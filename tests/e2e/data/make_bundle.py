"""Writes alex-sample.json: one invented patient's records, as a provider would export
them. Everything here is made up; regenerate it with `python make_bundle.py` after a
change, and commit both.

What it exercises, by phr-sync's sync step (tests/e2e/test_e2e.py checks each):
  - bundle import: every type Health Assistant's import stores (Organization,
    Practitioner, Device, Encounter, Condition, AllergyIntolerance, MedicationRequest,
    MedicationStatement, Observation, DiagnosticReport, Communication), and what
    phr-sync fits on the way: a visit with only an end date, a medication named only by
    reference, two results with the same name and time, a dosage longer than Health
    Assistant stores (255)
  - visits: doctors from a bare Practitioner id (the config file's `ids`), a reference
    display (an `aliases` entry) and an exported Practitioner; facilities from a
    location display and from serviceProvider
  - events: every other type (Procedure, ServiceRequest, MedicationAdministration,
    FamilyMemberHistory, CareTeam, Coverage, QuestionnaireResponse, Appointments past and
    upcoming, a note with no visit), coded and uncoded; a condition linked to its visit
  - vaccinations: one CVX in Health Assistant's default catalog, one not
  - documents and notes: an HTML and a plain-text note, a PDF and a PNG

changed_bundle() is the same record as the provider later revised it (a dosage, an
order's status, a vaccination's lot): the change test uploads it over the first.
"""

from __future__ import annotations

import base64
import copy
import json
import struct
import zlib
from pathlib import Path

PATIENT = "e2e-patient"
REF = {"reference": f"Patient/{PATIENT}"}


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def _pdf(text: str) -> bytes:
    """A one-page PDF with one line of text, valid enough for any reader."""
    stream = f"BT /F1 18 Tf 72 720 Td ({text}) Tj ET".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R"
        b" /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out, offsets = bytearray(b"%PDF-1.4\n"), []
    for i, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += b"%d 0 obj\n%s\nendobj\n" % (i, body)
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objects) + 1)
    out += b"".join(b"%010d 00000 n \n" % o for o in offsets)
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (
        len(objects) + 1,
        xref,
    )
    return bytes(out)


def _png() -> bytes:
    """A 1x1 grey PNG."""

    def chunk(kind: bytes, data: bytes) -> bytes:
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", 1, 1, 8, 0, 0, 0, 0)
    pixels = zlib.compress(b"\x00\x80")
    return (
        b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", header) + chunk(b"IDAT", pixels) + chunk(b"IEND", b"")
    )


def _coding(system: str, code: str, display: str) -> dict:
    return {"coding": [{"system": system, "code": code, "display": display}], "text": display}


SNOMED = "http://snomed.info/sct"
# Longer than medication.dosage (varchar 255) holds.
LONG_DOSAGE = (
    "500 mg by mouth twice daily with meals. Start with one tablet in the evening for the"
    " first week, then add a morning tablet. Swallow whole; do not crush or chew. Take with"
    " a full glass of water. If a dose is missed, skip it rather than doubling the next one."
    " Check blood glucose before breakfast and record it."
)
LOINC = "http://loinc.org"


def _first_resources() -> list[dict]:
    visit_1 = {
        "resourceType": "Encounter",
        "id": "e2e-visit-1",
        "status": "finished",
        "class": {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "AMB"},
        "type": [_coding(SNOMED, "185349003", "Encounter for check up")],
        "subject": REF,
        "period": {"start": "2024-03-04T09:00:00Z", "end": "2024-03-04T09:30:00Z"},
        # A bare id: only the config file knows who this is.
        "participant": [{"individual": {"reference": "Practitioner/e2e-pr-7"}}],
        "location": [{"location": {"display": "Example Family Clinic"}}],
        "reasonCode": [_coding(SNOMED, "38341003", "Hypertension")],
    }
    visit_2 = {
        "resourceType": "Encounter",
        "id": "e2e-visit-2",
        "status": "finished",
        "class": {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "AMB"},
        "type": [_coding(SNOMED, "390906007", "Follow-up encounter")],
        "subject": REF,
        "period": {"start": "2024-06-10T14:00:00Z", "end": "2024-06-10T14:20:00Z"},
        # A display the config file spells differently (an alias).
        "participant": [
            {"individual": {"reference": "Practitioner/e2e-pr-9", "display": "SMITH, JANE MD"}}
        ],
        "location": [{"location": {"display": "Example Family Clinic"}}],
    }
    note = "<html><body><p>Blood pressure recheck.</p><p>Continue lisinopril.</p></body></html>"
    return [
        {
            "resourceType": "Patient",
            "id": PATIENT,
            "name": [{"family": "Sample", "given": ["Alex"]}],
            "gender": "female",
            "birthDate": "1980-04-02",
        },
        visit_1,
        visit_2,
        {
            "resourceType": "Condition",
            "id": "e2e-condition-1",
            "clinicalStatus": _coding(
                "http://terminology.hl7.org/CodeSystem/condition-clinical", "active", "Active"
            ),
            "code": _coding(SNOMED, "38341003", "Hypertension"),
            "subject": REF,
            "encounter": {"reference": "Encounter/e2e-visit-1"},
            "onsetDateTime": "2024-03-04",
        },
        {
            "resourceType": "Observation",
            "id": "e2e-heart-rate-1",
            "status": "final",
            "category": [
                _coding(
                    "http://terminology.hl7.org/CodeSystem/observation-category",
                    "vital-signs",
                    "Vital Signs",
                )
            ],
            "code": _coding(LOINC, "8867-4", "Heart rate"),
            "subject": REF,
            "encounter": {"reference": "Encounter/e2e-visit-1"},
            "effectiveDateTime": "2024-03-04T09:05:00Z",
            "valueQuantity": {
                "value": 72,
                "unit": "/min",
                "system": "http://unitsofmeasure.org",
                "code": "/min",
            },
        },
        {
            "resourceType": "Observation",
            "id": "e2e-glucose-1",
            "status": "final",
            "category": [
                _coding(
                    "http://terminology.hl7.org/CodeSystem/observation-category",
                    "laboratory",
                    "Laboratory",
                )
            ],
            "code": _coding(LOINC, "2345-7", "Glucose [Mass/volume] in Serum or Plasma"),
            "subject": REF,
            "effectiveDateTime": "2024-06-10T14:10:00Z",
            "valueQuantity": {
                "value": 94,
                "unit": "mg/dL",
                "system": "http://unitsofmeasure.org",
                "code": "mg/dL",
            },
        },
        {
            "resourceType": "MedicationRequest",
            "id": "e2e-med-1",
            "status": "active",
            "intent": "order",
            "medicationCodeableConcept": _coding(
                "http://www.nlm.nih.gov/research/umls/rxnorm", "29046", "Lisinopril"
            ),
            "subject": REF,
            "authoredOn": "2024-03-04",
            "dosageInstruction": [{"text": "10 mg by mouth once daily"}],
        },
        {
            "resourceType": "MedicationRequest",
            "id": "e2e-med-2",
            "status": "active",
            "intent": "order",
            "medicationCodeableConcept": _coding(
                "http://www.nlm.nih.gov/research/umls/rxnorm", "6809", "Metformin"
            ),
            "subject": REF,
            "authoredOn": "2024-06-10",
            "dosageInstruction": [{"text": LONG_DOSAGE}],
        },
        {
            "resourceType": "Immunization",
            "id": "e2e-flu-1",
            "status": "completed",
            "vaccineCode": _coding(
                "http://hl7.org/fhir/sid/cvx",
                "158",
                "Influenza, injectable, quadrivalent, contains preservative",
            ),
            "patient": REF,
            "occurrenceDateTime": "2024-10-01",
            "primarySource": True,
        },
        {
            "resourceType": "AllergyIntolerance",
            "id": "e2e-allergy-1",
            "clinicalStatus": _coding(
                "http://terminology.hl7.org/CodeSystem/allergyintolerance-clinical",
                "active",
                "Active",
            ),
            "code": _coding(SNOMED, "764146007", "Penicillin"),
            "patient": REF,
            "recordedDate": "2024-03-04",
        },
        {
            "resourceType": "Procedure",
            "id": "e2e-procedure-1",
            "status": "completed",
            "code": _coding(SNOMED, "46973005", "Blood pressure taking"),
            "subject": REF,
            "encounter": {"reference": "Encounter/e2e-visit-2"},
            "performedDateTime": "2024-06-10T14:05:00Z",
        },
        {
            "resourceType": "DocumentReference",
            "id": "e2e-note-1",
            "status": "current",
            "type": _coding(LOINC, "11506-3", "Progress note"),
            "subject": REF,
            "date": "2024-06-10T14:30:00Z",
            "content": [{"attachment": {"contentType": "text/html", "data": _b64(note.encode())}}],
            "context": {"encounter": [{"reference": "Encounter/e2e-visit-2"}]},
        },
        {
            "resourceType": "DocumentReference",
            "id": "e2e-letter-1",
            "status": "current",
            "type": _coding(LOINC, "34133-9", "Summary of episode note"),
            "subject": REF,
            "date": "2024-06-11T10:00:00Z",
            "description": "Visit summary",
            "content": [
                {
                    "attachment": {
                        "contentType": "application/pdf",
                        "title": "visit-summary.pdf",
                        "data": _b64(_pdf("Synthetic visit summary for an invented patient")),
                    }
                }
            ],
        },
    ]


CVX = "http://hl7.org/fhir/sid/cvx"
RXNORM = "http://www.nlm.nih.gov/research/umls/rxnorm"
# In Health Assistant's default vaccine catalog (the other immunization's CVX 158 is not).
CATALOG_CVX = ("08", "Hep B, adolescent or pediatric")


def _more_resources() -> list[dict]:
    """The rest of what phr-sync sends: one of each remaining type."""
    when = "2024-08-20T10:00:00Z"
    return [
        # -- bundle import: the remaining stored types -------------------------------
        {
            "resourceType": "Organization",
            "id": "e2e-org-1",
            "name": "Example Medical Group",
        },
        {
            "resourceType": "Practitioner",
            "id": "e2e-pr-3",
            "name": [{"family": "Brooks", "given": ["Taylor"], "suffix": ["NP"]}],
        },
        {
            # Only an end date, at serviceProvider (no location), seen by a Practitioner
            # the export carries.
            "resourceType": "Encounter",
            "id": "e2e-visit-3",
            "status": "finished",
            "class": {
                "system": "http://terminology.hl7.org/CodeSystem/v3-ActCode",
                "code": "AMB",
            },
            "type": [_coding(SNOMED, "308335008", "Patient encounter procedure")],
            "subject": REF,
            "period": {"end": "2024-08-20T10:30:00Z"},
            "participant": [{"individual": {"reference": "Practitioner/e2e-pr-3"}}],
            "serviceProvider": {"reference": "Organization/e2e-org-1"},
        },
        {
            "resourceType": "Device",
            "id": "e2e-device-1",
            "status": "active",
            "deviceName": [{"name": "Home blood pressure monitor", "type": "user-friendly-name"}],
            "patient": REF,
        },
        {
            "resourceType": "Medication",
            "id": "e2e-medication-1",
            "code": _coding(RXNORM, "17767", "Amlodipine"),
        },
        {
            # Named only by reference: phr-sync gives it the Medication's concept.
            "resourceType": "MedicationStatement",
            "id": "e2e-med-3",
            "status": "active",
            "medicationReference": {"reference": "Medication/e2e-medication-1"},
            "subject": REF,
            "effectivePeriod": {"start": "2024-08-20"},
            "dosage": [{"text": "5 mg by mouth once daily"}],
        },
        {
            "resourceType": "DiagnosticReport",
            "id": "e2e-report-1",
            "status": "final",
            "code": _coding(LOINC, "24323-8", "Comprehensive metabolic panel"),
            "subject": REF,
            "effectiveDateTime": "2024-06-10T14:10:00Z",
            "result": [{"reference": "Observation/e2e-glucose-1"}],
        },
        {
            "resourceType": "Communication",
            "id": "e2e-message-1",
            "status": "completed",
            "subject": REF,
            "sent": when,
            "payload": [{"contentString": "Your results are in and look normal."}],
        },
        # Two readings with the same name and time, different values: kept apart.
        *(
            {
                "resourceType": "Observation",
                "id": f"e2e-heart-rate-{n}",
                "status": "final",
                "code": _coding(LOINC, "8867-4", "Heart rate"),
                "subject": REF,
                "effectiveDateTime": when,
                "valueQuantity": {
                    "value": value,
                    "unit": "/min",
                    "system": "http://unitsofmeasure.org",
                    "code": "/min",
                },
            }
            for n, value in ((2, 70), (3, 74))
        ),
        # As Epic sends them: the generic vital-signs code (8716-3) before the real one,
        # and a cuff pressure whose values are only in its components.
        {
            "resourceType": "Observation",
            "id": "e2e-respirations-1",
            "status": "final",
            "code": {
                "text": "Respirations",
                "coding": [{"system": LOINC, "code": c} for c in ("8716-3", "9279-1")],
            },
            "subject": REF,
            "effectiveDateTime": when,
            "valueQuantity": {"value": 15, "unit": "/min"},
        },
        {
            "resourceType": "Observation",
            "id": "e2e-blood-pressure-1",
            "status": "final",
            "code": {
                "text": "NIBP",
                "coding": [{"system": LOINC, "code": c} for c in ("8716-3", "55284-4")],
            },
            "subject": REF,
            "effectiveDateTime": when,
            "component": [
                {
                    "code": _coding(LOINC, code, name),
                    "valueQuantity": {"value": value, "unit": "mmHg"},
                }
                for code, name, value in (
                    ("8480-6", "Systolic", 118),
                    ("8462-4", "Diastolic", 76),
                )
            ],
        },
        # -- events -------------------------------------------------------------------
        {
            "resourceType": "ServiceRequest",
            "id": "e2e-order-1",
            "status": "active",
            "intent": "order",
            "code": _coding(LOINC, "24331-1", "Lipid panel"),
            "subject": REF,
            "authoredOn": "2024-08-20",
            "encounter": {"reference": "Encounter/e2e-visit-3"},
        },
        {
            "resourceType": "MedicationAdministration",
            "id": "e2e-med-given-1",
            "status": "completed",
            "medicationCodeableConcept": _coding(RXNORM, "161", "Acetaminophen"),
            "subject": REF,
            "effectiveDateTime": when,
        },
        {
            # No code at all: an uncoded event.
            "resourceType": "FamilyMemberHistory",
            "id": "e2e-family-1",
            "status": "completed",
            "patient": REF,
            "relationship": {"text": "Mother"},
            "condition": [{"code": {"text": "Type 2 diabetes"}}],
        },
        {
            "resourceType": "CareTeam",
            "id": "e2e-care-team-1",
            "status": "active",
            "name": "Primary care team",
            "subject": REF,
            "participant": [{"member": {"reference": "Practitioner/e2e-pr-3"}}],
        },
        {
            "resourceType": "Coverage",
            "id": "e2e-coverage-1",
            "status": "active",
            "beneficiary": REF,
            "payor": [{"display": "Example Health Plan"}],
            "period": {"start": "2024-01-01"},
        },
        {
            "resourceType": "QuestionnaireResponse",
            "id": "e2e-questionnaire-1",
            "status": "completed",
            "subject": REF,
            "authored": when,
            "item": [
                {
                    "linkId": "1",
                    "text": "How would you rate your health today?",
                    "answer": [{"valueString": "Good"}],
                }
            ],
        },
        *(
            {
                "resourceType": "Appointment",
                "id": f"e2e-appointment-{n}",
                "status": status,
                "serviceType": [{"text": "Annual physical"}],
                "start": start,
                "participant": [
                    {"actor": REF, "status": "accepted"},
                    {"actor": {"reference": "Practitioner/e2e-pr-3"}, "status": "accepted"},
                ],
            }
            for n, status, start in (
                (1, "fulfilled", "2024-05-01T09:00:00Z"),
                (2, "booked", "2027-02-01T09:00:00Z"),
            )
        ),
        {
            # Plain text, on no visit: an event of its own.
            "resourceType": "DocumentReference",
            "id": "e2e-note-2",
            "status": "current",
            "type": _coding(LOINC, "34746-8", "Nurse note"),
            "subject": REF,
            "date": "2024-09-02T08:00:00Z",
            "content": [
                {
                    "attachment": {
                        "contentType": "text/plain",
                        "data": _b64(b"Called to confirm the lab order. No concerns."),
                    }
                }
            ],
        },
        # -- vaccinations and documents --------------------------------------------
        {
            "resourceType": "Immunization",
            "id": "e2e-hepb-1",
            "status": "completed",
            "vaccineCode": _coding(CVX, *CATALOG_CVX),
            "patient": REF,
            "occurrenceDateTime": "2024-08-20",
            "lotNumber": "LOT-1",
            "primarySource": True,
        },
        {
            "resourceType": "DocumentReference",
            "id": "e2e-photo-1",
            "status": "current",
            "type": {"text": "Photo"},
            "subject": REF,
            "date": "2024-08-20T10:15:00Z",
            "content": [
                {
                    "attachment": {
                        "contentType": "image/png",
                        "title": "rash.png",
                        "data": _b64(_png()),
                    }
                }
            ],
            "context": {"encounter": [{"reference": "Encounter/e2e-visit-3"}]},
        },
    ]


def resources() -> list[dict]:
    return [*_first_resources(), *_more_resources()]


def _bundle(items: list[dict]) -> dict:
    return {
        "resourceType": "Bundle",
        "type": "collection",
        "entry": [{"fullUrl": f"urn:uuid:{r['id']}", "resource": r} for r in items],
    }


def bundle() -> dict:
    return _bundle(resources())


# What changed_bundle() revises, one per kind of update phr-sync makes.
CHANGED_DOSAGE = "20 mg by mouth once daily"  # e2e-med-1: re-imported
CHANGED_ORDER_STATUS = "completed"  # e2e-order-1: its event updated
CHANGED_LOT = "LOT-2"  # e2e-hepb-1: its vaccination updated


def changed_bundle() -> dict:
    """The record after the provider revised a dosage, an order's status and a
    vaccination's lot number."""
    items = copy.deepcopy(resources())
    for r in items:
        if r["id"] == "e2e-med-1":
            r["dosageInstruction"] = [{"text": CHANGED_DOSAGE}]
        elif r["id"] == "e2e-order-1":
            r["status"] = CHANGED_ORDER_STATUS
        elif r["id"] == "e2e-hepb-1":
            r["lotNumber"] = CHANGED_LOT
    return _bundle(items)


if __name__ == "__main__":
    out = Path(__file__).with_name("alex-sample.json")
    out.write_text(json.dumps(bundle(), indent=2) + "\n")
    print(out)
