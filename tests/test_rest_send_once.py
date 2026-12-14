"""A send with `from_address` is posted to the Gmail API once (#32), and is
confirmed only by a message id in Google's answer.

A SendAs alias sends through the Gmail API (users.messages.send). The
vendored httplib2 posts a request again when the connection drops before a
status line comes back, and follows some redirects, so one call could post
one email twice and report the second as the only one. Now the send is
posted once per call: an answer that is lost, cut off, unreadable, or
carries no message id is `sent_unconfirmed`, with a pending receipt under
the request_id, as on the path through Google's server. An answer Google
did give is still what it says: a 4xx is a refusal, a 401 refreshes the
token, even when the body that came with it was cut off.

Each test calls the served tool over the real GmailClient, googleapiclient,
google_auth_httplib2 and httplib2, with only the connection's socket
replaced by the stand-in of helpers.py (`RestGoogle`), and the real sent
log on disk. Counted: the send POSTs, token refreshes and GETs Google
received, and the receipts in the file.
"""
import gzip
import json

import pytest

import gmail_client
from helpers import RestGoogle, call, call_error, http_answer, rest_credentials
from signin_config import SENT_LOG_NAME
from test_pending_receipt import CHECK_SENT, REFUSED, UNCONFIRMED_WITH_ID, _pending, _receipts, _told

ALIAS = "alias@example.com"
SEND = {"to": ["a@example.com"], "subject": "Invoice 7", "body": "plain",
        "from_address": ALIAS, "request_id": "r-1"}
REPLY = {"messageId": "msg-1", "to": ["b@example.com"], "body": "plain",
         "from_address": ALIAS, "request_id": "r-1"}
CALLS = {"send_message": SEND, "reply": REPLY}
UNCONFIRMED = {"status": "sent_unconfirmed", "message": UNCONFIRMED_WITH_ID}
HANG = RestGoogle.HANG


@pytest.fixture
def rest(in_service, monkeypatch):
    """The server in service, its Gmail API client the real one over the
    stand-in. The send's own wait for an answer is cut to half a second."""
    import server
    google = RestGoogle()
    google.install(monkeypatch)
    monkeypatch.setattr(gmail_client, "SEND_TIMEOUT_SECONDS", 0.5, raising=False)
    google.use = lambda expired=False: monkeypatch.setattr(
        server, "_client", gmail_client.GmailClient(rest_credentials(expired)))
    google.use()
    google.log = in_service.world.dir / SENT_LOG_NAME
    return google


def _new_requests(rest, before):
    return rest.received[before:]


# ── Posted once ────────────────────────────────────────────────────────────

LOST = {
    "closed-without-a-status-line": {"send": [b""]},
    "no-answer-in-time": {"send": [HANG]},
    "401-refreshed-then-closed": {"send": [http_answer(401, "{}"), b""]},
}


@pytest.mark.parametrize("lost", sorted(LOST))
@pytest.mark.parametrize("tool", sorted(CALLS))
def test_a_from_address_send_is_posted_once(rest, tool, lost):
    """0.20.0 posted the email again on the same call when the connection
    closed without a status line (also after waiting for one in vain), and
    reported the second message id as the send. Now one POST per call (two
    when Google's first answer was a 401: the token is refreshed and the
    send made again, as an answer allows), sent_unconfirmed, and a retry
    with the request_id is refused without reaching Google."""
    rest.plan = LOST[lost]
    out = call(tool, CALLS[tool])
    assert out == UNCONFIRMED
    assert len(rest.sends()) == (2 if lost.startswith("401") else 1)
    assert len(rest.tokens()) == (1 if lost.startswith("401") else 0)
    assert len(_pending(_receipts(rest.log, "r-1"))) == 1

    before = len(rest.received)
    assert call_error(tool, CALLS[tool]) == _told(tool, REFUSED)
    assert _new_requests(rest, before) == []


# ── Confirmed only by a message id ─────────────────────────────────────────

CUT = http_answer(200, "{", length=42)          # 42 bytes promised, 1 sent, closed
NO_ID = {
    "200-empty-object": http_answer(200, "{}"),
    "200-null": http_answer(200, "null"),
    "200-json-ends-at-the-id": http_answer(200, '{"id":'),
    "200-body-cut-off": CUT,
    "200-not-gzip": http_answer(200, "not gzip", ["Content-Encoding: gzip"]),
    "200-not-utf-8": http_answer(200, b'{"id": "\xff\xfe"}'),
    "200-error-member": http_answer(200, '{"error": {"code": 503}}'),
    "200-id-beside-an-error-member": http_answer(200, '{"id": "m-1", "error": {"code": 503}}'),
    "200-id-not-a-string": http_answer(200, '{"id": 7}'),
    "202-with-an-id": http_answer(202, '{"id": "m-1"}'),
    "204": http_answer(204),
    "303": http_answer(303, "", [
        "Location: https://gmail.googleapis.com/gmail/v1/users/me/messages/abc?alt=json"]),
    "308": http_answer(308, "", [
        "Location: https://gmail.googleapis.com/gmail/v1/users/me/messages/send?alt=json&r=1"]),
    "503": http_answer(503, '{"error": {"code": 503, "message": "backend"}}'),
}


@pytest.mark.parametrize("shape", sorted(NO_ID))
def test_a_rest_answer_without_a_message_id_is_pending(rest, shape):
    """0.20.0 recorded several of these as sent (an id beside an error, a
    202, an id that is no string), failed on others with a tool error and
    no receipt, so a retry sent again (no id, a body it could not read, a
    503), and followed a 303 with a GET and a 308 with a second POST. Now
    each is one POST, sent_unconfirmed, a pending receipt, and a refused
    retry."""
    rest.plan = {"send": [NO_ID[shape]]}
    assert call("send_message", SEND) == UNCONFIRMED
    assert len(rest.sends()) == 1 and rest.gets() == []
    assert len(_pending(_receipts(rest.log, "r-1"))) == 1
    assert len(_receipts(rest.log, "r-1")) == 1

    assert call_error("send_message", SEND) == _told("send_message", REFUSED)
    assert len(rest.sends()) == 1


def test_a_cut_off_400_is_still_a_refusal(rest):
    """0.20.0 failed on reading the cut-off body and lost the status with
    it. The status line is Google's answer: refused, nothing recorded."""
    rest.plan = {"send": [http_answer(400, "{", length=42)]}
    text = call_error("send_message", SEND)
    assert "Gmail API error 400" in text and text.endswith(" " + CHECK_SENT)
    assert len(rest.sends()) == 1
    assert _receipts(rest.log, "r-1") == []


def test_a_cut_off_401_still_refreshes_and_sends(rest):
    """0.20.0 failed on reading the cut-off body and never refreshed. A 401
    is an answer: the token is refreshed and the send made again."""
    rest.plan = {"send": [http_answer(401, "{", length=42)]}
    assert call("send_message", SEND) == {"message_id": "m-2", "already_sent": False}
    assert len(rest.sends()) == 2 and len(rest.tokens()) == 1
    assert [r["message_id"] for r in _receipts(rest.log, "r-1")] == ["m-2"]


def test_a_401_on_a_connection_said_to_stay_open_still_refreshes_and_sends(rest):
    """Google answers the first POST 401 and says the connection stays open,
    then closes it while the token is refreshed. The refreshed POST is made
    on a new connection, so it reaches Google and its answer confirms the
    send; on the old connection it would have gone nowhere, and the send
    would have read as unconfirmed."""
    rest.plan = {"send": [http_answer(401, "{}", close=False)]}
    assert call("send_message", SEND) == {"message_id": "m-2", "already_sent": False}
    assert len(rest.sends()) == 2 and len(rest.tokens()) == 1
    assert [r["message_id"] for r in _receipts(rest.log, "r-1")] == ["m-2"]


@pytest.mark.parametrize("tool", sorted(CALLS))
def test_a_send_cut_off_while_its_body_goes_out_is_pending(rest, tool):
    """The connection is closed by Google's side once the request's head
    arrived, while its body is still being written: the request may have
    reached Google, so the send is unconfirmed and its request_id pending,
    as when the answer is lost."""
    rest.plan = {"send": [RestGoogle.CUT]}
    big = CALLS[tool] | {"body": "x" * 4_000_000}
    assert call(tool, big) == UNCONFIRMED
    assert len(rest.sends()) == 1
    assert len(_pending(_receipts(rest.log, "r-1"))) == 1
    assert call_error(tool, big) == _told(tool, REFUSED)
    assert len(rest.sends()) == 1


def test_a_second_401_after_the_refresh_is_the_refusal(rest):
    """A send makes at most one refresh: the POST refused with 401, then the
    one POST with the refreshed token. A second 401 is Google's refusal:
    nothing recorded. Until now the token was refreshed a second time and
    the email posted a third time."""
    rest.plan = {"send": [http_answer(401, "{}"), http_answer(401, "{}")]}
    text = call_error("send_message", SEND)
    assert "Gmail API error 401" in text and text.endswith(" " + CHECK_SENT)
    assert len(rest.sends()) == 2 and len(rest.tokens()) == 1
    assert _receipts(rest.log, "r-1") == []


@pytest.mark.parametrize("tool", sorted(CALLS))
def test_an_expired_token_and_two_401s_still_make_two_send_posts(rest, tool):
    """An expired token is refreshed before the first POST, as always; after
    a 401 it is refreshed once more at most. Two POSTs, the second 401 is
    the refusal, nothing recorded."""
    rest.use(expired=True)
    rest.plan = {"send": [http_answer(401, "{}"), http_answer(401, "{}")]}
    text = call_error(tool, CALLS[tool])
    assert "Gmail API error 401" in text and text.endswith(" " + CHECK_SENT)
    assert len(rest.sends()) == 2 and len(rest.tokens()) == 2
    assert _receipts(rest.log, "r-1") == []


def test_an_error_of_the_send_that_is_no_value_error_says_to_check_sent(rest):
    """After a 401 the token is refreshed and the reconnection is refused:
    the send step ends in a connection error, not a refusal Google worded.
    It carries the sentence too, and nothing is recorded."""
    rest.plan = {"send": [http_answer(401, "{}")]}
    rest.refuse_after_sends = 1
    text = call_error("send_message", SEND)
    assert "Connection refused" in text and text.endswith(" " + CHECK_SENT)
    assert len(rest.sends()) == 1 and len(rest.tokens()) == 1
    assert _receipts(rest.log, "r-1") == []


# ── Regression controls: as in 0.20.0 ──────────────────────────────────────

@pytest.mark.parametrize("encoding", ["plain", "gzip"])
@pytest.mark.parametrize("tool", sorted(CALLS))
def test_control_a_confirmed_rest_send_is_recorded(rest, tool, encoding):
    """Regression control (0.20.0 did the same)."""
    if encoding == "gzip":
        rest.plan = {"send": [http_answer(200, gzip.compress(b'{"id": "m-1"}'),
                                          ["Content-Encoding: gzip"])]}
    assert call(tool, CALLS[tool]) == {"message_id": "m-1", "already_sent": False}
    before = len(rest.received)
    assert call(tool, CALLS[tool]) == {"message_id": "m-1", "already_sent": True}
    assert _new_requests(rest, before) == []
    assert len(rest.sends()) == 1
    assert [r["message_id"] for r in _receipts(rest.log, "r-1")] == ["m-1"]


def test_control_a_rest_send_that_never_left_is_an_error(rest):
    """Regression control (0.20.0 did the same): the connection could not
    be made, so nothing was posted. A tool error, no receipt, and the same
    request_id then sends once."""
    rest.refuse = True
    text = call_error("send_message", SEND)
    assert "Connection refused" in text
    assert rest.received == [] and _receipts(rest.log, "r-1") == []
    rest.refuse = False
    assert call("send_message", SEND) == {"message_id": "m-1", "already_sent": False}
    assert len(rest.sends()) == 1


def test_control_a_complete_400_records_nothing(rest):
    """Regression control (0.20.0 did the same)."""
    refusal = http_answer(400, '{"error": {"code": 400, "message": "Invalid To header"}}')
    rest.plan = {"send": [refusal]}
    text = call_error("send_message", SEND)
    assert "Gmail API error 400: Invalid To header" in text and text.endswith(" " + CHECK_SENT)
    assert _receipts(rest.log, "r-1") == []
    assert call("send_message", SEND) == {"message_id": "m-2", "already_sent": False}


@pytest.mark.parametrize("when", ["token-expired", "after-a-401"])
def test_control_a_refresh_that_fails_sent_nothing(rest, when):
    """Regression control (0.20.0 did the same): the token endpoint closes
    without answering. Before the send (an expired token) nothing was
    posted; after a 401 the one POST was refused. A tool error either way,
    and nothing recorded."""
    rest.plan = {"token": [b""] * 4}
    if when == "token-expired":
        rest.use(expired=True)
    else:
        rest.plan["send"] = [http_answer(401, "{}")]
    call_error("send_message", SEND)
    assert len(rest.sends()) == (0 if when == "token-expired" else 1)
    assert _receipts(rest.log, "r-1") == []


def test_control_a_401_refreshes_and_sends(rest):
    """Regression control (0.20.0 did the same)."""
    rest.plan = {"send": [http_answer(401, "{}")]}
    assert call("send_message", SEND) == {"message_id": "m-2", "already_sent": False}
    assert len(rest.sends()) == 2 and len(rest.tokens()) == 1
    assert [r["message_id"] for r in _receipts(rest.log, "r-1")] == ["m-2"]


# ── A failure to close the connection after Google's answer ────────────────

def test_a_failed_close_after_a_confirmed_send_keeps_it_sent(rest, monkeypatch):
    """Google answers the one POST with 200 and a message id on a connection
    kept open, then closing it fails. The send stands: the message id, a
    receipt, and the same request_id returns it without a second POST. Had
    the close's error replaced the answer, no receipt would be written and
    the retry would post the email again."""
    import httplib2
    close = httplib2.HTTPSConnectionWithTimeout.close
    failed = []

    def fail_once_after_the_send(conn):
        close(conn)
        if rest.sends() and not failed:
            failed.append(conn)
            raise OSError(9, "Bad file descriptor")
    monkeypatch.setattr(httplib2.HTTPSConnectionWithTimeout, "close", fail_once_after_the_send)
    rest.plan = {"send": [http_answer(200, '{"id": "m-1"}', close=False)]}
    assert call("send_message", SEND) == {"message_id": "m-1", "already_sent": False}
    assert failed
    assert call("send_message", SEND) == {"message_id": "m-1", "already_sent": True}
    assert len(rest.sends()) == 1
    assert [r["message_id"] for r in _receipts(rest.log, "r-1")] == ["m-1"]
