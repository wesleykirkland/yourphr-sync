"""The HTTP clients: every call's error and response-shape handling.

Errors must name the status and path only (bodies can hold medical records).
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from phr_sync.clients import Fasten, HealthAssistant, SyncError, YourPHR

SECRET = "Jane Doe's diagnosis"


def _client(cls: type, handler: Callable[[httpx.Request], httpx.Response], **kw: Any) -> Any:
    return cls("http://svc", transport=httpx.MockTransport(handler), **kw)


def _status(code: int, body: Any = None) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        if isinstance(body, bytes):
            return httpx.Response(code, content=body)
        return httpx.Response(code, json={"detail": SECRET} if body is None else body)

    return handler


# Every Health Assistant call, and what to call it with.
HA_CALLS: list[tuple[str, Callable[[HealthAssistant], Any]]] = [
    ("import", lambda ha: ha.import_bundle("f.json", {"resourceType": "Bundle"})),
    ("events", lambda ha: ha.events("p")),
    ("event create", lambda ha: ha.create_event({})),
    ("event update", lambda ha: ha.update_event("e", {})),
    ("event delete", lambda ha: ha.delete_event("e")),
    ("vaccine catalog", lambda ha: ha.vaccine_catalog()),
    ("vaccine catalog create", lambda ha: ha.create_vaccine({})),
    ("vaccinations", lambda ha: ha.vaccinations("p")),
    ("vaccination create", lambda ha: ha.create_vaccination("p", {})),
    ("vaccination update", lambda ha: ha.update_vaccination("v", {})),
    ("medications", lambda ha: ha.medications("p")),
    ("examinations", lambda ha: ha.examinations("p")),
    ("visit update", lambda ha: ha.update_examination("x", {})),
    ("doctors", lambda ha: ha.doctors()),
    ("doctor create", lambda ha: ha.create_doctor({})),
    ("organizations", lambda ha: ha.organizations()),
    ("organization create", lambda ha: ha.create_organization({})),
    ("documents", lambda ha: ha.document_names()),
    (
        "document upload",
        lambda ha: ha.upload_document(
            patient_id="p",
            filename="f.pdf",
            content_type="application/pdf",
            body=b"%PDF",
            examination_id=None,
            extract=False,
        ),
    ),
]


@pytest.mark.parametrize(("what", "call"), HA_CALLS, ids=[w for w, _ in HA_CALLS])
def test_every_health_assistant_call_fails_with_status_and_path_only(
    what: str, call: Callable[[HealthAssistant], Any]
) -> None:
    ha = _client(HealthAssistant, _status(500))
    with pytest.raises(SyncError) as caught:
        call(ha)
    message = str(caught.value)
    assert f"Health Assistant {what}: HTTP 500 from /api/v1/" in message
    assert SECRET not in message


def test_a_missing_event_is_already_deleted() -> None:
    _client(HealthAssistant, _status(404)).delete_event("gone")


def test_list_calls_drop_rows_that_are_not_objects_and_odd_shapes() -> None:
    ha = _client(HealthAssistant, _status(200, [{"id": "a"}, "junk", 3]))
    assert ha.medications("p") == [{"id": "a"}]
    assert ha.doctors() == [{"id": "a"}]
    assert ha.organizations() == [{"id": "a"}]
    assert ha.examinations("p") == [{"id": "a"}]
    odd = _client(HealthAssistant, _status(200, {"unexpected": True}))
    assert odd.medications("p") == []
    assert odd.doctors() == []
    assert odd.organizations() == []
    assert odd.examinations("p") == []


def test_paged_calls_read_every_page() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params["offset"])
        size = 200 if offset < 400 else 3
        path = request.url.path
        if path == "/api/v1/documents":
            rows = [{"filename": f"f{offset + i}"} for i in range(size)]
            return httpx.Response(200, json={"items": rows} if offset else rows)
        rows = [{"id": f"r{offset + i}"} for i in range(size)]
        return httpx.Response(200, json={"items": rows} if offset == 200 else rows)

    ha = _client(HealthAssistant, handler)
    assert len(ha.events("p")) == 403
    assert len(ha.examinations("p")) == 200  # a non-list page reads as empty, and ends it
    assert len(ha.document_names()) == 403


def test_import_answers_that_are_not_a_result() -> None:
    with pytest.raises(SyncError, match="not JSON"):
        _client(HealthAssistant, _status(200, b"<html>")).import_bundle("f", {})
    with pytest.raises(SyncError, match="unexpected response shape"):
        _client(HealthAssistant, _status(200, [1])).import_bundle("f", {})
    with pytest.raises(SyncError, match=r"status failed \(2 errors\)"):
        _client(
            HealthAssistant, _status(200, {"status": "FAILED", "errors": ["a", "b"]})
        ).import_bundle("f", {})


def test_health_assistant_sign_in_answers() -> None:
    with pytest.raises(SyncError, match="HTTP 401"):
        _client(HealthAssistant, _status(401, b"not json")).sign_in("a@b", "pw")
    with pytest.raises(SyncError, match="not JSON"):
        _client(HealthAssistant, _status(200, b"<html>")).sign_in("a@b", "pw")
    with pytest.raises(SyncError, match="not JSON"):
        _client(HealthAssistant, _status(200, ["a list"])).sign_in("a@b", "pw")
    with pytest.raises(SyncError, match="no access token"):
        _client(HealthAssistant, _status(200, {"token_type": "bearer"})).sign_in("a@b", "pw")


def test_health_assistant_sends_a_host_override_only_when_given() -> None:
    seen: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers)
        return httpx.Response(200, json=[])

    _client(HealthAssistant, handler).doctors()
    _client(HealthAssistant, handler, host="health.example.test").doctors()
    assert seen[0]["host"] == "svc" and "x-forwarded-proto" not in seen[0]
    assert seen[1]["host"] == "health.example.test"
    assert seen[1]["x-forwarded-proto"] == "https"


def test_document_upload_sends_the_visit_when_there_is_one() -> None:
    forms: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        forms.append(request.content)
        return httpx.Response(200, json={})

    ha = _client(HealthAssistant, handler)
    for exam in ("exam-1", None):
        ha.upload_document(
            patient_id="p",
            filename="f.pdf",
            content_type="application/pdf",
            body=b"%PDF",
            examination_id=exam,
            extract=True,
        )
    assert b'name="examination_id"' in forms[0] and b"exam-1" in forms[0]
    assert b'name="examination_id"' not in forms[1]
    assert b"true" in forms[0]


# ---- YourPHR and Fasten ----------------------------------------------------------


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (_status(503), "YourPHR sign-in: HTTP 503 from /api/auth/signin"),
        (_status(200, b"<html>"), "YourPHR sign-in: response is not JSON"),
        (_status(200, {"success": False}), "the service answered success=false"),
        (_status(200, {"success": True, "data": ""}), "no token in the response"),
        (_status(200, {"success": True, "data": {"token": "x"}}), "no token in the response"),
    ],
)
def test_yourphr_sign_in_failures(response: Any, message: str) -> None:
    with pytest.raises(SyncError, match=message):
        _client(YourPHR, response).sign_in("u", "p")


def test_yourphr_sources_skip_rows_without_an_id() -> None:
    y = _client(YourPHR, _status(200, {"data": [{"id": "s1"}, {"name": "x"}, "junk"]}))
    assert y.sources() == [{"id": "s1"}]
    assert _client(YourPHR, _status(200, {"data": None})).sources() == []
    assert _client(YourPHR, _status(200, [{"id": "s2"}])).sources() == [{"id": "s2"}]


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (_status(500), "YourPHR export: HTTP 500"),
        (_status(200, b"<html>"), "not JSON"),
        (_status(200, {"resourceType": "Patient"}), "not a FHIR Bundle"),
        (_status(200, [1]), "not a FHIR Bundle"),
    ],
)
def test_yourphr_export_failures(response: Any, message: str) -> None:
    with pytest.raises(SyncError, match=message):
        _client(YourPHR, response).export("s1")


def test_yourphr_upload_failure() -> None:
    with pytest.raises(SyncError, match="YourPHR upload: HTTP 413"):
        _client(YourPHR, _status(413)).upload("f.json", {"resourceType": "Bundle"})


def test_fasten_sign_in_and_resources() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/auth/signin":
            return httpx.Response(200, json={"success": True, "data": "ftok"})
        assert request.headers["authorization"] == "Bearer ftok"
        if request.url.path == "/api/secure/source":
            return httpx.Response(200, json={"data": [{"id": "a"}, {}]})
        return httpx.Response(
            200,
            json={
                "data": [
                    {"resource_raw": json.dumps({"resourceType": "Observation", "id": "o1"})},
                    {"resource_raw": {"resourceType": "Condition", "id": "c1"}},
                    {"resource_raw": "{not json"},
                    {"resource_raw": {"id": "no type"}},
                    "junk",
                ]
            },
        )

    f = _client(Fasten, handler)
    f.sign_in("u", "p")
    assert f.sources() == [{"id": "a"}]
    assert [r["id"] for r in f.resources("a")] == ["o1", "c1"]
    f.close()
    with pytest.raises(SyncError, match="no token"):
        _client(Fasten, _status(200, {"data": None})).sign_in("u", "p")
    assert _client(Fasten, _status(200, {"data": None})).resources("a") == []
