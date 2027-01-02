"""HTTP clients for YourPHR, Health Assistant and (for the one-time import) Fasten.

Every error message carries status codes and paths only, never a response body:
bodies can contain medical records, and these messages end up in logs.
"""

from __future__ import annotations

import contextlib
import json
from typing import Any

import httpx

TIMEOUT = httpx.Timeout(30.0, read=300.0)

# Methods that may be sent twice with the same result.
_IDEMPOTENT = frozenset({"GET", "HEAD", "OPTIONS", "PUT", "DELETE"})


class _RetryStale(httpx.BaseTransport):
    """Sends an idempotent request once more when its connection dies under it.

    A server that fails after answering (Health Assistant 0.17.1 raises after some
    500s) closes the kept-alive connection, and the next request reused from the
    pool reads a reset. The pool drops that connection, so the second try opens a
    new one. A POST is not retried: it may already have been applied.
    """

    def __init__(self, inner: httpx.BaseTransport) -> None:
        self.inner = inner

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        try:
            return self.inner.handle_request(request)
        except (httpx.ReadError, httpx.RemoteProtocolError):
            if request.method not in _IDEMPOTENT:
                raise
            return self.inner.handle_request(request)

    def close(self) -> None:
        self.inner.close()


def _transport(transport: httpx.BaseTransport | None, verify: bool = True) -> _RetryStale:
    return _RetryStale(transport or httpx.HTTPTransport(verify=verify))


class SyncError(RuntimeError):
    """A failure worth logging and retrying on the next pass."""


def _fail(what: str, response: httpx.Response) -> SyncError:
    return SyncError(f"{what}: HTTP {response.status_code} from {response.request.url.path}")


def _data(what: str, response: httpx.Response) -> Any:
    if response.status_code >= 400:
        raise _fail(what, response)
    try:
        payload = response.json()
    except ValueError as exc:
        raise SyncError(f"{what}: response is not JSON") from exc
    if isinstance(payload, dict) and payload.get("success") is False:
        raise SyncError(f"{what}: the service answered success=false")
    return payload.get("data") if isinstance(payload, dict) else payload


class YourPHR:
    """YourPHR's own API, as the account that owns the records (records are per user)."""

    def __init__(self, base_url: str, *, transport: httpx.BaseTransport | None = None) -> None:
        self.http = httpx.Client(
            base_url=base_url, timeout=TIMEOUT, transport=_transport(transport)
        )

    def sign_in(self, username: str, password: str) -> None:
        # A session is at most 12 h, so the sync signs in on every pass. YourPHR
        # throttles after 5 failures in 15 minutes; one attempt per pass stays under it.
        r = self.http.post("/api/auth/signin", json={"username": username, "password": password})
        token = _data("YourPHR sign-in", r)
        if not isinstance(token, str) or not token:
            raise SyncError("YourPHR sign-in: no token in the response")
        self.http.headers["Authorization"] = f"Bearer {token}"

    def sources(self) -> list[dict[str, Any]]:
        data = _data("YourPHR sources", self.http.get("/api/secure/source"))
        return [s for s in data or [] if isinstance(s, dict) and s.get("id")]

    def export(self, source_id: str) -> dict[str, Any]:
        r = self.http.get(f"/api/secure/source/{source_id}/export")
        if r.status_code >= 400:
            raise _fail("YourPHR export", r)
        try:
            bundle = r.json()
        except ValueError as exc:
            raise SyncError("YourPHR export: response is not JSON") from exc
        if not isinstance(bundle, dict) or bundle.get("resourceType") != "Bundle":
            raise SyncError("YourPHR export: response is not a FHIR Bundle")
        return bundle

    def upload(self, filename: str, bundle: dict[str, Any]) -> None:
        body = json.dumps(bundle).encode()
        r = self.http.post(
            "/api/secure/source/manual",
            files={"file": (filename, body, "application/json")},
        )
        if r.status_code >= 400:
            raise _fail("YourPHR upload", r)

    def close(self) -> None:
        self.http.close()


class HealthAssistant:
    """Health Assistant's bundle import, as a signed-in user or with an API token.

    POST /import/fhir sits behind RoleChecker([MANAGER, ADMIN]) (still so in
    v0.18.2), which refuses every scoped credential ("Scoped credentials cannot
    satisfy a role gate") whatever its permissions, so an ha_pat_ token cannot
    import. Until upstream drops that gate, sign in as a Manager account
    (sign_in) instead.

    The backend only accepts the Host in its APP_URL (TrustedHostMiddleware). Calls
    made straight to the backend container (``base_url`` http://backend:8000, not the
    public URL) pass that host as ``host``: it is sent as the Host header, with
    ``X-Forwarded-Proto: https`` as a reverse proxy in front of it would. Calls to the
    public URL leave ``host`` empty and send neither.
    """

    def __init__(
        self,
        base_url: str,
        *,
        host: str = "",
        token: str = "",
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        headers = {"Host": host, "X-Forwarded-Proto": "https"} if host else {}
        self.http = httpx.Client(
            base_url=base_url,
            timeout=TIMEOUT,
            transport=_transport(transport),
            headers=headers,
        )
        if token:
            self.http.headers["Authorization"] = f"Bearer {token}"

    def sign_in(self, email: str, password: str) -> None:
        # OAuth2 password form (username = the account's email). The JSON body
        # carries a bearer access token for scripts; sign in on every pass so
        # its lifetime never matters.
        r = self.http.post("/api/v1/auth/login", data={"username": email, "password": password})
        if r.status_code >= 400:
            mfa = False
            with contextlib.suppress(ValueError):
                mfa = "mfa_required" in json.dumps(r.json())
            if mfa:
                raise SyncError(
                    "Health Assistant sign-in: the account requires MFA; use an account without it"
                )
            raise _fail("Health Assistant sign-in", r)
        try:
            access = r.json().get("access_token")
        except (ValueError, AttributeError) as exc:
            raise SyncError("Health Assistant sign-in: response is not JSON") from exc
        if not access:
            raise SyncError("Health Assistant sign-in: no access token in the response")
        self.http.headers["Authorization"] = f"Bearer {access}"

    def import_bundle(self, filename: str, bundle: dict[str, Any]) -> dict[str, Any]:
        body = json.dumps(bundle).encode()
        r = self.http.post(
            "/api/v1/import/fhir",
            files={"file": (filename, body, "application/json")},
        )
        if r.status_code >= 400:
            raise _fail("Health Assistant import", r)
        try:
            result = r.json()
        except ValueError as exc:
            raise SyncError("Health Assistant import: response is not JSON") from exc
        if not isinstance(result, dict):
            raise SyncError("Health Assistant import: unexpected response shape")
        if str(result.get("status", "")).lower() == "failed":
            raise SyncError(
                f"Health Assistant import: status failed ({len(result.get('errors') or [])} errors)"
            )
        return result

    def events(self, patient_id: str) -> list[dict[str, Any]]:
        """Every clinical event of the patient (Conditions land here too)."""
        out: list[dict[str, Any]] = []
        while True:
            page = _events_page(self, patient_id, len(out))
            out.extend(page)
            if len(page) < 200:
                return out

    def create_event(self, event: dict[str, Any]) -> str:
        """Creates the event; returns its id."""
        r = self.http.post("/api/v1/clinical-events", json=event)
        if r.status_code >= 400:
            raise _fail("Health Assistant event create", r)
        try:
            event_id = r.json().get("id")
        except (ValueError, AttributeError) as exc:
            raise SyncError("Health Assistant event create: response is not JSON") from exc
        if not event_id:
            raise SyncError("Health Assistant event create: no id in the response")
        return str(event_id)

    def update_event(self, event_id: str, fields: dict[str, Any]) -> None:
        r = self.http.put(f"/api/v1/clinical-events/{event_id}", json=fields)
        if r.status_code >= 400:
            raise _fail("Health Assistant event update", r)

    def delete_event(self, event_id: str) -> None:
        r = self.http.delete(f"/api/v1/clinical-events/{event_id}")
        if r.status_code >= 400 and r.status_code != 404:
            raise _fail("Health Assistant event delete", r)

    def biomarkers(self) -> list[dict[str, Any]]:
        """Every biomarker the account sees (the household's and the built-in ones)."""
        rows = _data("Health Assistant biomarkers", self.http.get("/api/v1/biomarkers/"))
        return [b for b in rows if isinstance(b, dict)] if isinstance(rows, list) else []

    def create_biomarker(self, entry: dict[str, Any]) -> None:
        r = self.http.post("/api/v1/biomarkers/", json=entry)
        if r.status_code >= 400:
            raise _fail("Health Assistant biomarker create", r)

    def vaccine_catalog(self) -> list[dict[str, Any]]:
        r = self.http.get("/api/v1/vaccines/catalog")
        if r.status_code >= 400:
            raise _fail("Health Assistant vaccine catalog", r)
        return r.json()

    def create_vaccine(self, entry: dict[str, Any]) -> dict[str, Any]:
        r = self.http.post("/api/v1/vaccines/catalog", json=entry)
        if r.status_code >= 400:
            raise _fail("Health Assistant vaccine catalog create", r)
        return r.json()

    def vaccinations(self, patient_id: str) -> list[dict[str, Any]]:
        r = self.http.get(f"/api/v1/vaccines/patient/{patient_id}")
        if r.status_code >= 400:
            raise _fail("Health Assistant vaccinations", r)
        return r.json()

    def create_vaccination(self, patient_id: str, body: dict[str, Any]) -> None:
        r = self.http.post(f"/api/v1/vaccines/patient/{patient_id}", json=body)
        if r.status_code >= 400:
            raise _fail("Health Assistant vaccination create", r)

    def update_vaccination(self, vaccination_id: str, body: dict[str, Any]) -> None:
        r = self.http.put(f"/api/v1/vaccines/{vaccination_id}", json=body)
        if r.status_code >= 400:
            raise _fail("Health Assistant vaccination update", r)

    def medications(self, patient_id: str) -> list[dict[str, Any]]:
        """Every medication row of the patient (id = phr-sync's stable id for synced ones)."""
        r = self.http.get(f"/api/v1/medications/patient/{patient_id}")
        if r.status_code >= 400:
            raise _fail("Health Assistant medications", r)
        data = r.json()
        return [m for m in data if isinstance(m, dict)] if isinstance(data, list) else []

    def examinations(self, patient_id: str) -> list[dict[str, Any]]:
        """Every visit of the patient, with its doctors and organization (visits.py)."""
        out: list[dict[str, Any]] = []
        while True:
            r = self.http.get(
                "/api/v1/examinations",
                params={"patient_id": patient_id, "limit": 200, "offset": len(out)},
            )
            if r.status_code >= 400:
                raise _fail("Health Assistant examinations", r)
            page = r.json()
            page = [e for e in page if isinstance(e, dict)] if isinstance(page, list) else []
            out.extend(page)
            if len(page) < 200:
                return out

    def update_examination(self, exam_id: str, fields: dict[str, Any]) -> None:
        # Only the fields given change (ExaminationUpdate, exclude_unset).
        r = self.http.put(f"/api/v1/examinations/{exam_id}", json=fields)
        if r.status_code >= 400:
            raise _fail("Health Assistant visit update", r)

    def doctors(self) -> list[dict[str, Any]]:
        """The account's doctors (tenant-wide), for finding one by name."""
        r = self.http.get("/api/v1/doctors")
        if r.status_code >= 400:
            raise _fail("Health Assistant doctors", r)
        data = r.json()
        return [d for d in data if isinstance(d, dict)] if isinstance(data, list) else []

    def create_doctor(self, body: dict[str, Any]) -> dict[str, Any]:
        r = self.http.post("/api/v1/doctors", json=body)
        if r.status_code >= 400:
            raise _fail("Health Assistant doctor create", r)
        return r.json()

    def update_doctor(self, doctor_id: str, fields: dict[str, Any]) -> None:
        r = self.http.put(f"/api/v1/doctors/{doctor_id}", json=fields)
        if r.status_code >= 400:
            raise _fail("Health Assistant doctor update", r)

    def delete_doctor(self, doctor_id: str) -> None:
        r = self.http.delete(f"/api/v1/doctors/{doctor_id}")
        if r.status_code >= 400 and r.status_code != 404:
            raise _fail("Health Assistant doctor delete", r)

    def organizations(self) -> list[dict[str, Any]]:
        """The account's organizations (facilities), tenant-wide."""
        r = self.http.get("/api/v1/organizations")
        if r.status_code >= 400:
            raise _fail("Health Assistant organizations", r)
        data = r.json()
        return [o for o in data if isinstance(o, dict)] if isinstance(data, list) else []

    def create_organization(self, body: dict[str, Any]) -> dict[str, Any]:
        # Admin or Manager only (RoleChecker): phr-sync signs in as a Manager.
        r = self.http.post("/api/v1/organizations", json=body)
        if r.status_code >= 400:
            raise _fail("Health Assistant organization create", r)
        return r.json()

    def document_names(self) -> list[str]:
        """The filename of every document this account can see (tenant-wide for a
        Manager). GET /documents has no patient filter, so phr-sync matches its own
        by the id in the name."""
        out: list[str] = []
        while True:
            r = self.http.get("/api/v1/documents", params={"limit": 200, "offset": len(out)})
            if r.status_code >= 400:
                raise _fail("Health Assistant documents", r)
            page = r.json()
            page = page if isinstance(page, list) else (page.get("items") or [])
            out.extend(str(d.get("filename") or "") for d in page if isinstance(d, dict))
            if len(page) < 200:
                return out

    def upload_document(
        self,
        *,
        patient_id: str,
        filename: str,
        content_type: str,
        body: bytes,
        examination_id: str | None,
        extract: bool,
    ) -> None:
        form = {"patient_id": patient_id, "include_in_extraction": str(extract).lower()}
        if examination_id:
            form["examination_id"] = examination_id
        r = self.http.post(
            "/api/v1/documents",
            data=form,
            files={"file": (filename, body, content_type)},
        )
        if r.status_code >= 400:
            raise _fail("Health Assistant document upload", r)

    def close(self) -> None:
        self.http.close()


def _events_page(ha: HealthAssistant, patient_id: str, offset: int) -> list[dict[str, Any]]:
    r = ha.http.get(
        "/api/v1/clinical-events",
        params={"patient_id": patient_id, "limit": 200, "offset": offset},
    )
    if r.status_code >= 400:
        raise _fail("Health Assistant events", r)
    data = r.json()
    return data if isinstance(data, list) else (data.get("items") or [])


class Fasten:
    """Fasten OnPrem's API, read-only, for the one-time move into YourPHR."""

    def __init__(
        self,
        base_url: str,
        *,
        verify: bool = True,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.http = httpx.Client(
            base_url=base_url, timeout=TIMEOUT, transport=_transport(transport, verify)
        )

    def use_token(self, token: str) -> None:
        self.http.headers["Authorization"] = f"Bearer {token}"

    def sign_in(self, username: str, password: str) -> None:
        r = self.http.post("/api/auth/signin", json={"username": username, "password": password})
        token = _data("Fasten sign-in", r)
        if not isinstance(token, str) or not token:
            raise SyncError("Fasten sign-in: no token in the response")
        self.use_token(token)

    def sources(self) -> list[dict[str, Any]]:
        data = _data("Fasten sources", self.http.get("/api/secure/source"))
        return [s for s in data or [] if isinstance(s, dict) and s.get("id")]

    def resources(self, source_id: str) -> list[dict[str, Any]]:
        """Every resource of one source. Without sourceResourceType or page, Fasten
        returns all of them from every table in one response."""
        data = _data(
            "Fasten resources",
            self.http.get("/api/secure/resource/fhir", params={"sourceID": source_id}),
        )
        out = []
        for row in data or []:
            raw = row.get("resource_raw") if isinstance(row, dict) else None
            if isinstance(raw, str):
                try:
                    raw = json.loads(raw)
                except ValueError:
                    continue
            if isinstance(raw, dict) and raw.get("resourceType"):
                out.append(raw)
        return out

    def close(self) -> None:
        self.http.close()
