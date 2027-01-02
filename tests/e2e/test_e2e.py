"""phr-sync against the pinned YourPHR and Health Assistant (compose.yml), with the
synthetic record in data/alex-sample.json. Run by `mise run e2e`, and by every release
before anything is published.

One test per sync step, in the order a pass runs them, on what the first pass wrote;
then the passes after it: one that must change nothing, one after the provider revised
the record, forced passes, and the cleanup of retired immunization events.
"""

from __future__ import annotations

import json
import re
import subprocess
import time
from typing import Any

import pytest
from conftest import Stack
from data.make_bundle import (
    CATALOG_CVX,
    CHANGED_DOSAGE,
    CHANGED_LOT,
    LONG_DOSAGE,
    changed_bundle,
    resources,
)

from phr_sync.clients import HealthAssistant, YourPHR
from phr_sync.transform import IMPORTABLE_TYPES


def _log(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout + result.stderr


def _ok(result: subprocess.CompletedProcess[str]) -> str:
    log = _log(result)
    assert result.returncode == 0, log[-4000:]
    assert "pass ok" in log, log[-4000:]
    assert " ERROR " not in log, log[-4000:]
    return log


@pytest.fixture(scope="module")
def first_pass(stack: Stack) -> str:
    return _ok(stack.sync())


@pytest.fixture(scope="module")
def patient(stack: Stack) -> str:
    return stack.patient_id


def _get(ha: HealthAssistant, path: str, **params: Any) -> Any:
    r = ha.http.get(f"/api/v1{path}", params=params)
    assert r.status_code == 200, f"{path}: HTTP {r.status_code}"
    data = r.json()
    return data.get("items", data) if isinstance(data, dict) else data


def _visits(ha: HealthAssistant, patient: str) -> dict[str, dict[str, Any]]:
    return {e["examination_date"]: e for e in ha.examinations(patient)}


def _events(ha: HealthAssistant, patient: str) -> dict[str, dict[str, Any]]:
    """phr-sync's events by the FHIR resource they came from; Conditions (made by
    Health Assistant's import, not phr-sync) by title."""
    return {
        (e.get("event_metadata") or {}).get("fhir") or e["title"]: e for e in ha.events(patient)
    }


def _medications(ha: HealthAssistant, patient: str) -> dict[str, dict[str, Any]]:
    return {m["code"]["text"]: m for m in ha.medications(patient)}


def _vaccinations(ha: HealthAssistant, patient: str) -> dict[str, dict[str, Any]]:
    return {v["vaccine_code"]["coding"][0]["code"]: v for v in ha.vaccinations(patient)}


def _documents(ha: HealthAssistant, patient: str) -> dict[str, dict[str, Any]]:
    """The patient's documents from phr-sync (its id in the name), by file name. The
    list is tenant-wide: test_clients.py's patient has one too."""
    return {
        d["filename"]: d
        for d in _get(ha, "/documents", limit=200)
        if d["patient_id"] == patient and "[phr-" in d["filename"]
    }


def _doc(documents: dict[str, dict[str, Any]], prefix: str) -> dict[str, Any]:
    (name,) = [n for n in documents if n.startswith(prefix)]
    return documents[name]


def _counts(ha: HealthAssistant, patient: str) -> dict[str, int]:
    """How many of each thing phr-sync writes: a re-send must not add any."""
    return {
        "visits": len(ha.examinations(patient)),
        "events": len(ha.events(patient)),
        "medications": len(ha.medications(patient)),
        "vaccinations": len(ha.vaccinations(patient)),
        "observations": len(_get(ha, "/observations", patient_id=patient, limit=200)),
        "allergies": len(_get(ha, f"/allergies/patient/{patient}")),
        "documents": len(_documents(ha, patient)),
        "doctors": len(ha.doctors()),
        "organizations": len(ha.organizations()),
    }


# ---- the first pass, step by step -------------------------------------------------


def test_the_first_pass_imports_every_importable_type(first_pass: str) -> None:
    importable = [r for r in resources() if r["resourceType"] in IMPORTABLE_TYPES]
    # Each type Health Assistant's import stores is in the record at least once.
    assert {r["resourceType"] for r in importable} == set(IMPORTABLE_TYPES)
    assert re.search(
        rf"sent {len(importable)} new or changed resources \(created \d+, updated \d+, "
        r"0 entry errors\)",
        first_pass,
    ), first_pass[-4000:]


def test_results_and_allergies(first_pass: str, ha: HealthAssistant, patient: str) -> None:
    observations = _get(ha, "/observations", patient_id=patient, limit=200)
    readings = sorted(
        (o["code"]["coding"][0]["code"], round(o["value_quantity"]["value"], 1))
        for o in observations
        if o["value_quantity"]
    )
    # Two heart rates with the same name and time stay two readings.
    assert [r for r in readings if r[0] == "8867-4"] == [
        ("8867-4", 70),
        ("8867-4", 72),
        ("8867-4", 74),
    ]
    assert [r[0] for r in readings if r[0] != "8867-4"] == ["2345-7", "9279-1"]
    allergies = _get(ha, f"/allergies/patient/{patient}")
    assert [a["code"]["text"] for a in allergies] == ["Penicillin"]


def test_vital_signs_reach_the_dashboards_biomarkers(
    first_pass: str, ha: HealthAssistant, patient: str
) -> None:
    """The series Health Assistant's dashboard cards read, by biomarker slug."""
    trends = _get(ha, "/analytics/trends", patient_id=patient, period="all-time")
    series = {k: {p["value"] for p in v} for k, v in trends["biomarkers"].items()}
    assert series["systolic-blood-pressure"] == {118}
    assert series["diastolic-blood-pressure"] == {76}
    assert {70, 72, 74} <= series["heart-rate"]
    assert series["respirations"] == {15}


def test_medications(first_pass: str, ha: HealthAssistant, patient: str) -> None:
    medications = _medications(ha, patient)
    # Amlodipine is named only through a Medication reference.
    assert set(medications) == {"Lisinopril", "Metformin", "Amlodipine"}
    assert medications["Lisinopril"]["dosage"] == "10 mg by mouth once daily"
    assert medications["Amlodipine"]["dosage"] == "5 mg by mouth once daily"
    # Too long for medication.dosage: shortened there, whole on the note.
    long = medications["Metformin"]
    assert len(long["dosage"]) == 255
    assert long["dosage"].endswith("\u2026")
    assert LONG_DOSAGE.startswith(long["dosage"][:-1])
    assert long["note"] == f"Dosage: {LONG_DOSAGE}"


def test_events(first_pass: str, ha: HealthAssistant, patient: str) -> None:
    visits = _visits(ha, patient)
    events = _events(ha, patient)
    # (coding system, code, status, the visit it is on)
    expected = {
        "Procedure/e2e-procedure-1": ("snomed", "46973005", "RESOLVED", "2024-06-10"),
        "ServiceRequest/e2e-order-1": ("loinc", "24331-1", "ACTIVE", "2024-08-20"),
        "MedicationAdministration/e2e-med-given-1": (None, None, "RESOLVED", None),
        "FamilyMemberHistory/e2e-family-1": (None, None, "RESOLVED", None),
        "CareTeam/e2e-care-team-1": (None, None, "ACTIVE", None),
        "Coverage/e2e-coverage-1": (None, None, "ACTIVE", None),
        "QuestionnaireResponse/e2e-questionnaire-1": (None, None, "RESOLVED", None),
        "Appointment/e2e-appointment-1": (None, None, "RESOLVED", None),  # past
        "Appointment/e2e-appointment-2": (None, None, "ACTIVE", None),  # upcoming
        # A note on no visit is an event; the one on a visit is on its notes instead.
        "DocumentReference/e2e-note-2": ("loinc", "34746-8", "RESOLVED", None),
        "Hypertension": ("snomed", "38341003", "ACTIVE", "2024-03-04"),
    }
    assert set(events) == set(expected)
    for key, (system, code, status, day) in expected.items():
        event = events[key]
        assert (event["coding_system"], event["code"], event["status"]) == (system, code, status)
        on = [x["id"] for x in event["examinations"]]
        assert on == ([visits[day]["id"]] if day else []), key


def test_conditions_are_linked_to_their_visits(
    first_pass: str, ha: HealthAssistant, patient: str
) -> None:
    visits = _visits(ha, patient)
    condition = _events(ha, patient)["Hypertension"]
    assert [x["id"] for x in condition["examinations"]] == [visits["2024-03-04"]["id"]]
    assert "1 conditions linked to visits" in first_pass, first_pass[-4000:]


def test_visits_get_their_doctors_facility_and_notes(
    first_pass: str, ha: HealthAssistant, patient: str
) -> None:
    visits = _visits(ha, patient)
    # The third visit has only an end date.
    assert set(visits) == {"2024-03-04", "2024-06-10", "2024-08-20"}
    doctors = {day: [d["name"] for d in v["doctors"]] for day, v in visits.items()}
    assert doctors == {
        "2024-03-04": ["Robert Lee, DPM"],  # a bare Practitioner id, the config file's `ids`
        "2024-06-10": ["Jane Smith, MD"],  # a provider display, an `aliases` entry
        "2024-08-20": ["Taylor Brooks"],  # a Practitioner in the export
    }
    facilities = {day: v["organization"]["name"] for day, v in visits.items()}
    assert facilities == {
        "2024-03-04": "Example Family Clinic",  # a location display
        "2024-06-10": "Example Family Clinic",
        "2024-08-20": "Example Medical Group",  # serviceProvider
    }
    # The HTML visit note, as text on the visit it belongs to.
    assert "Blood pressure recheck." in visits["2024-06-10"]["notes"]
    assert "Continue lisinopril." in visits["2024-06-10"]["notes"]


def test_vaccinations(first_pass: str, ha: HealthAssistant, patient: str) -> None:
    vaccinations = _vaccinations(ha, patient)
    assert set(vaccinations) == {"158", CATALOG_CVX[0]}
    # In the default catalog: linked to it by CVX.
    hep_b = vaccinations[CATALOG_CVX[0]]
    assert hep_b["vaccine_catalog_id"]
    assert hep_b["lot_number"] == "LOT-1"
    # Not in it: phr-sync adds it to the catalog first (0.17.1 refused that), then links it.
    assert vaccinations["158"]["vaccine_catalog_id"]
    assert all(v["external_id"] for v in vaccinations.values())


def test_documents(first_pass: str, ha: HealthAssistant, patient: str) -> None:
    visits = _visits(ha, patient)
    documents = _documents(ha, patient)
    assert len(documents) == 2
    assert _doc(documents, "2024-06-11 visit-summary.pdf [phr-")["examination_id"] is None
    photo = _doc(documents, "2024-08-20 rash.png [phr-")
    assert photo["examination_id"] == visits["2024-08-20"]["id"]


# ---- the passes after it ----------------------------------------------------------


def _snapshot(ha: HealthAssistant, patient: str) -> str:
    """Everything phr-sync writes for the patient, as one comparable text."""
    parts = {
        "visits": ha.examinations(patient),
        "events": ha.events(patient),
        "medications": ha.medications(patient),
        "vaccinations": ha.vaccinations(patient),
        "allergies": _get(ha, f"/allergies/patient/{patient}"),
        "observations": _get(ha, "/observations", patient_id=patient, limit=200),
        "documents": sorted(_documents(ha, patient)),
        "doctors": ha.doctors(),
        "organizations": ha.organizations(),
    }
    return json.dumps(parts, sort_keys=True, default=str)


def test_a_second_pass_changes_nothing(
    first_pass: str, stack: Stack, ha: HealthAssistant, patient: str
) -> None:
    before = _snapshot(ha, patient)
    log = _ok(stack.sync())
    assert "no new or changed records" in log
    assert _snapshot(ha, patient) == before


def _wait_for_lot(yourphr: YourPHR, lot: str) -> None:
    """YourPHR imports an upload in the background."""
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline:
        (source,) = yourphr.sources()
        if f'"{lot}"' in json.dumps(yourphr.export(str(source["id"]))):
            return
        time.sleep(1)
    pytest.fail(f"YourPHR did not import the revised record ({lot})")


def test_a_revised_record_is_updated_in_place(
    first_pass: str, stack: Stack, ha: HealthAssistant, yourphr: YourPHR, patient: str
) -> None:
    before = _counts(ha, patient)
    # Uploaded with phr-sync's own YourPHR client; the same patient lands in the
    # same source.
    yourphr.upload("alex-sample.json", changed_bundle())
    _wait_for_lot(yourphr, CHANGED_LOT)

    log = _ok(stack.sync())
    assert re.search(r"sent 1 new or changed resources .*0 entry errors", log), log[-4000:]
    assert re.search(r"events \(1 written\)", log), log[-4000:]
    assert re.search(r"vaccinations \(1 written", log), log[-4000:]
    assert _medications(ha, patient)["Lisinopril"]["dosage"] == CHANGED_DOSAGE
    assert _events(ha, patient)["ServiceRequest/e2e-order-1"]["status"] == "RESOLVED"
    assert _vaccinations(ha, patient)[CATALOG_CVX[0]]["lot_number"] == CHANGED_LOT
    assert _counts(ha, patient) == before


def _set_status(ha: HealthAssistant, medication: dict[str, Any], status: str) -> None:
    r = ha.http.put(f"/api/v1/medications/{medication['id']}", json={"status": status})
    assert r.status_code < 400, r.text[:300]


def test_a_forced_pass_resends_everything_and_keeps_statuses(
    first_pass: str, stack: Stack, ha: HealthAssistant, patient: str
) -> None:
    before = _counts(ha, patient)
    # Marked stopped by hand in Health Assistant: the record still says active.
    _set_status(ha, _medications(ha, patient)["Metformin"], "STOPPED")

    log = _ok(stack.sync("--force"))
    assert "no new or changed records" not in log
    assert re.search(r"kept Health Assistant's status on [1-9]", log), log[-4000:]
    assert _medications(ha, patient)["Metformin"]["status"] == "STOPPED"
    assert _counts(ha, patient) == before

    # --status puts the record's status back.
    _ok(stack.sync("--force", "--status"))
    assert _medications(ha, patient)["Metformin"]["status"] == "ACTIVE"
    assert _counts(ha, patient) == before


def test_old_immunization_events_are_retired(
    first_pass: str, stack: Stack, ha: HealthAssistant, patient: str
) -> None:
    """Immunizations used to be events; a pass removes the ones phr-sync made. Its
    Manager may not delete events, so it warns and carries on."""
    source = _events(ha, patient)["Procedure/e2e-procedure-1"]["event_metadata"]["source"]
    old = ha.create_event(
        {
            "patient_id": patient,
            "title": "Immunization: Influenza",
            "status": "RESOLVED",
            "event_metadata": {"source": source, "fhir": "Immunization/e2e-flu-1"},
        }
    )
    log = _ok(stack.sync())
    assert "cannot remove old immunization events" in log, log[-4000:]
    assert old in {e["id"] for e in ha.events(patient)}
    # As an admin, as the warning says.
    admin = stack.health_assistant_admin()
    admin.delete_event(old)
    admin.close()
    assert old not in {e["id"] for e in ha.events(patient)}
    assert len(_vaccinations(ha, patient)) == 2


def test_a_duplicate_doctors_details_and_visits_move_to_the_one_kept(
    first_pass: str, stack: Stack, ha: HealthAssistant, patient: str
) -> None:
    specialty = _get(ha, "/concepts", kind="specialty")
    specialty = (specialty if isinstance(specialty, list) else specialty["items"])[0]["id"]
    # The provider's spelling (an alias in the config file), with details the kept one lacks.
    dup = ha.create_doctor({"name": "SMITH, JANE MD", "phone": "555-0100"})["id"]
    ha.update_doctor(dup, {"specialty_concept_id": specialty})
    ha.update_doctor(dup, {"license_number": "E2E-1"})
    visit = _visits(ha, patient)["2024-06-10"]
    (jane,) = [d["id"] for d in visit["doctors"]]
    ha.update_examination(visit["id"], {"doctor_ids": [jane, dup]})

    log = _ok(stack.sync())
    assert "cannot copy details" not in log, log[-4000:]
    assert [d["id"] for d in _visits(ha, patient)["2024-06-10"]["doctors"]] == [jane]
    (kept,) = [d for d in ha.doctors() if d["id"] == jane]
    assert (kept["name"], kept["phone"], kept["license_number"], kept["specialty_concept_id"]) == (
        "Jane Smith, MD",
        "555-0100",
        "E2E-1",
        specialty,
    )
    # The leftover (a Manager cannot delete it) is not put back on the visit.
    before = _snapshot(ha, patient)
    _ok(stack.sync())
    assert _snapshot(ha, patient) == before
