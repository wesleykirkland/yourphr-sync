"""A pass when one of its calls fails: the source fails, says where, and retries later."""

from __future__ import annotations

import base64
import logging
from pathlib import Path

import httpx
import pytest
from test_phr_sync import _URLS, PATIENT, SRC, FakeServices, _visit_encounter

from phr_sync import sync
from phr_sync.clients import HealthAssistant, YourPHR
from phr_sync.metrics import Metrics
from phr_sync.sync import Config, State, run_pass
from phr_sync.transform import stable_id


class Failing(FakeServices):
    """FakeServices with chosen calls answering 500: (method, path prefix)."""

    def __init__(self, resources: list[dict], *fail: tuple[str, str]) -> None:
        super().__init__(resources)
        self.fail = list(fail)

    def _refused(self, request: httpx.Request) -> bool:
        return any(request.method == m and request.url.path.startswith(p) for m, p in self.fail)

    def yourphr(self, request: httpx.Request) -> httpx.Response:
        return httpx.Response(500) if self._refused(request) else super().yourphr(request)

    def ha(self, request: httpx.Request) -> httpx.Response:
        if self._refused(request):
            return httpx.Response(500)
        if request.url.path == "/api/v1/auth/login":
            return httpx.Response(200, json={"access_token": "session"})
        return super().ha(request)


def _cfg(**env: str) -> Config:
    return Config.from_env(
        {
            **_URLS,
            "PHR_SYNC_YOURPHR_USERNAME": "me",
            "PHR_SYNC_YOURPHR_PASSWORD": "pw",
            "PHR_SYNC_HA_API_TOKEN": "ha_pat_test",
            "PHR_SYNC_HA_PATIENT_ID": PATIENT,
            **env,
        }
    )


def _run(fake: FakeServices, tmp_path: Path, metrics: Metrics, **env: str) -> bool:
    cfg = _cfg(**env)
    yourphr = YourPHR("http://yourphr", transport=httpx.MockTransport(fake.yourphr))
    ha = HealthAssistant("http://ha", token=cfg.ha_token, transport=httpx.MockTransport(fake.ha))
    return run_pass(cfg, metrics, yourphr=yourphr, ha=ha, state=State(tmp_path), now=0)


def _pdf_note(rid: str, encounter: str | None = None, data: str | None = None) -> dict:
    return {
        "resourceType": "DocumentReference",
        "id": rid,
        "date": "2024-05-02",
        "content": [
            {
                "attachment": {
                    "contentType": "application/pdf",
                    "data": base64.b64encode(b"%PDF-1.4").decode() if data is None else data,
                }
            }
        ],
        **(
            {"context": {"encounter": [{"reference": f"Encounter/{encounter}"}]}}
            if encounter
            else {}
        ),
    }


_PROCEDURE = {
    "resourceType": "Procedure",
    "id": "proc-1",
    "status": "completed",
    "code": {"text": "Biopsy"},
    "performedDateTime": "2024-05-02",
}
_IMMUNIZATION = {
    "resourceType": "Immunization",
    "id": "imm-1",
    "status": "completed",
    "vaccineCode": {"coding": [{"system": "http://hl7.org/fhir/sid/cvx", "code": "999"}]},
    "occurrenceDateTime": "2024-05-02",
}


@pytest.mark.parametrize(
    ("resources", "fail", "stage"),
    [
        ([_PROCEDURE], ("GET", "/api/secure/source/source-1/export"), "export"),
        ([_PROCEDURE], ("GET", "/api/v1/clinical-events"), "events"),
        ([_visit_encounter()], ("GET", "/api/v1/examinations"), "visits"),
        ([_IMMUNIZATION], ("GET", "/api/v1/vaccines/patient"), "vaccinations"),
        ([_pdf_note("d1")], ("GET", "/api/v1/documents"), "documents"),
    ],
    ids=["export", "events", "visits", "vaccinations", "documents"],
)
def test_a_failing_step_fails_the_source_and_names_its_stage(
    tmp_path: Path, resources: list[dict], fail: tuple[str, str], stage: str
) -> None:
    metrics = Metrics()
    assert not _run(Failing(resources, fail), tmp_path, metrics)
    assert metrics.get("phr_sync_failures_total", stage=stage) == 1
    # Not recorded as sent: the next pass sends it all again.
    assert State(tmp_path).data["sources"] == {}


def test_a_failing_doctor_merge_fails_the_pass_but_the_sources_sync(tmp_path: Path) -> None:
    metrics = Metrics()
    assert not _run(Failing([_PROCEDURE], ("GET", "/api/v1/doctors")), tmp_path, metrics)
    # Before the sources and after them; neither stops the source.
    assert metrics.get("phr_sync_failures_total", stage="merge_doctors") == 2
    assert State(tmp_path).data["sources"] != {}


def test_a_failing_step_after_an_unchanged_export_also_fails(tmp_path: Path) -> None:
    fake = Failing([_PROCEDURE])
    assert _run(fake, tmp_path, Metrics())
    fake.fail.append(("GET", "/api/v1/clinical-events"))
    metrics = Metrics()
    assert not _run(fake, tmp_path, metrics)
    assert metrics.get("phr_sync_sources_unchanged_total") == 1
    assert metrics.get("phr_sync_failures_total", stage="events") == 1


def test_a_forced_pass_that_cannot_read_statuses_sends_nothing(tmp_path: Path) -> None:
    medication = {
        "resourceType": "MedicationRequest",
        "id": "m1",
        "status": "active",
        "medicationCodeableConcept": {"text": "Example"},
    }
    fake = Failing([medication], ("GET", "/api/v1/medications"))
    state = State(tmp_path)
    state.forget(keep_status=True)
    cfg = _cfg()
    metrics = Metrics()
    yourphr = YourPHR("http://y", transport=httpx.MockTransport(fake.yourphr))
    ha = HealthAssistant("http://h", token="t", transport=httpx.MockTransport(fake.ha))
    assert not run_pass(cfg, metrics, yourphr=yourphr, ha=ha, state=state, now=0)
    assert metrics.get("phr_sync_failures_total", stage="medications") == 1
    assert fake.imports == []


def test_entry_errors_are_logged_only_when_asked(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    class Partial(FakeServices):
        def ha(self, request: httpx.Request) -> httpx.Response:
            if request.url.path == "/api/v1/import/fhir":
                return httpx.Response(
                    200,
                    json={
                        "status": "partial",
                        "created_resources": {"Observation": 1},
                        "updated_resources": {},
                        "errors": ["row 2: bad value"],
                    },
                )
            return super().ha(request)

    obs = {"resourceType": "Observation", "id": "o1", "code": {"text": "CBC"}}
    caplog.set_level(logging.WARNING, logger="phr_sync")
    metrics = Metrics()
    assert _run(Partial([obs]), tmp_path / "quiet", metrics)
    assert not any("import error" in r.getMessage() for r in caplog.records)
    assert _run(Partial([obs]), tmp_path / "loud", metrics, PHR_SYNC_LOG_ERRORS="true")
    assert any("import error: row 2: bad value" in r.getMessage() for r in caplog.records)
    assert metrics.get("phr_sync_import_errors_total") == 2


def test_a_changed_event_is_updated_and_conditions_link_only_to_known_visits(
    tmp_path: Path,
) -> None:
    conditions = [
        {"resourceType": "Condition", "id": "c1", "encounter": {"reference": "Encounter/enc-1"}},
        {"resourceType": "Condition", "id": "c2", "encounter": {"reference": "Encounter/gone"}},
        {"resourceType": "Condition", "id": "c3", "encounter": {"reference": "Encounter/enc-1"}},
    ]
    fake = FakeServices([_visit_encounter(participant=[]), _PROCEDURE, *conditions])
    # Health Assistant stored c1 as an event with its own id; c3 it never stored.
    c1 = stable_id(SRC, "Condition", "c1")
    fake.events[c1] = {"id": c1, "event_metadata": {}, "examinations": []}
    assert _run(fake, tmp_path, Metrics())
    linked = [w for w in fake.event_writes if w[0] == "PUT" and w[1] == c1]
    assert linked == [
        ("PUT", c1, {"examinations": [{"examination_id": stable_id(SRC, "Encounter", "enc-1")}]})
    ]
    # An event edited in Health Assistant (its digest no longer matches) is written back.
    [proc_id] = [k for k, e in fake.events.items() if "Biopsy" in str(e.get("title"))]
    fake.events[proc_id]["event_metadata"]["phr_sync_digest"] = "edited"
    fake.event_writes.clear()
    metrics = Metrics()
    assert _run(fake, tmp_path, metrics)
    assert [w[:2] for w in fake.event_writes] == [("PUT", proc_id)]
    assert metrics.get("phr_sync_events_written_total") == 1


def test_a_vaccine_catalog_refusal_still_writes_the_vaccination(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = Failing([_IMMUNIZATION], ("POST", "/api/v1/vaccines/catalog"))
    metrics = Metrics()
    caplog.set_level(logging.WARNING, logger="phr_sync")
    assert _run(fake, tmp_path, metrics)
    assert metrics.get("phr_sync_failures_total", stage="vaccine-catalog") == 1
    assert any("cannot add CVX 999" in r.getMessage() for r in caplog.records)
    [(method, body)] = fake.vaccine_writes
    assert method == "POST"
    assert body["vaccine_catalog_id"] is None


def test_documents_that_cannot_be_decoded_or_are_refused_do_not_fail_the_pass(
    tmp_path: Path,
) -> None:
    fake = FakeServices([_pdf_note("empty", data=""), _pdf_note("refused")])
    fake.doc_refuse = lambda fields: True
    metrics = Metrics()
    assert _run(fake, tmp_path, metrics)
    assert len(fake.uploads) == 1  # the empty one never goes up; the other has no visit to drop
    assert metrics.get("phr_sync_documents_pending", source="source-1") == 2
    assert metrics.get("phr_sync_failures_total", stage="document") == 1


def test_documents_can_be_turned_off(tmp_path: Path) -> None:
    fake = FakeServices([_pdf_note("d1")])
    assert _run(fake, tmp_path, Metrics(), PHR_SYNC_DOCUMENTS="false")
    assert fake.uploads == []


def test_a_pass_signs_in_to_health_assistant_when_a_user_is_set(tmp_path: Path) -> None:
    fake = Failing([_PROCEDURE])
    assert _run(
        fake,
        tmp_path,
        Metrics(),
        PHR_SYNC_HA_USERNAME="sync@example.test",
        PHR_SYNC_HA_PASSWORD="pw",
    )
    assert all(h["authorization"] == "Bearer session" for h in fake.ha_headers)


def test_config_rejects_out_of_range_numbers() -> None:
    problems = _cfg(
        PHR_SYNC_INTERVAL_SECONDS="5",
        PHR_SYNC_CHUNK_SIZE="0",
        PHR_SYNC_DOCUMENTS_PER_PASS="-1",
        PHR_SYNC_HA_USERNAME="a@b",
        PHR_SYNC_HA_PASSWORD="pw",
    ).problems()
    assert problems == [
        "PHR_SYNC_INTERVAL_SECONDS must be at least 60",
        "PHR_SYNC_CHUNK_SIZE must be at least 1",
        "PHR_SYNC_DOCUMENTS_PER_PASS must be 0 or more",
    ]


# ---- one_pass and run_forever ----------------------------------------------------


def _clients(monkeypatch: pytest.MonkeyPatch, yourphr: object, ha: object = None) -> None:
    def ha_handler(request: httpx.Request) -> httpx.Response:  # pragma: no cover - unused
        return httpx.Response(500)

    monkeypatch.setattr(
        sync, "YourPHR", lambda url: YourPHR(url, transport=httpx.MockTransport(yourphr))
    )
    monkeypatch.setattr(
        sync,
        "HealthAssistant",
        lambda url, **kw: HealthAssistant(
            url, **kw, transport=httpx.MockTransport(ha or ha_handler)
        ),
    )


def test_one_pass_counts_a_failed_sign_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _clients(monkeypatch, lambda request: httpx.Response(401))
    metrics = Metrics()
    assert not sync.one_pass(_cfg(), metrics, State(tmp_path))
    assert metrics.get("phr_sync_failures_total", stage="pass") == 1
    assert metrics.get("phr_sync_runs_total", result="error") == 1
    assert metrics.get("phr_sync_last_success_timestamp_seconds") == 0


def test_one_pass_survives_an_unexpected_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("a bug")

    _clients(monkeypatch, boom)
    metrics = Metrics()
    assert not sync.one_pass(_cfg(), metrics, State(tmp_path))
    assert metrics.get("phr_sync_failures_total", stage="unexpected") == 1


def test_one_pass_fails_on_a_broken_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bad = tmp_path / "config.toml"
    bad.write_text("not = [toml")
    _clients(monkeypatch, lambda request: httpx.Response(500))
    metrics = Metrics()
    assert not sync.one_pass(_cfg(PHR_SYNC_CONFIG_FILE=str(bad)), metrics, State(tmp_path))
    assert metrics.get("phr_sync_failures_total", stage="pass") == 1


class _Stop(Exception):
    pass


def test_run_forever_idles_until_configured_then_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        raise _Stop

    monkeypatch.setattr(sync.time, "sleep", sleep)
    metrics = Metrics()
    unconfigured = Config.from_env({})
    with pytest.raises(_Stop):
        sync.run_forever(unconfigured, metrics)
    assert metrics.get("phr_sync_configured") == 0
    assert metrics.get("phr_sync_runs_total", result="unconfigured") == 1

    passes: list[bool] = []
    monkeypatch.setattr(sync, "locked_pass", lambda cfg, metrics: passes.append(True))
    configured = _cfg(PHR_SYNC_STATE_DIR=str(tmp_path))
    with pytest.raises(_Stop):
        sync.run_forever(configured, metrics)
    assert metrics.get("phr_sync_configured") == 1
    assert passes == [True]
    assert sleeps == [900, pytest.approx(900, abs=5)]


def test_a_coded_event_whose_update_fails_is_coded_on_the_next_pass(tmp_path: Path) -> None:
    """The create lands without its coding or digest; when the update that adds them
    fails, the next pass sees the digest missing and sends the update again."""
    coded = {
        **_PROCEDURE,
        "code": {
            "text": "Biopsy",
            "coding": [{"system": "http://snomed.info/sct", "code": "86273004"}],
        },
    }
    fake = Failing([coded], ("PUT", "/api/v1/clinical-events/"))
    assert not _run(fake, tmp_path, Metrics())
    (event,) = fake.events.values()
    assert event["coding_system"] is None
    assert "phr_sync_digest" not in event["event_metadata"]

    fake.fail.clear()
    assert _run(fake, tmp_path, Metrics())
    (event,) = fake.events.values()
    assert (event["coding_system"], event["code"]) == ("snomed", "86273004")
    assert event["event_metadata"]["phr_sync_digest"]
    assert [m for m, _, _ in fake.event_writes].count("POST") == 1
