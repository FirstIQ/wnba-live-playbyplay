"""
WNBA LIVE PLAY BY PLAY -- hardened Google Sheets client.

Sheets enforces a per-minute, per-user read quota, and it is enforced per
SERVICE ACCOUNT -- not per repo. This repo shares one service account with
the main pipeline, so both are drawing on the same quota bucket.

That matters more here than anywhere else in the system. This is the most
quota-hungry component by a wide margin: it polls every 5 minutes for
~4.4 hours during game windows, and each poll does a full get_all_values()
on four tabs plus a whole-tab rewrite of Play By Play. Everything else in
the system runs a handful of times a day.

The main pipeline learned this the hard way on 2026-08-27, when a 429 on
a Sheets read killed a run outright (gspread raises APIError and the step
dies), and fixed it with exponential backoff in firstiq/sheets.py. This
repo is deliberately independent of that codebase -- it is public, the
pipeline is private, and it can't import across that line -- so it never
received the fix and kept calling gspread.authorize() bare. This module is
that fix, duplicated here on purpose for the same reason _get()'s retry
policy is duplicated in wnba_playbyplay_live.py.

authorize() returns an ordinary gspread client whose single HTTP choke
point is wrapped in backoff, and which gives up on a request that hangs.
Retried, for reads (GET) and range writes (PUT) only: a 429 or 5xx from
Sheets -- including the HTML 502/503 pages Google's front end sends, which
gspread reports with code -1 -- a dropped connection, a timeout or a body
cut off mid-read from `requests`, and a failed token refresh from
google-auth. An append (POST) is never retried; see _RETRYABLE_METHODS. Every read and write in gspread funnels
through that one method, so one wrapper covers the whole surface and
callers keep using the normal gspread API.

    import sheets
    client = sheets.authorize(creds)
"""

import google.auth.exceptions
import gspread
import requests as _requests
from tenacity import (
    retry,
    retry_if_exception,
    stop_after_attempt,
    wait_exponential_jitter,
)

# 429 is the quota ceiling this exists for; the 5xx entries are Google's
# ordinary transient failures. Every other 4xx (bad sheet ID, revoked
# credentials, malformed range) is a real error that will not fix itself.
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}


# How long one request may wait on Google before `requests` gives up with a
# Timeout, which is retried like a 5xx. Without it a hung request waits until
# the cycle's 20-minute poll ceiling kills the whole poll. A normal Sheets
# call answers in well under a second; 60s is far past a slow one.
REQUEST_TIMEOUT_SECONDS = 60

# The retry policy, named so its worst case can be computed (see
# worst_case_seconds()). tenacity's wait_exponential_jitter waits
# initial * 2**n plus up to `jitter` seconds, capped at `max`.
MAX_ATTEMPTS = 5
BACKOFF_INITIAL_SECONDS = 5
BACKOFF_MAX_SECONDS = 60
BACKOFF_JITTER_SECONDS = 1


def worst_case_seconds(retried):
    """The longest one request can take before it gives up: every attempt
    running to the request timeout, plus the longest backoff between them.
    About 6 minutes for a retried request (GET, PUT), 60s for one that is
    not (POST). The watcher's clock window (write_window.py) uses this to
    refuse to START a write whose retries could run past the window."""
    if not retried:
        return REQUEST_TIMEOUT_SECONDS
    waits = sum(min(BACKOFF_INITIAL_SECONDS * 2 ** n, BACKOFF_MAX_SECONDS) + BACKOFF_JITTER_SECONDS
                for n in range(MAX_ATTEMPTS - 1))
    return MAX_ATTEMPTS * REQUEST_TIMEOUT_SECONDS + waits


def _status_code(exc):
    """The HTTP status of a failed request, or None.

    The response's own status first: gspread 6 sets APIError.code to -1
    when the error body is not JSON, which is what Google's front end sends
    with a 502 or 503, so .code alone would hide exactly the transient
    errors this exists for. .code is the fallback, and only a real one."""
    resp = getattr(exc, "response", None)
    status = getattr(resp, "status_code", None)
    if isinstance(status, int):
        return status
    code = getattr(exc, "code", None)
    if isinstance(code, int) and code > 0:
        return code
    return None


def _is_retryable(exc):
    # A dropped connection, a timeout, or an answer cut off mid-body
    # (ChunkedEncodingError) never gave us Sheets' full answer; neither did
    # a token refresh that failed on the network (google-auth's
    # TransportError, raised before the request is sent). For a GET or a
    # PUT, sending it again is safe. (gspread sends through the plain
    # `requests` library, not curl_cffi.)
    if isinstance(exc, (_requests.exceptions.ConnectionError, _requests.exceptions.Timeout,
                        _requests.exceptions.ChunkedEncodingError,
                        google.auth.exceptions.TransportError)):
        return True
    return isinstance(exc, gspread.exceptions.APIError) and _status_code(exc) in _RETRYABLE_STATUS


# Methods it is safe to send twice.
#
# GET is a read. PUT is values.update, which writes a specific range: doing
# it again with the same body produces the same sheet, so a retry is free.
#
# POST is neither. values:append is a POST, and Google can commit an append
# and STILL return a 5xx -- the row is in the sheet, the caller sees a
# failure, and a blind retry appends it a second time.
#
# This repo is the one that appends. wnba_playbyplay_live.py appends to
# 'Live First Basket', to the dispatch tab and to the grading dispatch tab,
# and the FirstIQ app reads 'Live First Basket' directly: a duplicate row
# there is a first basket recorded twice for one game, which the app then
# joins to its slate. Nothing downstream dedupes it, and nothing logs that
# it happened.
#
# A duplicate row is silent and permanent. A failed append is loud and the
# next poll retries it 300 seconds later, which is the recoverable half of
# the trade.
_RETRYABLE_METHODS = {"GET", "PUT"}


def _request_method(args, kwargs):
    """The HTTP verb from gspread's request(method, endpoint, ...) call.

    Returns None when it cannot be determined, which is treated as
    non-retryable -- guessing wrong in that direction costs a retry, and
    guessing wrong in the other costs a duplicated row.
    """
    method = kwargs.get("method")
    if method is None and args:
        method = args[0]
    return method.upper() if isinstance(method, str) else None


class ReadOnlyViolation(RuntimeError):
    """A dry run tried to send something other than a read."""


def authorize(creds, read_only=False):
    """gspread.authorize(), plus a request timeout and retry on quota and
    transient errors: a 429 or 5xx (JSON or HTML body), a dropped
    connection, a timeout, a body cut off mid-read, or a failed token
    refresh.

    5 attempts with ~5s/10s/20s/40s jittered backoff. The read quota is
    per *minute*, so the point of the long tail is to still be trying once
    the window has rolled over rather than to retry quickly.

    Worst case for ONE request: 5 attempts of up to 60s each (the request
    timeout) plus about 75s of backoff -- about 6 minutes. A poll sends a
    dozen or so retryable requests, so a poll in which Sheets keeps
    failing can run far past the 300s between polls; the cycle stops a
    poll after 20 minutes (POLL_TIMEOUT_SECONDS in
    wnba_playbyplay_cycle.py). A retried run delays the next poll's start;
    polls run one after the other, so it never overlaps it.

    Only GET and PUT are retried -- see _RETRYABLE_METHODS. Retrying an
    append can duplicate a row Google already committed before it returned
    an error, and this process appends to the tab the app reads.

    read_only=True is the dry run's lock. Every request that is not a GET
    is refused HERE, before it is sent -- including a verb this cannot
    read. The caller already branches around its writes; this is what
    still holds if a new write is ever added without that branch.
    """
    client = gspread.authorize(creds)

    # gspread 6: client.set_timeout() sets http_client.timeout, which every
    # request passes to requests. Older clients without it keep no timeout.
    set_timeout = getattr(client, "set_timeout", None)
    if callable(set_timeout):
        set_timeout(REQUEST_TIMEOUT_SECONDS)

    # gspread 6 moved transport onto client.http_client; 5.x kept
    # request() on the client itself. Wrap whichever one is really there.
    transport = getattr(client, "http_client", client)
    inner = transport.request

    @retry(
        stop=stop_after_attempt(MAX_ATTEMPTS),
        wait=wait_exponential_jitter(initial=BACKOFF_INITIAL_SECONDS, max=BACKOFF_MAX_SECONDS,
                                     jitter=BACKOFF_JITTER_SECONDS),
        retry=retry_if_exception(_is_retryable),
        reraise=True,
    )
    def _request_with_retry(*args, **kwargs):
        return inner(*args, **kwargs)

    def request(*args, **kwargs):
        if read_only and _request_method(args, kwargs) != "GET":
            raise ReadOnlyViolation(
                f"dry run: refused a {_request_method(args, kwargs) or 'unreadable'} request "
                f"to Google Sheets; a dry run only reads.")
        if _request_method(args, kwargs) in _RETRYABLE_METHODS:
            return _request_with_retry(*args, **kwargs)
        # Non-idempotent (POST: values:append, batchUpdate). One attempt,
        # and let the failure surface.
        return inner(*args, **kwargs)

    transport.request = request
    return client
