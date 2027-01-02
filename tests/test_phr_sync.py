"""phr-sync - YourPHR -> Health Assistant.

The transform is pure and tested directly; the pass runs against httpx mock
transports standing in for both services.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import threading
from pathlib import Path

import httpx
import pytest

from phr_sync import doctors, fasten_import, sync
from phr_sync.clients import Fasten, HealthAssistant, SyncError, YourPHR
from phr_sync.metrics import Metrics
from phr_sync.sync import Config, State, locked_pass, pass_lock, run_pass
from phr_sync.transform import (
    IMPORTABLE_TYPES,
    keep_medication_status,
    resource_digests,
    source_key,
    stable_id,
    to_ha_entries,
    transaction_bundles,
)

PATIENT = "0b9a6f0e-3c1d-4e8a-9f2b-7d6c5b4a3210"
SRC = "https://fhir.example.org/R4"
UCUM = "http://unitsofmeasure.org"
_URLS = {"YOURPHR_URL": "http://yourphr:8080", "HA_URL": "http://health-assistant-backend:8000"}


def _export() -> list[dict]:
    return [
        {"resourceType": "Patient", "id": "p1", "name": [{"family": "Doe"}]},
        {"resourceType": "Practitioner", "id": "dr1"},
        {
            "resourceType": "Encounter",
            "id": "e1",
            "subject": {"reference": "Patient/p1"},
            "participant": [{"individual": {"reference": f"{SRC}/Practitioner/dr1/_history/3"}}],
        },
        {
            "resourceType": "Observation",
            "id": "o1",
            "meta": {"versionId": "7", "profile": ["http://hl7.org/fhir/us/core/x"]},
            "subject": {"reference": "Patient/p1"},
            "encounter": {"reference": "Encounter/e1"},
            "performer": [
                {"reference": "Practitioner/missing", "display": "Dr. Gone"},
                {"reference": "Organization/also-missing"},
            ],
            "contained": [{"resourceType": "Specimen", "id": "s1"}],
            "specimen": {"reference": "#s1"},
        },
        {"resourceType": "Observation", "id": "o2", "hasMember": [{"reference": "urn:uuid:o1"}]},
        {"resourceType": "Immunization", "id": "i1", "patient": {"reference": "Patient/p1"}},
        {"resourceType": "AllergyIntolerance", "id": "a1"},
    ]


def _by_type(entries: list[dict]) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for e in entries:
        out.setdefault(e["resource"]["resourceType"], []).append(e["resource"])
    return out


# ---- transform -----------------------------------------------------------------


def test_stable_id_is_deterministic_and_scoped() -> None:
    a = stable_id(SRC, "Observation", "o1")
    assert a == stable_id(SRC, "Observation", "o1")
    assert (
        len(
            {
                a,
                stable_id(SRC, "Observation", "o2"),
                stable_id("other", "Observation", "o1"),
                stable_id(SRC, "Condition", "o1"),
            }
        )
        == 4
    )


def test_entries_collapse_patients_and_rewrite_references() -> None:
    entries, stats = to_ha_entries(_export(), source_key=SRC, patient_id=PATIENT)
    by = _by_type(entries)

    assert "Patient" not in by
    assert stats.patients_collapsed == 1
    assert stats.skipped == {"Immunization": 1}

    enc = by["Encounter"][0]
    assert enc["id"] == stable_id(SRC, "Encounter", "e1")
    assert enc["subject"] == {"reference": f"Patient/{PATIENT}"}
    # Absolute and versioned references resolve too.
    assert enc["participant"][0]["individual"]["reference"] == (
        f"Practitioner/{stable_id(SRC, 'Practitioner', 'dr1')}"
    )

    o1 = next(r for r in by["Observation"] if r["meta"]["source"].endswith("Observation/o1"))
    assert o1["encounter"]["reference"] == f"Encounter/{stable_id(SRC, 'Encounter', 'e1')}"
    # Unresolved targets keep their display; a bare one disappears from the list.
    assert o1["performer"] == [{"display": "Dr. Gone"}]
    assert stats.references_dropped == 2
    # Contained references are local and untouched.
    assert o1["specimen"] == {"reference": "#s1"}
    # The provider's meta (versionId, US Core profile claims) is replaced.
    assert "profile" not in o1["meta"]
    assert "versionId" not in o1["meta"]
    assert o1["meta"]["tag"][0]["code"] == "phr-sync"

    o2 = next(r for r in by["Observation"] if r["meta"]["source"].endswith("Observation/o2"))
    assert o2["hasMember"][0]["reference"] == f"Observation/{stable_id(SRC, 'Observation', 'o1')}"
    # A patient-scoped resource without a patient gets the configured one.
    assert o2["subject"] == {"reference": f"Patient/{PATIENT}"}
    assert by["AllergyIntolerance"][0]["patient"] == {"reference": f"Patient/{PATIENT}"}


def test_a_subject_that_cannot_be_kept_still_lands_on_the_patient() -> None:
    export = [
        {
            "resourceType": "Observation",
            "id": "o9",
            "subject": {"reference": "Group/household", "display": "The Does"},
        }
    ]
    [entry], _ = to_ha_entries(export, source_key=SRC, patient_id=PATIENT)
    assert entry["resource"]["subject"] == {
        "display": "The Does",
        "reference": f"Patient/{PATIENT}",
    }


def test_entries_are_puts_in_dependency_order() -> None:
    entries, _ = to_ha_entries(_export(), source_key=SRC, patient_id=PATIENT)
    order = [IMPORTABLE_TYPES.index(e["resource"]["resourceType"]) for e in entries]
    assert order == sorted(order)
    for e in entries:
        r = e["resource"]
        assert e["request"] == {"method": "PUT", "url": f"{r['resourceType']}/{r['id']}"}
        assert e["fullUrl"] == f"urn:uuid:{r['id']}"


def test_transform_does_not_mutate_the_export() -> None:
    export = _export()
    before = json.dumps(export, sort_keys=True)
    to_ha_entries(export, source_key=SRC, patient_id=PATIENT)
    assert json.dumps(export, sort_keys=True) == before


def test_include_limits_entries_but_references_still_resolve() -> None:
    entries, _ = to_ha_entries(
        _export(), source_key=SRC, patient_id=PATIENT, include={"Observation/o1"}
    )
    assert [e["resource"]["id"] for e in entries] == [stable_id(SRC, "Observation", "o1")]
    # Encounter e1 is not re-sent, but the reference to it still resolves.
    assert entries[0]["resource"]["encounter"] == {
        "reference": f"Encounter/{stable_id(SRC, 'Encounter', 'e1')}"
    }


def test_chunks_keep_order_and_size() -> None:
    entries, _ = to_ha_entries(_export(), source_key=SRC, patient_id=PATIENT)
    bundles = transaction_bundles(entries, 2)
    assert [len(b["entry"]) for b in bundles] == [2, 2, 1]
    assert all(b["type"] == "transaction" for b in bundles)
    assert [e for b in bundles for e in b["entry"]] == entries
    with pytest.raises(ValueError):
        transaction_bundles(entries, 0)


def test_digests_ignore_key_order() -> None:
    a = resource_digests([{"resourceType": "Observation", "id": "o1", "a": 1, "b": 2}])
    b = resource_digests([{"b": 2, "id": "o1", "a": 1, "resourceType": "Observation"}])
    assert a == b
    assert list(a) == ["Observation/o1"]


def test_source_key_prefers_the_fhir_server() -> None:
    assert source_key({"id": "source-3", "api_endpoint_base_url": f"{SRC}/"}) == SRC
    assert source_key({"id": "source-4", "api_endpoint_base_url": ""}) == "source-4"


# ---- state ---------------------------------------------------------------------


def test_state_reports_changes_and_survives_a_restart(tmp_path: Path) -> None:
    digests = {"Observation/o1": "x", "Observation/o2": "y"}
    state = State(tmp_path)
    assert state.changed(SRC, digests, PATIENT) == set(digests)
    state.record(SRC, digests, PATIENT, 0)
    state.save()

    reloaded = State(tmp_path)
    assert reloaded.changed(SRC, digests, PATIENT) == set()
    assert reloaded.changed(SRC, {**digests, "Observation/o2": "z"}, PATIENT) == {"Observation/o2"}
    # Another target patient means everything goes again.
    other = "11111111-2222-3333-4444-555555555555"
    assert reloaded.changed(SRC, digests, other) == set(digests)


def test_unreadable_state_starts_over(tmp_path: Path) -> None:
    (tmp_path / "state.json").write_text("{not json")
    assert State(tmp_path).changed(SRC, {"Observation/o1": "x"}, PATIENT) == {"Observation/o1"}


# ---- config --------------------------------------------------------------------


def _held_elsewhere(directory: Path) -> bool:
    """Whether another open file description can take the pass lock right now."""
    with open(directory / "pass.lock", "a") as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(f, fcntl.LOCK_UN)
        return False


def test_pass_lock_excludes_a_second_pass_until_released(tmp_path: Path) -> None:
    with pass_lock(tmp_path / "state"):
        assert _held_elsewhere(tmp_path / "state")
    assert not _held_elsewhere(tmp_path / "state")


def test_pass_lock_waits_for_the_running_pass(tmp_path: Path) -> None:
    order: list[str] = []
    first_in = threading.Event()

    def second() -> None:
        first_in.wait()
        with pass_lock(tmp_path):
            order.append("second")

    t = threading.Thread(target=second)
    with pass_lock(tmp_path):
        first_in.set()
        t.start()
        t.join(0.3)
        assert t.is_alive()  # blocked behind the first pass, not skipped or failed
        order.append("first")
    t.join(5)
    assert order == ["first", "second"]


def test_locked_pass_reads_state_inside_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = Config.from_env({**_URLS, "PHR_SYNC_STATE_DIR": str(tmp_path)})
    saved = State(tmp_path)
    saved.record("src", {"Observation/o1": "d"}, PATIENT, 0)
    saved.save()  # what the other process wrote before this pass got the lock
    seen: list[dict] = []

    def fake_one_pass(cfg: Config, metrics: Metrics, state: State) -> bool:
        assert _held_elsewhere(tmp_path)
        seen.append((dict(state.data["sources"]), state.keep_status))
        return True

    monkeypatch.setattr(sync, "one_pass", fake_one_pass)
    assert locked_pass(cfg, Metrics())
    assert locked_pass(cfg, Metrics(), force=True)
    assert locked_pass(cfg, Metrics(), force=True, status=True)
    assert list(seen[0][0]) == ["src"]
    assert seen[0][1] is False  # an ordinary pass sends the provider's status
    assert seen[1] == ({}, True)  # --force forgets what was sent, keeps HA statuses
    assert seen[2] == ({}, False)  # --force --status overwrites them too
    assert not _held_elsewhere(tmp_path)


def test_config_names_what_is_missing() -> None:
    assert set(Config.from_env({}).problems()) == {
        "YOURPHR_URL is not set",
        "HA_URL is not set",
        "PHR_SYNC_YOURPHR_USERNAME is not set",
        "PHR_SYNC_YOURPHR_PASSWORD is not set",
        "PHR_SYNC_HA_USERNAME / PHR_SYNC_HA_PASSWORD (or PHR_SYNC_HA_API_TOKEN) is not set",
        "PHR_SYNC_HA_PATIENT_ID is not set",
    }
    half = Config.from_env(
        {
            **_URLS,
            "PHR_SYNC_YOURPHR_USERNAME": "u",
            "PHR_SYNC_YOURPHR_PASSWORD": "p",
            "PHR_SYNC_HA_USERNAME": "sync@example.test",
            "PHR_SYNC_HA_PATIENT_ID": PATIENT,
        }
    )
    assert half.problems() == ["set both PHR_SYNC_HA_USERNAME and PHR_SYNC_HA_PASSWORD"]
    bad = Config.from_env(
        {
            **_URLS,
            "PHR_SYNC_YOURPHR_USERNAME": "u",
            "PHR_SYNC_YOURPHR_PASSWORD": "p",
            "PHR_SYNC_HA_API_TOKEN": "ha_pat_x",
            "PHR_SYNC_HA_PATIENT_ID": "not-a-uuid",
        }
    )
    assert bad.problems() == ["PHR_SYNC_HA_PATIENT_ID is not a UUID"]


# ---- a full pass against fake services -------------------------------------------


class _EventsMixin:
    def _events(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "DELETE":
            self.events.pop(path.rsplit("/", 1)[1], None)
            self.event_writes.append(("DELETE", path.rsplit("/", 1)[1], {}))
            return httpx.Response(200, json={})
        if request.method == "GET":
            offset = int(request.url.params.get("offset", "0"))
            return httpx.Response(200, json=list(self.events.values())[offset : offset + 200])
        body = json.loads(request.content)
        if request.method == "POST":
            event_id = f"ev-{len(self.events)}"
            self.events[event_id] = {"id": event_id, **body}
            self.event_writes.append(("POST", event_id, body))
            if body.get("coding_system"):
                # Health Assistant 0.17.1: saved, then a 500 serialising the reply.
                return httpx.Response(500, json={"detail": "Internal Server Error"})
            return httpx.Response(200, json=self.events[event_id])
        event_id = path.rsplit("/", 1)[1]
        self.events[event_id].update(body)
        self.event_writes.append(("PUT", event_id, body))
        return httpx.Response(200, json=self.events[event_id])


class _VaccinesMixin:
    def _vaccines(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/vaccines/catalog":
            if request.method == "POST":
                entry = {"id": f"cat-{len(self.catalog)}", **json.loads(request.content)}
                self.catalog.append(entry)
                return httpx.Response(201, json=entry)
            return httpx.Response(200, json=self.catalog)
        if request.method == "GET":
            return httpx.Response(200, json=list(self.vaccinations.values()))
        body = json.loads(request.content)
        if request.method == "POST":
            vid = f"vac-{len(self.vaccinations)}"
            self.vaccinations[vid] = {"id": vid, **body}
        else:
            vid = path.rsplit("/", 1)[1]
            self.vaccinations[vid].update(body)
        self.vaccine_writes.append((request.method, body))
        return httpx.Response(200, json=self.vaccinations[vid])


class _DocumentsMixin:
    def _documents(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            offset = int(request.url.params.get("offset", "0"))
            return httpx.Response(200, json=self.documents[offset : offset + 200])
        # multipart/form-data: pull the form fields and the file part apart.
        ctype = request.headers["content-type"]
        boundary = ctype.split("boundary=", 1)[1].encode()
        fields: dict[str, object] = {}
        for part in request.content.split(b"--" + boundary)[1:-1]:
            head, _, body = part.partition(b"\r\n\r\n")
            body = body[: -len(b"\r\n")]
            name = head.split(b'name="', 1)[1].split(b'"', 1)[0].decode()
            if b"filename=" in head:
                fields["filename"] = head.split(b'filename="', 1)[1].split(b'"', 1)[0].decode()
                fields["file"] = body
            else:
                fields[name] = body.decode()
        self.uploads.append(fields)
        if self.doc_refuse(fields):
            return httpx.Response(404, json={"detail": "Examination not found: secret"})
        doc = {"id": f"doc-{len(self.documents)}", "filename": fields["filename"]}
        self.documents.append(doc)
        return httpx.Response(200, json=doc)


class _VisitsMixin:
    """Health Assistant's examinations, doctors and organizations (visits.py)."""

    def _visits(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/v1/examinations" and request.method == "GET":
            offset = int(request.url.params.get("offset", "0"))
            return httpx.Response(200, json=list(self.exams.values())[offset : offset + 200])
        if path.startswith("/api/v1/examinations/") and request.method == "PUT":
            exam_id = path.rsplit("/", 1)[1]
            fields = json.loads(request.content)
            self.exam_writes.append((exam_id, fields))
            exam = self.exams[exam_id]
            if "doctor_ids" in fields:
                exam["doctors"] = [{"id": i} for i in fields["doctor_ids"]]
            if "organization_id" in fields:
                exam["organization"] = {"id": fields["organization_id"]}
            return httpx.Response(200, json=exam)
        if path.startswith("/api/v1/doctors/"):  # PUT: a rename or copied details
            row = next(d for d in self.doctors if d["id"] == path.rsplit("/", 1)[1])
            row.update(json.loads(request.content))
            return httpx.Response(200, json=row)
        table = self.doctors if path == "/api/v1/doctors" else self.orgs
        if request.method == "GET":
            return httpx.Response(200, json=table)
        row = {"id": f"{path.rsplit('/', 1)[1]}-{len(table)}", **json.loads(request.content)}
        table.append(row)
        return httpx.Response(201, json=row)


class FakeServices(_EventsMixin, _VaccinesMixin, _DocumentsMixin, _VisitsMixin):
    def __init__(self, resources: list[dict]) -> None:
        self.exams: dict[str, dict] = {}  # GET /examinations (summaries)
        self.exam_writes: list[tuple[str, dict]] = []
        self.doctors: list[dict] = []
        self.orgs: list[dict] = []
        self.documents: list[dict] = []
        self.uploads: list[dict] = []
        self.doc_refuse = lambda fields: False
        self.resources = resources
        self.imports: list[dict] = []
        self.ha_status = 200
        self.ha_reject = False
        self.events: dict[str, dict] = {}  # clinical events by id
        self.vaccinations: dict[str, dict] = {}
        self.vaccine_writes: list[tuple[str, dict]] = []
        self.catalog = [{"id": "cat-flu", "code": "141", "coding_system": "cvx"}]
        self.event_writes: list[tuple[str, str, dict]] = []
        self.ha_headers: list[httpx.Headers] = []
        self.yourphr_auth: list[str] = []
        self.biomarkers: list[dict] = []
        self.medications: list[dict] = []  # GET /medications/patient/{id}

    def yourphr(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/signin":
            assert json.loads(request.content) == {"username": "me", "password": "pw"}
            return httpx.Response(200, json={"success": True, "data": "tok"})
        self.yourphr_auth.append(request.headers.get("authorization", ""))
        if request.url.path == "/api/secure/source":
            return httpx.Response(
                200,
                json={"success": True, "data": [{"id": "source-1", "api_endpoint_base_url": SRC}]},
            )
        if request.url.path == "/api/secure/source/source-1/export":
            return httpx.Response(
                200,
                json={
                    "resourceType": "Bundle",
                    "type": "collection",
                    "entry": [{"resource": r} for r in self.resources],
                },
            )
        return httpx.Response(404)

    def ha(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.startswith("/api/v1/clinical-events"):
            return self._events(request)
        if path == "/api/v1/documents":
            return self._documents(request)
        if path.startswith("/api/v1/vaccines"):
            return self._vaccines(request)
        if path == "/api/v1/biomarkers/":
            if request.method == "POST":
                self.biomarkers.append(json.loads(request.content))
                return httpx.Response(201, json=self.biomarkers[-1])
            return httpx.Response(200, json=self.biomarkers)
        if path == f"/api/v1/medications/patient/{PATIENT}":
            return httpx.Response(200, json=self.medications)
        if path.startswith(("/api/v1/examinations", "/api/v1/doctors", "/api/v1/organizations")):
            return self._visits(request)
        assert path == "/api/v1/import/fhir"
        self.ha_headers.append(request.headers)
        if self.ha_status != 200:
            return httpx.Response(self.ha_status, json={"detail": "record text must not leak"})
        body = request.content
        start = body.index(b"{")
        end = body.rindex(b"}") + 1
        bundle = json.loads(body[start:end])
        self.imports.append(bundle)
        if self.ha_reject:
            # What v0.12.2 answers when the whole bundle fails validation.
            return httpx.Response(
                200,
                json={
                    "status": "partial",
                    "created_resources": {},
                    "updated_resources": {},
                    "errors": ["1 validation error for Bundle: Jane Doe's record"],
                    "warnings": [],
                },
            )
        return httpx.Response(
            200,
            json={
                "status": "completed",
                "created_resources": {"Observation": len(bundle["entry"])},
                "updated_resources": {},
                "errors": [],
                "warnings": [],
            },
        )


def _pass(
    fake: FakeServices, state: State, metrics: Metrics, config_file: Path | None = None
) -> bool:
    cfg = Config.from_env(
        {
            **_URLS,
            "HA_HOST": "health.example.test",
            "PHR_SYNC_YOURPHR_USERNAME": "me",
            "PHR_SYNC_YOURPHR_PASSWORD": "pw",
            "PHR_SYNC_HA_API_TOKEN": "ha_pat_test",
            "PHR_SYNC_HA_PATIENT_ID": PATIENT,
            "PHR_SYNC_CHUNK_SIZE": "3",
            **({"PHR_SYNC_CONFIG_FILE": str(config_file)} if config_file else {}),
        }
    )
    yourphr = YourPHR("http://yourphr:8080", transport=httpx.MockTransport(fake.yourphr))
    ha = HealthAssistant(
        "http://health-assistant-backend:8000",
        host=cfg.ha_host,
        token=cfg.ha_token,
        transport=httpx.MockTransport(fake.ha),
    )
    return run_pass(cfg, metrics, yourphr=yourphr, ha=ha, state=state, now=0)


def test_pass_sends_only_new_or_changed_records(tmp_path: Path) -> None:
    fake = FakeServices(_export())
    metrics = Metrics()
    state = State(tmp_path)

    assert _pass(fake, state, metrics)
    sent = [e for b in fake.imports for e in b["entry"]]
    assert len(sent) == 5  # 6 importable-or-patient minus the Patient and the Immunization
    assert len(fake.imports) == 2  # chunks of 3
    headers = fake.ha_headers[0]
    assert headers["host"] == "health.example.test"
    assert headers["x-forwarded-proto"] == "https"
    assert headers["authorization"] == "Bearer ha_pat_test"
    assert set(fake.yourphr_auth) == {"Bearer tok"}

    fake.imports.clear()
    assert _pass(fake, State(tmp_path), metrics)  # a restart, nothing changed
    assert fake.imports == []
    assert metrics.get("phr_sync_sources_unchanged_total") == 1

    fake.resources[3]["status"] = "amended"  # Observation o1
    assert _pass(fake, State(tmp_path), metrics)
    assert [e["resource"]["id"] for b in fake.imports for e in b["entry"]] == [
        stable_id(SRC, "Observation", "o1")
    ]


def test_failed_import_is_retried_and_leaks_nothing(tmp_path: Path) -> None:
    fake = FakeServices(_export())
    fake.ha_status = 500
    state = State(tmp_path)
    metrics = Metrics()
    assert not _pass(fake, state, metrics)
    assert metrics.get("phr_sync_failures_total", stage="import") == 1
    assert not (tmp_path / "state.json").exists()

    fake.ha_status = 200
    assert _pass(fake, State(tmp_path), metrics)
    assert sum(len(b["entry"]) for b in fake.imports) == 5


def test_a_rejected_bundle_is_not_recorded_as_sent(tmp_path: Path) -> None:
    fake = FakeServices(_export())
    fake.ha_reject = True
    metrics = Metrics()
    assert not _pass(fake, State(tmp_path), metrics)
    assert metrics.get("phr_sync_failures_total", stage="rejected") == 1
    assert not (tmp_path / "state.json").exists()

    fake.ha_reject = False
    fake.imports.clear()
    assert _pass(fake, State(tmp_path), metrics)
    assert sum(len(b["entry"]) for b in fake.imports) == 5


def test_errors_name_status_and_path_only() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(403, json={"detail": "Jane Doe's A1C is 9.1"})

    ha = HealthAssistant("http://ha", host="h", token="t", transport=httpx.MockTransport(handler))
    with pytest.raises(SyncError) as exc:
        ha.import_bundle("x.json", {"resourceType": "Bundle", "entry": []})
    assert str(exc.value) == "Health Assistant import: HTTP 403 from /api/v1/import/fhir"


def test_ha_sign_in_uses_the_session_token_for_imports() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/api/v1/auth/login":
            return httpx.Response(200, json={"access_token": "sess", "token_type": "bearer"})
        return httpx.Response(200, json={"status": "completed", "errors": []})

    ha = HealthAssistant("http://ha", host="h", transport=httpx.MockTransport(handler))
    ha.sign_in("sync@example.test", "p$w#d")
    ha.import_bundle("x.json", {"resourceType": "Bundle", "entry": []})
    login, imp = seen
    assert login.headers["content-type"] == "application/x-www-form-urlencoded"
    assert b"username=sync%40example.test" in login.content
    assert "authorization" not in login.headers
    assert imp.headers["authorization"] == "Bearer sess"


def test_ha_sign_in_names_mfa_and_leaks_nothing() -> None:
    def mfa(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "mfa_required", "mfa_token": "secret"})

    def bad(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"detail": "Invalid credentials for Jane"})

    ha = HealthAssistant("http://ha", host="h", transport=httpx.MockTransport(mfa))
    with pytest.raises(SyncError, match="requires MFA") as exc:
        ha.sign_in("a", "b")
    assert "secret" not in str(exc.value)
    ha = HealthAssistant("http://ha", host="h", transport=httpx.MockTransport(bad))
    with pytest.raises(SyncError) as exc:
        ha.sign_in("a", "b")
    assert str(exc.value) == "Health Assistant sign-in: HTTP 401 from /api/v1/auth/login"


def test_metrics_render_prometheus_text() -> None:
    m = Metrics()
    m.inc("phr_sync_resources_sent_total", 3, type="Observation")
    m.set("phr_sync_configured", 1)
    text = m.render()
    assert "# TYPE phr_sync_resources_sent_total counter" in text
    assert 'phr_sync_resources_sent_total{type="Observation"} 3' in text
    assert "phr_sync_configured 1" in text


# ---- the one-time Fasten import ----------------------------------------------------


def test_fasten_import_uploads_one_bundle_per_source() -> None:
    uploads: list[tuple[str, dict]] = []

    def fasten(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/signin":
            return httpx.Response(200, json={"success": True, "data": "jwt"})
        assert request.headers["authorization"] == "Bearer jwt"
        if request.url.path == "/api/secure/source":
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "data": [
                        {
                            "id": "8f14e45f-ceea-467a-9b36-3f1a2b3c4d5e",
                            "display": "Cerner Health / Main",
                        },
                        {"id": "c9f0f895-fb98-4b2c-8c8a-1b2c3d4e5f60", "display": ""},
                    ],
                },
            )
        if request.url.path == "/api/secure/resource/fhir":
            if request.url.params["sourceID"].startswith("8f14"):
                return httpx.Response(
                    200,
                    json={
                        "success": True,
                        "data": [
                            {"resource_raw": {"resourceType": "Observation", "id": "o1"}},
                            {"resource_raw": json.dumps({"resourceType": "Patient", "id": "p1"})},
                            {"resource_raw": "not json"},
                        ],
                    },
                )
            return httpx.Response(200, json={"success": True, "data": []})
        return httpx.Response(404)

    def yourphr(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/signin":
            return httpx.Response(200, json={"success": True, "data": "tok"})
        assert request.url.path == "/api/secure/source/manual"
        body = request.content
        name = body.split(b'filename="')[1].split(b'"')[0].decode()
        bundle = json.loads(body[body.index(b"{") : body.rindex(b"}") + 1])
        uploads.append((name, bundle))
        return httpx.Response(202, json={"success": True, "data": {"importing": True}})

    cfg = fasten_import.FastenConfig.from_env(
        {
            **_URLS,
            "FASTEN_URL": "https://fasten.example.test",
            "FASTEN_USERNAME": "u",
            "FASTEN_PASSWORD": "p",
            "PHR_SYNC_YOURPHR_USERNAME": "me",
            "PHR_SYNC_YOURPHR_PASSWORD": "pw",
        }
    )
    assert cfg.problems() == []
    f = Fasten(cfg.fasten_url, transport=httpx.MockTransport(fasten))
    y = YourPHR(cfg.yourphr_url, transport=httpx.MockTransport(yourphr))

    assert fasten_import.run(cfg, dry_run=True, fasten=f, yourphr=y) == 1
    assert uploads == []
    assert fasten_import.run(cfg, dry_run=False, fasten=f, yourphr=y) == 1
    [(name, bundle)] = uploads
    assert name == "fasten-cerner-health-main-8f14e45f.json"
    assert [e["resource"]["id"] for e in bundle["entry"]] == ["o1", "p1"]


# ---- fitting Health Assistant's Encounter mapping --------------------------------


def _encounter_entry(enc: dict) -> dict:
    entries, _ = to_ha_entries(
        [{"resourceType": "Encounter", "id": "e1", **enc}], source_key=SRC, patient_id=PATIENT
    )
    return entries[0]["resource"]


def test_encounter_without_start_takes_its_end_date() -> None:
    body = _encounter_entry({"period": {"end": "2024-03-05T10:00:00Z"}})
    assert body["period"] == {"start": "2024-03-05T10:00:00Z", "end": "2024-03-05T10:00:00Z"}
    kept = _encounter_entry({"period": {"start": "2024-01-01", "end": "2024-01-02"}})
    assert kept["period"]["start"] == "2024-01-01"


def test_encounter_type_becomes_the_notes_when_there_is_no_reason() -> None:
    body = _encounter_entry({"type": [{"coding": [{"display": "Office Visit"}]}]})
    assert body["reasonCode"] == [{"text": "Office Visit"}]
    with_reason = _encounter_entry(
        {"type": [{"text": "Office Visit"}], "reasonCode": [{"text": "Follow-up"}]}
    )
    assert with_reason["reasonCode"] == [{"text": "Follow-up"}]
    coded_only = _encounter_entry(
        {"type": [{"text": "Telehealth"}], "reasonCode": [{"coding": [{"code": "x"}]}]}
    )
    assert coded_only["reasonCode"] == [{"text": "Telehealth"}, {"coding": [{"code": "x"}]}]


def test_items_that_lose_a_required_reference_are_dropped() -> None:
    enc = _encounter_entry(
        {
            "location": [
                {"location": {"reference": "Location/l1"}, "status": "completed"},
                {"location": {"reference": "Location/l2", "display": "Clinic"}},
            ]
        }
    )
    assert enc["location"] == [{"location": {"display": "Clinic"}}]
    entries, _ = to_ha_entries(
        [
            {
                "resourceType": "DiagnosticReport",
                "id": "d1",
                "media": [{"link": {"reference": "Media/m1"}, "comment": "x"}],
            }
        ],
        source_key=SRC,
        patient_id=PATIENT,
    )
    assert "media" not in entries[0]["resource"]


def test_same_name_and_time_results_are_kept_apart() -> None:
    def obs(rid: str, value: str, when: str = "2024-05-01T09:30:00Z") -> dict:
        return {
            "resourceType": "Observation",
            "id": rid,
            "code": {"text": "Culture"},
            "effectiveDateTime": when,
            "valueString": value,
        }

    export = [
        obs("a", "Negative"),
        obs("b", "Negative"),  # an identical duplicate: left to merge
        obs("c", "Positive"),  # a different value at the same time: moved
        obs("d", "x", "2024-05-02"),
    ]
    entries, stats = to_ha_entries(export, source_key=SRC, patient_id=PATIENT)
    times = sorted(e["resource"]["effectiveDateTime"] for e in entries)
    assert times == [
        "2024-05-01T09:30:00Z",
        "2024-05-01T09:30:00Z",
        "2024-05-01T09:30:01Z",
        "2024-05-02",
    ]
    assert stats.observations_separated == 1

    # Sending only the moved result later still moves it the same way.
    only_c, _ = to_ha_entries(export, source_key=SRC, patient_id=PATIENT, include={"Observation/c"})
    assert only_c[0]["resource"]["effectiveDateTime"] == "2024-05-01T09:30:01Z"


@pytest.mark.parametrize(
    ("quantity", "kg"),
    [
        ({"value": 70420.22, "unit": "gram", "system": UCUM, "code": "g"}, 70.42),
        ({"value": 180, "unit": "lb", "system": UCUM, "code": "[lb_av]"}, 81.647),
        ({"value": 2800, "unit": "oz", "code": "[oz_av]"}, 79.379),
        ({"value": 165.5, "unit": "lbs"}, 75.07),
    ],
)
def test_body_weight_goes_over_in_kg(quantity: dict, kg: float) -> None:
    obs = {
        "resourceType": "Observation",
        "id": "w",
        "code": {"coding": [{"system": "http://loinc.org", "code": "29463-7"}]},
        "valueQuantity": quantity,
    }
    entries, stats = to_ha_entries([obs], source_key=SRC, patient_id=PATIENT)
    q = entries[0]["resource"]["valueQuantity"]
    assert q == {"value": kg, "unit": "kg", "system": UCUM, "code": "kg"}
    assert stats.weights_converted == 1


@pytest.mark.parametrize(
    "obs",
    [
        # Already kg.
        {
            "code": {"coding": [{"system": "http://loinc.org", "code": "29463-7"}]},
            "valueQuantity": {"value": 80.1, "unit": "kg", "system": UCUM, "code": "kg"},
        },
        # Not a body weight (a lab in grams stays in grams).
        {
            "code": {"coding": [{"system": "http://loinc.org", "code": "2885-2"}]},
            "valueQuantity": {"value": 7, "unit": "g", "system": UCUM, "code": "g"},
        },
        # 29463-7 in another code system.
        {
            "code": {"coding": [{"system": "urn:local", "code": "29463-7"}, "junk"]},
            "valueQuantity": {"value": 80000, "unit": "g", "code": "g"},
        },
        # A unit system that is not UCUM.
        {
            "code": {"coding": [{"system": "http://loinc.org", "code": "29463-7"}]},
            "valueQuantity": {"value": 80000, "system": "urn:local", "code": "g"},
        },
        # No numeric value, or no quantity at all.
        {
            "code": {"coding": [{"system": "http://loinc.org", "code": "29463-7"}]},
            "valueQuantity": {"value": True, "code": "g"},
        },
        {
            "code": {"coding": [{"system": "http://loinc.org", "code": "29463-7"}]},
            "valueQuantity": {"unit": "g"},
        },
        {
            "code": {"coding": [{"system": "http://loinc.org", "code": "29463-7"}]},
            "valueString": "refused",
        },
        {"valueQuantity": {"value": 80000, "code": "g"}},
    ],
)
def test_other_quantities_are_left_alone(obs: dict) -> None:
    obs = {"resourceType": "Observation", "id": "o", **obs}
    entries, stats = to_ha_entries([obs], source_key=SRC, patient_id=PATIENT)
    body = entries[0]["resource"]
    assert body.get("valueQuantity") == obs.get("valueQuantity")
    assert stats.weights_converted == 0


# ---- notes, clinical events, condition links ---------------------------------------

from phr_sync import extras  # noqa: E402


def _b64(text: str) -> str:
    import base64

    return base64.b64encode(text.encode()).decode()


def _note(rid: str, markup: str, encounter: str | None, ctype: str = "text/html") -> dict:
    doc = {
        "resourceType": "DocumentReference",
        "id": rid,
        "status": "current",
        "type": {"text": "Progress Note"},
        "date": "2024-05-01T10:00:00Z",
        "author": [{"display": "Dr. Example"}],
        "content": [{"attachment": {"contentType": ctype, "data": _b64(markup)}}],
    }
    if encounter:
        doc["context"] = {"encounter": [{"reference": f"Encounter/{encounter}"}]}
    return doc


def test_html_becomes_readable_text() -> None:
    text = extras.html_to_text(
        "<html><head><style>p{}</style></head><body><p>Seen today.</p>"
        "<table><tr><td>BP</td><td>120/80</td></tr></table>&amp; stable</body></html>"
    )
    assert text == "Seen today.\n\nBP 120/80\n\n& stable"


def test_visit_notes_land_on_the_examination_notes() -> None:
    export = [
        {"resourceType": "Encounter", "id": "e1", "type": [{"text": "Office Visit"}]},
        _note("n1", "<p>Plan: rest</p>", "e1"),
        _note("n2", "Second", "e1", ctype="text/plain"),
        {
            "resourceType": "DocumentReference",
            "id": "img",
            "content": [{"attachment": {"contentType": "image/png", "url": "Binary/x"}}],
        },
    ]
    stats = extras.ExtrasStats()
    with_notes = extras.attach_notes(export, stats)
    assert stats.notes_on_visits == 2
    assert stats.attachments_unreachable == 1
    assert "_phr_sync_notes" not in export[0]  # the export itself is untouched
    entries, _ = to_ha_entries(with_notes, source_key=SRC, patient_id=PATIENT)
    enc = next(e["resource"] for e in entries if e["resource"]["resourceType"] == "Encounter")
    assert "_phr_sync_notes" not in enc
    notes = enc["reasonCode"][0]["text"]
    assert notes.startswith("Office Visit\n\nProgress Note · 2024-05-01 · Dr. Example\nPlan: rest")
    assert notes.endswith("Second")
    # A visit-bound note is not also an event; nothing else here is an event.
    assert extras.to_events(with_notes, source_key=SRC, patient_id=PATIENT, stats=stats) == []


def test_unsupported_types_become_linked_events_written_once(tmp_path: Path) -> None:
    fake = FakeServices(
        [
            {"resourceType": "Encounter", "id": "e1", "period": {"start": "2024-05-01"}},
            {
                "resourceType": "Procedure",
                "id": "p1",
                "status": "completed",
                "code": {
                    "coding": [
                        {"system": "http://snomed.info/sct", "code": "1", "display": "Biopsy"}
                    ]
                },
                "performedDateTime": "2024-05-01",
                "encounter": {"reference": "Encounter/e1"},
            },
            _note("n9", "<p>Phone call</p>", None),
            {
                "resourceType": "Condition",
                "id": "c1",
                "code": {"coding": [{"display": "Asthma"}]},
                "onsetPeriod": {"start": "2020-01-01"},
                "encounter": {"reference": "Encounter/e1"},
            },
        ]
    )
    # Health Assistant stores the Condition as a clinical event under its own id.
    cond_id = stable_id(SRC, "Condition", "c1")
    fake.events[cond_id] = {"id": cond_id, "title": "Asthma", "examinations": []}
    assert _pass(fake, State(tmp_path), Metrics())

    created = {b["title"]: b for m, _, b in fake.event_writes if m == "POST"}
    assert set(created) == {"Procedure: Biopsy", "Note: Progress Note · 2024-05-01 · Dr. Example"}
    biopsy = created["Procedure: Biopsy"]
    assert biopsy["examinations"] == [{"examination_id": stable_id(SRC, "Encounter", "e1")}]
    assert biopsy["onset_date"] == "2024-05-01T00:00:00Z"
    assert biopsy["status"] == "RESOLVED"
    # Created without its coding or digest (Health Assistant 0.17.1 answers 500 to a
    # create that has one), then updated with everything.
    assert (biopsy["coding_system"], biopsy["code"]) == (None, None)
    assert "phr_sync_digest" not in biopsy["event_metadata"]
    biopsy_id = next(i for m, i, b in fake.event_writes if m == "POST" and b is biopsy)
    coded = [b for m, i, b in fake.event_writes if m == "PUT" and i == biopsy_id]
    assert len(coded) == 1
    assert (coded[0]["coding_system"], coded[0]["code"]) == ("snomed", "1")
    assert coded[0]["event_metadata"]["phr_sync_digest"]
    assert (fake.events[biopsy_id]["coding_system"], fake.events[biopsy_id]["code"]) == (
        "snomed",
        "1",
    )
    note = created["Note: Progress Note · 2024-05-01 · Dr. Example"]
    assert "Phone call" in note["description"]
    link = [b for m, i, b in fake.event_writes if m == "PUT" and i == cond_id]
    assert link == [{"examinations": [{"examination_id": stable_id(SRC, "Encounter", "e1")}]}]
    cond = next(
        e["resource"]
        for b in fake.imports
        for e in b["entry"]
        if e["resource"]["resourceType"] == "Condition"
    )
    assert cond["code"]["text"] == "Asthma"
    assert cond["onsetDateTime"] == "2020-01-01"
    assert "onsetPeriod" not in cond

    # Nothing changed: no event is written again (the condition stays linked).
    fake.events[cond_id]["examinations"] = link[0]["examinations"]
    fake.event_writes.clear()
    assert _pass(fake, State(tmp_path), Metrics())
    assert fake.event_writes == []


def _flu(**extra: object) -> dict:
    return {
        "resourceType": "Immunization",
        "id": "i1",
        "status": "completed",
        "vaccineCode": {
            "text": "Influenza, injectable",
            "coding": [{"system": "http://hl7.org/fhir/sid/cvx", "code": "141"}],
        },
        "occurrenceDateTime": "2024-10-01",
        "encounter": {"reference": "Encounter/e1"},
        "lotNumber": "L123",
        "manufacturer": {"display": "Acme"},
        "protocolApplied": [{"doseNumberPositiveInt": 2}],
        "site": {"text": "Left arm"},
        **extra,
    }


def test_immunizations_become_vaccinations_written_once(tmp_path: Path) -> None:
    fake = FakeServices(
        [{"resourceType": "Encounter", "id": "e1", "period": {"start": "2024-10-01"}}, _flu()]
    )
    # An "Immunization: ..." event from an earlier phr-sync is retired.
    fake.events["old"] = {
        "id": "old",
        "title": "Immunization: Flu",
        "event_metadata": {"source": SRC, "fhir": "Immunization/i1", "phr_sync_key": "x"},
    }
    assert _pass(fake, State(tmp_path), Metrics())
    assert "old" not in fake.events
    assert [m for m, _ in fake.vaccine_writes] == ["POST"]
    (vac,) = fake.vaccinations.values()
    assert vac["external_id"] == stable_id(SRC, "Immunization", "i1")
    assert vac["vaccine_catalog_id"] == "cat-flu"  # matched by CVX 141
    assert vac["vaccine_code"]["catalog_id"] == "cat-flu"
    assert vac["examination_id"] == stable_id(SRC, "Encounter", "e1")
    assert vac["administered_at"] == "2024-10-01T00:00:00Z"
    assert (vac["dose_number"], vac["lot_number"], vac["manufacturer"]) == ("2", "L123", "Acme")
    assert vac["note"] == "Site: Left arm"
    assert not [b for m, _, b in fake.event_writes if m == "POST"]  # not an event any more

    # Health Assistant hands times back in its own format: still no rewrite.
    vac["administered_at"] = "2024-10-01T00:00:00+00:00"
    fake.vaccine_writes.clear()
    assert _pass(fake, State(tmp_path), Metrics())
    assert fake.vaccine_writes == []

    # A corrected lot number is an update of the same row.
    fake.resources[1] = _flu(lotNumber="L999")
    assert _pass(fake, State(tmp_path), Metrics())
    assert [(m, b.get("lot_number")) for m, b in fake.vaccine_writes] == [("PUT", "L999")]
    assert len(fake.vaccinations) == 1


def _medication_entries(resources: list[dict]) -> list[dict]:
    entries, _ = to_ha_entries(resources, source_key=SRC, patient_id=PATIENT)
    return [
        e["resource"]
        for e in entries
        if e["resource"]["resourceType"] in ("MedicationRequest", "MedicationStatement")
    ]


def test_a_medication_named_only_by_reference_display_gets_a_concept() -> None:
    # athenahealth: the Medication is served "but not by patient", so only the display arrives.
    [mr] = _medication_entries(
        [
            {
                "resourceType": "MedicationRequest",
                "id": "m1",
                "status": "stopped",
                "medicationReference": {
                    "reference": "Medication/a-1.medication-9",
                    "display": "metformin 500 mg tablet",
                },
            }
        ]
    )
    assert mr["medicationCodeableConcept"] == {"text": "metformin 500 mg tablet"}
    assert "medicationReference" not in mr  # medication[x] is a choice


def test_a_referenced_medication_in_the_export_lends_its_codes() -> None:
    rxnorm = {"system": "http://www.nlm.nih.gov/research/umls/rxnorm", "code": "151227"}
    [ms] = _medication_entries(
        [
            {
                "resourceType": "Medication",
                "id": "med1",
                "code": {"coding": [{**rxnorm, "display": "Glucophage"}]},
            },
            {
                "resourceType": "MedicationStatement",
                "id": "s1",
                "status": "active",
                "medicationReference": {"reference": "Medication/med1"},
                "contained": [],
            },
            {
                "resourceType": "MedicationStatement",
                "id": "s2",
                "status": "active",
                "contained": [
                    {
                        "resourceType": "Medication",
                        "id": "c",
                        "code": {"text": "acetaminophen 500 mg"},
                    }
                ],
                "medicationReference": {"reference": "#c"},
            },
        ]
    )[:1]
    assert ms["medicationCodeableConcept"]["coding"][0]["code"] == "151227"
    assert ms["medicationCodeableConcept"]["text"] == "Glucophage"
    s2 = _medication_entries(
        [
            {
                "resourceType": "MedicationStatement",
                "id": "s2",
                "status": "active",
                "contained": [
                    {
                        "resourceType": "Medication",
                        "id": "c",
                        "code": {"text": "acetaminophen 500 mg"},
                    }
                ],
                "medicationReference": {"reference": "#c"},
            }
        ]
    )[0]
    assert s2["medicationCodeableConcept"] == {"text": "acetaminophen 500 mg"}


def test_a_medication_concept_already_present_is_left_alone() -> None:
    concept = {"text": "amoxicillin (Amoxil)"}
    [mr] = _medication_entries(
        [
            {
                "resourceType": "MedicationRequest",
                "id": "m2",
                "status": "completed",
                "medicationCodeableConcept": concept,
            }
        ]
    )
    assert mr["medicationCodeableConcept"] == concept


def _med_entry(rtype: str, rid: str, status: str) -> dict:
    return {"resource": {"resourceType": rtype, "id": rid, "status": status}}


def test_keep_medication_status_carries_health_assistants_status() -> None:
    entries = [
        _med_entry("MedicationRequest", "edited", "active"),
        _med_entry("MedicationRequest", "same", "stopped"),
        _med_entry("MedicationRequest", "new", "active"),
        _med_entry("MedicationRequest", "inactive", "active"),
        _med_entry("MedicationStatement", "ms-error", "active"),
        _med_entry("MedicationStatement", "ms-done", "active"),
        {"resource": {"resourceType": "Observation", "id": "edited", "status": "final"}},
    ]
    ha = {
        "edited": "COMPLETED",
        "same": "STOPPED",
        "inactive": "INACTIVE",  # no MedicationRequest status maps back to it
        "ms-error": "ENTERED_IN_ERROR",  # the statement import would read ENTERED-IN-ERROR
        "ms-done": "COMPLETED",
    }
    out, kept, held_back = keep_medication_status(entries, ha)
    by_id = {(e["resource"]["resourceType"], e["resource"]["id"]): e["resource"] for e in out}
    assert by_id[("MedicationRequest", "edited")]["status"] == "completed"
    assert by_id[("MedicationRequest", "same")]["status"] == "stopped"
    assert by_id[("MedicationRequest", "new")]["status"] == "active"  # not in HA yet
    assert by_id[("MedicationStatement", "ms-done")]["status"] == "completed"
    assert by_id[("Observation", "edited")]["status"] == "final"  # medications only
    assert ("MedicationRequest", "inactive") not in by_id  # held back, not overwritten
    assert ("MedicationStatement", "ms-error") not in by_id
    assert (kept, held_back) == (2, 2)


def test_forced_pass_keeps_statuses_unless_asked(tmp_path: Path) -> None:
    mr = {
        "resourceType": "MedicationRequest",
        "id": "rx1",
        "status": "active",
        "subject": {"reference": "Patient/p1"},
        "medicationCodeableConcept": {"text": "ibuprofen 200 mg"},
    }
    fake = FakeServices([mr])
    row_id = stable_id(SRC, "MedicationRequest", "rx1")
    fake.medications = [{"id": row_id, "status": "COMPLETED"}]

    def sent_status() -> str:
        [entry] = [
            e
            for e in fake.imports[-1]["entry"]
            if e["resource"]["resourceType"] == "MedicationRequest"
        ]
        return entry["resource"]["status"]

    state = State(tmp_path)
    assert _pass(fake, state, Metrics())  # an ordinary first pass: the provider's status
    assert sent_status() == "active"

    state = State(tmp_path)
    state.forget()  # once --force
    assert _pass(fake, state, Metrics())
    assert sent_status() == "completed"

    state = State(tmp_path)
    state.forget(keep_status=False)  # once --force --status
    assert _pass(fake, state, Metrics())
    assert sent_status() == "active"


def test_condition_keeps_a_non_period_onset() -> None:
    entries, _ = to_ha_entries(
        [
            {
                "resourceType": "Condition",
                "id": "c",
                "onsetString": "childhood",
                "recordedDate": "2020-02-02",
            }
        ],
        source_key=SRC,
        patient_id=PATIENT,
    )
    assert "onsetDateTime" not in entries[0]["resource"]


def test_sources_sharing_a_fhir_server_keep_separate_state(tmp_path: Path) -> None:
    state = State(tmp_path)
    state.record(f"{SRC}#source-3", {"Observation/a": "1"}, PATIENT, 0)
    state.record(f"{SRC}#source-4", {"Observation/b": "2"}, PATIENT, 0)
    assert state.changed(f"{SRC}#source-3", {"Observation/a": "1"}, PATIENT) == set()
    assert state.changed(f"{SRC}#source-4", {"Observation/b": "2"}, PATIENT) == set()


# ---- OpenTelemetry ------------------------------------------------------------------

from opentelemetry import trace as _otel_trace  # noqa: E402
from opentelemetry.sdk.metrics import MeterProvider as _MeterProvider  # noqa: E402
from opentelemetry.sdk.metrics.export import InMemoryMetricReader  # noqa: E402
from opentelemetry.sdk.trace import TracerProvider as _TracerProvider  # noqa: E402
from opentelemetry.sdk.trace.export import SimpleSpanProcessor  # noqa: E402
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (  # noqa: E402
    InMemorySpanExporter,
)

from phr_sync import telemetry  # noqa: E402

_SPANS = InMemorySpanExporter()
_provider = _TracerProvider()
_provider.add_span_processor(SimpleSpanProcessor(_SPANS))
_otel_trace.set_tracer_provider(_provider)  # once per process; telemetry.tracer proxies to it


def _one_pass_spans(tmp_path: Path, fake: FakeServices) -> list:
    from phr_sync.sync import one_pass

    _SPANS.clear()
    cfg = Config.from_env(
        {
            **_URLS,
            "PHR_SYNC_YOURPHR_USERNAME": "me",
            "PHR_SYNC_YOURPHR_PASSWORD": "pw",
            "PHR_SYNC_HA_API_TOKEN": "ha_pat_test",
            "PHR_SYNC_HA_PATIENT_ID": PATIENT,
        }
    )
    import phr_sync.sync as sync_mod

    real_y, real_h = sync_mod.YourPHR, sync_mod.HealthAssistant
    sync_mod.YourPHR = lambda url: real_y(url, transport=httpx.MockTransport(fake.yourphr))
    sync_mod.HealthAssistant = lambda url, **kw: real_h(
        url, transport=httpx.MockTransport(fake.ha), **kw
    )
    try:
        one_pass(cfg, Metrics(), State(tmp_path))
    finally:
        sync_mod.YourPHR, sync_mod.HealthAssistant = real_y, real_h
    return _SPANS.get_finished_spans()


def test_a_pass_is_one_trace_of_named_steps(tmp_path: Path) -> None:
    spans = _one_pass_spans(tmp_path, FakeServices(_export()))
    names = {s.name for s in spans}
    assert {
        "phr-sync pass",
        "yourphr sign-in",
        "yourphr sources",
        "phr-sync source",
        "yourphr export",
        "transform",
        "health-assistant import",
        "clinical events",
    } <= names
    assert len({s.context.trace_id for s in spans}) == 1
    root = next(s for s in spans if s.name == "phr-sync pass")
    assert root.parent is None
    assert root.attributes["phr_sync.ok"] is True
    source = next(s for s in spans if s.name == "phr-sync source")
    assert source.attributes["phr_sync.source.id"] == "source-1"


def test_failures_mark_their_spans_and_spans_carry_no_record_content(tmp_path: Path) -> None:
    fake = FakeServices(_export())
    fake.ha_reject = True
    spans = _one_pass_spans(tmp_path, fake)
    by = {s.name: s for s in spans}
    from opentelemetry.trace import StatusCode

    assert by["health-assistant import"].status.status_code == StatusCode.ERROR
    assert by["phr-sync source"].status.status_code == StatusCode.ERROR
    assert by["phr-sync pass"].status.status_code == StatusCode.ERROR
    blob = json.dumps([dict(s.attributes or {}) for s in spans])
    for resource in _export():
        for value in (resource.get("valueString"), (resource.get("code") or {}).get("text")):
            assert not value or value not in blob


def test_metrics_export_with_prometheus_friendly_names() -> None:
    reader = InMemoryMetricReader()
    metrics = Metrics()
    metrics.inc("phr_sync_runs_total", result="ok")
    metrics.set("phr_sync_last_success_timestamp_seconds", 123.0)
    telemetry.register(_MeterProvider(metric_readers=[reader]).get_meter("t"), metrics)
    data = reader.get_metrics_data()
    exported = {
        m.name: m for rm in data.resource_metrics for sm in rm.scope_metrics for m in sm.metrics
    }
    # A counter is exported without `_total` (the gateway adds it back) and is monotonic.
    runs = exported["phr_sync_runs"]
    assert runs.data.is_monotonic
    point = runs.data.data_points[0]
    assert point.value == 1
    assert dict(point.attributes) == {"result": "ok"}
    assert exported["phr_sync_last_success_timestamp_seconds"].data.data_points[0].value == 123.0
    assert all(not m.unit for m in exported.values())  # unit "1" would add `_ratio`


def test_log_lines_carry_the_trace_id(capsys: pytest.CaptureFixture[str]) -> None:
    import logging

    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    root = logging.getLogger()
    root.addHandler(handler)
    try:
        telemetry._stamp_logs()
        with telemetry.span("t") as current:
            logging.getLogger("phr_sync").warning("hello")
            trace_id = f"{current.get_span_context().trace_id:032x}"
        logging.getLogger("phr_sync").warning("outside")
    finally:
        root.removeHandler(handler)
    err = capsys.readouterr().err.splitlines()
    assert f"hello trace_id={trace_id}" in err
    assert "outside" in err


def test_a_refused_event_delete_does_not_fail_the_pass(tmp_path: Path) -> None:
    fake = FakeServices([_flu()])
    for n in range(3):
        fake.events[f"old{n}"] = {
            "id": f"old{n}",
            "event_metadata": {"source": SRC, "fhir": f"Immunization/x{n}"},
        }
    real = fake._events

    def refuse_delete(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            fake.event_writes.append(("DELETE", "", {}))
            return httpx.Response(403, json={"detail": "no"})
        return real(request)

    fake._events = refuse_delete  # type: ignore[method-assign]
    metrics = Metrics()
    assert _pass(fake, State(tmp_path), metrics)
    assert len([w for w in fake.event_writes if w[0] == "DELETE"]) == 1  # tried once
    assert metrics.get("phr_sync_retired_events_left", source="source-1") == 3
    assert len(fake.vaccinations) == 1


def test_missing_cvx_codes_are_added_to_the_catalog_once(tmp_path: Path) -> None:
    covid = _flu(
        id="i2",
        vaccineCode={
            "text": "COVID-19 vaccine",
            "coding": [
                {
                    "system": "http://hl7.org/fhir/sid/cvx",
                    "code": "208",
                    "display": "COVID-19, mRNA",
                }
            ],
        },
    )
    fake = FakeServices([_flu(), covid, {**covid, "id": "i3"}])
    assert _pass(fake, State(tmp_path), Metrics())
    added = [c for c in fake.catalog if c["id"] != "cat-flu"]
    assert [(c["code"], c["name"], c["coding_system"]) for c in added] == [
        ("208", "COVID-19, mRNA", "cvx")
    ]
    by_ext = {v["external_id"]: v for v in fake.vaccinations.values()}
    assert by_ext[stable_id(SRC, "Immunization", "i2")]["vaccine_catalog_id"] == added[0]["id"]
    assert by_ext[stable_id(SRC, "Immunization", "i1")]["vaccine_catalog_id"] == "cat-flu"

    # The entry exists now: a second pass adds nothing.
    assert _pass(fake, State(tmp_path), Metrics())
    assert len(fake.catalog) == 2


# --- documents YourPHR fetched (v3.28+, Binary in the export) -------------------

from phr_sync import documents  # noqa: E402

_PDF = b"%PDF-1.7\n% a synthetic file\n"


def _with_binaries() -> list[dict]:
    import base64

    return [
        {"resourceType": "Encounter", "id": "e1", "period": {"start": "2024-05-01"}},
        {
            "resourceType": "DocumentReference",
            "id": "d1",
            "type": {"text": "Discharge Summary"},
            "date": "2024-05-02T09:00:00Z",
            "context": {"encounter": [{"reference": "Encounter/e1"}]},
            "content": [
                {"attachment": {"contentType": "application/pdf", "url": f"{SRC}/Binary/b1"}}
            ],
        },
        {
            "resourceType": "DiagnosticReport",
            "id": "r1",
            "code": {"text": "CBC"},
            "presentedForm": [{"contentType": "application/pdf", "url": "Binary/b1"}],
        },
        {
            # A URL-only HTML note: YourPHR now holds its bytes too.
            "resourceType": "DocumentReference",
            "id": "d2",
            "type": {"text": "Progress Note"},
            "date": "2024-05-01T10:00:00Z",
            "context": {"encounter": [{"reference": "Encounter/e1"}]},
            "content": [{"attachment": {"contentType": "text/html", "url": "Binary/b2"}}],
        },
        {
            "resourceType": "Binary",
            "id": "b1",
            "contentType": "application/pdf",
            "data": base64.b64encode(_PDF).decode(),
        },
        {
            "resourceType": "Binary",
            "id": "b2",
            "contentType": "text/html",
            "data": _b64("<p>Doing well</p>"),
        },
        {
            "resourceType": "DocumentReference",
            "id": "d3",
            "content": [{"attachment": {"contentType": "image/png", "url": "Binary/not-fetched"}}],
        },
    ]


def test_binaries_are_inlined_without_touching_the_export() -> None:
    export = _with_binaries()
    out = documents.inline_binaries(export)
    assert not any(r["resourceType"] == "Binary" for r in out)
    assert "data" not in export[1]["content"][0]["attachment"]
    d1 = next(r for r in out if r["id"] == "d1")
    assert d1["content"][0]["attachment"]["data"] == export[4]["data"]
    assert documents.unreachable(out) == 1  # d3: YourPHR has no bytes for it


def test_fetched_documents_upload_once_linked_to_their_visit(tmp_path: Path) -> None:
    fake = FakeServices(_with_binaries())
    metrics = Metrics()
    assert _pass(fake, State(tmp_path), metrics)

    # One file, though a note and a report both point at it.
    assert len(fake.uploads) == 1
    up = fake.uploads[0]
    key = stable_id(SRC, "Binary", "b1")
    assert up["file"] == _PDF
    assert up["filename"] == f"2024-05-02 Discharge Summary [phr-{key}].pdf"
    assert up["patient_id"] == PATIENT
    assert up["examination_id"] == stable_id(SRC, "Encounter", "e1")
    assert up["include_in_extraction"] == "false"
    assert metrics.get("phr_sync_documents", source="source-1") == 1
    assert metrics.get("phr_sync_attachments_unreachable", source="source-1") == 1

    # The URL-only HTML note now reads as a visit note.
    enc = next(
        e["resource"]
        for b in fake.imports
        for e in b["entry"]
        if e["resource"]["resourceType"] == "Encounter"
    )
    assert "Doing well" in enc["reasonCode"][0]["text"]

    # Already there: nothing is uploaded again.
    fake.uploads.clear()
    assert _pass(fake, State(tmp_path), Metrics())
    assert fake.uploads == []


def test_a_refused_visit_link_falls_back_and_failures_do_not_fail_the_pass(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeServices(_with_binaries())
    fake.doc_refuse = lambda f: "examination_id" in f
    assert _pass(fake, State(tmp_path), Metrics())
    assert [("examination_id" in u) for u in fake.uploads] == [True, False]
    assert len(fake.documents) == 1

    fake2 = FakeServices(_with_binaries())
    fake2.doc_refuse = lambda f: True
    metrics = Metrics()
    assert _pass(fake2, State(tmp_path / "2"), metrics)
    assert metrics.get("phr_sync_documents_pending", source="source-1") == 1
    assert "secret" not in caplog.text
    assert "Discharge" not in caplog.text


def test_documents_are_paced_per_pass(tmp_path: Path) -> None:
    import base64

    pdfs = [
        {
            "resourceType": "DocumentReference",
            "id": f"d{i}",
            "content": [
                {
                    "attachment": {
                        "contentType": "application/pdf",
                        "data": base64.b64encode(_PDF).decode(),
                    }
                }
            ],
        }
        for i in range(30)
    ]
    fake = FakeServices(pdfs)
    # PHR_SYNC_DOCUMENTS_PER_PASS defaults to 25.
    assert _pass(fake, State(tmp_path), Metrics())
    assert len(fake.uploads) == 25
    assert _pass(fake, State(tmp_path), Metrics())
    assert len(fake.uploads) == 30
    assert len(documents.keys_in([d["filename"] for d in fake.documents])) == 30


def test_events_keep_codes_health_assistant_cannot_write_in_metadata() -> None:
    stats = extras.ExtrasStats()
    [event] = extras.to_events(
        [
            {
                "resourceType": "MedicationAdministration",
                "id": "m1",
                "status": "completed",
                "medicationCodeableConcept": {
                    "coding": [
                        {"system": "urn:oid:local", "code": "x"},
                        {
                            "system": "http://www.nlm.nih.gov/research/umls/rxnorm",
                            "code": "29046",
                            "display": "Lisinopril",
                        },
                    ]
                },
            }
        ],
        source_key=SRC,
        patient_id=PATIENT,
        stats=stats,
    )
    # RxNorm is registered, but Health Assistant v0.16.1 500s writing it (extras.py).
    assert (event["coding_system"], event["code"]) == (None, None)
    assert event["event_metadata"]["codes"] == ["rxnorm|29046"]


from phr_sync import visits  # noqa: E402
from phr_sync.transform import stable_id as _stable_id  # noqa: E402


def _visit_encounter(**over: object) -> dict:
    enc = {
        "resourceType": "Encounter",
        "id": "enc-1",
        "status": "finished",
        "subject": {"reference": "Patient/p1"},
        "period": {"start": "2024-05-02"},
        # As Cerner writes them: references to records the export does not carry, with names.
        "participant": [
            {"individual": {"reference": "Practitioner/pr-1", "display": "Smith MD, Jane"}},
            {"individual": {"reference": "Practitioner/pr-2", "display": "Physician"}},  # a role
            {"individual": {"reference": "RelatedPerson/rp-1", "display": "Mom"}},  # not a doctor
            {"individual": {"reference": "Practitioner/pr-1", "display": "Smith MD,  Jane"}},
        ],
        "location": [{"location": {"reference": "Location/loc-1", "display": "Cardiology Clinic"}}],
        "serviceProvider": {"reference": "Organization/org-1", "display": "General Health System"},
    }
    enc.update(over)
    return enc


def test_visit_plan_takes_doctors_and_facility_from_reference_names() -> None:
    [v] = visits.plan([_visit_encounter()], source_key=SRC)
    assert v.exam_id == _stable_id(SRC, "Encounter", "enc-1")
    assert v.doctors == [("pr-1", "Smith MD, Jane")]  # role display, RelatedPerson, repeat dropped
    assert (v.facility, v.parent, v.organization_id) == (
        "Cardiology Clinic",
        "General Health System",
        None,
    )


def test_visit_plan_prefers_exported_records_and_skips_visits_that_name_nobody() -> None:
    resources = [
        _visit_encounter(location=[]),
        {
            "resourceType": "Practitioner",
            "id": "pr-1",
            "name": [{"prefix": ["Dr."], "given": ["Jane"], "family": "Smith"}],
        },
        {"resourceType": "Organization", "id": "org-1", "name": "General Medical Center"},
        # athenahealth: bare references, nothing exported, so nothing to say.
        _visit_encounter(
            id="enc-2",
            participant=[{"individual": {"reference": "Practitioner/x"}}],
            location=[{"location": {"reference": "Location/y"}}],
            serviceProvider={"reference": "Organization/z"},
        ),
    ]
    [v] = visits.plan(resources, source_key=SRC)
    assert v.doctors == [("pr-1", "Dr. Jane Smith")]
    assert (v.facility, v.parent) == ("General Medical Center", "")
    assert v.organization_id == _stable_id(SRC, "Organization", "org-1")


def test_a_pass_fills_in_visit_doctors_and_facility_once_and_never_overrides(
    tmp_path: Path,
) -> None:
    exam_id = _stable_id(SRC, "Encounter", "enc-1")
    fake = FakeServices([_visit_encounter()])
    fake.exams[exam_id] = {"id": exam_id, "doctors": [], "organization": None}
    fake.doctors.append(
        {"id": "doc-own", "name": "SMITH md, jane"}
    )  # found by name, not duplicated
    metrics = Metrics()

    assert _pass(fake, State(tmp_path), metrics)
    assert [o["name"] for o in fake.orgs] == ["General Health System", "Cardiology Clinic"]
    assert fake.orgs[1]["part_of_id"] == fake.orgs[0]["id"]  # the clinic sits under its provider
    assert fake.exam_writes == [
        (exam_id, {"doctor_ids": ["doc-own"], "organization_id": fake.orgs[1]["id"]})
    ]
    assert metrics.get("phr_sync_visits_updated_total") == 1

    # Next pass: nothing to fill in. A doctor added by hand stays; a chosen facility wins.
    fake.exam_writes.clear()
    fake.exams[exam_id]["doctors"].append({"id": "doc-by-hand"})
    fake.exams[exam_id]["organization"] = {"id": "org-by-hand"}
    assert _pass(fake, State(tmp_path), metrics)
    assert fake.exam_writes == []
    assert len(fake.doctors) == 1
    assert len(fake.orgs) == 2


def test_a_visit_not_in_health_assistant_yet_is_left_for_the_next_pass(tmp_path: Path) -> None:
    fake = FakeServices([_visit_encounter()])
    assert _pass(fake, State(tmp_path), Metrics())
    assert fake.exam_writes == []
    assert fake.doctors == []
    assert fake.orgs == []


def test_events_name_their_doctors_labelled() -> None:
    procedure = {
        "resourceType": "Procedure",
        "id": "proc-1",
        "status": "completed",
        "code": {"text": "Echocardiogram"},
        "performer": [{"actor": {"reference": "Practitioner/pr-1", "display": "Smith MD, Jane"}}],
        "performedDateTime": "2024-05-02",
    }
    order = {
        "resourceType": "ServiceRequest",
        "id": "sr-1",
        "status": "active",
        "code": {"text": "Lipid panel"},
        "requester": {"reference": "Practitioner/pr-9"},
        "authoredOn": "2024-05-02",
    }
    named = {"resourceType": "Practitioner", "id": "pr-9", "name": [{"text": "Dr. Lee"}]}
    events = extras.to_events(
        [procedure, order, named], source_key=SRC, patient_id=PATIENT, stats=extras.ExtrasStats()
    )
    by_title = {e["title"]: e["description"] for e in events}
    proc = next(d for t, d in by_title.items() if "Echocardiogram" in t)
    sr = next(d for t, d in by_title.items() if "Lipid panel" in t)
    assert "Performed by: Smith MD, Jane" in proc
    assert proc.count("Smith MD, Jane") == 1  # labelled, not listed twice
    assert "Ordered by: Dr. Lee" in sr  # from the exported Practitioner


def _names(text: str, source_key: str = SRC) -> dict[str, str]:
    """A config file's mapping for one source."""
    return doctors.DoctorMap.parse(text).for_source(source_key)


_DOCTORS = """
# One table per person.
[[doctor]]
name = "Jane Smith, MD"
ids = ["a-100.Provider-7", "Practitioner/a-200.Provider-1"]
aliases = ["SMITH, JANE MD", "J.,Smith  Jane Smith MD"]

[[doctor]]
name = "Lee Park, PT"
ids = ["42"]
source = "fhir.example.org"     # a short id: only on that EHR's sources
"""


def test_config_file_maps_ids_and_aliases_case_and_spacing_aside() -> None:
    assert _names(_DOCTORS) == {
        "a-100.provider-7": "Jane Smith, MD",
        "a-200.provider-1": "Jane Smith, MD",
        "smith, jane md": "Jane Smith, MD",
        "j.,smith jane smith md": "Jane Smith, MD",
        "42": "Lee Park, PT",
    }
    # Scoped entries stay out of other sources.
    assert "42" not in _names(_DOCTORS, "https://other-ehr.example.net/fhir")
    assert doctors.DoctorMap.load(None).for_source(SRC) == {}


@pytest.mark.parametrize(
    ("text", "problem"),
    [
        ("[[doctor]]\nids = ['1']", "'name' is missing or empty"),
        ("[[doctor]]\nname = 'A'", "give at least one of 'ids' or 'aliases'"),
        ("[[doctor]]\nname = 'A'\nids = '1'", "'ids' must be a list of strings"),
        ("[[doctor]]\nname = 'A'\nid = ['1']", "unknown keys ['id']"),
        ("[[doctors]]\nname = 'A'", "unknown top-level keys ['doctors']"),
        (
            "[[doctor]]\nname = 'A'\nids = ['1']\n[[doctor]]\nname = 'B'\naliases = ['1']",
            "'1' is given to both 'A' and 'B'",
        ),
        ("name = ", "not valid TOML"),
    ],
)
def test_config_file_problems_are_named(text: str, problem: str) -> None:
    with pytest.raises(doctors.DoctorsFileError) as caught:
        doctors.DoctorMap.parse(text)
    assert any(problem in p for p in caught.value.problems), caught.value.problems


def test_config_reports_a_bad_or_missing_config_file(tmp_path: Path) -> None:
    bad = tmp_path / "config.toml"
    bad.write_text("[[doctor]]\nname = 'A'\n")
    cfg = Config.from_env({**_URLS, "PHR_SYNC_CONFIG_FILE": str(bad)})
    assert any(
        p.startswith("PHR_SYNC_CONFIG_FILE:") and "at least one of" in p for p in cfg.problems()
    )
    gone = Config.from_env({**_URLS, "PHR_SYNC_CONFIG_FILE": str(tmp_path / "nope.toml")})
    assert any(p.startswith("PHR_SYNC_CONFIG_FILE:") for p in gone.problems())


def _athena_export() -> list[dict]:
    """athenahealth as it really writes: visits reference Practitioner ids bare; only the
    CareTeam names anyone, and its PCP under a different (network) id."""
    bare = lambda pid: {"individual": {"reference": f"Practitioner/{pid}"}}  # noqa: E731
    return [
        *(
            _visit_encounter(
                id=f"enc-{n}", participant=[bare(pid)], location=[], serviceProvider={}
            )
            for n, pid in ((1, "a-9.Provider-1"), (2, "a-9.Provider-26"), (3, "a-9.Provider-5"))
        ),
        {
            "resourceType": "CareTeam",
            "id": "ct-1",
            "participant": [
                {"member": {"reference": "Practitioner/a-1.CP-7", "display": "PAT PRIMARY MD"}},
                {
                    "member": {
                        "reference": "Practitioner/a-9.Provider-26",
                        "display": "SAM HEALER, NP",
                    }
                },
            ],
        },
        {
            "resourceType": "Procedure",
            "id": "proc-1",
            "status": "completed",
            "code": {"text": "Wound care"},
            "performer": [{"actor": {"reference": "Practitioner/a-9.Provider-26"}}],
            "performedDateTime": "2024-05-02",
        },
    ]


def test_a_name_on_one_reference_names_that_id_on_bare_visits() -> None:
    plan = {v.exam_id: v.doctors for v in visits.plan(_athena_export(), source_key=SRC)}
    # Provider-26 is named on the CareTeam; Provider-1 and -5 nowhere, so not yet.
    assert plan == {_stable_id(SRC, "Encounter", "enc-2"): [("a-9.Provider-26", "SAM HEALER, NP")]}


def test_configured_names_fill_bare_ids_and_replace_written_names() -> None:
    names = _names(
        "[[doctor]]\nname = 'Pat Primary, MD'\nids = ['a-9.Provider-1']\n"
        "[[doctor]]\nname = 'Sam Healer, NP'\naliases = ['SAM HEALER, NP']\n"
    )
    plan = {
        v.exam_id: v.doctors
        for v in visits.plan(_athena_export(), source_key=SRC, doctor_names=names)
    }
    assert plan == {
        _stable_id(SRC, "Encounter", "enc-1"): [("a-9.Provider-1", "Pat Primary, MD")],
        _stable_id(SRC, "Encounter", "enc-2"): [("a-9.Provider-26", "Sam Healer, NP")],
    }
    # A configured id wins even over an exported Practitioner's own name.
    exported = {
        "resourceType": "Practitioner",
        "id": "a-9.Provider-1",
        "name": [{"text": "PRIMARY, PAT"}],
    }
    [v, *_] = visits.plan([*_athena_export(), exported], source_key=SRC, doctor_names=names)
    assert v.doctors == [("a-9.Provider-1", "Pat Primary, MD")]


def test_events_use_configured_and_learned_doctor_names() -> None:
    names = _names("[[doctor]]\nname = 'Sam Healer, NP'\naliases = ['SAM HEALER, NP']")
    events = extras.to_events(
        _athena_export(),
        source_key=SRC,
        patient_id=PATIENT,
        stats=extras.ExtrasStats(),
        doctor_names=names,
    )
    proc = next(e["description"] for e in events if "Wound care" in e["title"])
    assert "Performed by: Sam Healer, NP" in proc


def test_doctor_report_counts_named_and_unnamed_by_visits_then_records() -> None:
    resources = _athena_export()
    names = _names("[[doctor]]\nname = 'Pat Primary, MD'\nids = ['a-9.Provider-1']")
    named, unnamed = visits.doctor_report(resources, visits.Directory.of(resources, names))
    assert [(t.who, t.visits, t.records) for t in named] == [
        ("SAM HEALER, NP", 1, 3),  # its visit, the CareTeam and the procedure
        ("Pat Primary, MD", 1, 1),
        ("PAT PRIMARY MD", 0, 1),  # the CareTeam's network id
    ]
    assert [(t.who, t.visits, t.records) for t in unnamed] == [("a-9.Provider-5", 1, 1)]


def test_a_pass_logs_the_doctors_it_knows_and_the_ids_it_does_not(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    fake = FakeServices(_athena_export())
    caplog.set_level(logging.INFO, logger="phr_sync")
    assert _pass(fake, State(tmp_path), Metrics())
    lines = [r.getMessage() for r in caplog.records]
    named = (
        "2 doctors named: SAM HEALER, NP (1 visits, 3 records); "
        "PAT PRIMARY MD (0 visits, 1 records)"
    )
    unnamed = (
        "2 Practitioner ids with no name (add them to the config file): "
        "a-9.Provider-1 (1 visits, 1 records); a-9.Provider-5 (1 visits, 1 records)"
    )
    assert any(named in line for line in lines)
    assert any(unnamed in line for line in lines)


def test_events_carry_only_codes_health_assistant_can_write() -> None:
    def condition(rid: str, *codings: tuple[str, str]) -> dict:
        return {
            "resourceType": "Procedure",
            "id": rid,
            "status": "completed",
            "code": {
                "text": f"proc {rid}",
                "coding": [{"system": s, "code": c} for s, c in codings],
            },
            "performedDateTime": "2024-05-02",
        }

    icd, snomed, rx = (
        "http://hl7.org/fhir/sid/icd-10-cm",
        "http://snomed.info/sct",
        "http://www.nlm.nih.gov/research/umls/rxnorm",
    )
    events = extras.to_events(
        [
            condition("p1", (icd, "M54.2"), (snomed, "81680005")),
            condition("p2", (icd, "M54.2")),
            condition("p3", (rx, "123")),
        ],
        source_key=SRC,
        patient_id=PATIENT,
        stats=extras.ExtrasStats(),
    )
    by = {e["event_metadata"]["fhir"]: e for e in events}
    # SNOMED wins over the ICD-10-CM listed first; the ICD code is kept in the metadata.
    assert (by["Procedure/p1"]["coding_system"], by["Procedure/p1"]["code"]) == (
        "snomed",
        "81680005",
    )
    assert by["Procedure/p1"]["event_metadata"]["codes"] == ["icd10cm|M54.2", "snomed|81680005"]
    # Only systems Health Assistant cannot write: no coding (a 500 otherwise), codes kept.
    assert (by["Procedure/p2"]["coding_system"], by["Procedure/p2"]["code"]) == (None, None)
    assert by["Procedure/p2"]["event_metadata"]["codes"] == ["icd10cm|M54.2"]
    assert (by["Procedure/p3"]["coding_system"], by["Procedure/p3"]["code"]) == (None, None)


def test_appointments_become_dated_events_with_who_and_where() -> None:
    def appt(rid: str, status: str, start: str, service: str, **extra: object) -> dict:
        return {
            "resourceType": "Appointment",
            "id": rid,
            "status": status,
            "start": start,
            "serviceType": [{"text": service}],
            "description": service,
            "participant": [
                {"actor": {"reference": "Location/l1", "display": "Regional Clinic"}},
                {"actor": {"reference": "Practitioner/pr-1", "display": "SMITH, JANE MD"}},
                {"actor": {"reference": "Patient/p1", "display": "PATIENT, SYNTHETIC"}},
                {"actor": {"display": "EXAM ROOM 2"}},
            ],
            **extra,
        }

    events = extras.to_events(
        [
            appt("a1", "booked", "2027-06-01T13:00:00Z", "Office Visit", comment="Bring a list"),
            appt(
                "a2",
                "cancelled",
                "2027-01-15T10:00:00Z",
                "Surgery",
                cancelationReason={"text": "Patient request"},
            ),
        ],
        source_key=SRC,
        patient_id=PATIENT,
        stats=extras.ExtrasStats(),
        doctor_names=_names("[[doctor]]\nname = 'Jane Smith, MD'\naliases = ['SMITH, JANE MD']"),
    )
    by = {e["event_metadata"]["fhir"]: e for e in events}
    up = by["Appointment/a1"]
    assert up["title"] == "Appointment: Office Visit at Regional Clinic"
    assert (up["status"], up["onset_date"], up["resolved_date"]) == (
        "ACTIVE",
        "2027-06-01T13:00:00Z",
        None,
    )
    assert "With: Jane Smith, MD" in up["description"]
    assert "Comment: Bring a list" in up["description"]
    assert "PATIENT, SYNTHETIC" not in up["description"]
    assert "With: Jane Smith, MD\n" in up["description"]  # the room is no one
    gone = by["Appointment/a2"]
    assert gone["title"] == "Appointment: Surgery at Regional Clinic (cancelled)"
    assert gone["status"] == "RESOLVED"
    assert gone["description"].count("Patient request") == 1
    assert "Cancelled: Patient request" in gone["description"]


def test_an_appointment_the_patient_arrived_at_is_over() -> None:
    [event] = extras.to_events(
        [
            {
                "resourceType": "Appointment",
                "id": "a3",
                "status": "checked-in",
                "start": "2023-03-01T09:30:00Z",
                "serviceType": [{"text": "Ultrasound"}],
            }
        ],
        source_key=SRC,
        patient_id=PATIENT,
        stats=extras.ExtrasStats(),
    )
    assert event["status"] == "RESOLVED"


def test_a_pass_reads_the_config_file_and_a_broken_one_fails_it(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    exam_id = _stable_id(SRC, "Encounter", "enc-1")
    fake = FakeServices(_athena_export())
    fake.exams[exam_id] = {"id": exam_id, "doctors": [], "organization": None}
    mapping = tmp_path / "config.toml"
    mapping.write_text("[[doctor]]\nname = 'Pat Primary, MD'\nids = ['a-9.Provider-1']\n")
    state = tmp_path / "state"

    assert _pass(fake, State(state), Metrics(), config_file=mapping)
    assert [d["name"] for d in fake.doctors] == ["Pat Primary, MD"]

    # Edited between passes: read again. Broken: the pass stops before it signs in.
    mapping.write_text("[[doctor]]\nname = 'Pat Primary, MD'\n")
    caplog.set_level(logging.INFO, logger="phr_sync")
    again, metrics = State(state), Metrics()
    with pytest.raises(SyncError, match="config file"):
        _pass(fake, again, metrics, config_file=mapping)


def test_a_pass_renames_a_doctor_the_config_names_instead_of_adding_another(
    tmp_path: Path,
) -> None:
    exam_id = _stable_id(SRC, "Encounter", "enc-1")
    fake = FakeServices([_visit_encounter()])
    fake.exams[exam_id] = {"id": exam_id, "doctors": [{"id": "doc-1"}], "organization": None}
    fake.doctors.append({"id": "doc-1", "name": "Smith MD, Jane"})  # as the provider writes it
    mapping = tmp_path / "config.toml"
    mapping.write_text("[[doctor]]\nname = 'Jane Smith, MD'\naliases = ['Smith MD, Jane']\n")

    assert _pass(fake, State(tmp_path / "state"), Metrics(), config_file=mapping)
    assert fake.doctors == [{"id": "doc-1", "name": "Jane Smith, MD"}]
    assert fake.exams[exam_id]["doctors"] == [{"id": "doc-1"}]


def test_the_example_config_file_loads() -> None:
    example = Path(__file__).resolve().parents[1] / "examples/config.example.toml"
    mapping = doctors.DoctorMap.load(example)
    assert len(mapping) == 3
    assert mapping.for_source("https://fhir.example-ehr.com/r4")["4021"] == "Maria Garcia, PT"


def test_check_command_reports_problems_and_readiness(tmp_path: Path) -> None:
    from phr_sync.__main__ import main

    env = {
        **_URLS,
        "PHR_SYNC_YOURPHR_USERNAME": "me",
        "PHR_SYNC_YOURPHR_PASSWORD": "pw",
        "PHR_SYNC_HA_API_TOKEN": "ha_pat_test",
        "PHR_SYNC_HA_PATIENT_ID": PATIENT,
    }
    with pytest.MonkeyPatch.context() as mp:
        for k in list(os.environ):
            if k.startswith(("PHR_SYNC_", "YOURPHR_", "HA_")):
                mp.delenv(k)
        assert main(["check"]) == 2
        for k, v in env.items():
            mp.setenv(k, v)
        assert main(["check"]) == 0
        mp.setenv("PHR_SYNC_CONFIG_FILE", str(tmp_path / "missing.toml"))
        assert main(["check"]) == 2
