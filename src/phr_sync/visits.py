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

A doctor's name, in order: the doctors file (by Practitioner id, or by a name a
provider writes, which it then replaces; phr_sync.doctors), the exported
Practitioner, the reference's display, and a display written for the same id on
another reference. athenahealth writes ids only, except on CareTeam, which names the
Practitioner its visits reference bare; for the rest, the doctors file says who an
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


def _clean(text: Any) -> str:
    return re.sub(r"\s+", " ", text).strip() if isinstance(text, str) else ""


def _key(name: str) -> str:
    """How two names are the same name: case and spacing aside."""
    return _clean(name).casefold()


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


@dataclass
class Directory:
    """The Practitioner, Location and Organization records the export carried, by id,
    and what else names a Practitioner (configured names, names on other references)."""

    practitioners: dict[str, str] = field(default_factory=dict)
    locations: dict[str, str] = field(default_factory=dict)
    organizations: dict[str, str] = field(default_factory=dict)
    # The doctors file, for this source: _key(Practitioner id or written name) -> name.
    names: dict[str, str] = field(default_factory=dict)
    # Practitioner id -> a name written for it on some reference (athena's CareTeam).
    seen_as: dict[str, str] = field(default_factory=dict)

    @classmethod
    def of(
        cls, resources: Iterable[dict[str, Any]], names: dict[str, str] | None = None
    ) -> Directory:
        d = cls(names=dict(names or {}))
        resources = list(resources)
        for r in resources:
            for ref in _practitioner_refs(r):
                pid, display = _practitioner_id(ref), _clean(ref.get("display"))
                if pid and display and _key(display) not in _GENERIC:
                    d.seen_as.setdefault(pid, display)
            rid = r.get("id")
            if not isinstance(rid, str):
                continue
            rtype = r.get("resourceType")
            if rtype == "Practitioner" and person_name(r):
                d.practitioners[rid] = person_name(r)
            elif rtype == "Location" and _clean(r.get("name")):
                d.locations[rid] = _clean(r["name"])
            elif rtype == "Organization" and _clean(r.get("name")):
                d.organizations[rid] = _clean(r["name"])
        return d

    def named(self, ref: Any, rtype: str) -> tuple[str | None, str]:
        """(id, name) for a reference to ``rtype``: the record's own name when the
        export has it, else the reference's display. ("", "") when neither."""
        if not isinstance(ref, dict):
            return None, ""
        match = _REFERENCE.search(str(ref.get("reference") or ""))
        rid = match.group("id") if match and match.group("type") == rtype else None
        table = {
            "Practitioner": self.practitioners,
            "Location": self.locations,
            "Organization": self.organizations,
        }[rtype]
        if match and match.group("type") != rtype:
            return None, ""  # a reference to something else (RelatedPerson, ...)
        doctor = rtype == "Practitioner"
        if doctor and rid is not None and _key(rid) in self.names:
            return rid, self.names[_key(rid)]
        if rid is not None and rid in table:
            name = table[rid]
        else:
            name = _clean(ref.get("display"))
            if _key(name) in _GENERIC:
                name = ""
            if doctor and not name and rid is not None:
                name = self.seen_as.get(rid, "")
        if doctor:
            name = self.names.get(_key(name), name)
        return rid, name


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
    first. What the doctors file could fill in is the unnamed list."""
    named: dict[str, DoctorTally] = {}
    unnamed: dict[str, DoctorTally] = {}
    for r in resources:
        mine: set[tuple[bool, str]] = set()
        for ref in _practitioner_refs(r):
            rid, name = directory.named(ref, "Practitioner")
            # A Practitioner reference always has an id; a name, only sometimes.
            mine.add((True, name) if name else (False, str(rid)))
        for is_named, who in mine:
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
    doctor_names: dict[str, str] | None = None,
) -> list[Visit]:
    """Pure: the doctors and facility each Encounter names."""
    d = Directory.of(resources, doctor_names)
    visits = []
    for r in resources:
        if r.get("resourceType") != "Encounter" or not isinstance(r.get("id"), str):
            continue
        doctors: list[tuple[str | None, str]] = []
        seen: set[str] = set()
        for p in r.get("participant") or []:
            if not isinstance(p, dict):
                continue
            rid, name = d.named(p.get("individual"), "Practitioner")
            if name and _key(name) not in seen:
                seen.add(_key(name))
                doctors.append((rid, name))
        org_id, org = d.named(r.get("serviceProvider"), "Organization")
        place = ""
        for loc in r.get("location") or []:
            if isinstance(loc, dict):
                place = d.named(loc.get("location"), "Location")[1]
                if place:
                    break
        if place and _key(place) != _key(org):
            facility, parent, facility_org = place, org, None
        else:
            facility, parent = org, ""
            facility_org = org_id if org_id in d.organizations else None
        if doctors or facility:
            visits.append(
                Visit(
                    exam_id=stable_id(source_key, "Encounter", r["id"]),
                    doctors=doctors,
                    facility=facility,
                    parent=parent,
                    organization_id=(
                        stable_id(source_key, "Organization", facility_org)
                        if facility_org
                        else None
                    ),
                )
            )
    return visits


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


def apply(
    visits: list[Visit], *, ha: HealthAssistant, patient_id: str, source_key: str
) -> VisitStats:
    stats = VisitStats(visits=len(visits))
    if not visits:
        return stats
    exams = {str(e["id"]): e for e in ha.examinations(patient_id) if e.get("id")}
    stats.missing = sum(1 for v in visits if v.exam_id not in exams)
    visits = [v for v in visits if v.exam_id in exams]
    if not visits:
        return stats
    doctors = _Names(ha.doctors())
    orgs = _Names(ha.organizations())

    def doctor_id(rid: str | None, name: str) -> str:
        if rid is not None:
            imported = stable_id(source_key, "Practitioner", rid)
            if imported in doctors.ids:
                return imported
        found = doctors.by_name.get(_key(name))
        if found is None:
            found = str(ha.create_doctor({"name": name})["id"])
            doctors.by_name[_key(name)] = found
            doctors.ids.add(found)
            stats.doctors_created += 1
        return found

    def org_id(name: str, parent: str | None = None) -> str:
        found = orgs.by_name.get(_key(name))
        if found is None:
            body: dict[str, Any] = {"name": name, "org_type": "OTHER"}
            if parent:
                body["part_of_id"] = parent
            found = str(ha.create_organization(body)["id"])
            orgs.by_name[_key(name)] = found
            orgs.ids.add(found)
            stats.facilities_created += 1
        return found

    for v in visits:
        exam = exams[v.exam_id]
        fields: dict[str, Any] = {}
        have = [
            str(x["id"]) for x in exam.get("doctors") or [] if isinstance(x, dict) and x.get("id")
        ]
        want = [doctor_id(rid, name) for rid, name in v.doctors]
        if any(w not in have for w in want):
            fields["doctor_ids"] = list(dict.fromkeys([*have, *want]))
        if (
            v.facility
            and not (exam.get("organization") or {}).get("id")
            and not exam.get("organization_id")
        ):
            if v.organization_id and v.organization_id in orgs.ids:
                fields["organization_id"] = v.organization_id
            else:
                parent = org_id(v.parent) if v.parent else None
                fields["organization_id"] = org_id(v.facility, parent)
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
    doctor_names: dict[str, str] | None = None,
) -> VisitStats:
    return apply(
        plan(resources, source_key=source_key, doctor_names=doctor_names),
        ha=ha,
        patient_id=patient_id,
        source_key=source_key,
    )
