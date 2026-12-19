"""The command line, the metrics server and the OpenTelemetry wiring."""

from __future__ import annotations

import io
import logging
import urllib.error
import urllib.request
from pathlib import Path

import pytest
from test_phr_sync import _URLS, PATIENT

from phr_sync import __main__ as cli
from phr_sync import fasten_import, telemetry
from phr_sync.clients import SyncError
from phr_sync.metrics import Metrics, serve

READY = {
    **_URLS,
    "PHR_SYNC_YOURPHR_USERNAME": "me",
    "PHR_SYNC_YOURPHR_PASSWORD": "pw",
    "PHR_SYNC_HA_API_TOKEN": "ha_pat_test",
    "PHR_SYNC_HA_PATIENT_ID": PATIENT,
}


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> pytest.MonkeyPatch:
    """A clean environment: nothing of phr-sync's, OTel off, state in tmp."""
    import os

    for key in list(os.environ):
        if key.startswith(("PHR_SYNC_", "YOURPHR_", "HA_", "FASTEN_", "OTEL_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("OTEL_SDK_DISABLED", "true")
    monkeypatch.setenv("PHR_SYNC_STATE_DIR", str(tmp_path))
    return monkeypatch


def _set(mp: pytest.MonkeyPatch, values: dict[str, str]) -> None:
    for k, v in values.items():
        mp.setenv(k, v)


def test_once_runs_a_locked_pass_and_returns_its_result(env: pytest.MonkeyPatch) -> None:
    calls: list[tuple[bool, bool]] = []
    result = [True]

    def fake(cfg: object, metrics: object, *, force: bool, status: bool) -> bool:
        calls.append((force, status))
        return result[0]

    env.setattr(cli, "locked_pass", fake)
    assert cli.main(["once"]) == 2  # not configured
    _set(env, READY)
    assert cli.main(["once"]) == 0
    result[0] = False
    assert cli.main(["once", "--force", "--status"]) == 1
    assert calls == [(False, False), (True, True)]
    with pytest.raises(SystemExit):
        cli.main(["once", "--status"])


def test_serve_starts_metrics_and_runs_forever(env: pytest.MonkeyPatch) -> None:
    started: list[int] = []
    env.setattr(cli, "serve", lambda metrics, port: started.append(port))
    env.setattr(cli, "run_forever", lambda cfg, metrics: None)
    _set(env, READY)
    assert cli.main([]) == 0
    assert cli.main(["serve"]) == 0
    assert started == [9108, 9108]


def test_check_without_a_doctors_file(
    env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _set(env, READY)
    caplog.set_level(logging.INFO, logger="phr_sync")
    assert cli.main(["check"]) == 0
    assert any("doctors file: none" in r.getMessage() for r in caplog.records)


def test_import_fasten_command(env: pytest.MonkeyPatch) -> None:
    runs: list[bool] = []
    outcome: list[object] = [3]

    def fake_run(cfg: object, *, dry_run: bool, fasten: object, yourphr: object) -> int:
        runs.append(dry_run)
        if isinstance(outcome[0], Exception):
            raise outcome[0]
        return outcome[0]  # type: ignore[return-value]

    env.setattr(fasten_import, "run", fake_run)
    assert cli.main(["import-fasten"]) == 2  # nothing set
    _set(
        env,
        {
            **READY,
            "FASTEN_URL": "https://fasten.example.test",
            "FASTEN_TOKEN": "tok",
            "FASTEN_VERIFY_TLS": "false",
        },
    )
    assert cli.main(["import-fasten", "--dry-run"]) == 0
    outcome[0] = SyncError("refused")
    assert cli.main(["import-fasten"]) == 1
    assert runs == [True, False]


def test_fasten_config_names_what_is_missing() -> None:
    assert fasten_import.FastenConfig.from_env({}).problems() == [
        "FASTEN_URL is not set",
        "YOURPHR_URL is not set",
        "set FASTEN_TOKEN, or FASTEN_USERNAME and FASTEN_PASSWORD",
        "set PHR_SYNC_YOURPHR_USERNAME and PHR_SYNC_YOURPHR_PASSWORD",
    ]


def test_fasten_import_with_a_token(env: pytest.MonkeyPatch) -> None:
    class F:
        token = ""

        def use_token(self, token: str) -> None:
            self.token = token

        def sources(self) -> list[dict]:
            return [{"id": "s1", "display": "Empty"}]

        def resources(self, source_id: str) -> list[dict]:
            return []

    cfg = fasten_import.FastenConfig.from_env(
        {**READY, "FASTEN_URL": "https://f", "FASTEN_TOKEN": "tok"}
    )
    f = F()
    assert fasten_import.run(cfg, dry_run=True, fasten=f, yourphr=None) == 0  # type: ignore[arg-type]
    assert f.token == "tok"


# ---- metrics server --------------------------------------------------------------


def test_metrics_server_serves_metrics_and_health() -> None:
    metrics = Metrics()
    metrics.inc("phr_sync_runs_total", result="ok")
    metrics.inc("phr_sync_runs_total", result="error")
    server = serve(metrics, 0)
    port = server.server_address[1]
    try:
        body = urllib.request.urlopen(f"http://127.0.0.1:{port}/metrics", timeout=5).read()
        assert b'phr_sync_runs_total{result="ok"} 1' in body
        assert body.count(b"# TYPE phr_sync_runs_total counter") == 1
        health = urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=5)
        assert health.status == 200
        assert health.read() == b"ok\n"
        with pytest.raises(urllib.error.HTTPError) as caught:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/nope", timeout=5)
        assert caught.value.code == 404
    finally:
        server.shutdown()
        server.server_close()


# ---- telemetry -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("values", "traces", "metrics"),
    [
        ({}, False, False),
        (
            {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318", "OTEL_SDK_DISABLED": "true"},
            False,
            False,
        ),
        ({"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318"}, True, True),
        ({"OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "http://c:4318/v1/traces"}, True, False),
        (
            {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://c:4318", "OTEL_METRICS_EXPORTER": "none"},
            True,
            False,
        ),
    ],
)
def test_signals_are_on_only_when_configured(
    env: pytest.MonkeyPatch, values: dict[str, str], traces: bool, metrics: bool
) -> None:
    env.delenv("OTEL_SDK_DISABLED")
    _set(env, values)
    assert telemetry._enabled("traces") is traces
    assert telemetry._enabled("metrics") is metrics


def test_setup_starts_both_providers_and_shutdown_flushes_them(
    env: pytest.MonkeyPatch,
) -> None:
    from opentelemetry import metrics as otel_metrics
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http import metric_exporter, trace_exporter
    from opentelemetry.instrumentation import httpx as httpx_instrumentation
    from opentelemetry.sdk.metrics.export import ConsoleMetricExporter
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    installed: dict[str, object] = {}
    env.delenv("OTEL_SDK_DISABLED")
    _set(env, {"OTEL_EXPORTER_OTLP_ENDPOINT": "http://127.0.0.1:9", "OTEL_SERVICE_NAME": "t"})
    # Nothing global changes and nothing leaves the process.
    env.setattr(trace_exporter, "OTLPSpanExporter", InMemorySpanExporter)
    env.setattr(
        metric_exporter, "OTLPMetricExporter", lambda: ConsoleMetricExporter(out=io.StringIO())
    )
    env.setattr(trace, "set_tracer_provider", lambda p: installed.setdefault("traces", p))
    env.setattr(otel_metrics, "set_meter_provider", lambda p: installed.setdefault("metrics", p))

    class NoInstrumentation:
        def instrument(self, **kw: object) -> None:
            installed["httpx"] = kw

    env.setattr(httpx_instrumentation, "HTTPXClientInstrumentor", NoInstrumentation)
    env.setattr(telemetry, "_providers", [])
    metrics = Metrics()
    metrics.inc("phr_sync_runs_total", result="ok")
    telemetry.setup(metrics)
    assert set(installed) == {"traces", "metrics", "httpx"}
    assert len(telemetry._providers) == 2
    telemetry.shutdown()


def test_a_failed_flush_is_logged_not_raised(
    env: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    class Broken:
        def force_flush(self) -> None:
            raise RuntimeError("collector gone")

    env.setattr(telemetry, "_providers", [Broken()])
    caplog.set_level(logging.WARNING, logger="phr_sync")
    telemetry.shutdown()
    assert any("flush failed" in r.getMessage() for r in caplog.records)


def test_stamping_logs_twice_does_not_stamp_twice() -> None:
    handler = logging.StreamHandler(io.StringIO())
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        telemetry._stamp_logs()
        telemetry._stamp_logs()
        fmt = handler.formatter._fmt  # type: ignore[union-attr]
        assert fmt is not None
        assert fmt.count("%(trace)s") == 1
    finally:
        root.removeHandler(handler)
