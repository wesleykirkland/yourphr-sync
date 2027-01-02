"""phr-sync's metric store: counts and timestamps, never record content.

Exported over OTLP by :mod:`phr_sync.telemetry`. ``/metrics`` (Prometheus text)
stays on the health port for a quick `curl` while debugging; nothing scrapes it.
"""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

_HELP = {
    "phr_sync_configured": ("gauge", "1 when every required setting is present."),
    "phr_sync_runs_total": ("counter", "Sync passes, by result."),
    "phr_sync_last_run_timestamp_seconds": ("gauge", "When the last pass finished."),
    "phr_sync_last_success_timestamp_seconds": (
        "gauge",
        "When the last pass without errors finished.",
    ),
    "phr_sync_doctors_merged_total": (
        "counter",
        "Duplicate doctors merged into one, by what was done (visits, renamed, deleted).",
    ),
    "phr_sync_duplicate_doctors": (
        "gauge",
        "Duplicate doctors still in Health Assistant after the last merge.",
    ),
    "phr_sync_sources": ("gauge", "Sources seen in YourPHR on the last pass."),
    "phr_sync_sources_imported_total": (
        "counter",
        "Source exports sent to Health Assistant.",
    ),
    "phr_sync_sources_unchanged_total": (
        "counter",
        "Source exports skipped as unchanged.",
    ),
    "phr_sync_resources_sent_total": (
        "counter",
        "Resources sent to Health Assistant, by type.",
    ),
    "phr_sync_resources_skipped_total": (
        "counter",
        "Resources not sent (a type Health Assistant cannot import), by type.",
    ),
    "phr_sync_resources_filtered_total": (
        "counter",
        "Resources not sent on purpose, by reason: duplicate (copies another source's "
        "visit) or unreferenced_practitioner (a provider with no data attached).",
    ),
    "phr_sync_references_dropped_total": (
        "counter",
        "References removed because their target is not imported.",
    ),
    "phr_sync_import_errors_total": (
        "counter",
        "Entry errors Health Assistant reported during import.",
    ),
    "phr_sync_failures_total": ("counter", "Failed steps, by stage."),
    "phr_sync_last_run_duration_seconds": ("gauge", "How long the last pass took."),
    "phr_sync_source_last_success_timestamp_seconds": (
        "gauge",
        "When each source last synced without errors, by source.",
    ),
    "phr_sync_events": ("gauge", "Clinical events phr-sync keeps, by source and type."),
    "phr_sync_events_written_total": ("counter", "Clinical events created or updated."),
    "phr_sync_notes_on_visits": (
        "gauge",
        "Provider notes carried on visits, by source.",
    ),
    "phr_sync_conditions_linked_total": (
        "counter",
        "Condition events linked to their visit (Health Assistant drops the link).",
    ),
    "phr_sync_visits_updated_total": (
        "counter",
        "Visits given their doctors and/or facility (the Encounter import keeps neither).",
    ),
    "phr_sync_doctors_created_total": (
        "counter",
        "Health Assistant doctors phr-sync added by name for visits.",
    ),
    "phr_sync_facilities_created_total": (
        "counter",
        "Health Assistant organizations phr-sync added by name as visit facilities.",
    ),
    "phr_sync_attachments_unreachable": (
        "gauge",
        "Attachments only at the provider (not in YourPHR's export), by source.",
    ),
    "phr_sync_documents": (
        "gauge",
        "Files (PDF, image, DICOM) phr-sync keeps as documents, by source.",
    ),
    "phr_sync_documents_pending": (
        "gauge",
        "Files not yet in Health Assistant after the last pass, by source.",
    ),
    "phr_sync_documents_uploaded_total": (
        "counter",
        "Files uploaded to Health Assistant as documents.",
    ),
    "phr_sync_observations_separated_total": (
        "counter",
        "Results moved a second apart so Health Assistant does not merge them.",
    ),
    "phr_sync_weights_converted_total": (
        "counter",
        "Body weights sent as kg that the provider recorded in g, lb or oz.",
    ),
    "phr_sync_vitals_recoded_total": (
        "counter",
        "Vital signs sent with the code that says what was measured first.",
    ),
    "phr_sync_vaccinations": ("gauge", "Vaccinations phr-sync keeps, by source."),
    "phr_sync_vaccinations_written_total": (
        "counter",
        "Vaccinations created or updated.",
    ),
    "phr_sync_vaccine_catalog_added_total": (
        "counter",
        "Vaccine catalog entries added for CVX codes Health Assistant lacked.",
    ),
    "phr_sync_retired_events_left": (
        "gauge",
        "Old phr-sync events it could not delete (needs an admin), by source.",
    ),
}
KINDS = _HELP


class Metrics:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._values: dict[tuple[str, tuple[tuple[str, str], ...]], float] = {}

    def set(self, name: str, value: float, **labels: str) -> None:
        with self._lock:
            self._values[(name, tuple(sorted(labels.items())))] = value

    def inc(self, name: str, amount: float = 1, **labels: str) -> None:
        key = (name, tuple(sorted(labels.items())))
        with self._lock:
            self._values[key] = self._values.get(key, 0) + amount

    def get(self, name: str, **labels: str) -> float:
        with self._lock:
            return self._values.get((name, tuple(sorted(labels.items()))), 0)

    def series(self, name: str) -> list[tuple[tuple[tuple[str, str], ...], float]]:
        """Every (labels, value) of one metric."""
        with self._lock:
            return [(labels, v) for (n, labels), v in self._values.items() if n == name]

    def render(self) -> str:
        with self._lock:
            items = sorted(self._values.items())
        lines: list[str] = []
        seen: set[str] = set()
        for (name, labels), value in items:
            if name not in seen:
                kind, text = _HELP.get(name, ("untyped", name))
                lines += [f"# HELP {name} {text}", f"# TYPE {name} {kind}"]
                seen.add(name)
            label_text = ",".join(f'{k}="{_escape(v)}"' for k, v in labels)
            lines.append(f"{name}{{{label_text}}} {value:g}" if labels else f"{name} {value:g}")
        return "\n".join(lines) + "\n"


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def serve(metrics: Metrics, port: int) -> ThreadingHTTPServer:
    """Serve /metrics and /healthz on ``port`` in a daemon thread."""

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path == "/metrics":
                body = metrics.render().encode()
                content_type = "text/plain; version=0.0.4; charset=utf-8"
            elif self.path == "/healthz":
                body, content_type = b"ok\n", "text/plain; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args: object) -> None:
            pass  # one line per scrape is noise in the logs

    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True, name="metrics").start()
    return server
