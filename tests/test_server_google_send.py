"""send_message, reply and forward through Google's Gmail MCP server, and by
REST when a SendAs alias (from_address) is given.

The served tools (`server.mcp.call_tool`, the async `_tool` wrapper) run over
the real GoogleMcp client against a fake Google on a real local
streamable-HTTP server at 2026-07-28 (the helpers of test_google_mcp.py),
with the three sending tools taking Google's argument shapes and asking
ALLOW_ONCE / DENY_ONCE as Google does. The fake can hold an answered send
mid-call, so two calls can be made to overlap for real. The sent log is the
real one on disk. Fixtures are synthetic.
"""
import asyncio
import base64
import json
import threading
import time
import urllib.parse
from datetime import datetime, timezone
from email import message_from_bytes, policy
from unittest.mock import MagicMock, patch

import pytest
from pydantic import BaseModel

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import InputRequiredResult

from google_mcp import GoogleMcp
from test_google_mcp import (FakeGoogle, TokenEndpoint, Wire, _answers, _auth,
                             _choice, _env, _full, _legacy, _prompt, _serve)

SEND_CHOICES = ["ALLOW_ONCE", "DENY_ONCE"]


class Sent(BaseModel):
    id: str
    threadId: str


def build_send_server(fake):
    server = MCPServer("fake-gmail-send")

    def deliver(tool, ctx):
        choice = _choice(ctx)
        if choice is None:
            return _prompt("Send this email?", SEND_CHOICES)
        if choice != "ALLOW_ONCE":
            raise ToolError("Action canceled")
        if fake.hold is not None:          # the test holds this send mid-call
            fake.holding.set()
            fake.hold.wait(10)
        fake.sent.append(tool)
        return Sent(id=f"sent-{len(fake.sent)}", threadId="thr-9")

    @server.tool()
    def send_message(ctx: Context, to: list[str] | None = None, subject: str = "",
                     body: str = "", htmlBody: str = "", cc: list[str] | None = None,
                     bcc: list[str] | None = None, includeSignature: bool = False,
                     replyThreadId: str = "", replyToMessageId: str = "",
                     attachments: list[dict] | None = None,
                     draftId: str = "") -> Sent | InputRequiredResult:
        return deliver("send_message", ctx)

    @server.tool()
    def reply(messageId: str, ctx: Context, to: list[str] | None = None,
              body: str = "", htmlBody: str = "", cc: list[str] | None = None,
              bcc: list[str] | None = None, includeSignature: bool = False,
              replyAll: bool = False,
              attachments: list[dict] | None = None) -> Sent | InputRequiredResult:
        return deliver("reply", ctx)

    @server.tool()
    def forward(messageId: str, ctx: Context, to: list[str] | None = None,
                forwardText: str = "", htmlBody: str = "", cc: list[str] | None = None,
                bcc: list[str] | None = None, includeSignature: bool = False,
                attachments: list[dict] | None = None) -> Sent | InputRequiredResult:
        return deliver("forward", ctx)

    return server


@pytest.fixture(scope="module")
def _send_server():
    fake = FakeGoogle()
    app = build_send_server(fake).streamable_http_app(
        json_response=True, stateless_http=True)
    server, thread, url = _serve(Wire(app, fake))
    yield fake, url
    server.should_exit = True
    thread.join(5)


@pytest.fixture
def google(_send_server):
    fake, url = _send_server
    fake.reset()
    fake.url = url
    fake.hold = None
    fake.holding = threading.Event()
    yield fake
    if fake.hold is not None:
        fake.hold.set()


@pytest.fixture
def served(google, monkeypatch, tmp_path):
    """The server in service: Google client on the fake, the real sent log,
    a REST client that records (and must stay unused unless from_address)."""
    import server
    from attachments import AttachmentManager
    from sent_log import SentLog
    endpoint = TokenEndpoint(google)
    monkeypatch.setattr("auth.AuthRequest", lambda: endpoint)
    _env(monkeypatch)
    auth = _auth(tmp_path, _full())
    monkeypatch.setattr(server, "_auth", auth)
    monkeypatch.setattr(server, "_authenticated", True)
    monkeypatch.setattr(server, "_google", GoogleMcp(auth.google_grant, url=google.url,
                                                     timeout=5.0))
    monkeypatch.setattr(server, "_log", SentLog(str(tmp_path / "sent_log.json")))
    monkeypatch.setattr(server, "_att", AttachmentManager(str(tmp_path / "data")))
    monkeypatch.setattr(server, "_client", MagicMock(name="rest"))
    return server


def call(name, arguments):
    import server
    result = asyncio.run(server.mcp.call_tool(name, arguments))
    assert not result.is_error, result
    return json.loads(result.content[0].text)


def call_error(name, arguments):
    import server
    with pytest.raises(ToolError) as info:
        asyncio.run(server.mcp.call_tool(name, arguments))
    return str(info.value)


def _rounds(google, tool):
    """The arguments of every tools/call of `tool` Google received."""
    return [r["payload"]["params"]["arguments"] for r in google.calls(tool)]


def _rest_sends(server):
    rest = server._client
    return rest.send_email.call_count + rest.reply_to_message.call_count


def _tools():
    import server
    return {t.name: t for t in asyncio.run(server.mcp.list_tools())}


SEND = {"to": ["a@example.org"], "subject": "Invoice 7", "body": "plain"}
REPLY = {"messageId": "msg-1", "to": ["a@example.org"], "body": "plain"}
FORWARD = {"messageId": "msg-1", "to": ["a@example.org"], "forwardText": "fyi"}
CALLS = {"send_message": SEND, "reply": REPLY, "forward": FORWARD}


# ── Google's confirmation: ALLOW_ONCE in the tool's own call ───────────────

@pytest.mark.parametrize("tool", sorted(CALLS))
def test_send_answers_allow_once(served, google, tool):
    out = call(tool, CALLS[tool])
    assert out == {"message_id": "sent-1", "already_sent": False}
    calls = google.calls(tool)
    assert len(calls) == 2
    assert _answers(calls[0]) == {}
    assert _answers(calls[1])["approval_choice"]["content"] == {
        "approval_choice": "ALLOW_ONCE"}
    assert google.sent == [tool]
    assert _rest_sends(served) == 0


# ── Arguments as Google receives them ──────────────────────────────────────

@pytest.mark.parametrize("tool", sorted(CALLS))
def test_attachment_paths_become_base64_attachments(served, google, tool, tmp_path,
                                                    monkeypatch):
    import casa_handoff
    root = tmp_path / "handoff"
    root.mkdir(mode=0o770)
    monkeypatch.setenv(casa_handoff.HANDOFF_ENV, str(root))
    pdf = casa_handoff.publish("accounting", "q3.pdf", data=b"%PDF-1")["path"]
    blob = casa_handoff.publish("accounting", "data.bin", data=b"\x00\xff")["path"]
    call(tool, CALLS[tool] | {"attachment_paths": [pdf, blob]})
    for arguments in _rounds(google, tool):
        assert arguments["attachments"] == [
            {"filename": "q3.pdf", "content": base64.b64encode(b"%PDF-1").decode(),
             "mimeType": "application/pdf"},
            {"filename": "data.bin", "content": base64.b64encode(b"\x00\xff").decode(),
             "mimeType": "application/octet-stream"}]
        assert "attachment_paths" not in arguments


def test_send_message_passes_googles_arguments(served, google):
    arguments = {"to": ["a@example.org", "b@example.org"], "subject": "Invoice 7",
                 "body": "plain", "htmlBody": "<p>html</p>", "cc": ["c@example.org"],
                 "bcc": ["d@example.org"], "includeSignature": True,
                 "replyThreadId": "thr-1", "replyToMessageId": "msg-1"}
    call("send_message", arguments | {"request_id": "r-1"})
    assert _rounds(google, "send_message") == [arguments, arguments]


def test_unset_optional_arguments_are_left_out(served, google):
    call("send_message", {"to": ["a@example.org"], "subject": "S", "cc": [], "bcc": []})
    call("forward", {"messageId": "msg-1", "to": ["a@example.org"]})
    assert _rounds(google, "send_message")[-1] == {"to": ["a@example.org"], "subject": "S"}
    assert _rounds(google, "forward")[-1] == {"messageId": "msg-1", "to": ["a@example.org"]}


@pytest.mark.parametrize("extra", [{}, {"cc": []}, {"cc": ["c@example.org"]},
                                   {"cc": ["c@example.org"], "bcc": ["d@example.org"]}])
def test_reply_never_uses_google_default_recipients(served, google, extra):
    call("reply", REPLY | extra)
    for arguments in _rounds(google, "reply"):
        assert "replyAll" not in arguments
        assert arguments["to"] == ["a@example.org"]
        assert arguments.get("cc") == (extra.get("cc") or None)
        assert ("cc" in arguments) == bool(extra.get("cc"))
        assert arguments["messageId"] == "msg-1"


def test_forward_text_reaches_google(served, google):
    call("forward", {"messageId": "msg-1", "to": ["a@example.org"],
                     "forwardText": "See below", "htmlBody": "<p>See below</p>",
                     "cc": ["c@example.org"], "includeSignature": True})
    assert _rounds(google, "forward")[-1] == {
        "messageId": "msg-1", "to": ["a@example.org"], "forwardText": "See below",
        "htmlBody": "<p>See below</p>", "cc": ["c@example.org"], "includeSignature": True}


def test_json_shaped_strings_arrive_as_sent(served, google):
    """Text, and text inside a list, reaches Google as the agent sent it."""
    arguments = {"to": ["1234567890@example.org"], "subject": "null", "body": "true",
                 "htmlBody": "[1]", "cc": ["null"], "bcc": ['["a"]']}
    call("send_message", arguments)
    assert _rounds(google, "send_message")[-1] == arguments


# ── The schemas the agent sees ─────────────────────────────────────────────

def test_send_has_no_draft_id_parameter():
    tools = _tools()
    assert "draftId" not in tools["send_message"].input_schema["properties"]
    assert "replyAll" not in tools["reply"].input_schema["properties"]
    assert "attachments" not in set().union(
        *(tools[t].input_schema["properties"] for t in CALLS))
    assert "from_address" not in tools["forward"].input_schema["properties"]


def _array_of_strings(spec):
    options = spec.get("anyOf", [spec])
    arrays = [o for o in options if o.get("type") == "array"]
    assert len(arrays) == 1, spec
    assert arrays[0]["items"] == {"type": "string"}, spec
    assert all(o.get("type") in ("array", "null") for o in options), spec
    return arrays[0]


@pytest.mark.parametrize("tool", sorted(CALLS))
def test_list_parameters_advertised_as_arrays(tool):
    schema = _tools()[tool].input_schema
    for name in ("to", "cc", "bcc", "attachment_paths"):
        _array_of_strings(schema["properties"][name])
    assert schema["properties"]["to"].get("type") == "array"     # never null
    assert "to" in schema["required"]


GOOGLE_ARGS = {
    "send_message": {"to", "subject", "body", "htmlBody", "cc", "bcc", "includeSignature",
                     "replyThreadId", "replyToMessageId"},
    "reply": {"messageId", "to", "body", "htmlBody", "cc", "bcc", "includeSignature"},
    "forward": {"messageId", "to", "forwardText", "htmlBody", "cc", "bcc",
                "includeSignature"},
}
PLUGIN_ARGS = {
    "send_message": {"attachment_paths", "request_id", "from_address"},
    "reply": {"attachment_paths", "request_id", "from_address"},
    "forward": {"attachment_paths", "request_id"},
}
REQUIRED = {"send_message": {"to", "subject"}, "reply": {"messageId", "to"},
            "forward": {"messageId", "to"}}


@pytest.mark.parametrize("tool", sorted(CALLS))
def test_arguments_carry_googles_descriptions(tool):
    import google_args
    schema = _tools()[tool].input_schema
    properties = schema["properties"]
    assert set(properties) == GOOGLE_ARGS[tool] | PLUGIN_ARGS[tool]
    assert set(schema["required"]) == REQUIRED[tool]
    for name in GOOGLE_ARGS[tool]:
        assert properties[name]["description"] == google_args.ARGUMENTS[tool][name], name
    for name in PLUGIN_ARGS[tool]:
        assert "description" not in properties[name], name
    assert properties["to"]["description"].startswith("Required.")
    if tool == "reply":
        assert "default reply recipients are never used" in properties["to"]["description"]


def test_reply_description_says_how_to_reply_to_all():
    description = _tools()["reply"].description
    assert "reply to all" in description and "cc" in description


# ── Refusals before anything is sent ───────────────────────────────────────

@pytest.mark.parametrize("tool", sorted(CALLS))
@pytest.mark.parametrize("to", [[], [""], ["  "]])
def test_empty_to_rejected(served, google, tool, to):
    text = call_error(tool, CALLS[tool] | {"to": to, "request_id": "r-1"})
    assert "to" in text and "recipient" in text
    assert google.calls() == []
    assert served._client.method_calls == []


@pytest.mark.parametrize("tool,field,value", [
    ("send_message", "htmlBody", "<p>x</p>"),
    ("send_message", "includeSignature", True),
    ("send_message", "replyThreadId", "thr-1"),
    ("send_message", "replyToMessageId", "msg-1"),
    ("reply", "htmlBody", "<p>x</p>"),
    ("reply", "includeSignature", True),
])
def test_from_address_rejects_html_signature_threading(served, google, tool, field, value):
    text = call_error(tool, CALLS[tool] | {"from_address": "alias@example.com",
                                           "request_id": "r-1", field: value})
    assert field in text and "from_address" in text
    assert google.calls() == []
    assert served._client.method_calls == []


# ── from_address: the REST path, plain body only ───────────────────────────

def _rest_stack(monkeypatch):
    """A real GmailClient over a stub Gmail service."""
    import server
    from gmail_client import GmailClient
    with patch("gmail_client.build") as build:
        client = GmailClient(MagicMock())
    service = build.return_value
    client._service = service
    messages = service.users.return_value.messages.return_value
    messages.send.return_value.execute.side_effect = lambda: {"id": f"rest-{messages.send.call_count}"}
    messages.get.return_value.execute.return_value = {
        "id": "msg-1", "threadId": "thr-1", "payload": {"headers": [
            {"name": "Subject", "value": "Hello"},
            {"name": "From", "value": "Odd ; Sender <odd@example.net>"},
            {"name": "Message-ID", "value": "<orig@mail.example>"}]}}
    monkeypatch.setattr(server, "_client", client)
    return messages


def _mime(send_call):
    raw = send_call.kwargs["body"]["raw"]
    return message_from_bytes(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)),
                              policy=policy.default)


def _addresses(msg, header):
    return sorted(a.addr_spec for a in msg[header].addresses) if msg[header] else []


def test_from_address_sends_by_rest(served, google, monkeypatch):
    messages = _rest_stack(monkeypatch)
    out = call("send_message", {"to": ["a@example.org", "Bob <b@example.org>"],
                                "subject": "Invoice 7", "body": "plain body",
                                "cc": ["c@example.org"], "bcc": ["d@example.org"],
                                "from_address": "alias@example.com"})
    assert out == {"message_id": "rest-1", "already_sent": False}
    msg = _mime(messages.send.call_args)
    assert _addresses(msg, "To") == ["a@example.org", "b@example.org"]
    assert _addresses(msg, "Cc") == ["c@example.org"]
    assert _addresses(msg, "Bcc") == ["d@example.org"]
    assert _addresses(msg, "From") == ["alias@example.com"]
    assert msg["Subject"] == "Invoice 7"
    assert msg.get_content().strip() == "plain body"

    out = call("reply", {"messageId": "msg-1", "to": ["a@example.org"], "body": "reply body",
                         "cc": ["c@example.org"], "from_address": "alias@example.com"})
    assert out == {"message_id": "rest-2", "already_sent": False}
    assert messages.get.call_args.kwargs["id"] == "msg-1"
    assert messages.send.call_args.kwargs["body"]["threadId"] == "thr-1"
    msg = _mime(messages.send.call_args)
    # Exactly the approved recipients; the original sender is not added.
    assert _addresses(msg, "To") == ["a@example.org"]
    assert _addresses(msg, "Cc") == ["c@example.org"]
    assert msg["Bcc"] is None
    assert _addresses(msg, "From") == ["alias@example.com"]
    assert msg["Subject"] == "Re: Hello"
    assert msg["In-Reply-To"] == "<orig@mail.example>"
    assert msg.get_content().strip() == "reply body"
    assert google.calls() == []


# ── The sent log: one send per request_id ──────────────────────────────────

def test_same_request_id_sends_once(served, google):
    """Two overlapping calls with one request_id: the second waits for the
    first (held mid-call at Google) and then finds it in the log."""
    google.hold = threading.Event()
    arguments = SEND | {"request_id": "r-1"}

    async def scenario():
        first = asyncio.create_task(served.mcp.call_tool("send_message", arguments))
        deadline = time.monotonic() + 10
        while not google.holding.is_set():
            assert time.monotonic() < deadline, "the first send never reached Google"
            await asyncio.sleep(0.01)
        second = asyncio.create_task(served.mcp.call_tool("send_message", arguments))
        await asyncio.sleep(0.5)        # the second call gets as far as it can
        reached = len(google.calls("send_message"))
        google.hold.set()
        return reached, await asyncio.gather(first, second)

    reached, results = asyncio.run(scenario())
    assert reached == 2      # the first call's prompt and answered rounds only
    outs = [json.loads(r.content[0].text) for r in results]
    assert outs == [{"message_id": "sent-1", "already_sent": False},
                    {"message_id": "sent-1", "already_sent": True}]
    assert google.sent == ["send_message"]
    assert len(google.calls("send_message")) == 2


def test_different_request_ids_do_not_wait_for_each_other(served, google):
    google.hold = threading.Event()

    async def scenario():
        first = asyncio.create_task(served.mcp.call_tool(
            "send_message", SEND | {"request_id": "r-1"}))
        deadline = time.monotonic() + 10
        while not google.holding.is_set():
            assert time.monotonic() < deadline
            await asyncio.sleep(0.01)
        second = asyncio.create_task(served.mcp.call_tool(
            "send_message", SEND | {"request_id": "r-2"}))
        deadline = time.monotonic() + 10
        while len(google.calls("send_message")) < 3:
            assert time.monotonic() < deadline, "r-2 waited for r-1"
            await asyncio.sleep(0.01)
        google.hold.set()
        return await asyncio.gather(first, second)

    asyncio.run(scenario())
    assert google.sent == ["send_message", "send_message"]


@pytest.mark.parametrize("tool", sorted(CALLS))
def test_retry_with_cc_bcc_is_already_sent(served, google, tool):
    arguments = CALLS[tool] | {"request_id": "r-1", "cc": ["c@example.org", "Bob <b@example.org>"],
                               "bcc": ["d@example.org"]}
    first = call(tool, arguments)
    assert first == {"message_id": "sent-1", "already_sent": False}
    # The same address sets: other order, other display name, domain case.
    again = call(tool, arguments | {"cc": ["b@EXAMPLE.org", "c@example.org"],
                                    "bcc": ["Hidden <d@example.org>"]})
    assert again == {"message_id": "sent-1", "already_sent": True}
    assert google.sent == [tool]
    # A changed recipient is a new send.
    changed = call(tool, arguments | {"bcc": []})
    assert changed == {"message_id": "sent-2", "already_sent": False}


def test_a_reused_request_id_still_stops_the_first_sends_retry(served, google):
    """Final review A1: send to A, then to B with the same request_id and
    subject; retrying the send to A must not deliver it again."""
    to_a = SEND | {"request_id": "r-1", "to": ["a@example.org"]}
    to_b = SEND | {"request_id": "r-1", "to": ["b@example.org"]}
    assert call("send_message", to_a) == {"message_id": "sent-1", "already_sent": False}
    assert call("send_message", to_b) == {"message_id": "sent-2", "already_sent": False}
    assert call("send_message", to_a) == {"message_id": "sent-1", "already_sent": True}
    assert call("send_message", to_b) == {"message_id": "sent-2", "already_sent": True}
    assert google.sent == ["send_message", "send_message"]
    assert len(google.calls("send_message")) == 4       # two prompts, two answers


def test_a_reply_to_another_message_is_a_new_send(served, google):
    call("reply", REPLY | {"request_id": "r-1"})
    out = call("reply", REPLY | {"request_id": "r-1", "messageId": "msg-2"})
    assert out["already_sent"] is False and google.sent == ["reply", "reply"]


def _seed(tmp_path, records):
    (tmp_path / "sent_log.json").write_text(json.dumps(records))


_NOW = datetime.now(timezone.utc).isoformat()


@pytest.mark.parametrize("record", [
    {"to": "18c2f3a4b5c6d7e8", "subject": "Re: Hello", "cc": [], "bcc": []},   # 0.16.0
    {"to": "18c2f3a4b5c6d7e8", "subject": "Re: Hello"},                        # 0.15.0
    {"to": "18c2f3a4b5c6d7e8", "subject": "Re: Hello", "cc": ["c@example.org"], "bcc": []},
], ids=["0.16.0", "0.15.0", "with-cc"])
@pytest.mark.parametrize("from_address", ["", "alias@example.com"])
def test_legacy_reply_record_counts_as_sent(served, google, tmp_path, record, from_address):
    """A reply_to_thread record keeps the thread ID in `to`; with the same
    request_id, a reply counts as already sent whatever it says now."""
    _seed(tmp_path, {"r-old": {"message_id": "old-reply", "timestamp": _NOW, **record}})
    out = call("reply", REPLY | {"request_id": "r-old", "from_address": from_address})
    assert out == {"message_id": "old-reply", "already_sent": True}
    assert google.calls() == []
    assert served._client.method_calls == []


def test_legacy_reply_record_does_not_block_a_send(served, google, tmp_path):
    _seed(tmp_path, {"r-old": {"message_id": "old-reply", "timestamp": _NOW,
                               "to": "18c2f3a4b5c6d7e8", "subject": "Invoice 7"}})
    out = call("send_message", SEND | {"request_id": "r-old"})
    assert out == {"message_id": "sent-1", "already_sent": False}


@pytest.mark.parametrize("stored_to", ["a@example.org", "Alice <a@example.org>",
                                       "a@EXAMPLE.ORG"])
@pytest.mark.parametrize("version", ["0.16.0", "0.15.0"])
@pytest.mark.parametrize("from_address", ["", "alias@example.com"])
def test_legacy_sent_log_record_blocks_duplicate(served, google, tmp_path, stored_to,
                                                 version, from_address):
    """Review Focus 6: a send_email record (`to` a comma string) stops the
    same request after the upgrade, on either backend."""
    record = {"message_id": "old-send", "timestamp": _NOW, "to": stored_to,
              "subject": "Invoice 7"}
    if version == "0.16.0":
        record |= {"cc": [], "bcc": []}
    _seed(tmp_path, {"r-old": record})
    out = call("send_message", SEND | {"request_id": "r-old", "to": ["a@example.org"],
                                       "from_address": from_address})
    assert out == {"message_id": "old-send", "already_sent": True}
    assert google.calls() == []
    assert served._client.method_calls == []


# ── Failures: nothing recorded ─────────────────────────────────────────────

class _Spy:
    def __init__(self, inner):
        self.inner, self.calls = inner, []

    async def call(self, tool, arguments, **kwargs):
        self.calls.append(tool)
        return await self.inner.call(tool, arguments, **kwargs)


@pytest.mark.parametrize("tool", sorted(CALLS))
def test_send_failure_records_nothing(served, google, monkeypatch, tool):
    """Review Focus 2: Google unavailable on the answered round."""
    spy = _Spy(served._google)
    monkeypatch.setattr(served, "_google", spy)
    record = MagicMock(wraps=served._log.record)
    monkeypatch.setattr(served._log, "record", record)
    google.fault("tools/call", "status", status=503, skip=1)
    text = call_error(tool, CALLS[tool] | {"request_id": "r-1"})
    assert "unavailable" in text and "check Sent" in text
    record.assert_not_called()
    assert spy.calls == [tool]
    assert google.sent == []


def test_sent_unconfirmed_records_nothing_and_says_so(served, google, monkeypatch):
    record = MagicMock(wraps=served._log.record)
    monkeypatch.setattr(served._log, "record", record)
    google.fault("tools/call", "body", skip=1, body=b"not json")
    out = call("send_message", SEND | {"request_id": "r-1"})
    assert out["status"] == "sent_unconfirmed"
    assert "check Sent" in out["message"]
    record.assert_not_called()
    assert google.sent == ["send_message"]


def test_a_completed_send_without_an_id_still_stops_a_retry(served, google, monkeypatch):
    class NoId:
        def __init__(self):
            self.calls = 0

        async def call(self, tool, arguments, **kwargs):
            self.calls += 1
            return {"text": "sent"}       # completed, but no structuredContent id

    fake = NoId()
    monkeypatch.setattr(served, "_google", fake)
    first = call("send_message", SEND | {"request_id": "r-1"})
    again = call("send_message", SEND | {"request_id": "r-1"})
    assert first == {"message_id": "", "already_sent": False}
    assert again == {"message_id": "", "already_sent": True}
    assert fake.calls == 1


def test_a_send_cancelled_while_google_sends_is_still_recorded(served, google):
    """Casa's notifications/cancelled interrupts the handler's anyio scope
    (the SDK's default peer_cancel_mode). Google completes the held send all
    the same, so the log must have it and the retry must not send again."""
    import anyio
    google.hold = threading.Event()
    arguments = SEND | {"request_id": "r-1"}

    async def scenario():
        scope = anyio.CancelScope()

        async def first():
            with scope:
                await served.mcp.call_tool("send_message", arguments)

        async with anyio.create_task_group() as tg:
            tg.start_soon(first)
            deadline = time.monotonic() + 10
            while not google.holding.is_set():
                assert time.monotonic() < deadline, "the first send never reached Google"
                await anyio.sleep(0.01)
            scope.cancel()
            await anyio.sleep(0.2)
            google.hold.set()
        return await served.mcp.call_tool("send_message", arguments)

    retry = anyio.run(scenario)
    assert json.loads(retry.content[0].text) == {"message_id": "sent-1", "already_sent": True}
    assert google.sent == ["send_message"]


# ── Erasure waits out sends (final review A5, rounds 1 and 2) ─────────────
#
# Every send holds the sends lock from before its duplicate check (its wait
# behind an earlier send with the same request_id included) through its
# receipt. An erase meanwhile does nothing and reports incomplete; run again
# once the sends are done, it completes and nothing comes back.

async def _until_held(google):
    deadline = time.monotonic() + 10
    while not google.holding.is_set():
        assert time.monotonic() < deadline, "the send never reached Google"
        await asyncio.sleep(0.01)


def _erase_and_check_nothing_comes_back(served, google, log, eraser):
    erased = call(eraser, {})
    assert erased["erasure"] == "complete", erased["report"]
    assert not log.exists()
    return erased


@pytest.mark.parametrize("eraser", ["erase_gmail_data", "erase_gmail"])
def test_an_erase_during_a_send_at_google_is_incomplete(served, google, tmp_path,
                                                       monkeypatch, eraser):
    """Round 2, Terra S1: the erase used to complete under a held send and
    drop its receipt, so the retry delivered twice."""
    log = tmp_path / "sent_log.json"
    arguments = SEND | {"request_id": "r-1"}
    google.hold = threading.Event()

    async def scenario():
        send = asyncio.create_task(served.mcp.call_tool("send_message", arguments))
        await _until_held(google)
        erased = await served.mcp.call_tool(eraser, {})
        google.hold.set()
        return json.loads(erased.content[0].text), json.loads((await send).content[0].text)

    erased, sent = asyncio.run(scenario())
    assert erased["erasure"] == "incomplete" and "sending an email or saving an attachment" in erased["report"]
    assert sent == {"message_id": "sent-1", "already_sent": False}
    assert call("send_message", arguments) == {"message_id": "sent-1", "already_sent": True}
    assert google.sent == ["send_message"]
    assert len(google.calls("send_message")) == 2
    google.hold = None
    _erase_and_check_nothing_comes_back(served, google, log, eraser)


def test_a_retry_queued_behind_a_send_also_stops_the_erase(served, google, tmp_path):
    """Round 2, Astra S1: the same request_id waiting on the first send's
    per-request lock is a send too; it must neither deliver again nor let
    the erase complete."""
    log = tmp_path / "sent_log.json"
    arguments = SEND | {"request_id": "r-1"}
    google.hold = threading.Event()

    async def scenario():
        first = asyncio.create_task(served.mcp.call_tool("send_message", arguments))
        await _until_held(google)
        queued = asyncio.create_task(served.mcp.call_tool("send_message", arguments))
        await asyncio.sleep(0.3)          # the retry waits on the first send's lock
        erased = await served.mcp.call_tool("erase_gmail_data", {})
        google.hold.set()
        return (json.loads(erased.content[0].text),
                [json.loads(r.content[0].text) for r in await asyncio.gather(first, queued)])

    erased, outs = asyncio.run(scenario())
    assert erased["erasure"] == "incomplete"
    assert outs == [{"message_id": "sent-1", "already_sent": False},
                    {"message_id": "sent-1", "already_sent": True}]
    assert google.sent == ["send_message"]
    assert len(google.calls("send_message")) == 2
    google.hold = None
    _erase_and_check_nothing_comes_back(served, google, log, "erase_gmail_data")
    # A send after a complete erase is recorded as usual.
    assert call("send_message", SEND | {"request_id": "r-2"})["already_sent"] is False
    assert call("send_message", SEND | {"request_id": "r-2"})["already_sent"] is True
    assert "r-2" in json.loads(log.read_text())


def test_an_erase_between_the_check_and_the_send_is_incomplete(served, google, tmp_path,
                                                              monkeypatch):
    """Round 2, Terra S2: an erase run right after the duplicate check (as
    another process could) used to complete, and the send then wrote the
    erased log back."""
    log = tmp_path / "sent_log.json"
    erased = []
    check = served._log.check

    def check_then_erase(*args, **kwargs):
        found = check(*args, **kwargs)
        erased.append(json.loads(served.erase_gmail_data()))
        return found
    monkeypatch.setattr(served._log, "check", check_then_erase)
    out = call("send_message", SEND | {"request_id": "r-1"})
    assert [e["erasure"] for e in erased] == ["incomplete"]
    assert out == {"message_id": "sent-1", "already_sent": False}
    assert call("send_message", SEND | {"request_id": "r-1"})["already_sent"] is True
    assert google.sent == ["send_message"] and len(google.calls("send_message")) == 2
    monkeypatch.setattr(served._log, "check", check)
    _erase_and_check_nothing_comes_back(served, google, log, "erase_gmail_data")


def test_an_erase_during_a_send_by_the_gmail_api_is_incomplete(served, google, tmp_path):
    """The from_address send (REST) takes the same lock."""
    log = tmp_path / "sent_log.json"
    erased = []

    def send_email(*args, **kwargs):
        erased.append(json.loads(served.erase_gmail_data()))
        return "rest-1"
    served._client.send_email.side_effect = send_email
    arguments = SEND | {"request_id": "r-1", "from_address": "alias@example.com"}
    assert call("send_message", arguments) == {"message_id": "rest-1", "already_sent": False}
    assert [e["erasure"] for e in erased] == ["incomplete"]
    assert call("send_message", arguments)["already_sent"] is True
    assert served._client.send_email.call_count == 1 and google.calls() == []
    _erase_and_check_nothing_comes_back(served, google, log, "erase_gmail_data")


def test_a_retry_scheduled_before_an_erase_is_answered_from_its_receipt(served, google,
                                                                        tmp_path):
    """Round 3, Astra S1: the retry is scheduled first and the erase second on
    one event loop. The retry used to yield to a worker thread for its lock
    before checking its receipt; the erase then completed, deleted the
    receipt, and the retry delivered again. It takes the lock before it yields."""
    log = tmp_path / "sent_log.json"
    arguments = SEND | {"request_id": "r-1"}
    assert call("send_message", arguments) == {"message_id": "sent-1", "already_sent": False}

    async def scenario():
        retry = asyncio.create_task(served.mcp.call_tool("send_message", arguments))
        erase = asyncio.create_task(served.mcp.call_tool("erase_gmail_data", {}))
        return [json.loads(r.content[0].text) for r in await asyncio.gather(retry, erase)]

    retried, erased = asyncio.run(scenario())
    assert retried == {"message_id": "sent-1", "already_sent": True}
    assert google.sent == ["send_message"]
    assert len(google.calls("send_message")) == 2
    # Either the erase met the retry (incomplete) or ran after it, leaving nothing.
    assert erased["erasure"] == "incomplete" or not log.exists(), erased


def test_a_send_holds_the_sends_lock_before_it_waits_its_turn(served, google, monkeypatch):
    """The lock is taken before the wait behind an earlier send with the same
    request_id, not after: a retry queued there is a send in progress, and an
    erase between the first send's end and the retry's turn must not run."""
    import sent_log
    seen = []
    real = served._one_send_at_a_time

    def observed(request_id):
        with sent_log.no_send_running(served._log.path) as free:
            seen.append(free)
        return real(request_id)
    monkeypatch.setattr(served, "_one_send_at_a_time", observed)
    call("send_message", SEND | {"request_id": "r-1"})
    assert seen == [False]


def test_a_request_lock_is_only_taken_under_the_sends_lock(served, google, monkeypatch):
    """An erase and the daily cleanup delete the request lock files while
    they hold the sends lock exclusively. That is safe only because a send
    never has one of those files open without holding the sends lock."""
    import sent_log
    seen = []
    real = sent_log.request_lock

    def observed(path, request_id):
        with sent_log.no_send_running(path) as free:
            seen.append(free)
        return real(path, request_id)
    monkeypatch.setattr(sent_log, "request_lock", observed)
    call("send_message", SEND | {"request_id": "r-1"})
    assert seen == [False]


def _request_lock_fails(patched, step, tmp_path):
    """The request_id's lock file cannot be made, opened or locked. Returns
    what each descriptor refused its lock was open on, by descriptor."""
    refused = {}
    import fcntl
    import os
    import sent_log
    folder = str(tmp_path / sent_log.SEND_IDS_DIR)
    if step == "makedirs":
        real_makedirs = os.makedirs

        def makedirs(name, *args, **kwargs):
            if str(name) == folder:
                raise OSError(28, "No space left on device")
            return real_makedirs(name, *args, **kwargs)
        patched.setattr(os, "makedirs", makedirs)
    elif step == "open":
        real_open = os.open

        def os_open(path, *args, **kwargs):
            if str(path).startswith(folder + os.sep):
                raise OSError(24, "Too many open files")
            return real_open(path, *args, **kwargs)
        patched.setattr(os, "open", os_open)
    else:
        class Fcntl:
            def __getattr__(self, attribute):
                return getattr(fcntl, attribute)

            def flock(self, fd, operation):
                if operation == fcntl.LOCK_EX | fcntl.LOCK_NB:
                    refused[fd] = os.fstat(fd)
                    raise OSError(37, "No locks available")
                return fcntl.flock(fd, operation)
        patched.setattr(sent_log, "fcntl", Fcntl())
    return refused


def _still_open_on(fd, file) -> bool:
    """Whether descriptor `fd` is still open on `file` (an os.stat_result)."""
    import os
    try:
        return os.path.samestat(os.fstat(fd), file)
    except OSError:
        return False


@pytest.mark.parametrize("from_address", ["", "alias@example.com"])
@pytest.mark.parametrize("step,reason", [("makedirs", "No space left on device"),
                                         ("open", "Too many open files"),
                                         ("flock", "No locks available")])
def test_a_request_lock_that_cannot_be_taken_sends_nothing(served, google, monkeypatch,
                                                            tmp_path, step, reason,
                                                            from_address):
    """Without the lock, another session may be sending this request_id
    right now. The call fails before anything is sent and says why, and it
    lets go of the sends lock and of this process's lock for the request_id:
    an erase can run, and the same request_id is sent by the next call."""
    import sent_log
    arguments = SEND | {"request_id": "r-1"} | (
        {"from_address": from_address} if from_address else {})
    served._client.send_email.return_value = "rest-1"
    with monkeypatch.context() as patched:
        refused = _request_lock_fails(patched, step, tmp_path)
        text = call_error("send_message", arguments)
    # The descriptor refused its lock is closed, not left open on the lock
    # file: each failure would otherwise cost the process one descriptor.
    assert len(refused) == (1 if step == "flock" else 0)
    assert [fd for fd, file in refused.items() if _still_open_on(fd, file)] == []
    assert "lock for this request_id could not be taken" in text
    assert reason in text and "Nothing was sent" in text
    assert google.calls() == [] and served._client.send_email.call_count == 0
    assert not (tmp_path / "sent_log.json").exists()
    assert served._send_locks == {}
    with sent_log.no_send_running(served._log.path) as free:
        assert free
    first = call("send_message", arguments)
    assert first["already_sent"] is False
    assert call("send_message", arguments) == {"message_id": first["message_id"],
                                               "already_sent": True}
    assert len(google.sent) + served._client.send_email.call_count == 1


def test_a_sent_log_write_failure_still_reports_the_send(served, google, monkeypatch):
    def full(*args, **kwargs):
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(served._log, "record", full)
    out = call("send_message", SEND | {"request_id": "r-1"})
    assert out["message_id"] == "sent-1" and out["already_sent"] is False
    assert "sent log could not be written" in out["note"]
    assert "send it again" in out["note"]
    assert google.sent == ["send_message"]


class _OpensButDoesNotRead:
    """A file that opened and then fails every read with an I/O error."""

    def __init__(self, file):
        self._file = file

    def __enter__(self):
        self._file.__enter__()
        return self

    def __exit__(self, *exc):
        return self._file.__exit__(*exc)

    def read(self, *args):
        raise OSError(5, "Input/output error")


@pytest.mark.parametrize("fault", ["open", "read"])
@pytest.mark.parametrize("from_address", ["", "alias@example.com"])
def test_a_sent_log_that_cannot_be_read_sends_nothing(served, google, monkeypatch, tmp_path,
                                                       from_address, fault):
    """A log that could not be opened (no descriptor left, an I/O error) used
    to be renamed to .corrupt and read as empty, so a retry was sent again.
    The call now fails before anything is sent, and the log stays. The same
    holds when the log opens and the read then fails."""
    import sent_log
    arguments = SEND | {"request_id": "r-1"} | (
        {"from_address": from_address} if from_address else {})
    served._client.send_email.return_value = "rest-1"
    first = call("send_message", arguments)
    assert first["already_sent"] is False
    log = tmp_path / "sent_log.json"
    on_disk = log.read_bytes()

    faults = []

    def refuse(file, *args, **kwargs):
        if str(file) != str(log):
            return open(file, *args, **kwargs)
        faults.append(fault)
        if fault == "open":
            raise OSError(5, "Input/output error")
        return _OpensButDoesNotRead(open(file, *args, **kwargs))

    with monkeypatch.context() as patched:
        patched.setattr(sent_log, "open", refuse, raising=False)
        text = call_error("send_message", arguments)
    assert faults == [fault]
    assert "sent log could not be read" in text and "Nothing was sent" in text
    assert len(google.sent) + served._client.send_email.call_count == 1
    assert log.read_bytes() == on_disk
    assert [p.name for p in tmp_path.iterdir() if ".corrupt." in p.name] == []
    assert call("send_message", arguments) == {"message_id": first["message_id"],
                                               "already_sent": True}
    assert len(google.sent) + served._client.send_email.call_count == 1


# ── setup_gmail on the credential the Google tools use (final review A6, A7) ─

class _Endpoint(TokenEndpoint):
    """The token endpoint, refusing by what the refresh asks: `scoped` answers
    invalid_scope to any refresh that names scopes (the grant lacks one);
    `dead` answers invalid_grant to those refresh tokens (revoked)."""

    def __init__(self, google, scoped=None, dead=()):
        super().__init__(google)
        self.scoped, self.dead = scoped, set(dead)

    def __call__(self, url, method="GET", body=None, headers=None, **kwargs):
        raw = body.decode() if isinstance(body, bytes) else body
        asked = dict(urllib.parse.parse_qsl(raw))
        if asked.get("refresh_token") in self.dead:
            self.refuse.append("invalid_grant")
        elif self.scoped and "scope" in asked:
            self.refuse.append(self.scoped)
        return super().__call__(url, method, body, headers, **kwargs)


@pytest.fixture
def setup_seams(served, monkeypatch):
    """Casa's spool and broker, the only fakes: no link outstanding, and a
    minted link is accepted."""
    cb = MagicMock()
    cb.attempts.return_value = []
    cb.pending_mint_times.return_value = []
    monkeypatch.setattr(served, "_cb", cb)
    mints = []
    monkeypatch.setattr(served, "_flow_start", lambda a, c: mints.append(1) or {
        "auth_url": "https://accounts.example/x", "redirect_uri": "https://r",
        "instructions": "open it"})
    monkeypatch.setattr(served, "_deposit_link", lambda slot, url, **kw: "casa-cap-1")
    return mints


def test_setup_probes_the_grant_the_google_tools_refresh(served, google, monkeypatch,
                                                        setup_seams):
    """A6: the grant fails every scoped refresh with invalid_scope but passes
    an unscoped one. setup_gmail must not call that connected: it probes with
    the recorded scopes and asks for the permissions once."""
    endpoint = _Endpoint(google, scoped="invalid_scope")
    monkeypatch.setattr("auth.AuthRequest", lambda: endpoint)
    call_error("send_message", SEND)
    assert google.calls() == []
    out = call("setup_gmail", {})
    assert out["status"] == "permissions_update_needed", out
    assert out["auth_url"] == "casa-cap-1" and setup_seams == [1]
    assert [("scope" in b) for b in endpoint.bodies] == [True, True]
    assert endpoint.minted == []


def test_setup_puts_a_newer_credential_into_service(served, google, monkeypatch,
                                                   setup_seams):
    """A7: another process replaced the revoked credential this one runs on.
    setup_gmail verifies the replacement; the next send must use it."""
    endpoint = _Endpoint(google, dead={"rt-full"})
    monkeypatch.setattr("auth.AuthRequest", lambda: endpoint)
    served._auth.store.write_active(_full(rt="rt-new", generation=20.0))
    out = call("setup_gmail", {})
    assert out["status"] == "already_connected" and setup_seams == []
    sent = call("send_message", SEND)
    assert sent == {"message_id": "sent-1", "already_sent": False}
    assert [b["refresh_token"] for b in endpoint.bodies] == ["rt-new", "rt-new"]
    assert served._auth.active_generation == 20.0


def test_setup_probes_a_legacy_grant_without_scopes(served, google, monkeypatch,
                                                    setup_seams):
    """A6, the other side: a credential that records no scopes is probed
    unscoped, as the REST tools refresh it, and gets one re-consent link."""
    endpoint = _Endpoint(google, scoped="invalid_scope")
    monkeypatch.setattr("auth.AuthRequest", lambda: endpoint)
    served._auth.store.write_active(_legacy())
    out = call("setup_gmail", {})
    assert out["status"] == "permissions_update_needed", out
    # The session first adopts the stored grant (it is not the one in service),
    # then setup probes it: both refreshes unscoped, both of the legacy grant.
    assert [("scope" in b) for b in endpoint.bodies] == [False, False]
    assert {b["refresh_token"] for b in endpoint.bodies} == {"rt-legacy"}
