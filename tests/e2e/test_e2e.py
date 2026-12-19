"""phr-sync against the pinned YourPHR and Health Assistant (compose.yml), with the
synthetic record in data/alex-sample.json. Run by `mise run e2e`, and by every release
before anything is published.

The tests run in file order: the first pass, what it wrote, then a second pass that
must change nothing.
"""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest
from conftest import Stack
from data.make_bundle import LONG_DOSAGE

from phr_sync.clients import HealthAssistant


def _log(result: subprocess.CompletedProcess[str]) -> str:
    return result.stdout + result.stderr


@pytest.fixture(scope="module")
def first_pass(stack: Stack) -> subprocess.CompletedProcess[str]:
    return stack.sync()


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
    return {e["title"]: e for e in ha.events(patient)}


def _medications(ha: HealthAssistant, patient: str) -> dict[str, dict[str, Any]]:
    return {m["code"]["text"]: m for m in ha.medications(patient)}


def test_the_first_pass_succeeds(first_pass: subprocess.CompletedProcess[str]) -> None:
    log, code = _log(first_pass), first_pass.returncode
    assert code == 0, log[-4000:]
    assert "pass ok" in log
    assert " ERROR " not in log, log[-4000:]


def test_visits_get_their_doctors_facility_and_notes(
    first_pass: object, ha: HealthAssistant, patient: str
) -> None:
    visits = _visits(ha, patient)
    assert set(visits) == {"2024-03-04", "2024-06-10"}
    # A bare Practitioner id, named by the doctors file's `ids`.
    assert [d["name"] for d in visits["2024-03-04"]["doctors"]] == ["Robert Lee, DPM"]
    # A provider-written display, renamed by an `aliases` entry.
    assert [d["name"] for d in visits["2024-06-10"]["doctors"]] == ["Jane Smith, MD"]
    for visit in visits.values():
        assert visit["organization"]["name"] == "Example Family Clinic"
    # The HTML visit note, as text on the visit it belongs to.
    assert "Blood pressure recheck." in visits["2024-06-10"]["notes"]
    assert "Continue lisinopril." in visits["2024-06-10"]["notes"]


def test_conditions_and_procedures_are_coded_events_on_their_visits(
    first_pass: object, ha: HealthAssistant, patient: str
) -> None:
    visits = _visits(ha, patient)
    events = _events(ha, patient)
    assert set(events) == {"Hypertension", "Procedure: Blood pressure taking"}
    expected = {
        "Hypertension": ("38341003", "ACTIVE", "2024-03-04"),
        "Procedure: Blood pressure taking": ("46973005", "RESOLVED", "2024-06-10"),
    }
    for title, (code, status, day) in expected.items():
        event = events[title]
        assert (event["coding_system"], event["code"], event["status"]) == ("snomed", code, status)
        assert [x["id"] for x in event["examinations"]] == [visits[day]["id"]]


def test_results_allergies_and_medications_arrive(
    first_pass: object, ha: HealthAssistant, patient: str
) -> None:
    observations = _get(ha, "/observations", patient_id=patient)
    codes = {o["code"]["coding"][0]["code"] for o in observations}
    assert codes == {"8867-4", "2345-7"}
    allergies = _get(ha, f"/allergies/patient/{patient}")
    assert [a["code"]["text"] for a in allergies] == ["Penicillin"]

    medications = _medications(ha, patient)
    assert set(medications) == {"Lisinopril", "Metformin"}
    assert medications["Lisinopril"]["dosage"] == "10 mg by mouth once daily"
    # Too long for medication.dosage: shortened there, whole on the note.
    long = medications["Metformin"]
    assert len(long["dosage"]) == 255
    assert long["dosage"].endswith("\u2026")
    assert LONG_DOSAGE.startswith(long["dosage"][:-1])
    assert long["note"] == f"Dosage: {LONG_DOSAGE}"


def test_vaccinations_and_documents_arrive(
    first_pass: object, ha: HealthAssistant, patient: str
) -> None:
    vaccinations = ha.vaccinations(patient)
    assert [v["vaccine_code"]["coding"][0]["code"] for v in vaccinations] == ["158"]
    (document,) = ha.document_names()
    assert document.startswith("2024-06-11 visit-summary.pdf [phr-")


def _snapshot(ha: HealthAssistant, patient: str) -> str:
    """Everything phr-sync writes for the patient, as one comparable text."""
    parts = {
        "visits": ha.examinations(patient),
        "events": ha.events(patient),
        "medications": ha.medications(patient),
        "vaccinations": ha.vaccinations(patient),
        "allergies": _get(ha, f"/allergies/patient/{patient}"),
        "observations": _get(ha, "/observations", patient_id=patient),
        "documents": ha.document_names(),
        "doctors": ha.doctors(),
        "organizations": ha.organizations(),
    }
    return json.dumps(parts, sort_keys=True, default=str)


def test_a_second_pass_changes_nothing(
    first_pass: object, stack: Stack, ha: HealthAssistant, patient: str
) -> None:
    before = _snapshot(ha, patient)
    second = stack.sync()
    log, code = _log(second), second.returncode
    assert code == 0, log[-4000:]
    assert "no new or changed records" in log
    assert _snapshot(ha, patient) == before
