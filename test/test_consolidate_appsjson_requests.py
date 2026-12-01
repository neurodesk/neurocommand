from email.message import Message
from http.client import RemoteDisconnected
from pathlib import Path
from urllib.error import HTTPError, URLError
import io
import json

import pytest

from test.support.scripts import load_script

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / ".github" / "workflows" / "scripts" / "consolidate_appsjson_queue.py"

queue = load_script("consolidate_appsjson_queue_requests", SCRIPT)


class _Response:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8") if payload is not None else b""

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _http_error(code, body=b"{}", headers=None):
    hdrs = Message()
    for key, value in (headers or {}).items():
        hdrs[key] = value
    return HTTPError(
        url="https://api.example.invalid/repos/o/r/pulls",
        code=code,
        msg="error",
        hdrs=hdrs,
        fp=io.BytesIO(body),
    )


def test_github_request_retries_remote_disconnected_on_get(monkeypatch):
    timeouts = []
    sleeps = []

    def fake_urlopen(req, timeout=None):
        timeouts.append(timeout)
        if len(timeouts) < 3:
            raise RemoteDisconnected("Remote end closed connection without response")
        return _Response([{"filename": "neurodesk/apps.json"}])

    monkeypatch.setattr(queue, "urlopen", fake_urlopen)
    monkeypatch.setattr(queue.time, "sleep", sleeps.append)

    result = queue.github_request(
        "GET",
        "https://api.example.invalid",
        "/repos/neurodesk/neurocommand/pulls/1126/files",
        "token",
        attempts=4,
        retry_delay_seconds=1.5,
        timeout_seconds=12.0,
    )

    assert result == [{"filename": "neurodesk/apps.json"}]
    assert timeouts == [12.0, 12.0, 12.0]
    assert sleeps == [1.5, 3.0]


@pytest.mark.parametrize(
    "error_factory",
    [
        lambda: URLError("temporary DNS failure"),
        lambda: TimeoutError("timed out"),
        lambda: _http_error(502, b"bad gateway"),
        lambda: _http_error(503, b"service unavailable"),
    ],
)
def test_github_request_retries_transient_errors_on_idempotent_methods(
    monkeypatch, error_factory
):
    calls = 0
    sleeps = []

    def fake_urlopen(req, timeout=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise error_factory()
        return _Response({"ok": True})

    monkeypatch.setattr(queue, "urlopen", fake_urlopen)
    monkeypatch.setattr(queue.time, "sleep", sleeps.append)

    result = queue.github_request(
        "PATCH",
        "https://api.example.invalid",
        "/repos/neurodesk/neurocommand/pulls/1",
        "token",
        payload={"state": "closed"},
        attempts=3,
        retry_delay_seconds=1.0,
    )

    assert result == {"ok": True}
    assert calls == 2
    assert sleeps == [1.0]


def test_github_request_respects_capped_retry_after_header(monkeypatch):
    sleeps = []
    errors = [
        _http_error(429, b"rate limited", headers={"Retry-After": "5"}),
        _http_error(503, b"busy", headers={"Retry-After": "999"}),
    ]

    def fake_urlopen(req, timeout=None):
        if errors:
            raise errors.pop(0)
        return _Response({"ok": True})

    monkeypatch.setattr(queue, "urlopen", fake_urlopen)
    monkeypatch.setattr(queue.time, "sleep", sleeps.append)

    result = queue.github_request(
        "GET",
        "https://api.example.invalid",
        "/repos/neurodesk/neurocommand/pulls",
        "token",
        attempts=3,
        retry_delay_seconds=1.0,
    )

    assert result == {"ok": True}
    assert sleeps == [5.0, queue.GITHUB_REQUEST_MAX_RETRY_DELAY_SECONDS]


def test_github_request_raises_after_exhausting_retries(monkeypatch):
    calls = 0
    sleeps = []

    def fake_urlopen(req, timeout=None):
        nonlocal calls
        calls += 1
        raise RemoteDisconnected("Remote end closed connection without response")

    monkeypatch.setattr(queue, "urlopen", fake_urlopen)
    monkeypatch.setattr(queue.time, "sleep", sleeps.append)

    with pytest.raises(RemoteDisconnected):
        queue.github_request(
            "GET",
            "https://api.example.invalid",
            "/repos/neurodesk/neurocommand/pulls",
            "token",
            attempts=3,
            retry_delay_seconds=1.0,
        )

    assert calls == 3
    assert sleeps == [1.0, 2.0]


def test_github_request_does_not_retry_client_errors_and_preserves_body(monkeypatch):
    calls = 0
    sleeps = []

    def fake_urlopen(req, timeout=None):
        nonlocal calls
        calls += 1
        raise _http_error(403, b'{"message": "forbidden"}')

    monkeypatch.setattr(queue, "urlopen", fake_urlopen)
    monkeypatch.setattr(queue.time, "sleep", sleeps.append)

    with pytest.raises(HTTPError) as exc_info:
        queue.github_request(
            "GET",
            "https://api.example.invalid",
            "/repos/neurodesk/neurocommand/pulls",
            "token",
            attempts=3,
        )

    assert exc_info.value.code == 403
    assert exc_info.value.read() == b'{"message": "forbidden"}'
    assert calls == 1
    assert sleeps == []


@pytest.mark.parametrize("method", ["POST", "PUT"])
def test_github_request_does_not_retry_non_idempotent_methods(monkeypatch, method):
    calls = 0
    sleeps = []

    def fake_urlopen(req, timeout=None):
        nonlocal calls
        calls += 1
        raise RemoteDisconnected("Remote end closed connection without response")

    monkeypatch.setattr(queue, "urlopen", fake_urlopen)
    monkeypatch.setattr(queue.time, "sleep", sleeps.append)

    with pytest.raises(RemoteDisconnected):
        queue.github_request(
            method,
            "https://api.example.invalid",
            "/repos/neurodesk/neurocommand/pulls",
            "token",
            payload={"title": "test"},
            attempts=3,
        )

    assert calls == 1
    assert sleeps == []


def test_merge_pull_request_reports_transient_transport_error_without_raising(
    monkeypatch,
):
    def fake_request(method, api_url, path, token, query=None, payload=None):
        raise RemoteDisconnected("Remote end closed connection without response")

    monkeypatch.setattr(queue, "github_request", fake_request)

    status = queue.merge_pull_request(
        api_url="https://api.example.invalid",
        repo="neurodesk/neurocommand",
        token="tok",
        pr_number=739,
        merge_method="squash",
    )

    assert status == "failed (Remote end closed connection without response)"
