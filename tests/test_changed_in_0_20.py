"""What 0.20.0 does differently from 0.19.1, as the agent meets it.

0.20.0 carries release 0.2.0 of the shared sign-in library. Its changes
reach the agent through this plugin's tools in how a call to Google's Gmail
MCP server is judged:

1. A send (send_message, reply, forward without from_address) whose last
   answer is a 2xx that neither is a result nor says the request was not run
   is "sent_unconfirmed", with the sentence telling the agent to check Sent
   before trying again. 0.19.1 reported the same answer as Google refusing
   the send.
2. A call is judged by its last answer. 0.19.1 reported a send as
   "sent_unconfirmed" whenever its own record could not read one of
   Google's answers, the confirmation prompt included, whatever Google
   answered after the prompt.
3. An answer framed as an event stream whose lines end in a bare carriage
   return is read. 0.19.1 could not read that framing.
4. An error of Google's that quotes the access token of the call reaches
   the agent with the token replaced.

Each test runs the served tool over the library's real client against the
stand-in for Google of helpers.py, with the real sent log on disk, and says
in its docstring what 0.19.1 did. A send by the Gmail API (from_address)
does not go through that client and is not changed.

Since 0.21.0 a send that comes back "sent_unconfirmed" also keeps a pending
receipt under its request_id, which refuses a retry, and a send Google did
not answer at all is "sent_unconfirmed" too (tests/test_pending_receipt.py);
every other error of a send ends with a sentence on checking Sent
(`_refusal`). The tests below say so where 0.20.0 did otherwise.
"""
import dataclasses
import json

import pytest
from pydantic import BaseModel

from mcp.server.mcpserver.exceptions import ToolError

from casa_google_signin import GoogleMcp
from helpers import FakeGoogleMcp, Wire, call, call_error, serve, unauthorized_body
from signin_config import CONFIG, SENT_LOG_NAME
from test_server_google_send import build_send_server

T = CONFIG.texts
UNCONFIRMED = {"status": "sent_unconfirmed", "message": ("Google did not confirm whether it sent this email, and it may still arrive; "
    "check Sent again after a few minutes, and only if it is still not there send it "
    "with a new request_id.")}
REFUSED = ("Not sent: an earlier send with this request_id may have gone out, or may "
           "still arrive; check Sent again after a few minutes, and send what is "
           "still missing with a new request_id.")

SEND = {"to": ["jo@example.org"], "subject": "Invoice 7", "body": "plain"}
REPLY = {"messageId": "msg-1", "to": ["jo@example.org"], "body": "plain"}
FORWARD = {"messageId": "msg-1", "to": ["kim@example.net"], "forwardText": "fyi"}
CALLS = {"send_message": SEND, "reply": REPLY, "forward": FORWARD}
SENDS = sorted(CALLS)
LABEL = {"messageId": "msg-1", "labelIds": ["Label_9"]}


class Labelled(BaseModel):
    id: str
    labelIds: list[str]


def _build(fake):
    """Google's sending tools as test_server_google_send.py has them, and
    one tool that sends nothing. `fake.label_error` is what that tool fails
    with, given the bearer of the call."""
    server = build_send_server(fake)

    @server.tool()
    def label_message(messageId: str, labelIds: list[str]) -> Labelled:
        if fake.label_error is not None:
            bearer = fake.calls("label_message")[-1]["auth"].removeprefix("Bearer ")
            raise ToolError(fake.label_error(bearer))
        return Labelled(id=messageId, labelIds=labelIds)

    return server


@pytest.fixture(scope="module")
def _google_server():
    fake = FakeGoogleMcp()
    app = _build(fake).streamable_http_app(json_response=True, stateless_http=True)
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
    fake.label_error = None
    return fake


@pytest.fixture
def served(google, server_world):
    """The server in service, its Google client on the stand-in."""
    server_world.use(google)
    server_world.warm()
    return server_world.server


@pytest.fixture
def impatient(served, server_world, monkeypatch):
    """The server's Google client waits 0.5 s for an answer, not 5."""
    config = server_world.world.config
    config = dataclasses.replace(config, mcp=dataclasses.replace(config.mcp,
                                                                 url=server_world.mcp.url))
    monkeypatch.setattr(served, "_google",
                        GoogleMcp(served._signin.auth.google_grant, config, timeout=0.5))
    return served


def _log(server_world) -> dict:
    """The sent log as it is on disk."""
    path = server_world.world.dir / SENT_LOG_NAME
    return json.loads(path.read_text()) if path.exists() else {}


def _answer(**message):
    """Google's answer to the request, replaced by a JSON-RPC message."""
    return lambda answered: {"jsonrpc": "2.0", "id": answered["id"], **message}


def _reply(**message):
    """A body for a "status" fault: a JSON-RPC answer to the request."""
    return lambda request_id: json.dumps(
        {"jsonrpc": "2.0", "id": request_id, **message}).encode()


def _refused(tool, status, detail):
    return T.mcp_tool_refused.format(tool=tool, status=status, detail=detail)


def _told(tool, said):
    """The text the agent reads when `tool` fails with `said`."""
    return f"Error executing tool {tool}: {said}"


def _refusal(tool, said):
    """The text the agent reads when a send fails with `said`: since 0.21.0
    followed by the sentence on Sent (0.20.0 gave `said` alone)."""
    return _told(tool, f"{said} If this does not say why Google refused it, check Sent "
                       "before sending it again.")


# ── 1. A send's 2xx answer that settles nothing ───────────────────────────
#
# Google ran the send (the stand-in sent it) and its answer to the answered
# round is replaced by one of these. None of them says whether the email
# went out.

UNSETTLED = {
    "result-not-an-object": _answer(result=5),
    "result-null": _answer(result=None),
    "unknown-result-type": _answer(result={"resultType": "mystery"}),
    "internal-error": _answer(error={"code": -32603, "message": "Internal error"}),
    "server-defined-error": _answer(error={"code": -32001, "message": "Backend error"}),
    "result-and-error": _answer(result={"resultType": "input_required"},
                                error={"code": -32602, "message": "Invalid params"}),
}


@pytest.mark.parametrize("shape", sorted(UNSETTLED))
@pytest.mark.parametrize("tool", SENDS)
def test_a_send_whose_answer_settles_nothing_is_unconfirmed(served, google, server_world,
                                                            tool, shape):
    """0.19.1 answered the agent with a tool error, "Google refused <tool>
    (HTTP 200): ...", for an email Google may have sent. Now the agent is
    told to check Sent. 0.20.0 recorded nothing for the request_id, so a
    retry with it sent again; since 0.21.0 the sent log keeps a pending
    receipt and the retry is refused without reaching Google."""
    google.fault("tools/call", "rewrite", skip=1, fn=UNSETTLED[shape])
    out = call(tool, CALLS[tool] | {"request_id": "r-1"})
    assert out == UNCONFIRMED
    assert "refused" not in out["message"]
    assert google.sent == [tool]
    assert len(google.calls(tool)) == 2             # the prompt and the answered round
    assert [r.get("pending") for r in _log(server_world)["r-1"]["receipts"]] == [True]

    assert call_error(tool, CALLS[tool] | {"request_id": "r-1"}) == _told(tool, REFUSED)
    assert google.sent == [tool]
    assert len(google.calls(tool)) == 2


# A 2xx answer that says the request was not run is a refusal, as it was:
# nothing was sent, and the agent is told why.

NOT_RUN = {
    "invalid-params": ({"code": -32602, "message": "Invalid params"}, "Invalid params"),
    "method-not-found": ({"code": -32601, "message": "Method not found"}, "Method not found"),
    "invalid-request": ({"code": -32600, "message": "Invalid request"}, "Invalid request"),
}


@pytest.mark.parametrize("shape", sorted(NOT_RUN))
@pytest.mark.parametrize("tool", SENDS)
def test_a_send_google_says_it_did_not_run_is_still_refused(served, google, server_world,
                                                            tool, shape):
    """As in 0.19.1: Google answers the confirmed round with an error that
    says the request never reached the tool."""
    error, detail = NOT_RUN[shape]
    google.fault("tools/call", "status", skip=1, status=200, body=_reply(error=error))
    text = call_error(tool, CALLS[tool] | {"request_id": "r-1"})
    assert text == _refusal(tool, _refused(tool, 200, detail))
    assert google.sent == []
    assert _log(server_world) == {}

    again = call(tool, CALLS[tool] | {"request_id": "r-1"})
    assert again == {"message_id": "sent-1", "already_sent": False}
    assert google.sent == [tool]
    assert _log(server_world)["r-1"]["message_id"] == "sent-1"


# ── 2. The last answer decides ────────────────────────────────────────────
#
# Google's confirmation prompt comes as an event stream that opens with a
# comment line holding a byte that is not UTF-8. The SDK reads past it and
# the plugin answers ALLOW_ONCE; the library's own record of Google's
# answers reads none of that stream. What Google answers to the confirmed
# round decides the send.

_UNREAD_PROMPT = dict(kind="sse", comment=b"\xff")


def _prompt_then(google, prompt, **answered):
    google.fault("tools/call", **prompt)
    google.fault("tools/call", **answered)


@pytest.mark.parametrize("tool", SENDS)
def test_a_401_after_a_prompt_the_record_could_not_read_is_retried(served, google,
                                                                   server_world, tool):
    """0.19.1 reported "sent_unconfirmed" and asked the agent to check Sent,
    though Google had refused the token and sent nothing; the email was not
    sent. Now the token is refreshed, the send is made once and recorded,
    and a retry with the request_id is answered from the log."""
    _prompt_then(google, _UNREAD_PROMPT, kind="status", status=401, body=unauthorized_body)
    out = call(tool, CALLS[tool] | {"request_id": "r-1"})
    assert out == {"message_id": "sent-1", "already_sent": False}
    assert google.sent == [tool]
    rounds = google.calls(tool)
    assert len(rounds) == 4
    assert rounds[0]["auth"] == rounds[1]["auth"] != rounds[2]["auth"] == rounds[3]["auth"]
    assert _log(server_world)["r-1"]["message_id"] == "sent-1"

    again = call(tool, CALLS[tool] | {"request_id": "r-1"})
    assert again == {"message_id": "sent-1", "already_sent": True}
    assert google.sent == [tool]
    assert len(google.calls(tool)) == 4


_NOT_SENT = {
    "429": (dict(kind="status", status=429), lambda tool: T.mcp_quota),
    "403": (dict(kind="status", status=403,
                 body=_reply(error={"code": -32001,
                                    "message": "The caller does not have permission"})),
            lambda tool: _refused(tool, 403, "The caller does not have permission")),
}


@pytest.mark.parametrize("answer", sorted(_NOT_SENT))
@pytest.mark.parametrize("tool", SENDS)
def test_a_send_refused_after_a_prompt_the_record_could_not_read_says_why(
        served, google, server_world, tool, answer):
    """0.19.1 reported each of these as "sent_unconfirmed", whatever Google
    answered to the confirmed round. Now the agent reads Google's own
    answer: the request limit, the refusal, or that the server is
    unavailable with the sentence saying to check Sent. Nothing was sent,
    nothing is recorded, and a retry with the request_id sends. (A 503 is
    unconfirmed since 0.21.0: see the next test.)"""
    fault, said = _NOT_SENT[answer]
    _prompt_then(google, _UNREAD_PROMPT, **fault)
    text = call_error(tool, CALLS[tool] | {"request_id": "r-1"})
    assert text == _refusal(tool, said(tool))
    assert google.sent == []
    assert len(google.calls(tool)) == 2
    assert _log(server_world) == {}

    again = call(tool, CALLS[tool] | {"request_id": "r-1"})
    assert again == {"message_id": "sent-1", "already_sent": False}
    assert google.sent == [tool]
    assert _log(server_world)["r-1"]["message_id"] == "sent-1"


@pytest.mark.parametrize("tool", SENDS)
def test_a_503_after_a_prompt_the_record_could_not_read_is_unconfirmed(
        served, google, server_world, tool):
    """0.19.1: "sent_unconfirmed". 0.20.0: a tool error saying Google's
    server is unavailable, with nothing recorded, so a retry sent. Since
    0.21.0 a 5xx after the request left settles nothing: sent_unconfirmed,
    a pending receipt, and a refused retry."""
    _prompt_then(google, _UNREAD_PROMPT, kind="status", status=503)
    out = call(tool, CALLS[tool] | {"request_id": "r-1"})
    assert out == UNCONFIRMED
    assert [r.get("pending") for r in _log(server_world)["r-1"]["receipts"]] == [True]
    assert call_error(tool, CALLS[tool] | {"request_id": "r-1"}) == _told(tool, REFUSED)
    assert len(google.calls(tool)) == 2


@pytest.mark.parametrize("tool", SENDS)
def test_no_answer_after_a_prompt_the_record_could_not_read_says_to_check_sent(
        impatient, google, server_world, tool):
    """0.19.1: "sent_unconfirmed". 0.20.0: a tool error saying Google's
    server did not answer, with nothing recorded, so a retry with the
    request_id sent a second time; Google did run the send here. Since
    0.21.0: sent_unconfirmed, a pending receipt, and a refused retry."""
    _prompt_then(google, _UNREAD_PROMPT, kind="delay", seconds=1.0)
    out = call(tool, CALLS[tool] | {"request_id": "r-1"})
    assert out == UNCONFIRMED
    assert google.sent == [tool]
    assert [r.get("pending") for r in _log(server_world)["r-1"]["receipts"]] == [True]

    assert call_error(tool, CALLS[tool] | {"request_id": "r-1"}) == _told(tool, REFUSED)
    assert google.sent == [tool]


@pytest.mark.parametrize("tool", SENDS)
def test_a_send_completed_after_a_prompt_the_record_could_not_read_is_recorded(
        served, google, server_world, tool):
    """As in 0.19.1: the completed send is the outcome."""
    google.fault("tools/call", **_UNREAD_PROMPT)
    out = call(tool, CALLS[tool] | {"request_id": "r-1"})
    assert out == {"message_id": "sent-1", "already_sent": False}
    again = call(tool, CALLS[tool] | {"request_id": "r-1"})
    assert again == {"message_id": "sent-1", "already_sent": True}
    assert google.sent == [tool]


# ── 3. An event stream whose lines end in a bare carriage return is read ──

_BARE_CR_PROMPT = dict(kind="sse", eol="\r")


@pytest.mark.parametrize("tool", SENDS)
def test_a_refusal_framed_with_bare_carriage_returns_is_a_refusal(served, google,
                                                                  server_world, tool):
    """0.19.1 could not read the answer and reported "sent_unconfirmed" for
    a send Google said it had not run."""
    google.fault("tools/call", "status", skip=1, status=200, sse_eol="\r",
                 body=_reply(error={"code": -32602, "message": "Invalid params"}))
    text = call_error(tool, CALLS[tool] | {"request_id": "r-1"})
    assert text == _refusal(tool, _refused(tool, 200, "Invalid params"))
    assert google.sent == []
    assert _log(server_world) == {}

    again = call(tool, CALLS[tool] | {"request_id": "r-1"})
    assert again == {"message_id": "sent-1", "already_sent": False}
    assert google.sent == [tool]


@pytest.mark.parametrize("tool", SENDS)
def test_the_request_limit_after_a_bare_cr_prompt_is_the_request_limit(served, google,
                                                                       server_world, tool):
    """0.19.1 could not read the prompt and reported "sent_unconfirmed",
    though Google answered 429 to the confirmed round and sent nothing."""
    _prompt_then(google, _BARE_CR_PROMPT, kind="status", status=429)
    text = call_error(tool, CALLS[tool] | {"request_id": "r-1"})
    assert text == _refusal(tool, T.mcp_quota)
    assert google.sent == []
    assert _log(server_world) == {}


@pytest.mark.parametrize("tool", SENDS)
def test_a_send_answered_in_bare_cr_framing_is_recorded(served, google, server_world, tool):
    """As in 0.19.1: a completed send in that framing is the outcome."""
    google.fault("tools/call", "sse", skip=1, eol="\r")
    out = call(tool, CALLS[tool] | {"request_id": "r-1"})
    assert out == {"message_id": "sent-1", "already_sent": False}
    again = call(tool, CALLS[tool] | {"request_id": "r-1"})
    assert again == {"message_id": "sent-1", "already_sent": True}
    assert google.sent == [tool]


def test_an_error_answer_in_bare_cr_framing_is_googles_refusal(served, google):
    """A tool that sends nothing. 0.19.1: "Google's answer could not be
    read. Try again." Now the agent reads what Google said."""
    google.fault("tools/call", "status", status=200, sse_eol="\r",
                 body=_reply(error={"code": -32602, "message": "Invalid label id"}))
    text = call_error("label_message", LABEL)
    assert text == _told("label_message", _refused("label_message", 200, "Invalid label id"))


# ── 4. The access token of the call is not quoted to the agent ────────────

def test_an_error_of_googles_that_quotes_the_access_token_is_told_without_it(
        served, google, server_world):
    """0.19.1 passed Google's error text on as it came, the token included."""
    google.label_error = lambda bearer: f"The credential {bearer} may not label msg-1."
    text = call_error("label_message", LABEL)
    bearer = google.calls("label_message")[-1]["auth"].removeprefix("Bearer ")
    assert server_world.world.google.behind(bearer) == "rt-1"       # a token Google issued
    assert bearer not in text
    # The stand-in is an SDK server too, and names its own tool in the error.
    assert text == _told("label_message", _told(
        "label_message", "The credential <Google access token> may not label msg-1."))
