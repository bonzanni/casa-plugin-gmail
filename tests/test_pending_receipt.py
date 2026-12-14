"""A send Google did not confirm is remembered as pending (#40).

A send is confirmed only when Google's answer carries a message id. Any
other outcome after the request may have left (an internal error, a 5xx, a
dropped connection, a result with no id) is `sent_unconfirmed`, and with a
`request_id` the sent log keeps a pending receipt under it. While that
receipt is there, every send under the request_id is refused, whatever its
recipients or subject: the email may have gone out, or still go out, and
only Sent can tell. A send the agent finds still missing goes out with a new
request_id.

Each test runs the served tool over the sign-in library's real client
against the stand-in for Google of helpers.py, whose sending tools count
what they performed (`google.sent`), with the real sent log on disk. The
stand-in performs the send and only then answers as the test says, so what
is counted is what a recipient would get.
"""
import asyncio
import json
import os
import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

import sent_log
from casa_google_signin import durable
from helpers import FakeGoogleMcp, Wire, call, call_error, serve
from signin_config import CONFIG, SENT_LOG_NAME
from test_server_google_send import build_send_server

UNCONFIRMED = ("Google did not confirm whether it sent this email, and it may still "
               "arrive; check Sent again after a few minutes before trying again.")
UNCONFIRMED_WITH_ID = ("Google did not confirm whether it sent this email, and it may "
                       "still arrive; check Sent again after a few minutes, and only "
                       "if it is still not there send it with a new request_id.")
REFUSED = ("Not sent: an earlier send with this request_id may have gone out, or may "
           "still arrive; check Sent again after a few minutes, and send what is "
           "still missing with a new request_id.")
NOT_LOGGED = ("The sent log could not be written reliably ({error}); check Sent before "
              "any retry.")
SENT_NOT_LOGGED = ("Sent, but the sent log could not be written reliably ({error}); do "
                   "not send it again.")

SEND = {"to": ["a@example.com"], "subject": "Invoice 7", "body": "plain"}
REPLY = {"messageId": "msg-1", "to": ["a@example.com"], "body": "plain"}
FORWARD = {"messageId": "msg-1", "to": ["b@example.com"], "forwardText": "fyi"}
CALLS = {"send_message": SEND, "reply": REPLY, "forward": FORWARD}
SENDS = sorted(CALLS)


def _answer(**message):
    """Google's answer to the request, replaced by this JSON-RPC message."""
    return lambda answered: {"jsonrpc": "2.0", "id": answered["id"], **message}


# What Google answers to the confirmed round, after it performed the send.
# None of these carries a message id.
AFTER_THE_SEND = {
    "internal-error": dict(kind="rewrite", fn=_answer(
        error={"code": -32603, "message": "Internal error"})),
    "503": dict(kind="then", status=503),
    "connection-dropped": dict(kind="then", close=True),
    "empty-result": dict(kind="rewrite", fn=_answer(result={})),
    "result-without-an-id": dict(kind="rewrite", fn=_answer(result={
        "resultType": "complete", "content": [{"type": "text", "text": "sent"}],
        "structuredContent": {"threadId": "thr-9"}})),
    "result-with-an-empty-id": dict(kind="rewrite", fn=_answer(result={
        "resultType": "complete", "content": [{"type": "text", "text": "sent"}],
        "structuredContent": {"id": "", "threadId": "thr-9"}})),
}


@pytest.fixture(scope="module")
def _google_server():
    fake = FakeGoogleMcp()
    app = build_send_server(fake).streamable_http_app(json_response=True,
                                                      stateless_http=True)
    server, thread, url = serve(Wire(app, fake))
    yield fake, url
    server.should_exit = True
    thread.join(5)


@pytest.fixture
def google(_google_server):
    fake, url = _google_server
    fake.reset()
    fake.url = url
    fake.hold = None
    fake.holding = threading.Event()
    yield fake
    if fake.hold is not None:
        fake.hold.set()


@pytest.fixture
def served(google, server_world):
    """The server in service, its Google client on the stand-in."""
    server_world.use(google)
    server_world.warm()
    return server_world.server


@pytest.fixture
def log(served, server_world):
    """The sent log's file."""
    return server_world.world.dir / SENT_LOG_NAME


def _receipts(log, request_id) -> list[dict]:
    if not log.exists():
        return []
    return sent_log._receipts(json.loads(log.read_text()).get(request_id))


def _pending(receipts) -> list[dict]:
    return [r for r in receipts if r.get("pending")]


def _unconfirmed_after_the_send(google, shape):
    """The next send is performed and then answered with `shape`. The first
    tools/call is Google's confirmation prompt, which is left alone."""
    google.fault("tools/call", skip=1, **AFTER_THE_SEND[shape])


def _told(tool, said):
    """The text the agent reads when `tool` fails with `said`."""
    return f"Error executing tool {tool}: {said}"


# ── The pending receipt, and the refusal it answers with ──────────────────

@pytest.mark.parametrize("shape", sorted(AFTER_THE_SEND))
@pytest.mark.parametrize("tool", SENDS)
def test_an_unconfirmed_send_is_pending_and_its_retry_is_refused(served, google, log,
                                                                  tool, shape):
    """0.20.0 told the agent to check Sent and recorded nothing, so a retry
    with the same request_id sent the email a second time (an internal error,
    a 503, a dropped connection); a result without an id was recorded as
    sent, with an empty message id. Now the send is pending and the retry is
    refused before anything reaches Google."""
    _unconfirmed_after_the_send(google, shape)
    out = call(tool, CALLS[tool] | {"request_id": "r-1"})
    assert out == {"status": "sent_unconfirmed", "message": UNCONFIRMED_WITH_ID}
    assert google.sent == [tool]
    [receipt] = _receipts(log, "r-1")
    assert receipt["pending"] is True and receipt["message_id"] is None

    asked = len(google.requests)
    text = call_error(tool, CALLS[tool] | {"request_id": "r-1"})
    assert text == _told(tool, REFUSED)
    assert len(google.requests) == asked            # nothing reached Google
    assert google.sent == [tool]
    assert len(_receipts(log, "r-1")) == 1

    # Checked, and still missing: a new request_id sends it.
    again = call(tool, CALLS[tool] | {"request_id": "r-2"})
    assert again == {"message_id": "sent-2", "already_sent": False}
    assert google.sent == [tool, tool]
    assert [r["message_id"] for r in _receipts(log, "r-2")] == ["sent-2"]


def test_an_unconfirmed_send_without_a_request_id_says_check_sent(served, google, log):
    """With no request_id there is no receipt to keep, pending or not."""
    _unconfirmed_after_the_send(google, "internal-error")
    out = call("send_message", SEND)
    assert out == {"status": "sent_unconfirmed", "message": UNCONFIRMED}
    assert google.sent == ["send_message"]
    assert not log.exists()


def test_a_pending_id_refuses_other_recipients_and_subjects(served, google, log):
    """0.20.0 compared recipients and subject only with receipts of sends it
    had confirmed: moving a recipient from To to Cc, or changing the
    subject, sent again under the same request_id."""
    first = SEND | {"to": ["a@example.com", "b@example.com"], "request_id": "r-1"}
    _unconfirmed_after_the_send(google, "internal-error")
    assert call("send_message", first)["status"] == "sent_unconfirmed"

    moved = first | {"to": ["a@example.com"], "cc": ["b@example.com"]}
    assert call_error("send_message", moved) == _told("send_message", REFUSED)
    other = first | {"subject": "Invoice 8"}
    assert call_error("send_message", other) == _told("send_message", REFUSED)
    assert google.sent == ["send_message"]
    assert len(_receipts(log, "r-1")) == 1


def test_a_confirmed_receipt_beside_a_pending_one_still_answers(served, google, log):
    """A send confirmed under the request_id is answered already_sent; any
    other send under it is refused while the pending receipt is there."""
    to_a = SEND | {"request_id": "r-1"}
    assert call("send_message", to_a) == {"message_id": "sent-1", "already_sent": False}
    _unconfirmed_after_the_send(google, "internal-error")
    to_b = to_a | {"to": ["b@example.com"]}
    assert call("send_message", to_b)["status"] == "sent_unconfirmed"

    assert call("send_message", to_a) == {"message_id": "sent-1", "already_sent": True}
    assert call_error("send_message", to_b) == _told("send_message", REFUSED)
    to_c = to_a | {"to": ["c@example.com"]}
    assert call_error("send_message", to_c) == _told("send_message", REFUSED)
    assert google.sent == ["send_message", "send_message"]
    receipts = _receipts(log, "r-1")
    assert [r["message_id"] for r in receipts] == ["sent-1", None]
    assert len(_pending(receipts)) == 1


@pytest.mark.parametrize("old", ["empty", "missing"])
def test_a_receipt_without_a_message_id_reads_as_pending(served, google, log, old):
    """0.20.0 recorded a send whose result carried no id with an empty
    message id, and answered a retry already_sent: the agent was told the
    email had gone out, which nothing showed. Such a receipt now reads as
    pending."""
    receipt = {"timestamp": datetime.now(timezone.utc).isoformat(),
               "to": ["a@example.com"], "subject": "Invoice 7", "cc": [], "bcc": []}
    if old == "empty":
        receipt["message_id"] = ""
    log.write_text(json.dumps({"r-1": sent_log._entry([receipt])}))
    text = call_error("send_message", SEND | {"request_id": "r-1"})
    assert text == _told("send_message", REFUSED)
    assert google.calls() == [] and google.sent == []


def test_a_confirmed_receipt_after_an_old_empty_one_still_answers(served, google, log):
    """The receipts of one request_id in the order 0.20.0 could leave them:
    one with an empty message id, then a confirmed send to other recipients.
    The confirmed send is still answered already_sent; any other send under
    the request_id is refused."""
    now = datetime.now(timezone.utc).isoformat()
    old = {"timestamp": now, "message_id": "", "to": ["b@example.com"],
           "subject": "Invoice 7", "cc": [], "bcc": []}
    sent = old | {"message_id": "sent-0", "to": ["a@example.com"]}
    log.write_text(json.dumps({"r-1": sent_log._entry([old, sent])}))
    assert call("send_message", SEND | {"request_id": "r-1"}) == {
        "message_id": "sent-0", "already_sent": True}
    text = call_error("send_message", SEND | {"request_id": "r-1", "to": ["b@example.com"]})
    assert text == _told("send_message", REFUSED)
    assert google.calls() == [] and google.sent == []


# ── Two processes, one request_id ──────────────────────────────────────────
# (tests/test_send_two_processes.py holds the processes.)


# ── When the pending receipt cannot be written ─────────────────────────────

def _sent_log_write_fails(monkeypatch, log, step):
    """The sent log's next write fails at `step`: its rename into place
    ("replace", so the receipt is not published) or the sync of its folder
    that follows the rename ("fsync", so the receipt is in place)."""
    real_replace, real_fsync = os.replace, durable.fsync_dir
    renamed = []

    def replace(src, dst, *args, **kwargs):
        if str(dst) == str(log) and step == "replace":
            raise OSError(28, "No space left on device")
        real_replace(src, dst, *args, **kwargs)
        if str(dst) == str(log):
            renamed.append(dst)

    def fsync_dir(directory):
        real_fsync(directory)
        if renamed and step == "fsync":
            renamed.clear()
            raise OSError(28, "No space left on device")
    monkeypatch.setattr(os, "replace", replace)
    monkeypatch.setattr(durable, "fsync_dir", fsync_dir)


@pytest.mark.parametrize("step", ["replace", "fsync"])
def test_a_pending_receipt_write_that_fails_says_so(served, google, log, monkeypatch,
                                                    step):
    """The answer stays sent_unconfirmed, and its note says only what is
    known: the log could not be written reliably, check Sent before any
    retry. Whether the request_id is then refused depends on whether the
    receipt reached the disk."""
    _unconfirmed_after_the_send(google, "internal-error")
    with monkeypatch.context() as patched:
        _sent_log_write_fails(patched, log, step)
        out = call("send_message", SEND | {"request_id": "r-1"})
    assert out == {"status": "sent_unconfirmed", "message": UNCONFIRMED_WITH_ID,
                   "note": NOT_LOGGED.format(error="[Errno 28] No space left on device")}
    assert google.sent == ["send_message"]
    if step == "replace":
        assert _receipts(log, "r-1") == []
    else:
        assert len(_pending(_receipts(log, "r-1"))) == 1
        assert call_error("send_message", SEND | {"request_id": "r-1"}) == _told(
            "send_message", REFUSED)
        assert google.sent == ["send_message"]


def test_a_confirmed_receipt_write_that_fails_says_do_not_send_again(served, google, log,
                                                                     monkeypatch):
    """0.20.0's note predicted that a retry with the request_id would send
    the email again, which holds only when nothing reached the disk."""
    with monkeypatch.context() as patched:
        _sent_log_write_fails(patched, log, "replace")
        out = call("send_message", SEND | {"request_id": "r-1"})
    assert out == {"message_id": "sent-1", "already_sent": False,
                   "note": SENT_NOT_LOGGED.format(error="[Errno 28] No space left on device")}


# ── How long it holds, and the erase ───────────────────────────────────────

def _seed_pending(log, days_old):
    when = datetime.now(timezone.utc) - timedelta(days=days_old)
    receipt = {"message_id": None, "pending": True, "timestamp": when.isoformat(),
               "to": ["a@example.com"], "subject": "Invoice 7", "cc": [], "bcc": []}
    log.write_text(json.dumps({"r-1": sent_log._entry([receipt])}))


@pytest.mark.parametrize("days_old,refused", [(89, True), (91, False)])
def test_a_pending_receipt_lives_the_retention(served, google, log, days_old, refused):
    """A pending receipt is kept as long as any receipt (90 days), by the
    same daily cleanup. The 91-day row is a regression control: 0.20.0 sent
    there too."""
    _seed_pending(log, days_old)
    served._log.cleanup()
    if refused:
        assert call_error("send_message", SEND | {"request_id": "r-1"}) == _told(
            "send_message", REFUSED)
        assert google.sent == []
    else:
        out = call("send_message", SEND | {"request_id": "r-1"})
        assert out == {"message_id": "sent-1", "already_sent": False}
        assert google.sent == ["send_message"]
        assert [r["message_id"] for r in _receipts(log, "r-1")] == ["sent-1"]


async def _until_held(google):
    deadline = time.monotonic() + 10
    while not google.holding.is_set():
        assert time.monotonic() < deadline, "the send never reached Google"
        await asyncio.sleep(0.01)


def test_an_erase_while_a_send_is_held_then_unconfirmed(served, google, log):
    """The erase meets the send at Google and erases nothing; the send then
    comes back unconfirmed and leaves its pending receipt. Run again, the
    erase takes the log with the receipt in it."""
    google.hold = threading.Event()
    _unconfirmed_after_the_send(google, "internal-error")
    arguments = SEND | {"request_id": "r-1"}

    async def scenario():
        send = asyncio.create_task(served.mcp.call_tool("send_message", arguments))
        await _until_held(google)
        erased = await served.mcp.call_tool("erase_gmail_data", {})
        google.hold.set()
        return json.loads(erased.content[0].text), json.loads((await send).content[0].text)

    erased, sent = asyncio.run(scenario())
    assert erased["erasure"] == "incomplete"
    assert sent == {"status": "sent_unconfirmed", "message": UNCONFIRMED_WITH_ID}
    assert len(_pending(_receipts(log, "r-1"))) == 1
    google.hold = None
    erased = call("erase_gmail_data", {})
    assert erased["erasure"] == "complete", erased["report"]
    assert not log.exists()


CHECK_SENT = "If this does not say why Google refused it, check Sent before sending it again."


def _tool_error(text):
    return dict(kind="rewrite", skip=1, fn=_answer(result={
        "resultType": "complete", "isError": True,
        "content": [{"type": "text", "text": text}]}))


def _not_run(request_id):
    return json.dumps({"jsonrpc": "2.0", "id": request_id,
                       "error": {"code": -32602, "message": "Invalid params"}}).encode()


# Every error out of the send other than an unconfirmed outcome or a
# confirmation the plugin cannot give, and what it says before the sentence.
ERRORS = {
    "tool-error": (_tool_error("Internal error encountered."),
                   "Internal error encountered."),
    "tool-error-in-the-librarys-words": (
        _tool_error("Google refused to return the send result: internal error"),
        "Google refused to return the send result: internal error"),
    "quota": (_tool_error("RESOURCE_EXHAUSTED: Quota exceeded for quota metric 'Queries'"),
              CONFIG.texts.mcp_quota),
    "not-run": (dict(kind="status", skip=1, status=200, body=_not_run),
                CONFIG.texts.mcp_tool_refused.format(tool="{tool}", status=200,
                                                     detail="Invalid params")),
    "sign-in": (None, CONFIG.texts.mcp_refused),
}


@pytest.mark.parametrize("error", sorted(ERRORS))
@pytest.mark.parametrize("tool", SENDS)
def test_every_error_of_a_send_says_to_check_sent(served, google, log, tool, error):
    """Google may have performed the send before any error it answers with:
    a completed result that is an error (in any words, a request limit
    among them), or a sign-in it refused on the second try. Most such
    errors are real refusals that say why, so each stays a tool error with
    nothing recorded, and the corrected email is sent under the same
    request_id; each ends with the sentence on Sent, harmless after a real
    refusal. 0.20.0 gave the error alone; until now a request limit and a
    text beginning "Google refused" did too."""
    fault, said = ERRORS[error]
    if fault is None:
        google.reject_all = True
    else:
        google.fault("tools/call", **fault)
    text = call_error(tool, CALLS[tool] | {"request_id": "r-1"})
    assert text == _told(tool, said.format(tool=tool) + " " + CHECK_SENT)
    assert _receipts(log, "r-1") == []


@pytest.mark.parametrize("tool", SENDS)
def test_a_confirmation_the_plugin_cannot_give_says_nothing_was_sent(
        served, google, log, monkeypatch, tool):
    """Regression control (0.20.0 did the same): Google's question offers no
    one-time yes, so the send was not made. The error says so, without the
    sentence on Sent, and nothing is recorded."""
    import test_server_google_send
    monkeypatch.setattr(test_server_google_send, "SEND_CHOICES", ["ALLOW_ALWAYS", "DENY_ONCE"])
    text = call_error(tool, CALLS[tool] | {"request_id": "r-1"})
    assert text == _told(tool, CONFIG.texts.confirmation + " Nothing was sent.")
    assert google.sent == [] and _receipts(log, "r-1") == []


# ── Regression controls: as in 0.20.0 ──────────────────────────────────────

def test_control_a_confirmed_send_is_recorded_and_answers_its_retry(served, google, log):
    """Regression control (0.20.0 did the same)."""
    out = call("send_message", SEND | {"request_id": "r-1"})
    assert out == {"message_id": "sent-1", "already_sent": False}
    asked = len(google.requests)
    assert call("send_message", SEND | {"request_id": "r-1"}) == {
        "message_id": "sent-1", "already_sent": True}
    assert len(google.requests) == asked
    assert google.sent == ["send_message"]
    assert [r["message_id"] for r in _receipts(log, "r-1")] == ["sent-1"]


@pytest.mark.parametrize("refusal", ["invalid-params", "tool-error"])
def test_control_a_refusal_records_nothing(served, google, log, refusal):
    """Regression control (0.20.0 did the same): Google said it did not run
    the request, or its tool refused it. Nothing was sent, nothing is
    recorded, and the same request_id then sends."""
    if refusal == "invalid-params":
        google.fault("tools/call", "status", skip=1, status=200, body=lambda request_id: (
            json.dumps({"jsonrpc": "2.0", "id": request_id,
                        "error": {"code": -32602, "message": "Invalid params"}}).encode()))
        said = "Invalid params"
    else:
        google.fault("tools/call", "status", skip=1, status=200, body=lambda request_id: (
            json.dumps({"jsonrpc": "2.0", "id": request_id, "result": {
                "resultType": "complete", "isError": True,
                "content": [{"type": "text", "text": "Recipient address rejected"}]}}).encode()))
        said = "Recipient address rejected"
    text = call_error("send_message", SEND | {"request_id": "r-1"})
    assert said in text and "sent_unconfirmed" not in text
    assert google.sent == [] and not log.exists()
    assert call("send_message", SEND | {"request_id": "r-1"}) == {
        "message_id": "sent-1", "already_sent": False}


def test_control_a_send_google_never_received_is_an_error(served, google, log,
                                                          server_world, monkeypatch):
    """Regression control (0.20.0 did the same): Google's port takes no
    connection, so the request never left. A tool error, nothing recorded,
    and the request_id stays free."""
    import dataclasses
    import socket
    from casa_google_signin import GoogleMcp
    closed = socket.socket()
    closed.bind(("127.0.0.1", 0))
    try:
        config = server_world.world.config
        config = dataclasses.replace(config, mcp=dataclasses.replace(
            config.mcp, url=f"http://127.0.0.1:{closed.getsockname()[1]}/mcp"))
        monkeypatch.setattr(served, "_google",
                            GoogleMcp(served._signin.auth.google_grant, config, timeout=5.0))
        text = call_error("send_message", SEND | {"request_id": "r-1"})
    finally:
        closed.close()
    assert "did not answer" in text and text.endswith(" " + CHECK_SENT)
    assert google.requests == [] and not log.exists()


def test_control_a_send_without_request_id_holds_the_sends_lock(served, google, log):
    """Regression control (0.20.0 did the same): with no request_id there
    is no per-id lock, check or receipt, but the send holds the sends lock
    while it is at Google, so an erase meanwhile reports incomplete."""
    google.hold = threading.Event()

    async def scenario():
        send = asyncio.create_task(served.mcp.call_tool("send_message", SEND))
        await _until_held(google)
        with sent_log.no_send_running(served._log.path) as free:
            busy = not free
        google.hold.set()
        await send
        return busy

    assert asyncio.run(scenario()) is True
    google.hold = None
    assert not log.exists()
    assert not (log.parent / sent_log.SEND_IDS_DIR).exists() or not os.listdir(
        log.parent / sent_log.SEND_IDS_DIR)
