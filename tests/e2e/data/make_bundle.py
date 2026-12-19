"""Writes alex-sample.json: one invented patient's records, as a provider would export
them. Everything here is made up; regenerate it with `python make_bundle.py` after a
change, and commit both.

What it exercises, and what tests/e2e/test_e2e.py checks for:
  - two visits: one whose doctor is a bare Practitioner id (named only by the doctors
    file, `ids`), one whose doctor is a reference display (renamed by an `aliases` entry),
    each at a facility named only by a display
  - a condition, vitals and a lab result, an immunization (a vaccination in Health
    Assistant), an allergy and a procedure (a coded clinical event)
  - two medications, one with a dosage text longer than Health Assistant stores (255)
  - a visit note (HTML, on the visit's notes) and a PDF (a Health Assistant document)
"""

from __future__ import annotations

import base64
import json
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


def resources() -> list[dict]:
    visit_1 = {
        "resourceType": "Encounter",
        "id": "e2e-visit-1",
        "status": "finished",
        "class": {"system": "http://terminology.hl7.org/CodeSystem/v3-ActCode", "code": "AMB"},
        "type": [_coding(SNOMED, "185349003", "Encounter for check up")],
        "subject": REF,
        "period": {"start": "2024-03-04T09:00:00Z", "end": "2024-03-04T09:30:00Z"},
        # A bare id: only the doctors file knows who this is.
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
        # A display the doctors file spells differently (an alias).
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


def bundle() -> dict:
    return {
        "resourceType": "Bundle",
        "type": "collection",
        "entry": [{"fullUrl": f"urn:uuid:{r['id']}", "resource": r} for r in resources()],
    }


if __name__ == "__main__":
    out = Path(__file__).with_name("alex-sample.json")
    out.write_text(json.dumps(bundle(), indent=2) + "\n")
    print(out)
