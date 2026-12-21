"""Merge the Health Assistant doctors that are one person.

Two sources spell a doctor differently ("Jane Smith, MD", "S.,SMITH JANE"), and
a doctor created from a visit's name sits beside the imported Practitioner of the same name.
Doctors are one person when their names are the same name (case and spacing aside) or when the
config file's ``[[doctor]]`` tables give them the same ``name``/``aliases``. Each group keeps one
doctor: an imported Practitioner (its id is a version-5 UUID) when there is one, else the first
by id. The keeper takes the config's name, and every visit of the patient that named a duplicate
names the keeper instead.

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


def _imported(row: dict[str, Any]) -> bool:
    try:
        return uuid.UUID(str(row["id"])).version == 5
    except ValueError:
        return False


def plan(rows: list[dict[str, Any]], doctors: DoctorMap) -> list[Group]:
    """The groups of two or more doctors that are one person."""
    named = {_key(n): d.name for d in doctors.doctors for n in (d.name, *d.aliases)}
    buckets: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        if row.get("id") and _clean(row.get("name")):
            key = _key(named.get(_key(row["name"]), row["name"]))
            buckets.setdefault(key, []).append(row)
    groups = []
    for members in buckets.values():
        if len(members) < 2:
            continue
        members.sort(key=lambda r: (not _imported(r), str(r["id"])))
        keep, rest = members[0], members[1:]
        name = named.get(_key(keep["name"]), _clean(keep["name"]))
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
    stats = MergeStats(groups=len(groups))
    if not groups:
        return stats
    stats.visits = _repoint(ha, patient_id, groups)
    stats.renamed = _rename(ha, groups)
    if delete:
        stats.deleted = _delete(ha, groups)
    stats.remaining = sum(len(g.duplicates) for g in groups) - stats.deleted
    return stats
