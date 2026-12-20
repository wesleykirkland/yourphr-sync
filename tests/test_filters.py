"""Providers with no data attached are not sent; ``[[duplicate]]`` rules skip copies."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from test_phr_sync import _URLS, PATIENT, FakeServices

from phr_sync import doctors, filters
from phr_sync.clients import HealthAssistant, SyncError, YourPHR
from phr_sync.filters import DuplicateRule
from phr_sync.metrics import Metrics
from phr_sync.sync import Config, State, run_pass
from phr_sync.transform import stable_id

ORTHO = "https://fhir.ortho.example/r4"
COV = "https://clinic-ehr.example/r4"


def enc(eid: str, day: str, doctor: str, provider: str | None = None, **extra: Any) -> dict:
    out: dict[str, Any] = {
        "resourceType": "Encounter",
        "id": eid,
        "status": "finished",
        "class": {"code": "AMB"},
        "period": {"start": f"{day}T09:00:00Z", "end": f"{day}T09:30:00Z"},
        "participant": [{"individual": {"reference": "Practitioner/p-" + eid, "display": doctor}}],
        **extra,
    }
    if provider:
        out["serviceProvider"] = {"display": provider}
    return out


def prac(pid: str, name: str = "Some Doctor") -> dict:
    return {"resourceType": "Practitioner", "id": pid, "name": [{"text": name}]}


# ---- providers with no data attached ----------------------------------------------------


def test_unreferenced_practitioners_are_the_ones_nothing_uses() -> None:
    resources = [
        prac("used"),
        prac("via-role"),
        prac("lonely"),
        prac("only-in-directory"),
        {
            "resourceType": "PractitionerRole",
            "id": "r1",
            "practitioner": {"reference": "Practitioner/via-role"},
        },
        {
            "resourceType": "PractitionerRole",
            "id": "r2",
            "practitioner": {"reference": "Practitioner/only-in-directory"},
        },
        {
            "resourceType": "Encounter",
            "id": "e1",
            "participant": [{"individual": {"reference": "Practitioner/used"}}],
        },
        {"resourceType": "Condition", "id": "c1", "recorder": {"reference": "PractitionerRole/r1"}},
    ]
    assert filters.unreferenced_practitioners(resources) == {
        "Practitioner/lonely",
        "Practitioner/only-in-directory",
    }


def test_absolute_references_count_too() -> None:
    resources = [
        prac("abc"),
        {
            "resourceType": "Observation",
            "id": "o",
            "performer": [{"reference": "https://x.example/fhir/Practitioner/abc"}],
        },
    ]
    assert filters.unreferenced_practitioners(resources) == set()


# ---- the [[duplicate]] table ------------------------------------------------------------

RULE = DuplicateRule(provider=("Example Ortho *",), of="ortho", in_source="clinic-ehr")
CLINIC = {"id": "source-10", "display": "Example Health", "api_endpoint_base_url": COV}
ORTHO_SRC = {"id": "source-16", "display": "Example Ortho - Main", "api_endpoint_base_url": ORTHO}


def dupes(copies: list[dict], originals: list[dict], rule: DuplicateRule = RULE) -> set[str]:
    return filters.duplicate_encounters([rule], CLINIC, copies, lambda _r, _s: originals)


def test_a_labelled_copy_with_a_same_day_same_doctor_original_is_skipped() -> None:
    original = enc("t1", "2026-12-02", "Carter PT, Pat")
    copy = enc("c1", "2026-12-02", "C.,Carter Pat", "Example Ortho East")
    assert dupes([copy], [original]) == {"Encounter/c1"}


def test_only_labelled_encounters_are_candidates() -> None:
    original = enc("t1", "2026-12-02", "Carter PT, Pat")
    genuine = enc("c1", "2026-12-02", "C.,Carter Pat", "Example Health Clinic")
    unlabelled = enc("c2", "2026-12-02", "C.,Carter Pat")
    assert dupes([genuine, unlabelled], [original]) == set()


def test_a_copy_without_an_original_is_kept() -> None:
    copy = enc("c1", "2026-12-11", "C.,Carter Pat", "Example Ortho East")
    assert dupes([copy], []) == set()
    assert dupes([copy], [enc("t1", "2026-12-10", "Carter PT, Pat")]) == set()  # other day
    assert dupes([copy], [enc("t1", "2026-12-11", "Mills PA, Alex J")]) == set()  # other doctor


def test_one_original_accounts_for_one_copy() -> None:
    original = enc("t1", "2026-11-25", "Mills PA, Alex J")
    first = enc("c1", "2026-11-25", "M.,Mills Alex J", "Example Ortho East")
    second = enc("c2", "2026-11-25", "M.,Mills Alex J", "Example Ortho East")
    assert len(dupes([first, second], [original])) == 1


def test_match_on_date_alone() -> None:
    original = enc("t1", "2026-12-03", "Reyes PT, Dana")
    copy = enc("c1", "2026-12-03", "L.,Lang Sam R", "Example Ortho East")
    assert dupes([copy], [original]) == set()
    by_date = DuplicateRule(provider=("Example Ortho *",), of="ortho", match="date")
    assert dupes([copy], [original], by_date) == {"Encounter/c1"}


def test_the_rule_is_scoped_to_its_sources() -> None:
    original = enc("t1", "2026-12-02", "Carter PT, Pat")
    copy = enc("c1", "2026-12-02", "C.,Carter Pat", "Example Ortho East")
    other = {
        "id": "source-14",
        "display": "Other Health",
        "api_endpoint_base_url": "https://mgb.example",
    }
    assert filters.duplicate_encounters([RULE], other, [copy], lambda _r, _s: [original]) == set()


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ('[[duplicate]]\nof = "Example Ortho"\n', "'provider' needs at least one"),
        (
            '[[duplicate]]\nprovider = "Example Ortho *"\n',
            "'of' (the source holding the originals)",
        ),
        (
            '[[duplicate]]\nprovider = "Example Ortho *"\nof = "Example Ortho"\nmatch = "fuzzy"\n',
            "'match' must be one of",
        ),
        (
            '[[duplicate]]\nprovider = "Example Ortho *"\nof = "Example Ortho"\nbogus = 1\n',
            "unknown keys ['bogus']",
        ),
    ],
)
def test_duplicate_tables_are_validated(text: str, problem: str) -> None:
    with pytest.raises(
        doctors.DoctorsFileError,
        match=problem.replace("[", r"\[")
        .replace("]", r"\]")
        .replace("(", r"\(")
        .replace(")", r"\)"),
    ):
        doctors.DoctorMap.parse(text)


def test_one_file_holds_doctors_and_duplicate_rules() -> None:
    m = doctors.DoctorMap.parse(
        '[[doctor]]\nname = "Sam Lang, MD"\naliases = ["L.,Lang Sam R"]\n'
        "[[duplicate]]\n"
        'provider = ["Example Ortho *", "Example Orthopedic*"]\n'
        'of = "Example Ortho"\nin = "Example Health"\n'
    )
    assert set(m.for_source(COV).values()) == {"Sam Lang, MD"}
    assert m.duplicates == (
        DuplicateRule(
            ("Example Ortho *", "Example Orthopedic*"),
            "Example Ortho",
            "Example Health",
            "date+doctor",
            "",
        ),
    )


# ---- a whole pass, two sources -----------------------------------------------------------


class TwoSources(FakeServices):
    """YourPHR with two sources (a clinic's and a practice's); Health Assistant is FakeServices'."""

    def __init__(self, by_source: dict[str, list[dict]]) -> None:
        super().__init__([])
        self.by_source = by_source
        self.sources = [
            {"id": "source-10", "display": "Example Health", "api_endpoint_base_url": COV},
            {"id": "source-16", "display": "Example Ortho - Main", "api_endpoint_base_url": ORTHO},
        ]

    def yourphr(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/auth/signin":
            return httpx.Response(200, json={"success": True, "data": "tok"})
        if path == "/api/secure/source":
            return httpx.Response(200, json={"success": True, "data": self.sources})
        sid = path.split("/")[-2]
        return httpx.Response(
            200,
            json={
                "resourceType": "Bundle",
                "type": "collection",
                "entry": [{"resource": r} for r in self.by_source[sid]],
            },
        )

    def sent(self) -> set[str]:
        """What reached Health Assistant, as ``Type/<source id>`` (ids are stable UUIDs)."""
        sent = {
            f"{e['resource']['resourceType']}/{e['resource'].get('id', '')}"
            for bundle in self.imports
            for e in bundle.get("entry", [])
        }
        known = {
            f"{t}/{stable_id(base, t, rid)}": f"{t}/{rid}"
            for base, rs in (
                (COV, self.by_source["source-10"]),
                (ORTHO, self.by_source["source-16"]),
            )
            for t, rid in ((r["resourceType"], r["id"]) for r in rs)
        }
        return {known.get(x, x) for x in sent}


def run(fake: TwoSources, tmp: Path, doctors_text: str = "", **env: str) -> Metrics:
    file = tmp / "config.toml"
    file.write_text(doctors_text)
    cfg = Config.from_env(
        {
            **_URLS,
            "HA_HOST": "health.example.test",
            "PHR_SYNC_YOURPHR_USERNAME": "me",
            "PHR_SYNC_YOURPHR_PASSWORD": "pw",
            "PHR_SYNC_HA_API_TOKEN": "ha_pat_test",
            "PHR_SYNC_HA_PATIENT_ID": PATIENT,
            "PHR_SYNC_CONFIG_FILE": str(file),
            "PHR_SYNC_DOCUMENTS": "false",
            **env,
        }
    )
    metrics = Metrics()
    yourphr = YourPHR("http://yourphr:8080", transport=httpx.MockTransport(fake.yourphr))
    ha = HealthAssistant(
        "http://health-assistant-backend:8000",
        host=cfg.ha_host,
        token=cfg.ha_token,
        transport=httpx.MockTransport(fake.ha),
    )
    assert run_pass(cfg, metrics, yourphr=yourphr, ha=ha, state=State(tmp / "state"), now=0)
    return metrics


def ortho_and_clinic() -> TwoSources:
    ortho = [
        prac("p-t1", "Pat Carter, PT"),
        prac("directory-1"),
        prac("directory-2"),
        enc("t1", "2026-12-02", "Carter PT, Pat"),
        {
            "resourceType": "Condition",
            "id": "cond1",
            "subject": {"reference": "Patient/x"},
            "code": {"text": "Knee pain"},
        },
    ]
    clinic = [
        enc("c1", "2026-12-02", "C.,Carter Pat", "Example Ortho East"),  # a copy of t1
        enc(
            "c2", "2026-12-04", "C.,Carter Pat", "Example Ortho East"
        ),  # Example Ortho has not got it yet
        enc(
            "c3", "2026-12-02", "C.,Carter Pat", "Example Health Clinic"
        ),  # a real Example Health visit
    ]
    return TwoSources({"source-10": clinic, "source-16": ortho})


RULES = '[[duplicate]]\nprovider = "Example Ortho *"\nof = "Example Ortho"\nin = "Example Health"\n'


def test_a_pass_sends_neither_directory_practitioners_nor_copies(tmp_path: Path) -> None:
    fake = ortho_and_clinic()
    metrics = run(fake, tmp_path, RULES)
    sent = fake.sent()
    assert {"Encounter/t1", "Practitioner/p-t1", "Condition/cond1"} <= sent  # data attached
    assert not {"Practitioner/directory-1", "Practitioner/directory-2"} & sent
    assert "Encounter/c1" not in sent  # the copy
    assert {"Encounter/c2", "Encounter/c3"} <= sent  # no original / a different place: kept
    text = metrics.render()
    assert 'phr_sync_resources_filtered_total{reason="duplicate"} 1' in text
    assert 'phr_sync_resources_filtered_total{reason="unreferenced_practitioner"} 2' in text


def test_the_env_override_sends_every_practitioner(tmp_path: Path) -> None:
    fake = ortho_and_clinic()
    run(fake, tmp_path, RULES, PHR_SYNC_IMPORT_UNREFERENCED_PRACTITIONERS="true")
    assert {"Practitioner/directory-1", "Practitioner/directory-2"} <= fake.sent()


def test_without_rules_every_encounter_is_sent(tmp_path: Path) -> None:
    fake = ortho_and_clinic()
    run(fake, tmp_path, "")
    assert {"Encounter/c1", "Encounter/c2", "Encounter/c3", "Encounter/t1"} <= fake.sent()


def test_lifting_the_filter_sends_what_it_held_back(tmp_path: Path) -> None:
    """Filtered records are not recorded as sent, so a later pass sends them."""
    fake = ortho_and_clinic()
    run(fake, tmp_path, RULES)
    assert "Encounter/c1" not in fake.sent()
    run(fake, tmp_path, "")
    assert "Encounter/c1" in fake.sent()


def test_the_config_switch_defaults_off() -> None:
    assert Config.from_env({**_URLS}).import_unreferenced_practitioners is False
    on = Config.from_env({**_URLS, "PHR_SYNC_IMPORT_UNREFERENCED_PRACTITIONERS": "yes"})
    assert on.import_unreferenced_practitioners is True


# ---- the remaining branches (the repo holds 100% coverage) ------------------------------


def test_a_role_without_a_practitioner_brings_nothing_with_it() -> None:
    resources = [
        prac("p1"),
        {
            "resourceType": "PractitionerRole",
            "id": "r1",
            "organization": {"reference": "Organization/o"},
        },
        {"resourceType": "Condition", "id": "c", "recorder": {"reference": "PractitionerRole/r1"}},
    ]
    assert filters.unreferenced_practitioners(resources) == {"Practitioner/p1"}


def test_a_copy_without_an_id_is_matched_but_cannot_be_named_for_skipping() -> None:
    original = enc("t1", "2026-12-02", "Carter PT, Pat")
    copy = enc("c1", "2026-12-02", "C.,Carter Pat", "Example Ortho East")
    del copy["id"]
    assert dupes([copy], [original]) == set()


class FakeYourPHR:
    def __init__(self, fail: set[str] | None = None) -> None:
        self.calls: list[str] = []
        self.fail = fail or set()

    def export(self, sid: str) -> dict:
        self.calls.append(sid)
        if sid in self.fail:
            raise SyncError("boom")
        return {"entry": [{"resource": enc(f"e-{sid}", "2026-12-02", "Carter PT, Pat")}]}


def test_peers_fetch_each_source_once_and_never_the_source_itself() -> None:
    api = FakeYourPHR()
    peers = filters.Peers(api, [CLINIC, ORTHO_SRC])
    rule = DuplicateRule(provider=("Example Ortho *",), of="Example Ortho")
    assert [r["id"] for r in peers.originals(rule, CLINIC)] == ["e-source-16"]
    assert [r["id"] for r in peers.originals(rule, CLINIC)] == ["e-source-16"]
    assert api.calls == ["source-16"]  # cached
    assert peers.originals(rule, ORTHO_SRC) == []  # a source is not its own original


def test_an_unreadable_original_source_keeps_every_copy(caplog: pytest.LogCaptureFixture) -> None:
    api = FakeYourPHR(fail={"source-16"})
    peers = filters.Peers(api, [CLINIC, ORTHO_SRC])
    rule = DuplicateRule(provider=("Example Ortho *",), of="Example Ortho")
    with caplog.at_level("WARNING", logger="phr_sync.filters"):
        assert peers.originals(rule, CLINIC) == []
        assert peers.originals(rule, CLINIC) == []
    assert api.calls == ["source-16"]  # the failure is cached for the pass
    assert "keeping copies" in caplog.text


def test_only_duplicate_rules_make_a_file_non_empty() -> None:
    assert not doctors.DoctorMap.parse("")
    assert doctors.DoctorMap.parse(RULES)
    assert doctors.DoctorMap.parse('[[doctor]]\nname = "A"\naliases = ["a"]\n')


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ('duplicate = "nope"\n', "'duplicate' must be"),
        ("duplicate = [1]\n", "duplicate #1 is not a table"),
        ('[[duplicate]]\nprovider = "x"\nof = "y"\nin = 5\n', "'in' must be a string"),
        ('[[duplicate]]\nprovider = "x"\nof = "y"\nname = 5\n', "'name' must be a string"),
    ],
)
def test_more_duplicate_table_problems_are_named(text: str, problem: str) -> None:
    with pytest.raises(doctors.DoctorsFileError) as err:
        doctors.DoctorMap.parse(text)
    assert problem in str(err.value)


def test_the_old_setting_name_is_refused_not_ignored() -> None:
    cfg = Config.from_env({**_URLS, "PHR_SYNC_DOCTORS_FILE": "/config/doctors.toml"})
    assert any("renamed PHR_SYNC_CONFIG_FILE" in p for p in cfg.problems())
    assert not any("renamed" in p for p in Config.from_env({**_URLS}).problems())
