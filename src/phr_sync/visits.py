"""Doctors and facility on each visit (Health Assistant examinations).

Health Assistant's Encounter import (fhir_to_encounter_orm) keeps serviceProvider as
the visit's organization and nothing about who saw the patient or where: it never
reads participant or location. And the records those point at (Practitioner,
Location, Organization) mostly never arrive: providers serve them "but not by
patient", so YourPHR does not fetch them, and phr-sync drops a reference to a record
it does not have. What survives is the reference's display, when the provider wrote
one (Cerner does; athenahealth does not).

So after the import, per visit:

- doctors: every participant.individual naming a Practitioner. The imported
  Practitioner row (its stable id) when the export carried that Practitioner, else a
  Health Assistant doctor found or made by name (the Practitioner's name, else the
  reference's display).
- facility: where it took place (location[0]), else serviceProvider. The imported
  Organization row when the export carried it, else an organization found or made by
  name; a location sits under its serviceProvider organization (part_of).

A doctor's name, in order: the config file (by Practitioner id, or by a name a
provider writes, which it then replaces; phr_sync.doctors), the exported
Practitioner, the reference's display, and a display written for the same id on
another reference. athenahealth writes ids only, except on CareTeam, which names the
Practitioner its visits reference bare; for the rest, the config file says who an
id is.

It only fills in: doctors are added, never removed (so a doctor added by hand
stays), and the facility is set only on a visit that has none (the import's
serviceProvider and a hand-picked facility both win). Visits that already match are
not written.
"""

from __future__ import annotations

import logging
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from typing import Any

from phr_sync.clients import HealthAssistant
from phr_sync.transform import _REFERENCE, stable_id

log = logging.getLogger("phr_sync")

# Displays that say what someone is, not who: Epic writes "Physician" (yourphr#280).
_GENERIC = {
    "attending",
    "consultant",
    "doctor",
    "nurse",
    "pcp",
    "physician",
    "provider",
    "unknown",
}
# The record types Directory keeps a name for, by id.
_RECORD_TYPES = ("Practitioner", "Location", "Organization")


def _clean(text: Any) -> str:
    return re.sub(r"\s+", " ", text).strip() if isinstance(text, str) else ""


def _key(name: str) -> str:
    """How two names are the same name: case and spacing aside."""
    return _clean(name).casefold()


class DoctorNames(dict[str, str]):
    """The config file for one source: ``_key(id or written name) -> name``, and the aliases
    written as ``/regex/``, which match a whole name (never an id)."""

    def __init__(
        self,
        exact: dict[str, str] | None = None,
        patterns: Iterable[tuple[re.Pattern[str], str]] = (),
    ) -> None:
        super().__init__(exact or {})
        self.patterns = tuple(patterns)
        self._matched: dict[str, str] = {}

    def of(self, name: str) -> str:
        """The configured name for a name a provider wrote, or that name itself. An exact alias
        wins, then a name the file already gives someone, then a pattern. A name that patterns
        of two doctors match is left alone: linking a visit to the wrong one is worse."""
        key = _key(name)
        if key in self:
            return self[key]
        if key not in self._matched:
            self._matched[key] = self._by_pattern(name)
        return self._matched[key] or name

    def _by_pattern(self, name: str) -> str:
        if not self.patterns or _key(name) in {_key(n) for n in self._people()}:
            return ""
        found = {_key(n): n for p, n in self.patterns if p.fullmatch(_clean(name))}
        if len(found) > 1:
            log.warning(
                "config file: %r matches the patterns of %s; left as written",
                name,
                " and ".join(repr(n) for n in found.values()),
            )
        return next(iter(found.values())) if len(found) == 1 else ""

    def _people(self) -> list[str]:
        return [*self.values(), *(n for _, n in self.patterns)]


def person_name(resource: dict[str, Any]) -> str:
    """A Practitioner's name: its first HumanName's text, else prefix given family suffix."""
    for name in resource.get("name") or []:
        if not isinstance(name, dict):
            continue
        if _clean(name.get("text")):
            return _clean(name["text"])
        parts = [
            *(name.get("prefix") or []),
            *(name.get("given") or []),
            name.get("family") or "",
            *(name.get("suffix") or []),
        ]
        joined = _clean(" ".join(p for p in parts if isinstance(p, str)))
        if joined:
            return joined
    return ""


def _practitioner_refs(node: Any) -> Iterator[dict[str, Any]]:
    """Every reference to a Practitioner anywhere in a resource."""
    if isinstance(node, dict):
        if _practitioner_id(node) is not None:
            yield node
        for value in node.values():
            yield from _practitioner_refs(value)
    elif isinstance(node, list):
        for value in node:
            yield from _practitioner_refs(value)


def _practitioner_id(ref: dict[str, Any]) -> str | None:
    match = _REFERENCE.search(str(ref.get("reference") or ""))
    return match.group("id") if match and match.group("type") == "Practitioner" else None


def _display(ref: dict[str, Any]) -> str:
    """A reference's display, unless it says what someone is rather than who."""
    name = _clean(ref.get("display"))
    return "" if _key(name) in _GENERIC else name


@dataclass
class Directory:
    """The Practitioner, Location and Organization records the export carried, by id,
    and what else names a Practitioner (configured names, names on other references)."""

    practitioners: dict[str, str] = field(default_factory=dict)
    locations: dict[str, str] = field(default_factory=dict)
    organizations: dict[str, str] = field(default_factory=dict)
    # The config file, for this source: _key(Practitioner id or written name) -> name.
    names: DoctorNames = field(default_factory=DoctorNames)
    # Practitioner id -> a name written for it on some reference (athena's CareTeam).
    seen_as: dict[str, str] = field(default_factory=dict)

    @classmethod
    def of(cls, resources: Iterable[dict[str, Any]], names: DoctorNames | None = None) -> Directory:
        d = cls(names=DoctorNames() if names is None else names)
        for r in resources:
            d._note_displays(r)
            d._add_record(r)
        return d

    def _table(self, rtype: str) -> dict[str, str]:
        return {
            "Practitioner": self.practitioners,
            "Location": self.locations,
            "Organization": self.organizations,
        }[rtype]

    def _note_displays(self, resource: dict[str, Any]) -> None:
        """The first name written for each Practitioner id on the resource's references."""
        for ref in _practitioner_refs(resource):
            pid, display = _practitioner_id(ref), _display(ref)
            if pid and display:
                self.seen_as.setdefault(pid, display)

    def _add_record(self, resource: dict[str, Any]) -> None:
        """A Practitioner, Location or Organization the export carried, by its name."""
        rid, rtype = resource.get("id"), resource.get("resourceType")
        if not isinstance(rid, str) or rtype not in _RECORD_TYPES:
            return
        name = person_name(resource) if rtype == "Practitioner" else _clean(resource.get("name"))
        if name:
            self._table(rtype)[rid] = name

    def named(self, ref: Any, rtype: str) -> tuple[str | None, str]:
        """(id, name) for a reference to ``rtype``: the record's own name when the
        export has it, else the reference's display. ("", "") when neither."""
        if not isinstance(ref, dict):
            return None, ""
        match = _REFERENCE.search(str(ref.get("reference") or ""))
        if match and match.group("type") != rtype:
            return None, ""  # a reference to something else (RelatedPerson, ...)
        rid = match.group("id") if match else None
        if rtype == "Practitioner":
            return rid, self._doctor_name(ref, rid)
        table = self._table(rtype)
        return rid, table[rid] if rid is not None and rid in table else _display(ref)

    def _doctor_name(self, ref: dict[str, Any], rid: str | None) -> str:
        """The config file by id, else the exported Practitioner, else the display (or
        one written for the id elsewhere); then the config file by that name."""
        if rid is not None and _key(rid) in self.names:
            return self.names[_key(rid)]
        if rid is not None and rid in self.practitioners:
            name = self.practitioners[rid]
        else:
            name = _display(ref) or self.seen_as.get(rid or "", "")
        return self.names.of(name)


def _doctors_in(resource: dict[str, Any], directory: Directory) -> set[tuple[bool, str]]:
    """(True, name) for each doctor the resource names, (False, id) for each it does not."""
    mine: set[tuple[bool, str]] = set()
    for ref in _practitioner_refs(resource):
        rid, name = directory.named(ref, "Practitioner")
        # A Practitioner reference always has an id; a name, only sometimes.
        mine.add((True, name) if name else (False, str(rid)))
    return mine


@dataclass
class DoctorTally:
    """One doctor (or one unnamed Practitioner id) and how much of a source names them."""

    who: str
    visits: int = 0
    records: int = 0


def doctor_report(
    resources: list[dict[str, Any]], directory: Directory
) -> tuple[list[DoctorTally], list[DoctorTally]]:
    """(named, unnamed): every doctor a source's records name, by name, and every
    Practitioner id nothing names, each with the visits and records naming them, most
    first. What the config file could fill in is the unnamed list."""
    named: dict[str, DoctorTally] = {}
    unnamed: dict[str, DoctorTally] = {}
    for r in resources:
        for is_named, who in _doctors_in(r, directory):
            book = named if is_named else unnamed
            tally = book.setdefault(_key(who) if is_named else who, DoctorTally(who))
            tally.records += 1
            if r.get("resourceType") == "Encounter":
                tally.visits += 1

    def order(t: DoctorTally) -> tuple[int, int, str]:
        return (-t.visits, -t.records, t.who)

    return sorted(named.values(), key=order), sorted(unnamed.values(), key=order)


@dataclass
class Visit:
    """What one Encounter says about its doctors and facility."""

    exam_id: str
    # (Practitioner id or None, name); the id finds the imported row when there is one.
    doctors: list[tuple[str | None, str]]
    facility: str
    # The organization the facility belongs to ('' when the facility IS it, or unknown).
    parent: str
    # The facility's Organization id when it is an exported Organization (an imported row).
    organization_id: str | None


def plan(
    resources: list[dict[str, Any]],
    *,
    source_key: str,
    doctor_names: DoctorNames | None = None,
) -> list[Visit]:
    """Pure: the doctors and facility each Encounter names."""
    d = Directory.of(resources, doctor_names)
    visits = []
    for r in resources:
        if r.get("resourceType") != "Encounter" or not isinstance(r.get("id"), str):
            continue
        visit = _visit(r, d, source_key)
        if visit is not None:
            visits.append(visit)
    return visits


def _visit_doctors(encounter: dict[str, Any], d: Directory) -> list[tuple[str | None, str]]:
    """The Encounter's named participants, once each."""
    doctors: list[tuple[str | None, str]] = []
    seen: set[str] = set()
    for p in encounter.get("participant") or []:
        if not isinstance(p, dict):
            continue
        rid, name = d.named(p.get("individual"), "Practitioner")
        if name and _key(name) not in seen:
            seen.add(_key(name))
            doctors.append((rid, name))
    return doctors


def _visit_place(encounter: dict[str, Any], d: Directory) -> str:
    """The first of the Encounter's locations that has a name, else ''."""
    for loc in encounter.get("location") or []:
        if isinstance(loc, dict):
            place = d.named(loc.get("location"), "Location")[1]
            if place:
                return place
    return ""


def _visit(encounter: dict[str, Any], d: Directory, source_key: str) -> Visit | None:
    """The Encounter's doctors and facility, or None when it names neither."""
    doctors = _visit_doctors(encounter, d)
    org_id, org = d.named(encounter.get("serviceProvider"), "Organization")
    place = _visit_place(encounter, d)
    if place and _key(place) != _key(org):
        facility, parent, facility_org = place, org, None
    else:
        facility, parent = org, ""
        facility_org = org_id if org_id in d.organizations else None
    if not doctors and not facility:
        return None
    return Visit(
        exam_id=stable_id(source_key, "Encounter", encounter["id"]),
        doctors=doctors,
        facility=facility,
        parent=parent,
        organization_id=(
            stable_id(source_key, "Organization", facility_org) if facility_org else None
        ),
    )


@dataclass
class VisitStats:
    visits: int = 0
    updated: int = 0
    doctors_created: int = 0
    facilities_created: int = 0
    missing: int = 0  # visits Health Assistant does not have (yet)


class _Names:
    """Health Assistant rows by id and by name, creating a missing name once."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.ids = {str(r["id"]) for r in rows if r.get("id")}
        self.by_name: dict[str, str] = {}
        for r in rows:
            if r.get("id") and _clean(r.get("name")):
                self.by_name.setdefault(_key(r["name"]), str(r["id"]))


class _Writer:
    """The examination fields one Visit adds, creating the doctors and organizations it
    names that Health Assistant does not have yet (once each)."""

    def __init__(
        self,
        ha: HealthAssistant,
        source_key: str,
        stats: VisitStats,
        doctor_rows: dict[str, str] | None = None,
    ) -> None:
        self.ha, self.source_key, self.stats = ha, source_key, stats
        self.doctor_rows = doctor_rows or {}
        self.doctors = _Names(ha.doctors())
        self.orgs = _Names(ha.organizations())

    def doctor_id(self, rid: str | None, name: str) -> str:
        # The doctor consolidate.py kept, before any other row that matches: a duplicate it
        # could not delete would be put back on the visit, and taken off again, every pass.
        kept = self.doctor_rows.get(_key(name))
        if kept is not None:
            return kept
        if rid is not None:
            imported = stable_id(self.source_key, "Practitioner", rid)
            if imported in self.doctors.ids:
                return imported
        found = self.doctors.by_name.get(_key(name))
        if found is None:
            found = str(self.ha.create_doctor({"name": name})["id"])
            self.doctors.by_name[_key(name)] = found
            self.doctors.ids.add(found)
            self.stats.doctors_created += 1
        return found

    def org_id(self, name: str, parent: str | None = None) -> str:
        found = self.orgs.by_name.get(_key(name))
        if found is None:
            body: dict[str, Any] = {"name": name, "org_type": "OTHER"}
            if parent:
                body["part_of_id"] = parent
            found = str(self.ha.create_organization(body)["id"])
            self.orgs.by_name[_key(name)] = found
            self.orgs.ids.add(found)
            self.stats.facilities_created += 1
        return found

    def facility_id(self, v: Visit) -> str:
        if v.organization_id and v.organization_id in self.orgs.ids:
            return v.organization_id
        parent = self.org_id(v.parent) if v.parent else None
        return self.org_id(v.facility, parent)

    def changes(self, v: Visit, exam: dict[str, Any]) -> dict[str, Any]:
        fields: dict[str, Any] = {}
        have = [
            str(x["id"]) for x in exam.get("doctors") or [] if isinstance(x, dict) and x.get("id")
        ]
        want = [self.doctor_id(rid, name) for rid, name in v.doctors]
        if any(w not in have for w in want):
            fields["doctor_ids"] = list(dict.fromkeys([*have, *want]))
        if (
            v.facility
            and not (exam.get("organization") or {}).get("id")
            and not exam.get("organization_id")
        ):
            fields["organization_id"] = self.facility_id(v)
        return fields


def apply(
    visits: list[Visit],
    *,
    ha: HealthAssistant,
    patient_id: str,
    source_key: str,
    doctor_rows: dict[str, str] | None = None,
) -> VisitStats:
    stats = VisitStats(visits=len(visits))
    if not visits:
        return stats
    exams = {str(e["id"]): e for e in ha.examinations(patient_id) if e.get("id")}
    stats.missing = sum(1 for v in visits if v.exam_id not in exams)
    visits = [v for v in visits if v.exam_id in exams]
    if not visits:
        return stats
    writer = _Writer(ha, source_key, stats, doctor_rows)
    for v in visits:
        fields = writer.changes(v, exams[v.exam_id])
        if fields:
            ha.update_examination(v.exam_id, fields)
            stats.updated += 1
    return stats


def sync_visits(
    resources: list[dict[str, Any]],
    *,
    ha: HealthAssistant,
    patient_id: str,
    source_key: str,
    doctor_names: DoctorNames | None = None,
    doctor_rows: dict[str, str] | None = None,
) -> VisitStats:
    return apply(
        plan(resources, source_key=source_key, doctor_names=doctor_names),
        ha=ha,
        patient_id=patient_id,
        source_key=source_key,
        doctor_rows=doctor_rows,
    )
