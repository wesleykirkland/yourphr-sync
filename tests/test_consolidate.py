"""One doctor per person: duplicates found by name and config aliases, visits re-pointed."""

from __future__ import annotations

import json
import logging
import uuid

import httpx
import pytest

from phr_sync import consolidate
from phr_sync.clients import HealthAssistant, SyncError
from phr_sync.doctors import DoctorMap
from phr_sync.metrics import Metrics
from phr_sync.sync import Config, _merge_doctors

PATIENT = "0b9a6f0e-3c1d-4e8a-9f2b-7d6c5b4a3210"
IMPORTED = str(uuid.uuid5(uuid.NAMESPACE_URL, "imported"))  # a version-5 id
BY_NAME = "11111111-1111-4111-8111-111111111111"
BY_NAME_2 = "22222222-2222-4222-8222-222222222222"
OTHER = "33333333-3333-4333-8333-333333333333"
CONFIG = DoctorMap.parse(
    '[[doctor]]\nname = "Jane Smith, MD"\naliases = ["S.,SMITH JANE", "Jane L Smith"]\n'
)


class FakeHA:
    def __init__(self, doctors: list[dict], exams: list[dict]) -> None:
        self.doctors = {d["id"]: dict(d) for d in doctors}
        self.exams = {e["id"]: e for e in exams}
        self.puts: list[tuple[str, dict]] = []
        self.doctor_puts: list[dict] = []
        self.deny: set[str] = set()  # "PUT doctor", "DELETE doctor"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path, method = request.url.path, request.method
        if path == "/api/v1/doctors":
            return httpx.Response(200, json=list(self.doctors.values()))
        if path == "/api/v1/examinations":
            return httpx.Response(
                200, json=list(self.exams.values()) if request.url.params["offset"] == "0" else []
            )
        if path.startswith("/api/v1/examinations/") and method == "PUT":
            fields = json.loads(request.content)
            self.puts.append((path.rsplit("/", 1)[1], fields))
            self.exams[path.rsplit("/", 1)[1]]["doctors"] = [
                {"id": i} for i in fields["doctor_ids"]
            ]
            return httpx.Response(200, json={})
        if path.startswith("/api/v1/doctors/"):
            did = path.rsplit("/", 1)[1]
            if f"{method} doctor" in self.deny:
                return httpx.Response(403, json={"detail": "Access denied"})
            if method == "PUT":
                self.doctor_puts.append(json.loads(request.content))
                self.doctors[did].update(self.doctor_puts[-1])
            elif method == "DELETE":
                if did not in self.doctors:
                    return httpx.Response(404)
                del self.doctors[did]
            return httpx.Response(200, json={})
        return httpx.Response(404)

    def client(self) -> HealthAssistant:
        return HealthAssistant(
            "http://ha", host="ha", token="t", transport=httpx.MockTransport(self)
        )


def world() -> FakeHA:
    doctors = [
        {"id": IMPORTED, "name": "Jane L Smith"},
        {"id": BY_NAME, "name": "S.,SMITH JANE"},
        {"id": BY_NAME_2, "name": "jane  smith, md"},
        {"id": OTHER, "name": "Someone Else, MD"},
    ]
    exams = [
        {"id": "e1", "doctors": [{"id": BY_NAME}, {"id": OTHER}]},
        {"id": "e2", "doctors": [{"id": IMPORTED}, {"id": BY_NAME_2}]},
        {"id": "e3", "doctors": [{"id": OTHER}]},
    ]
    return FakeHA(doctors, exams)


def test_plan_groups_by_config_names_and_exact_names() -> None:
    rows = [
        {"id": BY_NAME, "name": "Pat O'Hara"},
        {"id": IMPORTED, "name": "pat  o'hara"},
        {"id": OTHER, "name": "Single Doctor"},
        {"id": "", "name": "no id"},
        {"id": "x", "name": "   "},
    ]
    (g,) = consolidate.plan(rows, DoctorMap())
    assert (g.keep["id"], [d["id"] for d in g.duplicates], g.name) == (
        IMPORTED,
        [BY_NAME],
        "pat o'hara",
    )


def test_the_imported_doctor_is_kept_and_takes_the_configs_name() -> None:
    fake = world()
    stats = consolidate.merge(fake.client(), PATIENT, CONFIG)
    assert stats == consolidate.MergeStats(
        groups=1,
        visits=2,
        renamed=1,
        deleted=0,
        remaining=2,
        rows={"jane smith, md": IMPORTED},
    )
    assert fake.doctors[IMPORTED]["name"] == "Jane Smith, MD"
    assert {i: [d["id"] for d in e["doctors"]] for i, e in fake.exams.items()} == {
        "e1": [IMPORTED, OTHER],
        "e2": [IMPORTED],  # the keeper once, not twice
        "e3": [OTHER],
    }
    assert BY_NAME in fake.doctors  # not deleted by default


def test_delete_removes_the_duplicates() -> None:
    fake = world()
    stats = consolidate.merge(fake.client(), PATIENT, CONFIG, delete=True)
    assert (stats.deleted, stats.remaining) == (2, 0)
    assert set(fake.doctors) == {IMPORTED, OTHER}


def test_a_second_merge_has_nothing_left_to_do_in_delete_mode() -> None:
    fake = world()
    consolidate.merge(fake.client(), PATIENT, CONFIG, delete=True)
    assert (
        consolidate.merge(fake.client(), PATIENT, CONFIG, delete=True) == consolidate.MergeStats()
    )


def test_no_duplicates_means_no_writes() -> None:
    fake = FakeHA([{"id": OTHER, "name": "Only One"}], [])
    assert consolidate.merge(fake.client(), PATIENT, DoctorMap()) == consolidate.MergeStats()
    assert fake.puts == []


def test_a_name_already_right_is_not_renamed() -> None:
    fake = FakeHA(
        [
            {"id": IMPORTED, "name": "Jane Smith, MD"},
            {"id": BY_NAME, "name": "S.,SMITH JANE"},
        ],
        [],
    )
    assert consolidate.merge(fake.client(), PATIENT, CONFIG).renamed == 0


def test_a_lone_doctor_takes_the_configs_name_once() -> None:
    fake = FakeHA([{"id": BY_NAME, "name": "S.,SMITH JANE"}], [])
    stats = consolidate.merge(fake.client(), PATIENT, CONFIG)
    assert stats == consolidate.MergeStats(renamed=1, rows={"jane smith, md": BY_NAME})
    assert fake.doctors[BY_NAME]["name"] == "Jane Smith, MD"
    assert consolidate.merge(fake.client(), PATIENT, CONFIG) == consolidate.MergeStats()


def test_the_doctor_named_right_then_the_most_detailed_is_kept() -> None:
    raw = {"id": BY_NAME, "name": "S.,SMITH JANE", "phone": "1", "email": "a@b.example"}
    right = {"id": BY_NAME_2, "name": "Jane Smith, MD"}
    other = {"id": OTHER, "name": "Jane L Smith"}
    (g,) = consolidate.plan([raw, right, other], CONFIG)
    assert g.keep["id"] == BY_NAME_2
    (g,) = consolidate.plan([other, raw], CONFIG)
    assert g.keep["id"] == BY_NAME


def test_a_pattern_alias_merges_every_spelling_it_matches() -> None:
    config = DoctorMap.parse(
        "[[doctor]]\nname = 'Jane Smith, MD'\naliases = ['/(S\\.,)?\\s*(Smith Jane|Jane L).*/']"
    )
    fake = world()
    assert consolidate.merge(fake.client(), PATIENT, config).remaining == 2
    assert fake.doctors[IMPORTED]["name"] == "Jane Smith, MD"
    assert fake.exams["e3"]["doctors"] == [{"id": OTHER}]


def _detailed(**details: str) -> FakeHA:
    return FakeHA(
        [
            {"id": IMPORTED, "name": "Jane L Smith", "phone": "own"},
            {"id": BY_NAME, "name": "Jane Smith, MD", "phone": "other", **details},
        ],
        [],
    )


def test_the_keeper_takes_the_details_it_lacks_the_licence_last() -> None:
    fake = _detailed(specialty_concept_id="c-1", license_number="L1", office_details="NPI: 1")
    consolidate.merge(fake.client(), PATIENT, CONFIG)
    assert fake.doctors[IMPORTED] == {
        "id": IMPORTED,
        "name": "Jane Smith, MD",
        "phone": "own",
        "specialty_concept_id": "c-1",
        "license_number": "L1",
        "office_details": "NPI: 1",
    }
    assert [sorted(f) for f in fake.doctor_puts] == [
        ["office_details", "specialty_concept_id"],
        ["license_number"],
        ["name"],
    ]
    consolidate.merge(fake.client(), PATIENT, CONFIG)
    assert len(fake.doctor_puts) == 3  # the duplicate is still there; nothing left to copy


def test_a_licence_without_a_specialty_is_not_copied() -> None:
    fake = _detailed(license_number="L1")
    consolidate.merge(fake.client(), PATIENT, CONFIG)
    assert "license_number" not in fake.doctors[IMPORTED]


def test_refused_details_are_logged(caplog: pytest.LogCaptureFixture) -> None:
    fake = _detailed(office_details="NPI: 1")
    fake.deny = {"PUT doctor"}
    with caplog.at_level(logging.WARNING, logger="phr_sync"):
        consolidate.merge(fake.client(), PATIENT, CONFIG)
    assert "cannot copy details" in caplog.text


def test_a_refused_rename_or_delete_is_logged_and_the_merge_carries_on(
    caplog: pytest.LogCaptureFixture,
) -> None:
    fake = world()
    fake.deny = {"PUT doctor", "DELETE doctor"}
    with caplog.at_level(logging.WARNING, logger="phr_sync"):
        stats = consolidate.merge(fake.client(), PATIENT, CONFIG, delete=True)
    assert (stats.visits, stats.renamed, stats.deleted, stats.remaining) == (2, 0, 0, 2)
    assert "cannot rename" in caplog.text
    assert "cannot delete" in caplog.text


def test_a_doctor_that_is_gone_counts_as_deleted() -> None:
    fake = world()
    ha = fake.client()
    fake.doctors.pop(BY_NAME)  # between listing and deleting
    assert ha.delete_doctor(BY_NAME) is None


def test_non_uuid_ids_are_never_imported() -> None:
    assert consolidate._imported({"id": "not-a-uuid"}) is False


def _cfg(mode: str) -> Config:
    return Config.from_env(
        {
            "YOURPHR_URL": "http://y",
            "HA_URL": "http://h",
            "PHR_SYNC_MERGE_DOCTORS": mode,
            "PHR_SYNC_HA_PATIENT_ID": PATIENT,
        }
    )


def test_the_merge_setting_defaults_on_and_is_validated() -> None:
    assert Config.from_env({"YOURPHR_URL": "http://y"}).merge_doctors == "true"
    assert not any("MERGE_DOCTORS" in p for p in _cfg("delete").problems())
    assert any("PHR_SYNC_MERGE_DOCTORS must be" in p for p in _cfg("sometimes").problems())


def test_a_pass_merges_unless_switched_off_and_counts_it() -> None:
    fake = world()
    metrics = Metrics()
    assert _merge_doctors(_cfg("true"), metrics, fake.client(), CONFIG) is not None
    text = metrics.render()
    assert 'phr_sync_doctors_merged_total{what="visits"} 2' in text
    assert "phr_sync_duplicate_doctors 2" in text
    untouched = world()
    assert (
        _merge_doctors(_cfg("false"), Metrics(), untouched.client(), CONFIG)
        == consolidate.MergeStats()
    )
    assert untouched.puts == []


def test_a_merge_with_nothing_to_merge_is_quiet() -> None:
    fake = FakeHA([{"id": OTHER, "name": "Only One"}], [])
    stats = _merge_doctors(_cfg("true"), Metrics(), fake.client(), DoctorMap())
    assert stats == consolidate.MergeStats()


def test_a_health_assistant_failure_fails_the_pass_not_the_process() -> None:
    def broken(_: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    ha = HealthAssistant("http://ha", host="ha", token="t", transport=httpx.MockTransport(broken))
    metrics = Metrics()
    assert _merge_doctors(_cfg("true"), metrics, ha, CONFIG) is None
    assert 'stage="merge_doctors"' in metrics.render()
    with pytest.raises(SyncError):
        consolidate.merge(ha, PATIENT, CONFIG)
