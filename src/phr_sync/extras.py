"""What Health Assistant's bundle import cannot store, carried another way.

The bundle import (Health Assistant ``restore_fhir``) stores 11 types phr-sync uses and
skips the rest, DocumentReference included. Two more routes reach the records:

- **Provider notes.** A DocumentReference with an inline text attachment (HTML or
  plain text) becomes text. A note that belongs to a visit is folded into that
  Encounter's notes (``reasonCode[0].text``, the only Encounter text Health
  Assistant keeps), below the visit type; :func:`attach_notes` does it before
  digests are taken, so a new note re-sends its visit.
- **Everything else** (immunizations, procedures, orders, ..., and notes with no
  visit) becomes a Health Assistant *clinical event*: a title, a dated
  description, a code, and a link to the visit. :func:`to_events` builds them;
  ``event_metadata.phr_sync_key`` is the resource's stable id, so a re-send
  updates the same event.

Attachments behind a ``Binary/...`` URL are fetched by YourPHR (v3.28+) and their
bytes inlined by :mod:`phr_sync.documents` before this runs, so a URL-only HTML
note reads like an inline one. Those YourPHR could not fetch are counted, not sent.
"""

from __future__ import annotations

import base64
import binascii
import copy
import hashlib
import html
import json
import re
from collections import Counter
from html.parser import HTMLParser
from typing import Any

from phr_sync import visits
from phr_sync.transform import _concept_text, stable_id

NOTES_FIELD = "_phr_sync_notes"  # on an Encounter copy; never sent as is

# Types sent as clinical events, with the label that starts each title.
# (Immunization goes to Health Assistant's Vaccinations instead: vaccines.py.)
EVENT_TYPES = {
    "Procedure": "Procedure",
    "ServiceRequest": "Order",
    "MedicationAdministration": "Medication given",
    "FamilyMemberHistory": "Family history",
    "CareTeam": "Care team",
    "Coverage": "Coverage",
    "QuestionnaireResponse": "Questionnaire",
    "DocumentReference": "Note",
    # Health Assistant has no appointments (its calendar publishes its own visits out), so
    # past and upcoming appointments are events, dated by their start.
    "Appointment": "Appointment",
}

_RESOLVED = {
    "completed",
    "entered-in-error",
    "stopped",
    "revoked",
    "inactive",
    "amended",
}
_ACTIVE = {"active", "in-progress", "on-hold", "draft", "requested", "preparation"}
# FHIR system -> Health Assistant coding-system registry id (app/core/coding_systems.py).
# v0.12.2 knew only loinc/snomed; since v0.15 the event schema validates against
# the registry, so any of these is accepted. A system not listed is not sent.
_CODING_SYSTEMS = {
    "http://loinc.org": "loinc",
    "http://snomed.info/sct": "snomed",
    "http://hl7.org/fhir/sid/icd-10-cm": "icd10cm",
    "http://hl7.org/fhir/sid/icd-10": "icd10",
    "http://hl7.org/fhir/sid/cvx": "cvx",
    "http://www.nlm.nih.gov/research/umls/rxnorm": "rxnorm",
}
_MAX_NOTE = 20000  # characters per note, so one huge attachment cannot bloat a row


class _Text(HTMLParser):
    """HTML to readable plain text: block elements become line breaks."""

    _BLOCK: frozenset[str] = frozenset(
        {"p", "div", "br", "tr", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table"}
    )
    _SKIP: frozenset[str] = frozenset({"script", "style", "head", "title"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self._SKIP:
            self._skip += 1
        elif tag in self._BLOCK:
            self.parts.append("\n")
        elif tag in ("td", "th"):
            self.parts.append("  ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP and self._skip:
            self._skip -= 1
        elif tag in self._BLOCK:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip:
            self.parts.append(data)


def html_to_text(markup: str) -> str:
    parser = _Text()
    parser.feed(markup)
    parser.close()
    text = html.unescape("".join(parser.parts))
    lines = [re.sub(r"[ \t\xa0]+", " ", line).strip() for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def note_text(doc: dict[str, Any]) -> str | None:
    """The readable text of a DocumentReference's inline attachments, if any."""
    out = []
    for content in doc.get("content") or []:
        att = (content or {}).get("attachment") or {}
        data, ctype = (
            att.get("data"),
            (att.get("contentType") or "").split(";")[0].strip(),
        )
        if not isinstance(data, str) or ctype not in (
            "text/html",
            "text/plain",
            "text/xml",
        ):
            continue
        try:
            raw = base64.b64decode(data, validate=False).decode("utf-8", errors="replace")
        except (binascii.Error, ValueError):
            continue
        text = raw.strip() if ctype == "text/plain" else html_to_text(raw)
        if text:
            out.append(text)
    if not out:
        return None
    joined = "\n\n".join(out)
    return joined if len(joined) <= _MAX_NOTE else joined[:_MAX_NOTE] + "\n[... truncated]"


def _ref_id(ref: Any, rtype: str) -> str | None:
    value = (ref or {}).get("reference") if isinstance(ref, dict) else None
    if isinstance(value, str) and value.startswith(f"{rtype}/"):
        return value.split("/", 1)[1].split("/")[0]
    return None


def _note_encounter(doc: dict[str, Any], encounters: set[str]) -> str | None:
    for ref in (doc.get("context") or {}).get("encounter") or []:
        rid = _ref_id(ref, "Encounter")
        if rid in encounters:
            return rid
    return None


def _note_heading(doc: dict[str, Any]) -> str:
    kind = _concept_text(doc.get("type")) or "Note"
    when = (doc.get("date") or "")[:10]
    authors = [a.get("display") for a in doc.get("author") or [] if isinstance(a, dict)]
    who = ", ".join(a for a in authors if a)
    return " · ".join(p for p in (kind, when, who) if p)


class ExtrasStats:
    def __init__(self) -> None:
        self.notes_on_visits = 0
        self.notes_as_events = 0
        self.attachments_unreachable = 0
        self.events: Counter = Counter()


def attach_notes(resources: list[dict[str, Any]], stats: ExtrasStats) -> list[dict[str, Any]]:
    """The export with each visit's text notes stored on a copy of its Encounter."""
    encounters = {
        r["id"]
        for r in resources
        if r.get("resourceType") == "Encounter" and isinstance(r.get("id"), str)
    }
    notes: dict[str, list[tuple[str, str]]] = {}
    for r in resources:
        if r.get("resourceType") != "DocumentReference":
            continue
        # A URL with no bytes: YourPHR has not fetched it (or cannot; documents.py).
        if any(
            att.get("url") and not att.get("data")
            for att in (((c or {}).get("attachment") or {}) for c in r.get("content") or [])
        ):
            stats.attachments_unreachable += 1
        text = note_text(r)
        if text is None:
            continue
        enc = _note_encounter(r, encounters)
        if enc:
            notes.setdefault(enc, []).append(((r.get("date") or ""), f"{_note_heading(r)}\n{text}"))
    out = []
    for r in resources:
        if r.get("resourceType") == "Encounter" and r.get("id") in notes:
            r = copy.copy(r)
            r[NOTES_FIELD] = [n for _, n in sorted(notes[r["id"]])]
            stats.notes_on_visits += len(r[NOTES_FIELD])
        out.append(r)
    return out


def fit_encounter_notes(body: dict[str, Any]) -> None:
    """Append the attached notes to reasonCode[0].text (Health Assistant's notes)."""
    notes = body.pop(NOTES_FIELD, None)
    if not notes:
        return
    reasons = body.get("reasonCode") or []
    head = _concept_text(reasons[0]) if reasons else None
    text = "\n\n".join([head, *notes] if head else notes)
    first = {"text": text}
    body["reasonCode"] = [first, *reasons[1:]] if reasons and head else [first, *reasons]


def _when(r: dict[str, Any]) -> str | None:
    for key in (
        "start",
        "occurrenceDateTime",
        "performedDateTime",
        "effectiveDateTime",
        "authoredOn",
        "authored",
        "date",
        "recorded",
    ):
        if isinstance(r.get(key), str):
            return r[key]
    for key in ("performedPeriod", "occurrencePeriod", "effectivePeriod", "period"):
        period = r.get(key)
        if isinstance(period, dict) and isinstance(period.get("start") or period.get("end"), str):
            return period.get("start") or period.get("end")
    return None


def _iso(value: str | None) -> str | None:
    """A datetime Health Assistant's schema accepts (a bare date gains midnight UTC)."""
    if not value:
        return None
    if len(value) == 4:
        value += "-01-01"
    if len(value) == 7:
        value += "-01"
    return value + "T00:00:00Z" if len(value) == 10 else value


def _main_concept(r: dict[str, Any]) -> dict[str, Any] | None:
    for key in ("vaccineCode", "code", "medicationCodeableConcept", "type", "category"):
        value = r.get(key)
        if isinstance(value, list):
            value = value[0] if value else None
        if isinstance(value, dict) and _concept_text(value):
            return value
    return None


def _title(r: dict[str, Any]) -> str:
    rtype = r["resourceType"]
    label = EVENT_TYPES[rtype]
    if rtype == "FamilyMemberHistory":
        who = _concept_text(r.get("relationship")) or "relative"
        conditions = [_concept_text(c.get("code")) for c in r.get("condition") or []]
        what = ", ".join(c for c in conditions if c)
        return f"{label}: {who}" + (f": {what}" if what else "")
    if rtype == "CareTeam":
        return f"{label}: {r.get('name') or _concept_text(_main_concept(r)) or 'team'}"
    if rtype == "Appointment":
        what = next(
            (t for t in (_concept_text(c) for c in r.get("serviceType") or []) if t),
            _concept_text(r.get("appointmentType")) or r.get("description") or "visit",
        )
        where = next(
            (
                (p.get("actor") or {}).get("display")
                for p in r.get("participant") or []
                if isinstance(p, dict)
                and str((p.get("actor") or {}).get("reference", "")).startswith("Location/")
                and (p.get("actor") or {}).get("display")
            ),
            None,
        )
        status = str(r.get("status") or "").lower()
        flag = {"cancelled": " (cancelled)", "noshow": " (no-show)"}.get(status, "")
        return f"{label}: {what}" + (f" at {where}" if where else "") + flag
    if rtype == "Coverage":
        payors = [p.get("display") for p in r.get("payor") or [] if isinstance(p, dict)]
        plan = next((p for p in payors if p), None) or _concept_text(r.get("type"))
        return f"{label}: {plan or 'plan'}"
    if rtype == "QuestionnaireResponse":
        q = r.get("questionnaire")
        return f"{label}: {q.rsplit('/', 1)[-1] if isinstance(q, str) else 'response'}"
    if rtype == "DocumentReference":
        return f"{label}: {_note_heading(r)}"
    return f"{label}: {_concept_text(_main_concept(r)) or rtype}"


def _displays(node: Any, out: list[str], depth: int = 0) -> None:
    """Human-readable leaves worth keeping: display names, texts, notes."""
    if depth > 6:
        return
    if isinstance(node, dict):
        for key, value in node.items():
            if key in ("display", "text") and isinstance(value, str) and value.strip():
                out.append(value.strip())
            elif key not in (
                "meta",
                "id",
                "extension",
                "identifier",
                "contained",
                "data",
            ):
                _displays(value, out, depth + 1)
    elif isinstance(node, list):
        for item in node:
            _displays(item, out, depth + 1)


def _qr_answers(r: dict[str, Any]) -> list[str]:
    lines: list[str] = []

    def walk(items: Any) -> None:
        for item in items or []:
            answers = []
            for a in item.get("answer") or []:
                for k, v in a.items():
                    if k.startswith("value"):
                        answers.append(
                            _concept_text(v) or v.get("display") if isinstance(v, dict) else str(v)
                        )
                walk(a.get("item"))
            if answers:
                lines.append(
                    f"{item.get('text') or item.get('linkId')}: {', '.join(filter(None, answers))}"
                )
            walk(item.get("item"))

    walk(r.get("item"))
    return lines


# Who did what, per event type: (field, inner reference key or None, label). A clinical
# event has no doctor of its own in Health Assistant, so the names go in its
# description, labelled, and out of the unlabelled list of displays.
_PEOPLE: dict[str, tuple[tuple[str, str | None, str], ...]] = {
    "Procedure": (("performer", "actor", "Performed by"),),
    "ServiceRequest": (
        ("requester", None, "Ordered by"),
        ("performer", None, "Performed by"),
    ),
    "MedicationAdministration": (("performer", "actor", "Given by"),),
    "CareTeam": (("participant", "member", "Care team member"),),
    "Appointment": (("participant", "actor", "With"),),
}


def _people(r: dict[str, Any], directory: visits.Directory) -> list[str]:
    """Labelled names of the Practitioners an event names (visits.Directory: the
    exported Practitioner's name, else the reference's display)."""
    lines = []
    for fld, inner, label in _PEOPLE.get(r["resourceType"], ()):
        value = r.get(fld)
        names: list[str] = []
        for item in value if isinstance(value, list) else [value]:
            ref = item.get(inner) if inner and isinstance(item, dict) else item
            if r["resourceType"] == "Appointment" and not str(
                ref.get("reference", "") if isinstance(ref, dict) else ""
            ).startswith("Practitioner/"):
                continue  # rooms and devices are participants too, named but not people
            name = directory.named(ref, "Practitioner")[1]
            if name and name not in names:
                names.append(name)
        if names:
            lines.append(f"{label}: {', '.join(names)}")
    return lines


def _description(r: dict[str, Any], directory: visits.Directory | None = None) -> str:
    rtype = r["resourceType"]
    lines = []
    if r.get("status"):
        lines.append(f"Status: {r['status']}")
    if rtype == "DocumentReference":
        text = note_text(r)
        if text:
            lines.append(text)
    elif rtype == "QuestionnaireResponse":
        lines.extend(_qr_answers(r))
    else:
        people = {fld for fld, _, _ in _PEOPLE.get(rtype, ())}
        lines.extend(_people(r, directory or visits.Directory()))
        said: tuple[str, ...] = ()
        if rtype == "Appointment":
            # Plain strings and a reason the display walk would list unlabelled.
            said = ("comment", "cancelationReason", "patientInstruction")
            reason = _concept_text(r.get("cancelationReason"))
            if reason:
                lines.append(f"Cancelled: {reason}")
            for fld, label in (
                ("comment", "Comment"),
                ("patientInstruction", "Instructions"),
            ):
                if isinstance(r.get(fld), str) and r[fld].strip():
                    lines.append(f"{label}: {r[fld].strip()}")
        seen: list[str] = []
        _displays(
            {
                k: v
                for k, v in r.items()
                if k not in ("subject", "patient", "beneficiary", *people, *said)
            },
            seen,
        )
        title = _title(r)
        lines.extend(dict.fromkeys(s for s in seen if s not in title))
    return "\n".join(lines)[:_MAX_NOTE]


# Appointment statuses (FHIR R4 appointmentstatus): still to come vs over, however it went.
# arrived / checked-in: the patient was there, whatever the provider never closed
# (Cerner can leave a past appointment "checked-in" for good).
_APPOINTMENT_ACTIVE = {"proposed", "pending", "booked", "waitlist"}
_APPOINTMENT_OVER = {
    "fulfilled",
    "arrived",
    "checked-in",
    "cancelled",
    "noshow",
    "entered-in-error",
}


def _status(r: dict[str, Any]) -> str:
    status = str(r.get("status") or "").lower()
    if r["resourceType"] == "Appointment":
        if status in _APPOINTMENT_ACTIVE:
            return "ACTIVE"
        return "RESOLVED" if status in _APPOINTMENT_OVER else "UNKNOWN"
    if status in _RESOLVED or r["resourceType"] in (
        "Immunization",
        "DocumentReference",
    ):
        return "RESOLVED"
    if status in _ACTIVE:
        return "ACTIVE"
    return "UNKNOWN"


# The systems Health Assistant v0.16.1 can write an event with. Any other registered
# one (icd10cm, rxnorm, cvx, ...) passes validation, is flushed as a plain string, and
# the create / update then fails serialising it (clinical_event.py to_dict:
# `self.coding_system.value`): HTTP 500, nothing saved, and the source's pass stops
# there (an Epic source's ICD-10-CM-only conditions, for one).
_WRITABLE_SYSTEMS = ("snomed", "loinc")


def _codes(r: dict[str, Any]) -> list[tuple[str, str]]:
    concept = _main_concept(r) or {}
    out = []
    for coding in concept.get("coding") or []:
        system = _CODING_SYSTEMS.get((coding or {}).get("system"))
        if system and (coding or {}).get("code"):
            out.append((system, str(coding["code"])))
    return out


def _code(r: dict[str, Any]) -> tuple[str | None, str | None]:
    """The event's coding: a SNOMED or LOINC one when the record has it (Health
    Assistant can write only those, see _WRITABLE_SYSTEMS), else none."""
    codes = _codes(r)
    for want in _WRITABLE_SYSTEMS:
        for system, code in codes:
            if system == want:
                return system, code
    return None, None


def to_events(
    resources: list[dict[str, Any]],
    *,
    source_key: str,
    patient_id: str,
    stats: ExtrasStats,
    doctor_names: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Clinical-event payloads (ClinicalEventCreate) for what the bundle cannot carry."""
    encounters = {
        r["id"]
        for r in resources
        if r.get("resourceType") == "Encounter" and isinstance(r.get("id"), str)
    }
    directory = visits.Directory.of(resources, doctor_names)
    events = []
    for r in resources:
        rtype, rid = r.get("resourceType"), r.get("id")
        if rtype not in EVENT_TYPES or not isinstance(rid, str):
            continue
        if rtype == "DocumentReference":
            # Visit notes already ride on their Encounter; textless ones have nothing.
            if note_text(r) is None or _note_encounter(r, encounters):
                continue
            stats.notes_as_events += 1
        enc = _ref_id(r.get("encounter"), "Encounter") or _note_encounter(r, encounters)
        when = _iso(_when(r))
        system, code = _code(r)
        status = _status(r)
        event: dict[str, Any] = {
            "patient_id": patient_id,
            "status": status,
            "title": _title(r)[:250],
            "description": _description(r, directory),
            "onset_date": when,
            "resolved_date": when if status == "RESOLVED" else None,
            "coding_system": system,
            "code": code,
            "event_metadata": {
                "phr_sync_key": stable_id(source_key, rtype, rid),
                "fhir": f"{rtype}/{rid}",
                "source": source_key,
                # Every code the record carries, the ones the event cannot hold too.
                **(
                    {"codes": [f"{s}|{c}" for s, c in _codes(r)]}
                    if any(s not in _WRITABLE_SYSTEMS for s, _ in _codes(r))
                    else {}
                ),
            },
            "examinations": (
                [{"examination_id": stable_id(source_key, "Encounter", enc)}]
                if enc in encounters
                else []
            ),
        }
        digest = hashlib.sha256(json.dumps(event, sort_keys=True).encode()).hexdigest()[:16]
        event["event_metadata"]["phr_sync_digest"] = digest
        events.append(event)
        stats.events[rtype] += 1
    return events
