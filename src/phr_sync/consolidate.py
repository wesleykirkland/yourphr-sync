"""Merge the Health Assistant doctors that are one person.

Two sources spell a doctor differently ("Jane Smith, MD", "S.,SMITH JANE"), and
a doctor created from a visit's name sits beside the imported Practitioner of the same name.
Doctors are one person when their names are the same name (case and spacing aside) or when the
config file's ``[[doctor]]`` tables give them the same ``name``/``aliases``. Each group keeps one
doctor: an imported Practitioner (its id is a version-5 UUID) when there is one, else the one
already named right, else the one with the most details, else the first by id. The keeper takes
the config's name and any detail (specialty, phone, ...) it lacks and a duplicate has, and every
visit of the patient that named a duplicate names the keeper instead. A doctor with no duplicate
is renamed too when the config names it differently.

It runs before the sources, so a visit finds its doctor under the config's name instead of adding
a second one, and again after them, for what they brought. ``MergeStats.rows`` tells visits.py
which doctor was kept: a duplicate left behind can carry the same name, or be the imported row.

Deleting the duplicates is a separate step (``PHR_SYNC_MERGE_DOCTORS=delete``): doctors are
shared by every patient of the household and phr-sync sees only its own patient's visits, so a
delete would also unlink another patient's visits. It also needs a Health Assistant account
that may delete doctors. Without it the duplicates stay, on no visit, and are counted.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, field
from typing import Any

from phr_sync.clients import HealthAssistant, SyncError
from phr_sync.doctors import DoctorMap
from phr_sync.visits import _clean, _key

log = logging.getLogger("phr_sync")


# What a keeper takes from a duplicate when it has none itself. The licence is sent on its own,
# last: Health Assistant refuses one on a doctor that had no specialty before the request.
_DETAILS = (
    "specialty_concept_id",
    "email",
    "phone",
    "telecom",
    "address",
    "office_number",
    "office_details",
)
_LICENSE = "license_number"


@dataclass
class Group:
    name: str  # what the keeper is called
    keep: dict[str, Any]
    duplicates: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class MergeStats:
    groups: int = 0
    visits: int = 0  # visits that now name the keeper
    renamed: int = 0
    deleted: int = 0
    remaining: int = 0  # duplicates still in Health Assistant
    rows: dict[str, str] = field(default_factory=dict)  # _key(name) -> the keeper's id


def _imported(row: dict[str, Any]) -> bool:
    try:
        return uuid.UUID(str(row["id"])).version == 5
    except ValueError:
        return False


def _rank(row: dict[str, Any], key: str) -> tuple[bool, bool, int, str]:
    """Sorts the doctor to keep first. Stable once merged: the keeper is then named right and
    has every detail its duplicates have."""
    details = sum(1 for f in (*_DETAILS, _LICENSE) if row.get(f))
    return not _imported(row), _key(row["name"]) != key, -details, str(row["id"])


def _keeper_first(members: list[dict[str, Any]], key: str) -> list[dict[str, Any]]:
    return sorted(members, key=lambda r: _rank(r, key))


def plan(rows: list[dict[str, Any]], doctors: DoctorMap) -> list[Group]:
    """The doctors that are one person, and each lone doctor the config renames."""
    names = doctors.written_names()
    buckets: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row.get("id") and _clean(row.get("name")):
            key = _key(names.of(_clean(row["name"])))
            buckets.setdefault(key, []).append(row)
    groups = []
    for key, members in buckets.items():
        keep, *rest = _keeper_first(members, key)
        name = names.of(_clean(keep["name"]))
        if rest or _clean(keep["name"]) != name:
            groups.append(Group(name, keep, rest))
    return sorted(groups, key=lambda g: g.name)


def _repoint(ha: HealthAssistant, patient_id: str, groups: list[Group]) -> int:
    keeper = {str(d["id"]): str(g.keep["id"]) for g in groups for d in g.duplicates}
    changed = 0
    for exam in ha.examinations(patient_id):
        ids = [str(d["id"]) for d in exam.get("doctors") or [] if d.get("id")]
        if not any(i in keeper for i in ids):
            continue
        new = list(dict.fromkeys(keeper.get(i, i) for i in ids))
        ha.update_examination(str(exam["id"]), {"doctor_ids": new})
        changed += 1
    return changed


def _missing(group: Group, names: tuple[str, ...]) -> dict[str, Any]:
    """The details in ``names`` the keeper lacks and a duplicate has."""
    out = {}
    for name in names:
        if not group.keep.get(name):
            value = next((d[name] for d in group.duplicates if d.get(name)), None)
            if value:
                out[name] = value
    return out


def _fill_details(ha: HealthAssistant, groups: list[Group]) -> None:
    for g in groups:
        details, license_number = _missing(g, _DETAILS), _missing(g, (_LICENSE,))
        if not g.keep.get("specialty_concept_id") and "specialty_concept_id" not in details:
            license_number = {}  # Health Assistant refuses a licence without a specialty
        try:
            for fields in (details, license_number):
                if fields:
                    ha.update_doctor(str(g.keep["id"]), fields)
        except SyncError as exc:
            log.warning("doctors: cannot copy details to %s (%s)", g.keep["id"], exc)


def _rename(ha: HealthAssistant, groups: list[Group]) -> int:
    renamed = 0
    for g in groups:
        if _clean(g.keep["name"]) == g.name:
            continue
        try:
            ha.update_doctor(str(g.keep["id"]), {"name": g.name})
        except SyncError as exc:
            log.warning(
                "doctors: cannot rename %s to %r (%s); left as is", g.keep["id"], g.name, exc
            )
            return renamed
        renamed += 1
    return renamed


def _delete(ha: HealthAssistant, groups: list[Group]) -> int:
    deleted = 0
    for g in groups:
        for dup in g.duplicates:
            try:
                ha.delete_doctor(str(dup["id"]))
            except SyncError as exc:
                log.warning("doctors: cannot delete duplicates (%s); leaving the rest", exc)
                return deleted
            deleted += 1
    return deleted


def merge(
    ha: HealthAssistant, patient_id: str, doctors: DoctorMap, *, delete: bool = False
) -> MergeStats:
    """Merge the duplicate doctors; raises SyncError when Health Assistant fails."""
    groups = plan(ha.doctors(), doctors)
    merged = [g for g in groups if g.duplicates]
    stats = MergeStats(groups=len(merged), rows={_key(g.name): str(g.keep["id"]) for g in groups})
    if merged:
        stats.visits = _repoint(ha, patient_id, merged)
        _fill_details(ha, merged)
    stats.renamed = _rename(ha, groups)
    if delete:
        stats.deleted = _delete(ha, groups)
    stats.remaining = sum(len(g.duplicates) for g in groups) - stats.deleted
    return stats
