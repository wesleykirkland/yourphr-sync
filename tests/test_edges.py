"""Edge cases of the pure mapping code: odd, partial and malformed FHIR."""

from __future__ import annotations

import base64

import pytest

from phr_sync import doctors, documents, extras, transform, vaccines, visits
from phr_sync.transform import stable_id

PATIENT = "0b9a6f0e-3c1d-4e8a-9f2b-7d6c5b4a3210"
SRC = "https://fhir.example.org/R4"


def _b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


# ---- extras ----------------------------------------------------------------------


def test_note_text_skips_undecodable_and_empty_attachments_and_truncates() -> None:
    def doc(*attachments: dict) -> dict:
        return {"content": [{"attachment": a} for a in attachments]}

    assert extras.note_text(doc({"contentType": "text/plain", "data": "abc"})) is None
    assert extras.note_text(doc({"contentType": "text/plain", "data": _b64("   ")})) is None
    assert extras.note_text(doc({"contentType": "application/pdf", "data": _b64("x")})) is None
    long = extras.note_text(doc({"contentType": "text/plain", "data": _b64("x" * 30000)}))
    assert long is not None
    assert long.endswith("[... truncated]")


def test_note_encounter_skips_visits_not_in_the_export() -> None:
    note = {
        "context": {
            "encounter": [{"reference": "Encounter/elsewhere"}, {"reference": "Encounter/e1"}]
        }
    }
    assert extras._note_encounter(note, {"e1"}) == "e1"
    assert extras._ref_id({"reference": "Encounter/e1/_history/2"}, "Encounter") == "e1"


def test_event_titles_dates_and_descriptions_for_every_kind() -> None:
    resources = [
        {
            "resourceType": "FamilyMemberHistory",
            "id": "f1",
            "status": "completed",
            "relationship": {"text": "Mother"},
            "condition": [{"code": {"text": "Diabetes"}}, {"code": {}}],
            "date": "1990",
        },
        {"resourceType": "FamilyMemberHistory", "id": "f2", "date": "1990-06"},
        {
            "resourceType": "Coverage",
            "id": "cv1",
            "status": "active",
            "payor": [{"display": ""}, {"display": "Example Health Plan"}],
            "period": {"start": "2024-01-01"},
        },
        {"resourceType": "Coverage", "id": "cv2", "type": {"text": "PPO"}},
        {"resourceType": "Coverage", "id": "cv3"},
        {
            "resourceType": "QuestionnaireResponse",
            "id": "q1",
            "status": "completed",
            "questionnaire": "https://forms.example.org/Questionnaire/phq-9",
            "authored": "2024-05-02T10:00:00Z",
            "item": [
                {
                    "linkId": "1",
                    "text": "Mood",
                    "answer": [
                        {"valueCoding": {"display": "Good"}},
                        {"valueString": "steady", "item": [{"linkId": "1.1"}]},
                    ],
                },
                {"linkId": "2", "answer": [{"valueCoding": {"code": "x"}}]},
                {"linkId": "3", "item": [{"linkId": "3.1", "answer": [{"valueInteger": 4}]}]},
            ],
        },
        {"resourceType": "QuestionnaireResponse", "id": "q2"},
        {
            "resourceType": "MedicationAdministration",
            "id": "ma1",
            "status": "weird-status",
            "code": [{"text": "Saline"}],
            "effectivePeriod": {"end": "2024-05-02T10:00:00Z"},
        },
        {"resourceType": "Procedure", "id": "p0", "status": "in-progress"},
        {
            "resourceType": "CareTeam",
            "id": "ct1",
            "category": [{"text": "Oncology"}],
            "note": [{"a": {"b": {"c": {"d": {"e": {"f": {"g": {"text": "too deep"}}}}}}}}],
        },
    ]
    events = {
        e["event_metadata"]["fhir"]: e
        for e in extras.to_events(
            resources, source_key=SRC, patient_id=PATIENT, stats=extras.ExtrasStats()
        )
    }
    assert events["FamilyMemberHistory/f1"]["title"] == "Family history: Mother: Diabetes"
    assert events["FamilyMemberHistory/f1"]["onset_date"] == "1990-01-01T00:00:00Z"
    assert events["FamilyMemberHistory/f2"]["title"] == "Family history: relative"
    assert events["FamilyMemberHistory/f2"]["onset_date"] == "1990-06-01T00:00:00Z"
    assert events["Coverage/cv1"]["title"] == "Coverage: Example Health Plan"
    assert events["Coverage/cv1"]["status"] == "ACTIVE"
    assert events["Coverage/cv2"]["title"] == "Coverage: PPO"
    assert events["Coverage/cv3"]["title"] == "Coverage: plan"
    q1 = events["QuestionnaireResponse/q1"]
    assert q1["title"] == "Questionnaire: phq-9"
    assert "Mood: Good, steady" in q1["description"]
    assert "3.1: 4" in q1["description"]
    assert events["QuestionnaireResponse/q2"]["title"] == "Questionnaire: response"
    ma = events["MedicationAdministration/ma1"]
    assert ma["title"] == "Medication given: Saline"
    assert ma["status"] == "UNKNOWN"
    assert ma["onset_date"] == "2024-05-02T10:00:00Z"
    assert events["Procedure/p0"]["title"] == "Procedure: Procedure"
    assert events["Procedure/p0"]["onset_date"] is None
    assert events["CareTeam/ct1"]["title"] == "Care team: Oncology"
    assert "too deep" not in events["CareTeam/ct1"]["description"]


def test_a_textless_note_description_is_its_status_only() -> None:
    note = {"resourceType": "DocumentReference", "id": "d", "status": "current"}
    assert extras._description(note) == "Status: current"


def test_an_appointment_with_an_unknown_status() -> None:
    [event] = extras.to_events(
        [{"resourceType": "Appointment", "id": "a", "status": "mystery", "start": "2024-01-01"}],
        source_key=SRC,
        patient_id=PATIENT,
        stats=extras.ExtrasStats(),
    )
    assert event["status"] == "UNKNOWN"
    assert event["title"] == "Appointment: visit"


# ---- transform -------------------------------------------------------------------


def test_references_to_patients_unknown_ids_and_non_references() -> None:
    resources = [
        {"resourceType": "Patient", "id": "pt"},
        {"resourceType": "Practitioner", "id": "dr"},
        {
            "resourceType": "Observation",
            "id": "o1",
            "subject": {"reference": "urn:uuid:pt"},
            "performer": [
                {"reference": "urn:uuid:dr"},
                {"reference": "urn:uuid:nobody", "display": "Somebody"},
                {"reference": "not a reference at all"},
            ],
        },
        {"id": "no-type"},
        {"resourceType": "Observation"},
    ]
    entries, stats = transform.to_ha_entries(resources, source_key=SRC, patient_id=PATIENT)
    [obs] = [e["resource"] for e in entries if e["resource"]["resourceType"] == "Observation"]
    assert obs["subject"] == {"reference": f"Patient/{PATIENT}"}
    assert obs["performer"] == [
        {"reference": f"Practitioner/{stable_id(SRC, 'Practitioner', 'dr')}"},
        {"display": "Somebody"},
    ]
    assert stats.references_dropped == 2
    assert stats.skipped["None"] == 1
    assert set(transform.resource_digests(resources)) == {
        "Patient/pt",
        "Practitioner/dr",
        "Observation/o1",
    }


@pytest.mark.parametrize(
    ("condition", "onset", "abatement"),
    [
        ({"onsetPeriod": {"end": "2020"}}, "2020", None),
        ({"onsetPeriod": {}}, None, None),
        ({"abatementPeriod": {"start": "2021-02"}}, None, "2021-02"),
        ({"abatementPeriod": {"end": 5}}, None, None),
        ({"abatementString": "childhood"}, None, None),
    ],
)
def test_condition_dates_come_from_periods_when_they_can(
    condition: dict, onset: str | None, abatement: str | None
) -> None:
    body = {"resourceType": "Condition", "code": {"coding": [{"display": "Asthma"}]}, **condition}
    transform._fit_condition(body)
    assert body.get("onsetDateTime") == onset
    assert body.get("abatementDateTime") == abatement
    assert body["code"]["text"] == "Asthma"


@pytest.mark.parametrize(
    "res",
    [
        {"medicationReference": "Medication/m1"},  # not a Reference
        {"medicationReference": {"reference": "Substance/s1", "display": ""}},
        {"medicationReference": {"reference": "Medication/absent"}},
        {"medicationReference": {"reference": "#missing"}},
    ],
)
def test_a_medication_with_nothing_to_name_it_is_left_alone(res: dict) -> None:
    before = dict(res)
    transform._name_medication(res, {})
    assert res == before


@pytest.mark.parametrize(
    "ref", [{"reference": "Substance/s1", "display": "Saline"}, {"display": "Saline"}]
)
def test_a_medication_reference_without_a_medication_keeps_its_display(ref: dict) -> None:
    res = {"medicationReference": ref}
    transform._name_medication(res, {})
    assert res == {"medicationCodeableConcept": {"text": "Saline"}}


@pytest.mark.parametrize(
    ("value", "seconds", "shifted"),
    [
        ("2024-05-02", 2, "2024-05-02T00:00:02Z"),
        ("2024-05", 2, "2024-05"),
        ("2024-05-02T10:00:00Z", 1, "2024-05-02T10:00:01Z"),
        ("2024-05-02T10:00:00+02:00", 1, "2024-05-02T10:00:01+02:00"),
        ("2024-05-02Tgarbage", 1, "2024-05-02Tgarbage"),
    ],
)
def test_shift_seconds(value: str, seconds: int, shifted: str) -> None:
    assert transform._shift_seconds(value, seconds) == shifted


def test_resources_of_skips_malformed_entries() -> None:
    bundle = {"entry": [{"resource": {"id": "a"}}, {"resource": "x"}, "junk", {}]}
    assert transform.resources_of(bundle) == [{"id": "a"}]
    with pytest.raises(ValueError):
        transform.transaction_bundles([], 0)


# ---- vaccines --------------------------------------------------------------------


def test_vaccination_fields_from_a_full_and_a_sparse_immunization() -> None:
    cvx = vaccines.CVX
    resources = [
        {
            "resourceType": "Immunization",
            "id": "i1",
            "status": "not-done",
            "statusReason": {"text": "Patient declined"},
            "vaccineCode": {
                "coding": [
                    {"system": "http://example.org/local", "code": "L1"},
                    "junk",
                    {"system": cvx, "code": "141", "display": "Influenza"},
                ]
            },
            "occurrenceDateTime": "2023",
            "protocolApplied": [{"series": "x"}, {"doseNumberString": "2"}],
            "performer": [{"actor": {"display": "Nurse Example"}}, {"actor": {}}],
            "site": {"text": "Left arm"},
            "route": {"text": "IM"},
            "note": [{"text": "Mild soreness"}],
        },
        {
            "resourceType": "Immunization",
            "id": "i2",
            "vaccineCode": {"text": "Something"},
            "recorded": "2023-09",
            "status": "not-done",
            "protocolApplied": [{"doseNumberPositiveInt": ""}],
        },
    ]
    one, two = vaccines.to_vaccinations(
        resources, source_key=SRC, patient_id=PATIENT, catalog_by_cvx={}
    )
    assert one["status"] == "not-done"
    assert one["administered_at"] == "2023-01-01T00:00:00Z"
    assert one["dose_number"] == "2"
    assert one["note"] == (
        "Mild soreness\nSite: Left arm\nRoute: IM\nGiven by: Nurse Example\n"
        "Not given: Patient declined"
    )
    assert two["status"] == "not-done"  # and no reason given
    assert two["administered_at"] == "2023-09-01T00:00:00Z"
    assert two["dose_number"] is None
    assert two["note"] is None
    assert vaccines.cvx_code(resources[1]) is None
    assert vaccines._iso(None) is None


def test_differs_on_each_field_it_owns() -> None:
    want = {
        "administered_at": "2024-05-02T00:00:00Z",
        "vaccine_code": {"text": "Flu", "coding": None, "catalog_id": "c1"},
        "lot_number": "L1",
    }
    same = {
        "administered_at": "2024-05-02T00:00:00+00:00",
        "vaccine_code": {"text": "Flu", "coding": None, "catalog_id": "c1"},
        "lot_number": "L1",
        "vaccine_catalog_id": "ignored",
    }
    assert not vaccines.differs(want, same)
    assert vaccines.differs(want, {**same, "administered_at": "2024-05-03T00:00:00Z"})
    assert vaccines.differs(want, {**same, "administered_at": "not a date"})
    assert vaccines.differs(want, {**same, "vaccine_code": {"text": "Flu (old)"}})
    assert vaccines.differs(want, {**same, "vaccine_code": None})
    assert vaccines.differs(want, {**same, "lot_number": "L2"})


# ---- visits ----------------------------------------------------------------------


def test_person_name_skips_bad_and_empty_names() -> None:
    assert visits.person_name({"name": ["junk", {"given": [1]}, {"family": "Doe"}]}) == "Doe"
    assert visits.person_name({"name": [{}]}) == ""


def test_directory_reads_locations_and_ignores_records_without_ids() -> None:
    d = visits.Directory.of(
        [
            {"resourceType": "Location", "id": "l1", "name": "Clinic A"},
            {"resourceType": "Location", "id": "l2"},
            {"resourceType": "Practitioner", "name": [{"text": "No Id"}]},
        ]
    )
    assert d.locations == {"l1": "Clinic A"}
    assert d.practitioners == {}


def test_plan_tolerates_odd_participants_and_locations() -> None:
    [v] = visits.plan(
        [
            {"resourceType": "Location", "id": "l1", "name": "Clinic A"},
            {
                "resourceType": "Encounter",
                "id": "e1",
                "participant": ["junk", {"individual": {"display": "Dr. Display Only"}}],
                "location": ["junk", {"location": {"reference": "Location/l1"}}],
            },
        ],
        source_key=SRC,
    )
    assert v.doctors == [(None, "Dr. Display Only")]
    assert (v.facility, v.parent) == ("Clinic A", "")


class _HA:
    """Just what visits.apply calls."""

    def __init__(self, exams: list[dict], doctors: list[dict], orgs: list[dict]) -> None:
        self.exams, self._doctors, self._orgs = exams, doctors, orgs
        self.writes: list[tuple[str, dict]] = []

    def examinations(self, patient_id: str) -> list[dict]:
        return self.exams

    def doctors(self) -> list[dict]:
        return self._doctors

    def organizations(self) -> list[dict]:
        return self._orgs

    def create_doctor(self, body: dict) -> dict:  # pragma: no cover - never reached here
        raise AssertionError(body)

    def create_organization(self, body: dict) -> dict:  # pragma: no cover
        raise AssertionError(body)

    def update_examination(self, exam_id: str, fields: dict) -> None:
        self.writes.append((exam_id, fields))


def test_apply_links_the_kept_doctor_not_a_leftover_duplicate() -> None:
    exam = stable_id(SRC, "Encounter", "e1")
    imported = stable_id(SRC, "Practitioner", "dr1")
    ha = _HA(
        exams=[{"id": exam, "doctors": [{"id": "kept"}]}],
        doctors=[{"id": imported, "name": "Dr. One"}, {"id": "kept", "name": "Dr. One"}],
        orgs=[],
    )
    stats = visits.apply(
        [visits.Visit(exam, [("dr1", "Dr. One")], "", "", None)],
        ha=ha,  # type: ignore[arg-type]
        patient_id=PATIENT,
        source_key=SRC,
        doctor_rows={"dr. one": "kept"},
    )
    assert (ha.writes, stats.updated) == ([], 0)


def test_apply_reuses_imported_doctors_and_organizations_and_existing_names() -> None:
    exam = stable_id(SRC, "Encounter", "e1")
    exam2 = stable_id(SRC, "Encounter", "e2")
    imported_dr = stable_id(SRC, "Practitioner", "dr1")
    imported_org = stable_id(SRC, "Organization", "org1")
    ha = _HA(
        exams=[{"id": exam}, {"id": exam2}],
        doctors=[{"id": imported_dr}, {"name": "no id"}, {"id": "d-9", "name": "dr. named"}],
        orgs=[{"id": imported_org}, {"id": "org-x", "name": "Clinic B"}, {"id": "org-y"}],
    )
    plan = [
        visits.Visit(exam, [("dr1", "Dr. One")], "General Hospital", "", imported_org),
        visits.Visit(exam2, [(None, "Dr.  Named")], "Clinic B", "", None),
    ]
    stats = visits.apply(plan, ha=ha, patient_id=PATIENT, source_key=SRC)  # type: ignore[arg-type]
    assert ha.writes == [
        (exam, {"doctor_ids": [imported_dr], "organization_id": imported_org}),
        (exam2, {"doctor_ids": ["d-9"], "organization_id": "org-x"}),
    ]
    assert stats.updated == 2
    assert stats.doctors_created == 0
    assert stats.facilities_created == 0
    assert visits.apply([], ha=ha, patient_id=PATIENT, source_key=SRC).visits == 0  # type: ignore[arg-type]


# ---- documents -------------------------------------------------------------------


def test_inline_binaries_fills_content_type_and_leaves_what_it_cannot() -> None:
    resources = [
        {"resourceType": "Binary", "id": "b1", "contentType": "application/pdf", "data": "UERG"},
        {"resourceType": "Binary", "id": "b2"},
        {
            "resourceType": "DocumentReference",
            "id": "d1",
            "content": [
                {"attachment": {"url": "Binary/b1"}},
                {"attachment": {"url": "Binary/b2"}},
                {"attachment": {"data": "already"}},
                {"attachment": "junk"},
            ],
        },
    ]
    [doc] = documents.inline_binaries(resources)
    atts = [c["attachment"] for c in doc["content"]]
    assert atts[0] == {"url": "Binary/b1", "data": "UERG", "contentType": "application/pdf"}
    assert atts[1] == {"url": "Binary/b2"}
    assert documents.unreachable([doc]) == 1


def test_decode_and_keys_in_tolerate_garbage() -> None:
    bad = documents.Document("k", "f.pdf", "application/pdf", "abc", None)
    assert documents.decode(bad) is None
    key = stable_id(SRC, "Binary", "b1")
    assert documents.keys_in([f"x [phr-{key}].pdf", "plain.pdf", None]) == {key}


# ---- config file ----------------------------------------------------------------


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("doctor = 1", "'doctor' must be [[doctor]] tables"),
        ("doctor = [1]", "doctor #1 is not a table"),
        ("[[doctor]]\nname = 'A'\naliases = ['  ']", "'aliases' has an empty entry"),
        ("[[doctor]]\nname = 'A'\nids = ['1']\nsource = 2", "'source' must be a string"),
    ],
)
def test_more_config_file_problems(text: str, problem: str) -> None:
    with pytest.raises(doctors.DoctorsFileError) as caught:
        doctors.DoctorMap.parse(text)
    assert any(problem in p for p in caught.value.problems), caught.value.problems


def test_a_scoped_conflict_names_its_source() -> None:
    text = (
        "[[doctor]]\nname = 'A'\nids = ['1']\nsource = 'ehr'\n"
        "[[doctor]]\nname = 'B'\nids = ['1']\nsource = 'ehr'\n"
        "[[doctor]]\nname = 'C'\nids = ['1']\nsource = 'other'\n"
    )
    with pytest.raises(doctors.DoctorsFileError) as caught:
        doctors.DoctorMap.parse(text)
    assert caught.value.problems == ["config file: '1' is given to both 'A' and 'B' (source 'ehr')"]


_LONG = "Take one tablet by mouth " + "x" * 280


@pytest.mark.parametrize(
    ("rtype", "key"),
    [("MedicationRequest", "dosageInstruction"), ("MedicationStatement", "dosage")],
)
@pytest.mark.parametrize(
    ("note", "expected_notes"),
    [
        (None, [{"text": f"Dosage: {_LONG}"}]),
        (
            [{"text": "Started at the visit", "authorString": "x"}, {"text": "second"}],
            [
                {"text": f"Started at the visit\n\nDosage: {_LONG}", "authorString": "x"},
                {"text": "second"},
            ],
        ),
        ([{"authorString": "x"}], [{"authorString": "x", "text": f"Dosage: {_LONG}"}]),
        (["not a note"], [{"text": f"Dosage: {_LONG}"}, "not a note"]),
    ],
)
def test_a_dosage_too_long_to_store_is_shortened_and_kept_on_the_note(
    rtype: str, key: str, note: list | None, expected_notes: list
) -> None:
    res = {
        "resourceType": rtype,
        "id": "m1",
        "status": "active",
        "medicationCodeableConcept": {"text": "Example"},
        key: [{"text": _LONG}, {"text": "second dosage"}],
    }
    if note is not None:
        res["note"] = note
    (entry,), _ = transform.to_ha_entries([res], source_key="k", patient_id="p")
    body = entry["resource"]
    assert len(body[key][0]["text"]) == 255
    assert body[key][0]["text"].endswith("\u2026")
    assert body[key][1] == {"text": "second dosage"}
    assert body["note"] == expected_notes


@pytest.mark.parametrize(
    "dosages",
    [None, [], ["text only"], [{}], [{"text": 7}], [{"text": "x" * 255}]],
)
def test_a_dosage_that_fits_is_left_alone(dosages: list | None) -> None:
    res = {
        "resourceType": "MedicationRequest",
        "id": "m1",
        "status": "active",
        "medicationCodeableConcept": {"text": "Example"},
    }
    if dosages is not None:
        res["dosageInstruction"] = dosages
    (entry,), _ = transform.to_ha_entries([res], source_key="k", patient_id="p")
    assert entry["resource"].get("dosageInstruction") == dosages
    assert "note" not in entry["resource"]


# ---- aliases written as /regex/ ----------------------------------------------------

_PATTERNS = r"""
[[doctor]]
name = "Jane Smith, MD"
ids = ["pr-1"]
aliases = ['/S\.,\s*Smith Jane.*/', "Exact Name"]

[[doctor]]
name = "Janet Smith, NP"
aliases = ['/.*Smith Janet.*/', '/exact .*/', '/jane smith.*/']

[[doctor]]
name = "Scoped Person"
aliases = ['/scoped.*/']
source = "elsewhere"
"""


@pytest.mark.parametrize(
    ("written", "name"),
    [
        ("S.,Smith Jane  Smith MD", "Jane Smith, MD"),
        ("s., SMITH JANE", "Jane Smith, MD"),
        ("Dr S.,Smith Jane", "Dr S.,Smith Jane"),  # the whole name, not a part of it
        ("exact name", "Jane Smith, MD"),  # a plain alias wins over a pattern
        ("jane smith, md", "jane smith, md"),  # someone's configured name is theirs
        ("pr-1x", "pr-1x"),
        ("Scoped Doctor", "Scoped Doctor"),  # another source's pattern
    ],
)
def test_a_pattern_alias_names_whole_names(written: str, name: str) -> None:
    assert doctors.DoctorMap.parse(_PATTERNS).for_source(SRC).of(written) == name


def test_a_name_two_doctors_patterns_match_is_left_alone_and_logged_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    names = doctors.DoctorMap.parse(_PATTERNS).for_source(SRC)
    assert names.of("S.,Smith Janet") == "S.,Smith Janet"
    assert names.of("S.,Smith Janet") == "S.,Smith Janet"
    assert caplog.text.count("left as written") == 1


@pytest.mark.parametrize(
    ("alias", "problem"),
    [
        ("/(/", "is not a valid regular expression"),
        ("/.*/", "matches an empty name"),
        ("//", "matches an empty name"),
    ],
)
def test_a_bad_pattern_is_a_config_problem(alias: str, problem: str) -> None:
    with pytest.raises(doctors.DoctorsFileError, match=problem):
        doctors.DoctorMap.parse(f"[[doctor]]\nname = 'A'\naliases = ['{alias}']")


def test_a_single_slash_is_a_plain_alias() -> None:
    names = doctors.DoctorMap.parse("[[doctor]]\nname = 'A'\naliases = ['/']").for_source(SRC)
    assert names.of("/") == "A"
