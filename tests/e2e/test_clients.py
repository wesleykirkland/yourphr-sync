"""phr-sync's API clients (phr_sync.clients) against the pinned YourPHR and Health
Assistant: every call phr-sync makes, with the payloads it sends, on a patient of
its own so test_e2e.py's record is left alone.

FastenOnPrem is not covered: it is only used by `import-fasten`, a one-time
migration that would need a Fasten stack.
"""

from __future__ import annotations

from collections.abc import Iterator

import pytest
from conftest import ADMIN, HA_HOST, HA_URL, SYNC, YOURPHR, YOURPHR_URL, Stack
from data.make_bundle import bundle

from phr_sync.clients import HealthAssistant, SyncError, YourPHR
from phr_sync.transform import stable_id, to_ha_entries, transaction_bundles

KEY = "e2e-clients"  # the source key these records are filed under
CVX = "http://hl7.org/fhir/sid/cvx"


@pytest.fixture(scope="module")
def patient(ha: HealthAssistant) -> str:
    r = ha.http.post(
        "/api/v1/patients",
        json={"name": {"given": ["Client"], "family": "Check"}, "birth_date": "1990-01-01"},
    )
    assert r.status_code < 400, r.text[:300]
    return str(r.json()["id"])


@pytest.fixture(scope="module")
def admin(stack: Stack) -> Iterator[HealthAssistant]:
    client = stack.health_assistant_admin()
    yield client
    client.close()


# ---- YourPHR ----------------------------------------------------------------------


def test_yourphr_sources_and_export(yourphr: YourPHR) -> None:
    (source,) = yourphr.sources()
    exported = yourphr.export(str(source["id"]))
    assert exported["resourceType"] == "Bundle"
    assert len(exported["entry"]) == len(bundle()["entry"])


def test_yourphr_sign_in_refused() -> None:
    client = YourPHR(YOURPHR_URL)
    with pytest.raises(SyncError, match="YourPHR sign-in"):
        client.sign_in(YOURPHR[0], "not-the-password")
    client.close()


# ---- Health Assistant: signing in ---------------------------------------------------


def test_health_assistant_sign_in_refused(stack: Stack) -> None:
    client = HealthAssistant(HA_URL, host=HA_HOST)
    with pytest.raises(SyncError, match="Health Assistant sign-in"):
        client.sign_in(SYNC[0], "not-the-password")
    # An account that must enrol MFA is named as the reason.
    with pytest.raises(SyncError, match="requires MFA"):
        client.sign_in(*ADMIN)
    client.close()


# ---- Health Assistant: import, visits, medications --------------------------------


def _client_records() -> list[dict]:
    """A visit, a medication on it and a result, filed for the client patient."""
    visit = {
        "resourceType": "Encounter",
        "id": "client-visit",
        "status": "finished",
        "class": {"code": "AMB"},
        "subject": {"reference": "Patient/client"},
        "period": {"start": "2025-01-15T09:00:00Z"},
    }
    medication = {
        "resourceType": "MedicationRequest",
        "id": "client-med",
        "status": "active",
        "intent": "order",
        "medicationCodeableConcept": {"text": "Client medication"},
        "subject": {"reference": "Patient/client"},
        "encounter": {"reference": "Encounter/client-visit"},
        "authoredOn": "2025-01-15",
        "dosageInstruction": [{"text": "1 tablet daily"}],
    }
    return [visit, medication]


def test_import_bundle_then_examinations_and_medications(ha: HealthAssistant, patient: str) -> None:
    entries, _ = to_ha_entries(_client_records(), source_key=KEY, patient_id=patient)
    (chunk,) = transaction_bundles(entries, 50)
    result = ha.import_bundle("client.json", chunk)
    assert result["status"] == "COMPLETED"
    assert result["failed_records"] == 0

    (visit,) = ha.examinations(patient)
    assert visit["id"] == stable_id(KEY, "Encounter", "client-visit")
    assert visit["examination_date"] == "2025-01-15"
    (medication,) = ha.medications(patient)
    assert medication["id"] == stable_id(KEY, "MedicationRequest", "client-med")
    assert medication["dosage"] == "1 tablet daily"

    # The same bundle again updates in place.
    again = ha.import_bundle("client.json", chunk)
    assert again["failed_records"] == 0
    assert len(ha.examinations(patient)) == 1
    assert len(ha.medications(patient)) == 1


def test_update_examination(ha: HealthAssistant, patient: str) -> None:
    (visit,) = ha.examinations(patient)
    ha.update_examination(visit["id"], {"notes": "Checked by the client test."})
    (visit,) = ha.examinations(patient)
    assert visit["notes"] == "Checked by the client test."


# ---- Health Assistant: doctors and organizations ----------------------------------


def test_create_and_list_doctors(ha: HealthAssistant) -> None:
    created = ha.create_doctor({"name": "Client Doctor"})
    assert created["id"]
    assert "Client Doctor" in {d["name"] for d in ha.doctors()}


def test_create_and_list_organizations(ha: HealthAssistant) -> None:
    created = ha.create_organization({"name": "Client Clinic", "org_type": "OTHER"})
    assert created["id"]
    assert "Client Clinic" in {o["name"] for o in ha.organizations()}


# ---- Health Assistant: events -----------------------------------------------------


def test_create_update_and_delete_events(
    ha: HealthAssistant, admin: HealthAssistant, patient: str
) -> None:
    event_id = ha.create_event(
        {
            "patient_id": patient,
            "title": "Client event",
            "status": "ACTIVE",
            "event_metadata": {"source": KEY, "phr_sync_key": "client-event"},
        }
    )
    ha.update_event(event_id, {"coding_system": "snomed", "code": "38341003", "description": "d"})
    (event,) = [e for e in ha.events(patient) if e["id"] == event_id]
    assert (event["title"], event["coding_system"], event["code"]) == (
        "Client event",
        "snomed",
        "38341003",
    )
    assert event["event_metadata"]["phr_sync_key"] == "client-event"

    # Deleting needs an admin (phr-sync's Manager is refused; it only warns).
    admin.delete_event(event_id)
    assert event_id not in {e["id"] for e in ha.events(patient)}
    admin.delete_event(event_id)  # already gone: not an error


# ---- Health Assistant: vaccinations -----------------------------------------------


def test_vaccine_catalog_and_vaccinations(ha: HealthAssistant, patient: str) -> None:
    catalog = {c["code"]: c for c in ha.vaccine_catalog() if c.get("coding_system") == "cvx"}
    hep_b = catalog["08"]
    body = {
        "patient_id": patient,
        "vaccine_catalog_id": hep_b["id"],
        "status": "completed",
        "vaccine_code": {
            "text": hep_b["name"],
            "coding": [{"system": CVX, "code": "08"}],
            "catalog_id": hep_b["id"],
        },
        "administered_at": "2025-01-15T00:00:00Z",
        "lot_number": "CLIENT-1",
        "external_id": stable_id(KEY, "Immunization", "client-hep-b"),
    }
    ha.create_vaccination(patient, body)
    (vaccination,) = ha.vaccinations(patient)
    assert vaccination["vaccine_catalog_id"] == hep_b["id"]
    assert vaccination["lot_number"] == "CLIENT-1"

    ha.update_vaccination(vaccination["id"], {**body, "lot_number": "CLIENT-2"})
    (vaccination,) = ha.vaccinations(patient)
    assert vaccination["lot_number"] == "CLIENT-2"


def test_create_vaccine(ha: HealthAssistant) -> None:
    entry = {
        "name": "Client vaccine",
        "coding_system": "cvx",
        "code": "998",
        "description": "Added by the client test.",
    }
    try:
        created = ha.create_vaccine(entry)
    except SyncError as exc:
        # Health Assistant's row-level security on seed_item_provenance refused it
        # (0.12.2 to 0.17.1, fixed in 0.18); phr-sync then warns and links the
        # vaccination without a catalog entry.
        pytest.xfail(f"Health Assistant refuses catalog creates: {exc}")
    assert created["id"]
    assert "998" in {c.get("code") for c in ha.vaccine_catalog()}


# ---- Health Assistant: documents --------------------------------------------------


def test_upload_and_list_documents(ha: HealthAssistant, patient: str) -> None:
    (visit,) = ha.examinations(patient)
    name = f"2025-01-15 client.txt [phr-{stable_id(KEY, 'DocumentReference', 'client')}].txt"
    ha.upload_document(
        patient_id=patient,
        filename=name,
        content_type="text/plain",
        body=b"Uploaded by the client test.",
        examination_id=visit["id"],
        extract=False,
    )
    assert name in ha.document_names()
