"""One sync pass: every new or changed YourPHR resource goes to Health Assistant."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import re
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from phr_sync import biomarkers, consolidate, documents, extras, telemetry, vaccines, visits
from phr_sync.clients import HealthAssistant, SyncError, YourPHR
from phr_sync.doctors import DoctorMap, DoctorsFileError
from phr_sync.filters import Peers, duplicate_encounters, unreferenced_practitioners
from phr_sync.metrics import Metrics
from phr_sync.transform import (
    keep_medication_status,
    resource_digests,
    resource_key,
    resources_of,
    source_key,
    stable_id,
    to_ha_entries,
    transaction_bundles,
)

log = logging.getLogger("phr_sync")

_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", re.IGNORECASE)
STATE_VERSION = 1


@dataclass(frozen=True)
class Config:
    yourphr_url: str
    yourphr_username: str
    yourphr_password: str
    ha_url: str
    ha_host: str
    ha_token: str
    ha_patient_id: str
    interval_seconds: int
    state_dir: Path
    metrics_port: int
    chunk_size: int
    log_errors: bool
    ha_username: str = ""
    ha_password: str = ""
    documents: bool = True
    documents_per_pass: int = 25
    documents_extract: bool = False
    # PHR_SYNC_IMPORT_UNREFERENCED_PRACTITIONERS: send Practitioners no record refers to
    # (a provider's whole directory). Off: only providers with data attached are sent.
    import_unreferenced_practitioners: bool = False
    # PHR_SYNC_MERGE_DOCTORS (phr_sync.consolidate): "true" (default) points the patient's visits
    # at one doctor per person; "delete" also deletes the duplicates (needs a Health Assistant
    # account that may); "false" leaves doctors alone.
    merge_doctors: str = "true"
    # PHR_SYNC_CONFIG_FILE (phr_sync.doctors): who a provider's Practitioner ids
    # are, and one name per doctor. Read at the start of every pass.
    config_file: Path | None = None
    # PHR_SYNC_DOCTORS_FILE, the setting's old name: refused, so a config is never silently ignored.
    renamed_doctors_file: str = ""

    def doctors(self) -> DoctorMap:
        """The config file, read now. Raises DoctorsFileError."""
        return DoctorMap.load(self.config_file)

    @classmethod
    def from_env(cls, env: dict[str, str] | None = None) -> Config:
        e = os.environ if env is None else env
        return cls(
            yourphr_url=e.get("YOURPHR_URL", "").strip(),
            yourphr_username=e.get("PHR_SYNC_YOURPHR_USERNAME", ""),
            yourphr_password=e.get("PHR_SYNC_YOURPHR_PASSWORD", ""),
            ha_url=e.get("HA_URL", "").strip(),
            # Only when HA_URL is the backend container itself: the Host its
            # APP_URL names (see clients.HealthAssistant). Empty: HA_URL's own.
            ha_host=e.get("HA_HOST", "").strip(),
            ha_token=e.get("PHR_SYNC_HA_API_TOKEN", ""),
            ha_patient_id=e.get("PHR_SYNC_HA_PATIENT_ID", "").strip(),
            interval_seconds=int(e.get("PHR_SYNC_INTERVAL_SECONDS", "900")),
            state_dir=Path(e.get("PHR_SYNC_STATE_DIR", "/state")),
            metrics_port=int(e.get("PHR_SYNC_METRICS_PORT", "9108")),
            chunk_size=int(e.get("PHR_SYNC_CHUNK_SIZE", "2000")),
            log_errors=e.get("PHR_SYNC_LOG_ERRORS", "").lower() in ("1", "true", "yes"),
            ha_username=e.get("PHR_SYNC_HA_USERNAME", "").strip(),
            ha_password=e.get("PHR_SYNC_HA_PASSWORD", ""),
            documents=e.get("PHR_SYNC_DOCUMENTS", "true").lower() not in ("0", "false", "no"),
            documents_per_pass=int(e.get("PHR_SYNC_DOCUMENTS_PER_PASS", "25")),
            # Off: the FHIR results are already imported; OCR of their PDFs would
            # add a second, AI-extracted copy of each value.
            documents_extract=e.get("PHR_SYNC_DOCUMENTS_EXTRACT", "").lower()
            in ("1", "true", "yes"),
            import_unreferenced_practitioners=e.get(
                "PHR_SYNC_IMPORT_UNREFERENCED_PRACTITIONERS", ""
            ).lower()
            in ("1", "true", "yes"),
            config_file=(
                Path(e["PHR_SYNC_CONFIG_FILE"])
                if e.get("PHR_SYNC_CONFIG_FILE", "").strip()
                else None
            ),
            merge_doctors=e.get("PHR_SYNC_MERGE_DOCTORS", "true").strip().lower() or "true",
            renamed_doctors_file=e.get("PHR_SYNC_DOCTORS_FILE", "").strip(),
        )

    def problems(self) -> list[str]:
        """What stops a pass from running; empty when it can."""
        out = []
        for name, value in (
            ("YOURPHR_URL", self.yourphr_url),
            ("HA_URL", self.ha_url),
            ("PHR_SYNC_YOURPHR_USERNAME", self.yourphr_username),
            ("PHR_SYNC_YOURPHR_PASSWORD", self.yourphr_password),
            ("PHR_SYNC_HA_PATIENT_ID", self.ha_patient_id),
        ):
            if not value:
                out.append(f"{name} is not set")
        # Health Assistant: a user sign-in (preferred; see clients.HealthAssistant)
        # or an API token.
        if self.ha_username or self.ha_password:
            if not (self.ha_username and self.ha_password):
                out.append("set both PHR_SYNC_HA_USERNAME and PHR_SYNC_HA_PASSWORD")
        elif not self.ha_token:
            out.append(
                "PHR_SYNC_HA_USERNAME / PHR_SYNC_HA_PASSWORD (or PHR_SYNC_HA_API_TOKEN) is not set"
            )
        if self.ha_patient_id and not _UUID.match(self.ha_patient_id):
            out.append("PHR_SYNC_HA_PATIENT_ID is not a UUID")
        if self.interval_seconds < 60:
            out.append("PHR_SYNC_INTERVAL_SECONDS must be at least 60")
        if self.chunk_size < 1:
            out.append("PHR_SYNC_CHUNK_SIZE must be at least 1")
        if self.documents_per_pass < 0:
            out.append("PHR_SYNC_DOCUMENTS_PER_PASS must be 0 or more")
        out.extend(self._config_file_problems())
        return out

    def _config_file_problems(self) -> list[str]:
        out = []
        if self.merge_doctors not in ("true", "delete", "false"):
            out.append("PHR_SYNC_MERGE_DOCTORS must be true, delete or false")
        if self.renamed_doctors_file:
            out.append(
                "PHR_SYNC_DOCTORS_FILE was renamed PHR_SYNC_CONFIG_FILE (the file holds more than "
                "doctors now): set PHR_SYNC_CONFIG_FILE and drop PHR_SYNC_DOCTORS_FILE"
            )
        try:
            self.doctors()
        except DoctorsFileError as exc:
            out.extend(f"PHR_SYNC_CONFIG_FILE: {p}" for p in exc.problems)
        return out


class State:
    """What was last sent, per source: a digest per resource, and the patient.

    Pointing the sync at another patient re-sends everything rather than skipping
    it as unchanged. Losing the file is harmless: everything is sent once more,
    and the PUTs with stable ids update the same rows.
    """

    def __init__(self, directory: Path) -> None:
        self.path = directory / "state.json"
        try:
            self.data: dict[str, Any] = json.loads(self.path.read_text())
        except FileNotFoundError:
            self.data = {}
        except (OSError, ValueError):
            log.warning("state file unreadable; every source will be re-sent (idempotent)")
            self.data = {}
        if self.data.get("version") != STATE_VERSION:
            self.data = {"version": STATE_VERSION, "sources": {}}
        self.keep_status = False

    def changed(self, key: str, digests: dict[str, str], patient_id: str) -> set[str]:
        seen = self.data["sources"].get(key) or {}
        if seen.get("patient_id") != patient_id:
            return set(digests)
        previous = seen.get("resources") or {}
        return {k for k, d in digests.items() if previous.get(k) != d}

    def record(self, key: str, digests: dict[str, str], patient_id: str, now: float) -> None:
        self.data["sources"][key] = {
            "patient_id": patient_id,
            "resources": digests,
            "at": int(now),
        }

    def forget(self, *, keep_status: bool = True) -> None:
        """Re-send everything on this pass (`once --force`). Medications Health
        Assistant already has keep the status set there unless ``keep_status`` is
        False (`--force --status`)."""
        self.data["sources"] = {}
        self.keep_status = keep_status

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, prefix=".state-")
        with os.fdopen(fd, "w") as f:
            json.dump(self.data, f, sort_keys=True, separators=(",", ":"))
        os.replace(tmp, self.path)


def sync_source(
    cfg: Config,
    metrics: Metrics,
    *,
    source: dict[str, Any],
    yourphr: YourPHR,
    ha: HealthAssistant,
    state: State,
    now: float,
    doctors: DoctorMap | None = None,
    peers: Peers | None = None,
) -> bool:
    sid = str(source["id"])
    with telemetry.span("phr-sync source", **{"phr_sync.source.id": sid}) as current:
        ok = _sync_source(
            cfg,
            metrics,
            source=source,
            yourphr=yourphr,
            ha=ha,
            state=state,
            now=now,
            doctors=DoctorMap() if doctors is None else doctors,
            peers=peers,
        )
        if ok:
            metrics.set(
                "phr_sync_source_last_success_timestamp_seconds",
                time.time(),
                source=sid,
            )
        else:
            telemetry.fail(current, "source failed")
        current.set_attribute("phr_sync.ok", ok)
        return ok


def _sync_source(
    cfg: Config,
    metrics: Metrics,
    *,
    source: dict[str, Any],
    yourphr: YourPHR,
    ha: HealthAssistant,
    state: State,
    now: float,
    doctors: DoctorMap,
    peers: Peers | None = None,
) -> bool:
    sid = str(source["id"])
    current = telemetry.trace.get_current_span()
    key = source_key(source)
    # State is per YourPHR source: two sources can share a FHIR server (two
    # connections to one athenahealth practice), and so share `key`, which keeps
    # their stable ids common (one record, one row) but must not share what was sent.
    state_key = f"{key}#{sid}"
    try:
        with telemetry.span("yourphr export"):
            export = yourphr.export(sid)
    except SyncError as exc:
        log.exception("source %s: %s", sid, exc)
        metrics.inc("phr_sync_failures_total", stage="export")
        return False
    xstats = extras.ExtrasStats()
    # Documents YourPHR fetched (v3.28+) ride in the export as Binary resources;
    # their bytes move into the attachments that name them. Visit notes then ride
    # on their Encounter, so both count in the digests.
    resources = extras.attach_notes(documents.inline_binaries(resources_of(export)), xstats)
    del export  # the Binary bytes are shared with `resources`; drop the rest
    resources = _drop_copies(metrics, sid, source, resources, doctors, peers)
    digests = resource_digests(resources)
    digests = _drop_unreferenced(cfg, metrics, sid, resources, digests)
    changed = state.changed(state_key, digests, cfg.ha_patient_id)
    current.set_attribute("phr_sync.resources", len(digests))
    current.set_attribute("phr_sync.changed", len(changed))
    extras_kw: dict[str, Any] = {
        "sid": sid,
        "key": key,
        "resources": resources,
        "ha": ha,
        "xstats": xstats,
        "doctors": doctors,
    }
    if not changed:
        metrics.inc("phr_sync_sources_unchanged_total")
        log.info("source %s: no new or changed records", sid)
        return sync_extras(cfg, metrics, **extras_kw)

    with telemetry.span("transform") as step:
        entries, stats = to_ha_entries(
            resources, source_key=key, patient_id=cfg.ha_patient_id, include=changed
        )
        step.set_attribute("phr_sync.entries", len(entries))
        step.set_attribute("phr_sync.references_dropped", stats.references_dropped)
    if state.keep_status and any(
        e["resource"]["resourceType"] in ("MedicationRequest", "MedicationStatement")
        for e in entries
    ):
        kept_entries = _keep_ha_status(cfg, metrics, sid=sid, ha=ha, entries=entries)
        if kept_entries is None:
            return False
        entries = kept_entries
    metrics.inc("phr_sync_observations_separated_total", stats.observations_separated)
    metrics.inc("phr_sync_weights_converted_total", stats.weights_converted)
    metrics.inc("phr_sync_vitals_recoded_total", stats.vitals_recoded)
    for rtype, n in stats.skipped.items():
        metrics.inc("phr_sync_resources_skipped_total", n, type=rtype)
    metrics.inc("phr_sync_references_dropped_total", stats.references_dropped)

    _ensure_vitals(metrics, sid=sid, ha=ha, entries=entries)
    imported = _import_entries(cfg, metrics, sid=sid, ha=ha, entries=entries)
    if imported is None:
        return False
    created, updated, errors = imported
    for rtype, n in stats.sent.items():
        metrics.inc("phr_sync_resources_sent_total", n, type=rtype)
    metrics.inc("phr_sync_sources_imported_total")
    log.info(
        "source %s: sent %d new or changed resources (created %d, updated %d, %d entry "
        "errors); %d of unsupported types not sent, %d references dropped",
        sid,
        stats.sent_total,
        created,
        updated,
        errors,
        sum(stats.skipped.values()),
        stats.references_dropped,
    )
    if not sync_extras(cfg, metrics, **extras_kw):
        return False
    # Entry errors in a chunk that stored something are per resource: Health
    # Assistant skipped those rows and kept the rest. They are recorded as sent
    # anyway, or one bad record would be re-sent every pass forever; it is retried
    # when it changes, or with `phr-sync once --force`.
    state.record(state_key, digests, cfg.ha_patient_id, now)
    state.save()
    return True


def _drop_copies(
    metrics: Metrics,
    sid: str,
    source: dict[str, Any],
    resources: list[dict[str, Any]],
    doctors: DoctorMap,
    peers: Peers | None,
) -> list[dict[str, Any]]:
    """``resources`` without the encounters a ``[[duplicate]]`` rule says copy another source's."""
    if not doctors.duplicates or peers is None:
        return resources
    skip = duplicate_encounters(doctors.duplicates, source, resources, peers.originals)
    if not skip:
        return resources
    metrics.inc("phr_sync_resources_filtered_total", len(skip), reason="duplicate")
    log.info("source %s: %d encounters copy another source's and are not sent", sid, len(skip))
    return [r for r in resources if resource_key(r) not in skip]


def _drop_unreferenced(
    cfg: Config,
    metrics: Metrics,
    sid: str,
    resources: list[dict[str, Any]],
    digests: dict[str, str],
) -> dict[str, str]:
    """``digests`` without the Practitioners no record refers to. They stay in
    ``resources``, so they still name the doctors on visits."""
    if cfg.import_unreferenced_practitioners:
        return digests
    unused = unreferenced_practitioners(resources) & digests.keys()
    if not unused:
        return digests
    metrics.inc(
        "phr_sync_resources_filtered_total", len(unused), reason="unreferenced_practitioner"
    )
    log.info(
        "source %s: %d Practitioners have no record attached and are not sent "
        "(PHR_SYNC_IMPORT_UNREFERENCED_PRACTITIONERS=true sends them)",
        sid,
        len(unused),
    )
    return {k: d for k, d in digests.items() if k not in unused}


def _keep_ha_status(
    cfg: Config,
    metrics: Metrics,
    *,
    sid: str,
    ha: HealthAssistant,
    entries: list[dict[str, Any]],
) -> list[dict[str, Any]] | None:
    """The entries with Health Assistant's current medication statuses kept, for a
    forced re-send; None when those statuses could not be read (logged and counted)."""
    try:
        with telemetry.span("health-assistant medications"):
            ha_status = {
                str(m["id"]): str(m.get("status") or "")
                for m in ha.medications(cfg.ha_patient_id)
                if m.get("id")
            }
    except SyncError as exc:
        # Without the current statuses a forced re-send would overwrite them.
        log.exception("source %s: %s", sid, exc)
        metrics.inc("phr_sync_failures_total", stage="medications")
        return None
    entries, kept, held_back = keep_medication_status(entries, ha_status)
    log.info(
        "source %s: kept Health Assistant's status on %d medications "
        "(%d held back: status has no FHIR form)",
        sid,
        kept,
        held_back,
    )
    return entries


def _ensure_vitals(
    metrics: Metrics, *, sid: str, ha: HealthAssistant, entries: list[dict[str, Any]]
) -> None:
    """The blood pressure and heart rate biomarkers the entries need, before the import
    makes its own. A failure only costs the name, so the records go over regardless."""
    codes = biomarkers.vitals_in(entries)
    if not codes:
        return
    try:
        for entry in biomarkers.missing(codes, ha.biomarkers()):
            ha.create_biomarker(entry)
            log.info("source %s: added biomarker %s", sid, entry["name"])
    except SyncError as exc:
        log.warning("source %s: cannot add the vital-sign biomarkers: %s", sid, exc)
        metrics.inc("phr_sync_failures_total", stage="biomarkers")


def _created_updated(result: dict[str, Any]) -> tuple[int, int]:
    return (
        sum((result.get("created_resources") or {}).values()),
        sum((result.get("updated_resources") or {}).values()),
    )


def _import_bundle(ha: HealthAssistant, *, sid: str, i: int, bundle: dict[str, Any]) -> Any:
    """One chunk into Health Assistant, under its own span."""
    with telemetry.span(
        "health-assistant import",
        **{
            "phr_sync.chunk": i,
            "phr_sync.entries": len(bundle.get("entry") or []),
        },
    ) as step:
        result = ha.import_bundle(f"phr-sync-{sid}-{i}.json", bundle)
        created, updated = _created_updated(result)
        step.set_attribute("phr_sync.created", created)
        step.set_attribute("phr_sync.updated", updated)
        step.set_attribute("phr_sync.errors", len(result.get("errors") or []))
        if result.get("errors") and not (
            result.get("created_resources") or result.get("updated_resources")
        ):
            telemetry.fail(step, "bundle rejected")
        return result


def _import_entries(
    cfg: Config,
    metrics: Metrics,
    *,
    sid: str,
    ha: HealthAssistant,
    entries: list[dict[str, Any]],
) -> tuple[int, int, int] | None:
    """The entries into Health Assistant in transaction bundles of ``chunk_size``.
    Returns (created, updated, entry errors), or None when a chunk failed or was
    rejected whole (logged and counted)."""
    created = updated = errors = 0
    for i, bundle in enumerate(transaction_bundles(entries, cfg.chunk_size)):
        try:
            result = _import_bundle(ha, sid=sid, i=i, bundle=bundle)
        except SyncError as exc:
            # Nothing is recorded, so the whole change set goes again next pass;
            # chunks already imported are updated in place, not duplicated.
            log.exception("source %s chunk %d: %s", sid, i, exc)
            metrics.inc("phr_sync_failures_total", stage="import")
            return None
        chunk_created, chunk_updated = _created_updated(result)
        created += chunk_created
        updated += chunk_updated
        entry_errors = result.get("errors") or []
        errors += len(entry_errors)
        if cfg.log_errors:
            # Off by default: Health Assistant's messages can quote record content.
            for message in entry_errors[:20]:
                log.warning("source %s: import error: %.300s", sid, message)
        if entry_errors and not (chunk_created or chunk_updated):
            # Nothing stored, with errors: Health Assistant validates the whole
            # bundle (fhir.resources R4B) before importing and rejects all of it
            # for one invalid resource. Recording it as sent would lose the chunk
            # for good, so fail the source and retry next pass instead.
            log.error(
                "source %s chunk %d: Health Assistant stored none of %d entries "
                "(%d errors; the bundle failed validation)",
                sid,
                i,
                len(bundle.get("entry") or []),
                len(entry_errors),
            )
            metrics.inc("phr_sync_import_errors_total", errors)
            metrics.inc("phr_sync_failures_total", stage="rejected")
            return None
    metrics.inc("phr_sync_import_errors_total", errors)
    return created, updated, errors


DOCTORS_LOGGED = 12


def log_doctors(
    sid: str, resources: list[dict[str, Any]], doctor_names: visits.DoctorNames
) -> None:
    """Who a source's records name, and which Practitioner ids nothing names (the ones
    the config file could fill in), most visits first."""
    named, unnamed = visits.doctor_report(resources, visits.Directory.of(resources, doctor_names))

    def listed(tallies: list[visits.DoctorTally]) -> str:
        shown = "; ".join(
            f"{t.who} ({t.visits} visits, {t.records} records)" for t in tallies[:DOCTORS_LOGGED]
        )
        more = len(tallies) - DOCTORS_LOGGED
        return shown + (f"; and {more} more" if more > 0 else "")

    if named:
        log.info("source %s: %d doctors named: %s", sid, len(named), listed(named))
    if unnamed:
        log.info(
            "source %s: %d Practitioner ids with no name (add them to the config file): %s",
            sid,
            len(unnamed),
            listed(unnamed),
        )


def sync_extras(cfg: Config, metrics: Metrics, **kw: Any) -> bool:
    with telemetry.span("clinical events") as current:
        ok = _sync_extras(cfg, metrics, **kw)
        if not ok:
            telemetry.fail(current, "events failed")
        return ok


def _sync_extras(
    cfg: Config,
    metrics: Metrics,
    *,
    sid: str,
    key: str,
    resources: list[dict[str, Any]],
    ha: HealthAssistant,
    xstats: extras.ExtrasStats,
    doctors: DoctorMap,
) -> bool:
    """Clinical events for what the bundle cannot carry, and Condition -> visit links.

    Runs every pass: each event carries a digest, so only new or changed ones are
    written, and an event deleted in Health Assistant comes back.
    """
    doctor_names = doctors.for_source(key)
    try:
        existing = ha.events(cfg.ha_patient_id)
        written = _write_events(
            cfg,
            ha=ha,
            key=key,
            resources=resources,
            existing=existing,
            xstats=xstats,
            doctor_names=doctor_names,
        )
        retired, leftover = _retire_immunization_events(ha, sid=sid, key=key, existing=existing)
        metrics.set("phr_sync_retired_events_left", leftover, source=sid)
        linked = _link_conditions(ha, key=key, resources=resources, existing=existing)
    except SyncError as exc:
        log.exception("source %s events: %s", sid, exc)
        metrics.inc("phr_sync_failures_total", stage="events")
        return False
    for rtype, n in xstats.events.items():
        metrics.set("phr_sync_events", n, source=sid, type=rtype)
    metrics.inc("phr_sync_events_written_total", written)
    metrics.inc("phr_sync_conditions_linked_total", linked)
    metrics.set("phr_sync_notes_on_visits", xstats.notes_on_visits, source=sid)
    metrics.set("phr_sync_attachments_unreachable", xstats.attachments_unreachable, source=sid)
    log_doctors(sid, resources, doctor_names)
    if not _sync_visits(
        cfg, metrics, sid=sid, key=key, resources=resources, ha=ha, doctors=doctors
    ):
        return False
    vaccinations = sync_vaccinations(cfg, metrics, sid=sid, key=key, resources=resources, ha=ha)
    if vaccinations is None:
        return False
    if (
        cfg.documents
        and sync_documents(cfg, metrics, sid=sid, key=key, resources=resources, ha=ha) is None
    ):
        return False
    current = telemetry.trace.get_current_span()
    current.set_attribute("phr_sync.events_retired", retired)
    current.set_attribute("phr_sync.events", sum(xstats.events.values()))
    current.set_attribute("phr_sync.events_written", written)
    current.set_attribute("phr_sync.conditions_linked", linked)
    log.info(
        "source %s: %d events (%d written), %d notes on visits, %d conditions linked "
        "to visits, %d attachments only at the provider",
        sid,
        sum(xstats.events.values()),
        written,
        xstats.notes_on_visits,
        linked,
        xstats.attachments_unreachable,
    )
    return True


def _write_events(
    cfg: Config,
    *,
    ha: HealthAssistant,
    key: str,
    resources: list[dict[str, Any]],
    existing: list[dict[str, Any]],
    xstats: extras.ExtrasStats,
    doctor_names: visits.DoctorNames,
) -> int:
    """Creates the events Health Assistant lacks and updates those whose digest
    changed. Returns how many were written."""
    by_key = {
        (e.get("event_metadata") or {}).get("phr_sync_key"): e
        for e in existing
        if (e.get("event_metadata") or {}).get("phr_sync_key")
    }
    written = 0
    for event in extras.to_events(
        resources,
        source_key=key,
        patient_id=cfg.ha_patient_id,
        stats=xstats,
        doctor_names=doctor_names,
    ):
        meta = event["event_metadata"]
        have = by_key.get(meta["phr_sync_key"])
        if have is None:
            _create_event(ha, event)
            written += 1
        elif (have.get("event_metadata") or {}).get("phr_sync_digest") != meta["phr_sync_digest"]:
            ha.update_event(
                str(have["id"]),
                {k: v for k, v in event.items() if k != "patient_id"},
            )
            written += 1
    return written


def _create_event(ha: HealthAssistant, event: dict[str, Any]) -> None:
    """Creates an event, its coding in a second call.

    Health Assistant 0.17.1 and 0.18.2 save a new event that has a coding_system, then fails
    serialising it (clinical_event.py to_dict, `self.coding_system.value` on the
    plain string the request carried): HTTP 500 after the commit. An update reloads
    the row first and answers normally. So the event is created without its coding
    and without its digest, then updated with everything: if that update fails, the
    next pass sees no digest and sends it again.
    """
    if not event.get("coding_system"):
        ha.create_event(event)
        return
    meta = {k: v for k, v in event["event_metadata"].items() if k != "phr_sync_digest"}
    event_id = ha.create_event(
        {**event, "coding_system": None, "code": None, "event_metadata": meta}
    )
    ha.update_event(event_id, {k: v for k, v in event.items() if k != "patient_id"})


def _is_retired_event(event: dict[str, Any], key: str) -> bool:
    meta = event.get("event_metadata") or {}
    return meta.get("source") == key and str(meta.get("fhir", "")).startswith("Immunization/")


def _retire_immunization_events(
    ha: HealthAssistant, *, sid: str, key: str, existing: list[dict[str, Any]]
) -> tuple[int, int]:
    """Events phr-sync made for types it now sends elsewhere (Immunization ->
    Vaccinations) are removed, so nothing shows twice. Returns (removed, left over)."""
    retired = leftover = 0
    for event in existing:
        if not _is_retired_event(event, key):
            continue
        if leftover:  # refused once: do not hammer the API with the rest
            leftover += 1
            continue
        try:
            ha.delete_event(str(event["id"]))
            retired += 1
        except SyncError as exc:
            # Deleting clinical records needs clinical:delete (Admin); a Manager
            # sign-in cannot. Best effort only: the vaccinations are correct
            # either way, these are leftovers to remove by hand.
            log.warning(
                "source %s: cannot remove old immunization events (%s); delete them "
                "as an admin (clinical events titled 'Immunization: ...')",
                sid,
                exc,
            )
            leftover = 1
    return retired, leftover


def _link_conditions(
    ha: HealthAssistant,
    *,
    key: str,
    resources: list[dict[str, Any]],
    existing: list[dict[str, Any]],
) -> int:
    """Health Assistant stores a Condition as a clinical event (same id) and drops
    Condition.encounter; restore the link to the visit. Returns how many were linked."""
    by_id = {str(e.get("id")): e for e in existing}
    encounters = {r.get("id") for r in resources if r.get("resourceType") == "Encounter"}
    linked = 0
    for r in resources:
        if r.get("resourceType") != "Condition":
            continue
        enc = extras._ref_id(r.get("encounter"), "Encounter")
        if enc not in encounters:
            continue
        event = by_id.get(stable_id(key, "Condition", r["id"]))
        exam = stable_id(key, "Encounter", enc)
        if event is None:
            continue
        have_links = {str(x.get("examination_id")) for x in event.get("examinations") or []}
        if exam not in have_links:
            ha.update_event(str(event["id"]), {"examinations": [{"examination_id": exam}]})
            linked += 1
    return linked


def _sync_visits(
    cfg: Config,
    metrics: Metrics,
    *,
    sid: str,
    key: str,
    resources: list[dict[str, Any]],
    ha: HealthAssistant,
    doctors: DoctorMap,
) -> bool:
    """Doctors and facility on each visit: the Encounter import keeps neither
    (visits.py). False on failure (logged and counted)."""
    try:
        with telemetry.span("health-assistant visits") as step:
            vstats = visits.sync_visits(
                resources,
                ha=ha,
                patient_id=cfg.ha_patient_id,
                source_key=key,
                doctor_names=doctors.for_source(key),
                doctor_rows=doctors.rows,
            )
            step.set_attribute("phr_sync.visits_updated", vstats.updated)
    except SyncError as exc:
        log.exception("source %s visits: %s", sid, exc)
        metrics.inc("phr_sync_failures_total", stage="visits")
        return False
    metrics.inc("phr_sync_visits_updated_total", vstats.updated)
    metrics.inc("phr_sync_doctors_created_total", vstats.doctors_created)
    metrics.inc("phr_sync_facilities_created_total", vstats.facilities_created)
    log.info(
        "source %s: %d visits name doctors or a facility; %d filled in (%d doctors, "
        "%d facilities added), %d not in Health Assistant yet",
        sid,
        vstats.visits,
        vstats.updated,
        vstats.doctors_created,
        vstats.facilities_created,
        vstats.missing,
    )
    return True


def sync_vaccinations(
    cfg: Config,
    metrics: Metrics,
    *,
    sid: str,
    key: str,
    resources: list[dict[str, Any]],
    ha: HealthAssistant,
) -> int | None:
    """Immunizations -> Health Assistant Vaccinations. Returns how many were
    written, or None on failure (logged and counted)."""
    if not any(r.get("resourceType") == "Immunization" for r in resources):
        metrics.set("phr_sync_vaccinations", 0, source=sid)
        return 0
    with telemetry.span("vaccinations") as current:
        try:
            catalog = {
                str(c["code"]): str(c["id"])
                for c in ha.vaccine_catalog()
                if c.get("code") and str(c.get("coding_system") or "cvx").lower() == "cvx"
            }
            added = 0
            for entry in vaccines.missing_catalog_entries(resources, catalog):
                try:
                    created_entry = ha.create_vaccine(entry)
                except SyncError as exc:
                    # v0.12.2 to v0.17.1: the API's catalog create failed on row-level
                    # security (seed_item_provenance), so a new CVX code may need adding
                    # by hand (README). The vaccination still lands, unlinked.
                    log.warning(
                        "source %s: cannot add CVX %s to the vaccine catalog (%s)",
                        sid,
                        entry["code"],
                        exc,
                    )
                    metrics.inc("phr_sync_failures_total", stage="vaccine-catalog")
                    break
                catalog[entry["code"]] = str(created_entry["id"])
                added += 1
            have = {
                v.get("external_id"): v
                for v in ha.vaccinations(cfg.ha_patient_id)
                if v.get("external_id")
            }
            want = vaccines.to_vaccinations(
                resources,
                source_key=key,
                patient_id=cfg.ha_patient_id,
                catalog_by_cvx=catalog,
            )
            written = 0
            for body in want:
                existing = have.get(body["external_id"])
                if existing is None:
                    ha.create_vaccination(cfg.ha_patient_id, body)
                    written += 1
                elif vaccines.differs(body, existing):
                    ha.update_vaccination(
                        str(existing["id"]),
                        {k: body[k] for k in vaccines.FIELDS if k != "vaccine_catalog_id"},
                    )
                    written += 1
        except SyncError as exc:
            log.exception("source %s vaccinations: %s", sid, exc)
            metrics.inc("phr_sync_failures_total", stage="vaccinations")
            telemetry.fail(current, "vaccinations failed")
            return None
        matched = sum(1 for b in want if b["vaccine_catalog_id"])
        current.set_attribute("phr_sync.vaccinations", len(want))
        current.set_attribute("phr_sync.vaccinations_written", written)
        current.set_attribute("phr_sync.vaccinations_in_catalog", matched)
        current.set_attribute("phr_sync.vaccine_catalog_added", added)
    metrics.set("phr_sync_vaccinations", len(want), source=sid)
    metrics.inc("phr_sync_vaccinations_written_total", written)
    metrics.inc("phr_sync_vaccine_catalog_added_total", added)
    log.info(
        "source %s: %d vaccinations (%d written, %d matched to the vaccine catalog by CVX, "
        "%d catalog entries added)",
        sid,
        len(want),
        written,
        matched,
        added,
    )
    return written


def sync_documents(
    cfg: Config,
    metrics: Metrics,
    *,
    sid: str,
    key: str,
    resources: list[dict[str, Any]],
    ha: HealthAssistant,
) -> int | None:
    """File attachments -> Health Assistant documents, each uploaded once.

    Health Assistant's upload has no idempotency key for a user, so what is
    already there is read back from the stable id in each filename. A document
    deleted in Health Assistant is therefore uploaded again, like an event. At
    most ``documents_per_pass`` go up per source and pass, so a first sync of a
    large record is paced rather than one long pass. One refused file does not
    fail the source; it is tried again next pass. Returns how many were
    uploaded, or None when Health Assistant's list could not be read.
    """
    want = documents.to_documents(resources, source_key=key)
    metrics.set("phr_sync_documents", len(want), source=sid)
    if not want:
        metrics.set("phr_sync_documents_pending", 0, source=sid)
        return 0
    with telemetry.span("documents") as current:
        try:
            have = documents.keys_in(ha.document_names())
        except SyncError as exc:
            log.exception("source %s documents: %s", sid, exc)
            metrics.inc("phr_sync_failures_total", stage="documents")
            telemetry.fail(current, "documents failed")
            return None
        missing = [d for d in want if d.key not in have]
        uploaded = failed = 0
        for doc in missing[: cfg.documents_per_pass]:
            body = documents.decode(doc)
            if body is None:
                failed += 1
                continue
            try:
                _upload(cfg, ha, doc, body)
                uploaded += 1
            except SyncError as exc:
                # Status and path only: the filename carries a document title.
                log.warning("source %s: document %s not uploaded (%s)", sid, doc.key, exc)
                metrics.inc("phr_sync_failures_total", stage="document")
                failed += 1
        pending = len(missing) - uploaded
        current.set_attribute("phr_sync.documents", len(want))
        current.set_attribute("phr_sync.documents_uploaded", uploaded)
        current.set_attribute("phr_sync.documents_pending", pending)
        if failed:
            telemetry.fail(current, f"{failed} documents not uploaded")
    metrics.set("phr_sync_documents_pending", pending, source=sid)
    metrics.inc("phr_sync_documents_uploaded_total", uploaded)
    log.info(
        "source %s: %d documents (%d uploaded, %d failed, %d still to upload)",
        sid,
        len(want),
        uploaded,
        failed,
        pending,
    )
    return uploaded


def _upload(cfg: Config, ha: HealthAssistant, doc: documents.Document, body: bytes) -> None:
    kw = {
        "patient_id": cfg.ha_patient_id,
        "filename": doc.filename,
        "content_type": doc.content_type,
        "body": body,
        "extract": cfg.documents_extract,
    }
    try:
        ha.upload_document(examination_id=doc.examination_id, **kw)
    except SyncError:
        if not doc.examination_id:
            raise
        # The visit may not be in Health Assistant (its import errored): keep the
        # file on the chart, unlinked, rather than refuse it every pass.
        ha.upload_document(examination_id=None, **kw)


def run_pass(
    cfg: Config,
    metrics: Metrics,
    *,
    yourphr: YourPHR,
    ha: HealthAssistant,
    state: State,
    now: float | None = None,
) -> bool:
    """One pass over every source. Returns True when all of them succeeded."""
    try:
        doctors = cfg.doctors()
    except DoctorsFileError as exc:
        # Not a pass with the doctors left out: names already given would come
        # back as duplicates under their raw spellings.
        raise SyncError(f"config file: {exc}") from exc
    with telemetry.span("yourphr sign-in"):
        yourphr.sign_in(cfg.yourphr_username, cfg.yourphr_password)
    if cfg.ha_username:
        with telemetry.span("health-assistant sign-in"):
            ha.sign_in(cfg.ha_username, cfg.ha_password)
    with telemetry.span("yourphr sources"):
        sources = yourphr.sources()
    metrics.set("phr_sync_sources", len(sources))
    telemetry.trace.get_current_span().set_attribute("phr_sync.sources", len(sources))
    # Before the sources, so their visits find each doctor under the config's name. A failure
    # fails the pass, but the sources still sync.
    before = _merge_doctors(cfg, metrics, ha, doctors)
    ok = before is not None
    if before is not None:
        doctors = replace(doctors, rows=before.rows)
    peers = Peers(yourphr, sources) if doctors.duplicates else None
    for source in sources:
        ok = (
            sync_source(
                cfg,
                metrics,
                source=source,
                yourphr=yourphr,
                ha=ha,
                state=state,
                now=time.time() if now is None else now,
                doctors=doctors,
                peers=peers,
            )
            and ok
        )
    return _merge_doctors(cfg, metrics, ha, doctors) is not None and ok


def _merge_doctors(
    cfg: Config, metrics: Metrics, ha: HealthAssistant, doctors: DoctorMap
) -> consolidate.MergeStats | None:
    """One doctor per person, before the sources and again after them (consolidate.py).
    None on failure (logged and counted)."""
    if cfg.merge_doctors == "false":
        return consolidate.MergeStats()
    try:
        with telemetry.span("health-assistant merge doctors"):
            stats = consolidate.merge(
                ha, cfg.ha_patient_id, doctors, delete=cfg.merge_doctors == "delete"
            )
    except SyncError as exc:
        log.exception("merge doctors: %s", exc)
        metrics.inc("phr_sync_failures_total", stage="merge_doctors")
        return None
    for what, n in (
        ("visits", stats.visits),
        ("renamed", stats.renamed),
        ("deleted", stats.deleted),
    ):
        metrics.inc("phr_sync_doctors_merged_total", n, what=what)
    metrics.set("phr_sync_duplicate_doctors", stats.remaining)
    if stats.groups or stats.renamed:
        log.info(
            "doctors: %d people are on several doctor records; %d visits now name one, "
            "%d renamed, %d duplicates deleted, %d remain (PHR_SYNC_MERGE_DOCTORS=delete "
            "removes them)",
            stats.groups,
            stats.visits,
            stats.renamed,
            stats.deleted,
            stats.remaining,
        )
    return stats


@contextmanager
def pass_lock(directory: Path) -> Iterator[None]:
    """One pass at a time, across processes: the service and `once` share this state
    directory. Overlapping passes would each upload the same new document (Health
    Assistant's upload has no idempotency key) and the last to save state.json would
    overwrite the other's. A second pass waits for the first; flock is released by
    the kernel if the holder dies, so a crash leaves no stale lock."""
    directory.mkdir(parents=True, exist_ok=True)
    with open(directory / "pass.lock", "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log.info("another pass is running; waiting for it to finish")
            fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def locked_pass(
    cfg: Config, metrics: Metrics, *, force: bool = False, status: bool = False
) -> bool:
    """A pass under pass_lock, with the state read inside it: the other process may
    have just saved, and a copy loaded before the wait would be stale."""
    with pass_lock(cfg.state_dir):
        state = State(cfg.state_dir)
        if force:
            state.forget(keep_status=not status)
        return one_pass(cfg, metrics, state)


def one_pass(cfg: Config, metrics: Metrics, state: State) -> bool:
    # The trace root: every source, step and HTTP call of the pass is a child.
    with telemetry.tracer.start_as_current_span("phr-sync pass") as root:
        ok = _one_pass(cfg, metrics, state)
        root.set_attribute("phr_sync.ok", ok)
        if not ok:
            telemetry.fail(root, "pass failed")
        return ok


def _one_pass(cfg: Config, metrics: Metrics, state: State) -> bool:
    started = time.time()
    yourphr = YourPHR(cfg.yourphr_url)
    ha = HealthAssistant(cfg.ha_url, host=cfg.ha_host, token=cfg.ha_token)
    try:
        ok = run_pass(cfg, metrics, yourphr=yourphr, ha=ha, state=state)
    except SyncError as exc:
        log.exception("pass failed: %s", exc)
        metrics.inc("phr_sync_failures_total", stage="pass")
        telemetry.trace.get_current_span().record_exception(exc)
        ok = False
    except Exception as exc:
        log.exception("pass failed unexpectedly")
        metrics.inc("phr_sync_failures_total", stage="unexpected")
        telemetry.trace.get_current_span().record_exception(exc)
        ok = False
    finally:
        yourphr.close()
        ha.close()
    finished = time.time()
    metrics.set("phr_sync_last_run_duration_seconds", finished - started)
    metrics.inc("phr_sync_runs_total", result="ok" if ok else "error")
    metrics.set("phr_sync_last_run_timestamp_seconds", finished)
    if ok:
        metrics.set("phr_sync_last_success_timestamp_seconds", finished)
    log.info("pass %s in %.1fs", "ok" if ok else "FAILED", finished - started)
    return ok


def run_forever(cfg: Config, metrics: Metrics) -> None:
    problems = cfg.problems()
    metrics.set("phr_sync_configured", 0 if problems else 1)
    while problems:
        # Idle instead of exiting: a crash loop would hide the reason, and the
        # stack should deploy before the accounts exist.
        log.warning("not configured, idling: %s", "; ".join(problems))
        metrics.inc("phr_sync_runs_total", result="unconfigured")
        time.sleep(cfg.interval_seconds)
    while True:
        started = time.time()
        locked_pass(cfg, metrics)
        time.sleep(max(0.0, cfg.interval_seconds - (time.time() - started)))
