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


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (_status(200, b"<html>"), "not JSON"),
        (_status(200, [1]), "unexpected response shape"),
        (_status(200, {"status": "FAILED", "errors": ["a", "b"]}), r"status failed \(2 errors\)"),
    ],
)
def test_import_answers_that_are_not_a_result(response: Any, message: str) -> None:
    ha = _client(HealthAssistant, response)
    with pytest.raises(SyncError, match=message):
        ha.import_bundle("f", {})


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (_status(401, b"not json"), "HTTP 401"),
        (_status(200, b"<html>"), "not JSON"),
        (_status(200, ["a list"]), "not JSON"),
        (_status(200, {"token_type": "bearer"}), "no access token"),
    ],
)
def test_health_assistant_sign_in_answers(response: Any, message: str) -> None:
    ha = _client(HealthAssistant, response)
    with pytest.raises(SyncError, match=message):
        ha.sign_in("a@b", "pw")


def test_health_assistant_sends_a_host_override_only_when_given() -> None:
    seen: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers)
        return httpx.Response(200, json=[])

    _client(HealthAssistant, handler).doctors()
    _client(HealthAssistant, handler, host="health.example.test").doctors()
    assert seen[0]["host"] == "svc"
    assert "x-forwarded-proto" not in seen[0]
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
    assert b'name="examination_id"' in forms[0]
    assert b"exam-1" in forms[0]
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
    y = _client(YourPHR, response)
    with pytest.raises(SyncError, match=message):
        y.sign_in("u", "p")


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
    y = _client(YourPHR, response)
    with pytest.raises(SyncError, match=message):
        y.export("s1")


def test_yourphr_upload_failure() -> None:
    y = _client(YourPHR, _status(413))
    bundle = {"resourceType": "Bundle"}
    with pytest.raises(SyncError, match="YourPHR upload: HTTP 413"):
        y.upload("f.json", bundle)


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
    tokenless = _client(Fasten, _status(200, {"data": None}))
    with pytest.raises(SyncError, match="no token"):
        tokenless.sign_in("u", "p")
    assert _client(Fasten, _status(200, {"data": None})).resources("a") == []


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (httpx.Response(200, text="not json"), "response is not JSON"),
        (httpx.Response(200, json=[1]), "response is not JSON"),
        (httpx.Response(200, json={}), "no id in the response"),
    ],
)
def test_event_create_needs_the_new_id(response: httpx.Response, message: str) -> None:
    ha = HealthAssistant("http://ha", transport=httpx.MockTransport(lambda _: response))
    with pytest.raises(SyncError, match=message):
        ha.create_event({"title": "x"})


class _ResetOnce(httpx.BaseTransport):
    """Fails the first request with a reset connection, then answers 200."""

    def __init__(self, error: type[Exception]) -> None:
        self.error, self.calls = error, 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        if self.calls == 1:
            raise self.error("connection reset", request=request)
        return httpx.Response(200, json={"id": "x"})


@pytest.mark.parametrize("error", [httpx.ReadError, httpx.RemoteProtocolError])
def test_an_idempotent_call_on_a_dead_connection_is_sent_again(error: type[Exception]) -> None:
    inner = _ResetOnce(error)
    ha = HealthAssistant("http://ha", transport=inner)
    assert ha.vaccinations("p") == {"id": "x"}
    assert inner.calls == 2


def test_a_post_on_a_dead_connection_is_not_sent_again() -> None:
    inner = _ResetOnce(httpx.ReadError)
    ha = HealthAssistant("http://ha", transport=inner)
    with pytest.raises(httpx.ReadError):
        ha.create_event({"title": "x"})
    assert inner.calls == 1


def test_clients_close_their_transport() -> None:
    closed = []

    class Inner(httpx.BaseTransport):
        def handle_request(self, request: httpx.Request) -> httpx.Response:
            return httpx.Response(200)

        def close(self) -> None:
            closed.append(True)

    YourPHR("http://y", transport=Inner()).close()
    assert closed == [True]


def test_without_a_transport_the_clients_use_httpx_with_tls_as_asked() -> None:
    fasten = Fasten("https://fasten", verify=False)
    assert isinstance(fasten.http._transport.inner, httpx.HTTPTransport)  # type: ignore[attr-defined]
    fasten.close()
