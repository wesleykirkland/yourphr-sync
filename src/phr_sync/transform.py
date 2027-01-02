"""Turn one YourPHR source export into Health Assistant transaction bundles.

Pure functions only, so the rules can be tested without either service.

Health Assistant matches an imported resource to an existing row only by a UUID
id (``app/core/converters.py`` ``to_uuid``). Provider ids are not UUIDs, so a
plain re-import would create every record again. Each resource therefore gets a
stable UUID derived from (source key, type, original id), every reference is
rewritten the same way, and each entry is a ``PUT Type/<uuid>``: Health
Assistant updates the row when it exists and creates it with that id when it
does not. Running the same export twice changes nothing.

Each provider brings its own Patient resource for the same person. Those are
dropped and every Patient reference points at the one Health Assistant patient
the sync is configured for, so records from all providers land on one chart.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
import uuid
from collections import Counter
from dataclasses import dataclass, field
from typing import Any

# Fixed namespace for phr-sync's ids. Never change it: every id already written
# to Health Assistant is derived from it, and a new namespace duplicates them all.
NAMESPACE = uuid.UUID("5f0c1d1e-7b8a-4c53-9a43-1f2d6e9b7c10")

# meta.tag system on every resource phr-sync writes. Changing it changes nothing
# else (ids and change detection do not depend on it).
TAG_SYSTEM = "https://github.com/wesleykirkland/yourphr-sync"

# The types Health Assistant's bundle import writes (docs/EXPORT_IMPORT.md section 4),
# minus Patient (collapsed, see above) and Provenance (Health Assistant records its
# own per imported entry). In dependency order, so a resource's targets are
# imported before it when a bundle is split into chunks.
# Immunization is importable since v0.15 (g8 _upsert_immunization) but stays out:
# that path sets no vaccine_catalog_id and no external_id, while vaccines.py links
# each vaccination to the catalog by CVX and keeps re-sends on one row.
IMPORTABLE_TYPES: tuple[str, ...] = (
    "Organization",
    "Practitioner",
    "Device",
    "Encounter",
    "Condition",
    "AllergyIntolerance",
    "MedicationRequest",
    "MedicationStatement",
    "Observation",
    "DiagnosticReport",
    "Communication",
)
_ORDER = {t: i for i, t in enumerate(IMPORTABLE_TYPES)}

# Where each patient-scoped type names its patient. A resource without it gets one,
# or Health Assistant would import it with no chart to show it on.
PATIENT_FIELD = {
    "Encounter": "subject",
    "Condition": "subject",
    "AllergyIntolerance": "patient",
    "MedicationRequest": "subject",
    "MedicationStatement": "subject",
    "Observation": "subject",
    "DiagnosticReport": "subject",
    "Communication": "subject",
}

# "Type/id", optionally absolute ("https://fhir.example/R4/Type/id") and/or with
# "/_history/<v>". FHIR ids are [A-Za-z0-9-.]{1,64}.
_REFERENCE = re.compile(
    r"(?:^|/)(?P<type>[A-Z][A-Za-z]+)/(?P<id>[A-Za-z0-9\-.]{1,64})(?:/_history/[^/]+)?$"
)
_URN_UUID = "urn:uuid:"


def stable_id(source_key: str, resource_type: str, resource_id: str) -> str:
    """The Health Assistant id for one source resource: same input, same UUID."""
    return str(uuid.uuid5(NAMESPACE, f"{source_key}\n{resource_type}\n{resource_id}"))


def resource_key(resource: dict[str, Any]) -> str | None:
    rtype, rid = resource.get("resourceType"), resource.get("id")
    return f"{rtype}/{rid}" if isinstance(rtype, str) and isinstance(rid, str) else None


def resource_digests(resources: list[dict[str, Any]]) -> dict[str, str]:
    """``Type/id`` -> a digest of the resource's content, for change detection.

    Only changed resources are sent: Health Assistant writes a Provenance row for
    every entry it updates, so re-sending a whole source on each change would grow
    the database with every sync.
    """
    out = {}
    for r in resources:
        key = resource_key(r)
        if key:
            canonical = json.dumps(r, sort_keys=True, separators=(",", ":"))
            out[key] = hashlib.sha256(canonical.encode()).hexdigest()[:32]
    return out


@dataclass
class ConvertStats:
    sent: Counter = field(default_factory=Counter)
    skipped: Counter = field(default_factory=Counter)
    patients_collapsed: int = 0
    references_dropped: int = 0
    patient_added: int = 0
    observations_separated: int = 0
    weights_converted: int = 0
    vitals_recoded: int = 0

    @property
    def sent_total(self) -> int:
        return sum(self.sent.values())


@dataclass
class _Context:
    source_key: str
    patient_id: str
    present: set[tuple[str, str]]
    by_bare_id: dict[str, str | None]
    stats: ConvertStats


def _resolve(ref: str, ctx: _Context) -> str | None:
    """The rewritten reference, or None when it points at nothing we import."""
    if ref.startswith(_URN_UUID):
        bare = ref[len(_URN_UUID) :]
        rtype = ctx.by_bare_id.get(bare)
        if rtype == "Patient":
            return f"Patient/{ctx.patient_id}"
        if rtype:
            return f"{rtype}/{stable_id(ctx.source_key, rtype, bare)}"
        return None
    match = _REFERENCE.search(ref)
    if not match:
        return None
    rtype, rid = match.group("type"), match.group("id")
    if rtype == "Patient":
        return f"Patient/{ctx.patient_id}"
    if (rtype, rid) in ctx.present:
        return f"{rtype}/{stable_id(ctx.source_key, rtype, rid)}"
    return None


def _rewrite(node: Any, ctx: _Context) -> Any:
    """Rewrite every Reference under ``node``. Returns None for a reference that
    resolved to nothing and carried nothing else, so the caller drops it."""
    if isinstance(node, list):
        out = [_rewrite(item, ctx) for item in node]
        return [item for item in out if item is not None]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for key, value in node.items():
        rewritten = _rewrite(value, ctx)
        if rewritten is None or (rewritten == [] and value != []):
            continue
        out[key] = rewritten
    ref = node.get("reference")
    if isinstance(ref, str) and not ref.startswith("#"):
        return _point_reference(out, ref, ctx)
    return out


def _point_reference(out: dict[str, Any], ref: str, ctx: _Context) -> dict[str, Any] | None:
    """``out`` (a rewritten Reference) pointing at ``ref``'s new id, or without the
    reference when it resolves to nothing; None if nothing else is left."""
    resolved = _resolve(ref, ctx)
    if resolved is not None:
        out["reference"] = resolved
        return out
    # A target we do not import (a type Health Assistant cannot store, or a
    # resource the export did not include). A dangling id would fail the
    # row, so keep only the human-readable part.
    out.pop("reference", None)
    ctx.stats.references_dropped += 1
    return out or None


def _concept_text(concept: Any) -> str | None:
    """A CodeableConcept's words: its text, else the first coding's display."""
    if not isinstance(concept, dict):
        return None
    if isinstance(concept.get("text"), str) and concept["text"].strip():
        return concept["text"].strip()
    for coding in concept.get("coding") or []:
        display = coding.get("display") if isinstance(coding, dict) else None
        if isinstance(display, str) and display.strip():
            return display.strip()
    return None


def _fit_encounter(body: dict[str, Any]) -> None:
    """Fill what Health Assistant's Encounter import reads (fhir_to_encounter_orm).

    It keeps only period.start (the examination date), reasonCode[0].text (the
    notes), serviceProvider and diagnosis displays, and ignores type. Providers
    often give only period.end (the date then shows as 1970), and describe the
    visit in type with no reasonCode (the examination shows nothing).
    """
    period = body.get("period")
    if isinstance(period, dict) and not period.get("start") and period.get("end"):
        period["start"] = period["end"]
    reasons = body.get("reasonCode")
    if not (isinstance(reasons, list) and reasons and _concept_text(reasons[0])):
        types = [t for t in (body.get("type") or []) if _concept_text(t)]
        if types:
            # Prepended, so the visit type is reasonCode[0] and any other reasons stay.
            body["reasonCode"] = [{"text": _concept_text(types[0])}, *(reasons or [])]


# Backbone lists whose items REQUIRE a reference (R4B, 1..1). When phr-sync drops
# that reference (a Location or Media it does not send), the item is left invalid,
# and Health Assistant rejects the whole bundle for one invalid resource. Such an
# item has nothing left worth showing, so it goes.
_REQUIRED_REFERENCE = {
    "Encounter": {"location": "location"},
    "DiagnosticReport": {"media": "link"},
}


def _drop_orphaned_items(rtype: str, body: dict[str, Any]) -> None:
    for list_field, required in _REQUIRED_REFERENCE.get(rtype, {}).items():
        items = body.get(list_field)
        if not isinstance(items, list):
            continue
        kept = [i for i in items if isinstance(i, dict) and i.get(required)]
        if kept:
            body[list_field] = kept
        else:
            body.pop(list_field, None)


def _fit_diagnostic_report(body: dict[str, Any]) -> None:
    _drop_orphaned_items("DiagnosticReport", body)


def _fit_encounter_all(body: dict[str, Any]) -> None:
    from phr_sync.extras import fit_encounter_notes  # extras imports this module

    _drop_orphaned_items("Encounter", body)
    _fit_encounter(body)
    fit_encounter_notes(body)


def _fit_condition(body: dict[str, Any]) -> None:
    """Fill what Health Assistant's Condition mapping reads (fhir_to_condition_orm).

    It becomes a clinical event titled from code.text only ("Untitled Condition"
    otherwise), dated from onsetDateTime / abatementDateTime only.
    """
    code = body.get("code")
    if isinstance(code, dict) and not code.get("text") and _concept_text(code):
        code["text"] = _concept_text(code)
    others = {k for k in body if k.startswith("onset")} - {
        "onsetDateTime",
        "onsetPeriod",
    }
    if not body.get("onsetDateTime") and not others:
        period = body.get("onsetPeriod") or {}
        onset = period.get("start") or period.get("end") or body.get("recordedDate")
        if isinstance(onset, str):
            body["onsetDateTime"] = onset
            body.pop("onsetPeriod", None)
    ab_others = {k for k in body if k.startswith("abatement")} - {
        "abatementDateTime",
        "abatementPeriod",
    }
    if not body.get("abatementDateTime") and not ab_others:
        period = body.get("abatementPeriod") or {}
        end = period.get("end") or period.get("start")
        if isinstance(end, str):
            body["abatementDateTime"] = end
            body.pop("abatementPeriod", None)


def _referenced_medication(
    res: dict[str, Any], target: Any, medications: dict[str, dict[str, Any]]
) -> dict[str, Any] | None:
    """The Medication ``target`` names: one in ``res``'s ``contained`` for a
    ``#local`` reference, else one from the export."""
    if not isinstance(target, str):
        return None
    if target.startswith("#"):
        return next(
            (
                c
                for c in res.get("contained") or []
                if isinstance(c, dict)
                and c.get("resourceType") == "Medication"
                and c.get("id") == target[1:]
            ),
            None,
        )
    match = _REFERENCE.search(target)
    if match and match.group("type") == "Medication":
        return medications.get(match.group("id"))
    return None


# Per-type fixes applied to every entry before it is sent.
def _name_medication(res: dict[str, Any], medications: dict[str, dict[str, Any]]) -> None:
    """Give a MedicationRequest/Statement the medicationCodeableConcept Health
    Assistant reads its name from (fhir_to_medication_request_orm and the statement
    mapping take ``code`` from it alone, and store "unknown" without it).

    Some providers (athenahealth) name the drug only by medicationReference to a
    Medication they serve "but not by patient", so YourPHR never fetches it and the
    reference carries just its display. Use the referenced Medication's code when the
    export or ``contained`` has it, else the display. medication[x] is a choice, so
    the reference goes. Runs before _rewrite, which would drop the reference.
    """
    if _concept_text(res.get("medicationCodeableConcept")):
        return
    ref = res.get("medicationReference")
    if not isinstance(ref, dict):
        return
    med = _referenced_medication(res, ref.get("reference"), medications)
    display = ref.get("display").strip() if isinstance(ref.get("display"), str) else ""
    code = med.get("code") if med else None
    if isinstance(code, dict) and _concept_text(code):
        concept = copy.deepcopy(code)
        concept["text"] = display or _concept_text(code)
    elif display:
        concept = {"text": display}
    else:
        return
    res.pop("medicationReference")
    res["medicationCodeableConcept"] = concept


_MEDICATION_TYPES = frozenset({"MedicationRequest", "MedicationStatement"})

# Health Assistant's medication.dosage is varchar(255); a longer dosage text fails
# the insert, and with it the whole bundle (fhir_to_medication*_orm read only the
# first dosage's text).
_DOSAGE_MAX = 255


def _fit_dosage(body: dict[str, Any], key: str) -> None:
    """Shortens a first dosage text that Health Assistant cannot store, and keeps the
    whole text on the note it does store (note[0].text, an unbounded column)."""
    dosages = body.get(key)
    first = dosages[0] if isinstance(dosages, list) and dosages else None
    text = first.get("text") if isinstance(first, dict) else None
    if not isinstance(text, str) or len(text) <= _DOSAGE_MAX:
        return
    first["text"] = text[: _DOSAGE_MAX - 1] + "\u2026"
    notes = body.get("note") if isinstance(body.get("note"), list) else []
    full = f"Dosage: {text}"
    if notes and isinstance(notes[0], dict):
        kept = notes[0].get("text")
        body["note"] = [{**notes[0], "text": f"{kept}\n\n{full}" if kept else full}, *notes[1:]]
    else:
        body["note"] = [{"text": full}, *notes]


def _fit_medication_request(body: dict[str, Any]) -> None:
    _fit_dosage(body, "dosageInstruction")


def _fit_medication_statement(body: dict[str, Any]) -> None:
    _fit_dosage(body, "dosage")


# Body weight, by LOINC code: the vital-signs profile's 29463-7 and the more specific
# measured / stated / estimated / clothed / usual codes.
_BODY_WEIGHT_CODES = frozenset(
    {"29463-7", "3141-9", "3142-7", "8335-2", "8350-1", "8351-9", "75292-3"}
)
# FHIR code-system URIs: defined with http://, never fetched.
_LOINC = "http://loinc.org"  # NOSONAR
_UCUM = "http://unitsofmeasure.org"
# kg per unit: the UCUM codes FHIR's Body Weight Units value set allows, plus the
# plain spellings found in ``unit`` when a provider sends no code.
_KG_PER = {
    "g": 0.001,
    "gram": 0.001,
    "grams": 0.001,
    "[lb_av]": 0.45359237,
    "lb": 0.45359237,
    "lbs": 0.45359237,
    "[oz_av]": 0.028349523125,
    "oz": 0.028349523125,
}


def _fit_observation(body: dict[str, Any]) -> bool:
    """Body weight in kg; True when it was converted.

    FHIR lets a provider send body weight in g, kg, [lb_av] or [oz_av], and some do
    send grams. Health Assistant converts a reading only to its biomarker's preferred
    unit, and has no gram unit at all, so one trend would hold 80 (kg) and 80000 (g)
    side by side. Every body weight goes over as kg. Other units are left alone.
    """
    codings = (body.get("code") or {}).get("coding") or []
    if not any(
        isinstance(c, dict) and c.get("system") == _LOINC and c.get("code") in _BODY_WEIGHT_CODES
        for c in codings
    ):
        return False
    q = body.get("valueQuantity")
    if not isinstance(q, dict) or q.get("system") not in (None, _UCUM):
        return False
    value = q.get("value")
    factor = _KG_PER.get(str(q.get("code") or q.get("unit") or ""))
    if factor is None or isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    body["valueQuantity"] = {
        **q,
        "value": round(value * factor, 3),
        "unit": "kg",
        "system": _UCUM,
        "code": "kg",
    }
    return True


# "Vital signs" as a whole. Epic puts it on every vital sign, often before the real code.
_VITAL_SIGNS_PANEL = "8716-3"
_BP_PANEL = "85354-9"
_BP_MARKERS = frozenset({"8480-6", "8462-4"})


def loinc_codes(concept: Any) -> list[str]:
    """The LOINC codes of a CodeableConcept, in order."""
    codings = concept.get("coding") if isinstance(concept, dict) else None
    return [
        c["code"]
        for c in codings or []
        if isinstance(c, dict) and c.get("system") == _LOINC and isinstance(c.get("code"), str)
    ]


def _fit_vital_codes(body: dict[str, Any]) -> bool:
    """Put the code that says what was measured first; True when the codes changed.

    Health Assistant files a reading under the biomarker of its first LOINC code alone.
    With 8716-3 first, pulse and respirations became one "Pulse" trend. That code is
    dropped when the reading has another. A reading with a systolic or diastolic
    component leads with the blood pressure panel code, whatever cuff code it came with.
    """
    codes = loinc_codes(body.get("code"))
    drop: set[str] = set()
    if set(codes) - {_VITAL_SIGNS_PANEL}:
        drop.add(_VITAL_SIGNS_PANEL)
    lead: list[dict[str, Any]] = []
    markers = {
        code
        for c in body.get("component") or []
        if isinstance(c, dict)
        for code in loinc_codes(c.get("code"))
    }
    if markers & _BP_MARKERS and codes[:1] != [_BP_PANEL]:
        drop.add(_BP_PANEL)
        lead = [{"system": _LOINC, "code": _BP_PANEL}]
    if not lead and not drop & set(codes):
        return False
    code = body.get("code") or {}
    kept = [
        c
        for c in code.get("coding") or []
        if not (isinstance(c, dict) and c.get("system") == _LOINC and c.get("code") in drop)
    ]
    body["code"] = {**code, "coding": [*lead, *kept]}
    return True


_FIT = {
    "Encounter": _fit_encounter_all,
    "DiagnosticReport": _fit_diagnostic_report,
    "Condition": _fit_condition,
    "MedicationRequest": _fit_medication_request,
    "MedicationStatement": _fit_medication_statement,
}


def _value_of(obs: dict[str, Any]) -> str:
    """A comparable rendering of an Observation's value(s)."""
    parts = {k: v for k, v in obs.items() if k.startswith("value") or k == "component"}
    return json.dumps(parts, sort_keys=True)


def _shift_seconds(value: str, seconds: int) -> str:
    """``value`` (FHIR dateTime) moved later by ``seconds``; a bare date gains a time."""
    from datetime import datetime, timedelta

    if "T" not in value:
        return f"{value}T00:00:{seconds:02d}Z" if len(value) == 10 else value
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return value
    out = (parsed + timedelta(seconds=seconds)).isoformat()
    return out.replace("+00:00", "Z") if value.endswith("Z") else out


def _collision_shifts(resources: list[dict[str, Any]]) -> dict[str, int]:
    """Seconds to move each Observation (by source id) so none are merged.

    For an Observation id it has not seen, Health Assistant's import
    (verbs._upsert_observation) updates any existing row with the same subject,
    effectiveDateTime and code.text instead of creating one. Two different results
    sharing a name and a timestamp (common for text-coded results) therefore
    overwrite each other. Each further distinct value in such a group moves one
    second later; identical duplicates are left to merge. Computed over the whole
    export, in its order, so a result gets the same time on every pass.
    """
    groups: dict[tuple[str, str], dict[str, int]] = {}
    shifts: dict[str, int] = {}
    for r in resources:
        when = r.get("effectiveDateTime")
        text = (r.get("code") or {}).get("text")
        rid = r.get("id")
        if r.get("resourceType") != "Observation" or not (
            isinstance(when, str) and text and isinstance(rid, str)
        ):
            continue
        seen = groups.setdefault((text, when), {})
        value = _value_of(r)
        if value not in seen:
            seen[value] = len(seen)
        if seen[value]:
            shifts[rid] = seen[value]
    return shifts


# Health Assistant's MedicationStatus -> the FHIR status its import maps back to it.
# MedicationRequest goes through fhir_to_medication_request_orm's status_map;
# MedicationStatement through .upper(), which only round-trips hyphen-free codes.
# A status with no entry here cannot be expressed, so that record is held back.
_HA_STATUS_TO_FHIR = {
    "MedicationRequest": {
        "ACTIVE": "active",
        "COMPLETED": "completed",
        "CANCELLED": "cancelled",
        "ENTERED_IN_ERROR": "entered-in-error",
        "STOPPED": "stopped",
        "ON_HOLD": "on-hold",
        "INTENDED": "draft",
        "UNKNOWN": "unknown",
    },
    "MedicationStatement": {
        "ACTIVE": "active",
        "COMPLETED": "completed",
        "INTENDED": "intended",
        "STOPPED": "stopped",
        "UNKNOWN": "unknown",
    },
}


def keep_medication_status(
    entries: list[dict[str, Any]], ha_status: dict[str, str]
) -> tuple[list[dict[str, Any]], int, int]:
    """Carry Health Assistant's current status into medications it already has,
    so a re-send updates the name, dose and notes but not a status set there.

    ``ha_status`` maps Health Assistant row id (the stable id) to its status.
    Returns (entries, kept, held_back): a record whose status has no FHIR form the
    import maps back to it (INACTIVE, or a hyphenated MedicationStatement status)
    is left out of this send rather than overwritten.
    """
    out: list[dict[str, Any]] = []
    kept = held_back = 0
    for entry in entries:
        res = entry["resource"]
        current = ha_status.get(res.get("id"))
        statuses = _HA_STATUS_TO_FHIR.get(res.get("resourceType"))
        if current is None or statuses is None:
            out.append(entry)
            continue
        fhir_status = statuses.get(current.upper())
        if fhir_status is None:
            held_back += 1
            continue
        if res.get("status") != fhir_status:
            res["status"] = fhir_status
            kept += 1
        out.append(entry)
    return out, kept, held_back


def _index(resources: list[dict[str, Any]]) -> tuple[set[tuple[str, str]], dict[str, str | None]]:
    """The (type, id) pairs we import, and each bare id's one type (None when ambiguous)."""
    present: set[tuple[str, str]] = set()
    by_bare_id: dict[str, str | None] = {}
    for r in resources:
        rtype, rid = r.get("resourceType"), r.get("id")
        if not isinstance(rtype, str) or not isinstance(rid, str):
            continue
        if rtype in _ORDER:
            present.add((rtype, rid))
        if rtype in _ORDER or rtype == "Patient":
            # A bare id seen under two types is ambiguous for urn:uuid references.
            by_bare_id[rid] = rtype if by_bare_id.get(rid, rtype) == rtype else None
    return present, by_bare_id


def _put_on_patient(body: dict[str, Any], rtype: str, patient_id: str, stats: ConvertStats) -> None:
    """Every patient-scoped resource ends up on the configured patient, including
    one whose subject was a target we could not keep (display text only)."""
    patient_field = PATIENT_FIELD.get(rtype)
    if not patient_field:
        return
    patient_ref = f"Patient/{patient_id}"
    current = body.get(patient_field)
    if not isinstance(current, dict) or current.get("reference") != patient_ref:
        kept = current if isinstance(current, dict) else {}
        body[patient_field] = {**kept, "reference": patient_ref}
        stats.patient_added += 1


def _to_body(
    r: dict[str, Any],
    rtype: str,
    rid: str,
    ctx: _Context,
    shifts: dict[str, int],
    medications: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """The Health Assistant resource for one export resource."""
    source = copy.deepcopy(r)
    if rtype in _MEDICATION_TYPES:
        _name_medication(source, medications)
    body = _rewrite(source, ctx) or {}
    body["resourceType"] = rtype
    body["id"] = stable_id(ctx.source_key, rtype, rid)
    fit = _FIT.get(rtype)
    if fit:
        fit(body)
    if rtype == "Observation" and _fit_observation(body):
        ctx.stats.weights_converted += 1
    if rtype == "Observation" and _fit_vital_codes(body):
        ctx.stats.vitals_recoded += 1
    if rtype == "Observation" and rid in shifts:
        body["effectiveDateTime"] = _shift_seconds(body["effectiveDateTime"], shifts[rid])
        ctx.stats.observations_separated += 1
    # Replace meta wholesale: the provider's versionId/lastUpdated are not ours,
    # and a meta.profile claim (US Core) would be checked against profiles
    # Health Assistant does not carry.
    body["meta"] = {
        "source": f"urn:phr-sync:{ctx.source_key}:{rtype}/{rid}",
        "tag": [{"system": TAG_SYSTEM, "code": "phr-sync"}],
    }
    _put_on_patient(body, rtype, ctx.patient_id, ctx.stats)
    return body


def to_ha_entries(
    resources: list[dict[str, Any]],
    *,
    source_key: str,
    patient_id: str,
    include: set[str] | None = None,
) -> tuple[list[dict[str, Any]], ConvertStats]:
    """Transaction-bundle entries for one source, in import order.

    ``resources`` is the whole export, so references to resources sent on an
    earlier pass still resolve; ``include`` (``Type/id`` keys) limits which of
    them become entries. None means all.
    """
    stats = ConvertStats()
    present, by_bare_id = _index(resources)
    ctx = _Context(source_key, patient_id, present, by_bare_id, stats)
    shifts = _collision_shifts(resources)
    medications = {
        r["id"]: r
        for r in resources
        if r.get("resourceType") == "Medication" and isinstance(r.get("id"), str)
    }

    entries: list[dict[str, Any]] = []
    for r in resources:
        rtype, rid = r.get("resourceType"), r.get("id")
        if rtype == "Patient":
            stats.patients_collapsed += 1
            continue
        if rtype not in _ORDER or not isinstance(rid, str):
            stats.skipped[str(rtype)] += 1
            continue
        if include is not None and f"{rtype}/{rid}" not in include:
            continue
        body = _to_body(r, rtype, rid, ctx, shifts, medications)
        entries.append(
            {
                "fullUrl": f"urn:uuid:{body['id']}",
                "resource": body,
                "request": {"method": "PUT", "url": f"{rtype}/{body['id']}"},
            }
        )
        stats.sent[rtype] += 1
    entries.sort(key=lambda e: _ORDER[e["resource"]["resourceType"]])
    return entries, stats


def transaction_bundles(entries: list[dict[str, Any]], chunk_size: int) -> list[dict[str, Any]]:
    """Split entries into transaction bundles of at most ``chunk_size`` (order kept)."""
    if chunk_size < 1:
        raise ValueError("chunk_size must be at least 1")
    return [
        {
            "resourceType": "Bundle",
            "type": "transaction",
            "entry": entries[i : i + chunk_size],
        }
        for i in range(0, len(entries), chunk_size)
    ]


def collection_bundle(resources: list[dict[str, Any]]) -> dict[str, Any]:
    """A plain collection bundle (what YourPHR's manual upload accepts)."""
    return {
        "resourceType": "Bundle",
        "type": "collection",
        "entry": [{"resource": r} for r in resources],
    }


def resources_of(bundle: dict[str, Any]) -> list[dict[str, Any]]:
    """The resources in a bundle, skipping malformed entries."""
    out = []
    for entry in bundle.get("entry") or []:
        resource = entry.get("resource") if isinstance(entry, dict) else None
        if isinstance(resource, dict):
            out.append(resource)
    return out


def source_key(source: dict[str, Any]) -> str:
    """What a source's ids are derived from: its FHIR server when it has one, so
    reconnecting the same provider keeps the same ids; else YourPHR's source id."""
    base = str(source.get("api_endpoint_base_url") or "").strip().rstrip("/")
    return base or str(source.get("id"))
