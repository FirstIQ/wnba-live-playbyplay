"""
The REAL sheets.authorize(), over a scripted transport: what is retried.

WHY: the retry wrapper missed the transient failures Sheets really has.
- An HTML 502/503 from Google's front end: gspread 6 sets APIError.code to
  -1 when the body is not JSON, and _status_code() trusted .code, so the
  502 was never retried.
- A dropped connection or a read timeout from `requests` (what gspread
  sends through): only APIError was retried.
- No client timeout at all, so a hung read could stall the poll forever.

What must NOT change: a POST (values:append) is sent exactly once,
whatever fails, because Google can commit an append and still answer 5xx.

No network: gspread.authorize is replaced by a fake client whose
http_client.request plays a script. Tenacity's sleeps are recorded, not slept.

    pip install pytest && python -m pytest tests/ -q
"""

import google.auth.exceptions
import gspread
import pytest
import requests
import tenacity

import sheets

URL = "https://sheets.googleapis.com/v4/spreadsheets/test-sheet/values/A1"


class FakeResponse:
    def __init__(self, status_code, body=None, text=""):
        self.status_code = status_code
        self.ok = status_code < 400
        self._body = body
        self.text = text

    def json(self):
        if self._body is None:
            raise ValueError("Expecting value: line 1 column 1 (char 0)")
        return self._body


OK = FakeResponse(200, body={})


def html_error(status):
    """Google's front end answers some 5xx with an HTML page."""
    return gspread.exceptions.APIError(FakeResponse(
        status, text=f"<!DOCTYPE html><html><body>Error {status} (Server Error)</body></html>"))


def json_error(status):
    return gspread.exceptions.APIError(FakeResponse(
        status, body={"error": {"code": status, "message": "boom", "status": "X"}}))


class FakeHttpClient:
    def __init__(self, script):
        self.script = list(script)
        self.calls = []
        self.timeout = None

    def set_timeout(self, timeout):
        self.timeout = timeout

    def request(self, method, endpoint, **kwargs):
        self.calls.append(method)
        outcome = self.script.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class FakeGspreadClient:
    def __init__(self, script):
        self.http_client = FakeHttpClient(script)

    def set_timeout(self, timeout=None):
        self.http_client.set_timeout(timeout)


@pytest.fixture
def sleeps(monkeypatch):
    slept = []
    monkeypatch.setattr(tenacity.nap.time, "sleep", slept.append)
    return slept


def client_with(monkeypatch, *script):
    fake = FakeGspreadClient(script)
    monkeypatch.setattr(sheets.gspread, "authorize", lambda creds, **kw: fake)
    return sheets.authorize(object())


def test_the_html_error_really_has_no_code():
    """Or the HTML tests below would not test what they say."""
    assert html_error(502).code == -1


TRANSIENT = {
    "html-502": lambda: html_error(502),
    "html-503": lambda: html_error(503),
    "connection-error": lambda: requests.exceptions.ConnectionError("Connection aborted."),
    "read-timeout": lambda: requests.exceptions.ReadTimeout("Read timed out. (read timeout=60)"),
    "timeout": lambda: requests.exceptions.Timeout("timed out"),
    "chunked-encoding": lambda: requests.exceptions.ChunkedEncodingError("Connection broken: IncompleteRead"),
    "auth-transport": lambda: google.auth.exceptions.TransportError("token refresh: connection reset"),
}


@pytest.mark.parametrize("method", ["get", "put"])
@pytest.mark.parametrize("failure", list(TRANSIENT))
def test_a_transient_failure_on_a_read_or_range_write_is_retried(monkeypatch, sleeps, method, failure):
    client = client_with(monkeypatch, TRANSIENT[failure](), OK)

    assert client.http_client.request(method, URL) is OK
    assert client.http_client.calls == [method, method]
    assert len(sleeps) == 1


# Controls: these hold before the fix and must still hold after it.

def test_a_json_503_on_a_put_is_retried(monkeypatch, sleeps):
    client = client_with(monkeypatch, json_error(503), json_error(503), OK)
    assert client.http_client.request("put", URL) is OK
    assert client.http_client.calls == ["put"] * 3


def test_a_json_400_on_a_put_is_one_attempt(monkeypatch, sleeps):
    client = client_with(monkeypatch, json_error(400), OK)
    with pytest.raises(gspread.exceptions.APIError):
        client.http_client.request("put", URL)
    assert client.http_client.calls == ["put"] and sleeps == []


POST_FAILURES = {
    "json-503": lambda: json_error(503),
    "html-502": lambda: html_error(502),
    "connection-error": lambda: requests.exceptions.ConnectionError("Connection aborted."),
    "read-timeout": lambda: requests.exceptions.ReadTimeout("Read timed out."),
    "chunked-encoding": lambda: requests.exceptions.ChunkedEncodingError("Connection broken: IncompleteRead"),
    "auth-transport": lambda: google.auth.exceptions.TransportError("token refresh: connection reset"),
}


@pytest.mark.parametrize("failure", list(POST_FAILURES))
def test_a_post_is_never_retried(monkeypatch, sleeps, failure):
    """An append Google committed before failing would be written twice."""
    client = client_with(monkeypatch, POST_FAILURES[failure](), OK)
    with pytest.raises(Exception):
        client.http_client.request("post", URL)
    assert client.http_client.calls == ["post"] and sleeps == []


def test_a_persistent_transient_failure_gives_up_after_five(monkeypatch, sleeps):
    client = client_with(monkeypatch, *[json_error(503)] * 6)
    with pytest.raises(gspread.exceptions.APIError):
        client.http_client.request("get", URL)
    assert len(client.http_client.calls) == 5


def test_authorize_sets_a_timeout(monkeypatch):
    """Either client.set_timeout(...), client.http_client.set_timeout(...)
    or assigning client.http_client.timeout satisfies this."""
    client = client_with(monkeypatch)
    timeout = client.http_client.timeout
    assert timeout is not None
    parts = timeout if isinstance(timeout, tuple) else (timeout,)
    assert all(isinstance(p, (int, float)) and p > 0 for p in parts), timeout
