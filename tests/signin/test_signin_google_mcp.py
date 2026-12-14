"""GoogleMcp against a fake Google MCP server, once for each of two plugin
configurations (one shaped like Google Calendar's, one like Gmail's): the
decision logic is the same for every plugin, only names and texts differ.

The fake is built with the mcp 2.x server API and served over a real local
streamable-HTTP endpoint (uvicorn on 127.0.0.1), so the bearer header, the
2026-07-28 request path and the SDK's input-required loop all run for real.
Faults Google can produce but an SDK server cannot (it validates its own
output) are injected at the HTTP boundary by an ASGI wrapper around the app:
a status before the tool runs, or a rewritten, garbled or late answer after
it ran. Every fixture is synthetic; the shapes follow captures of Google's
servers. Google's 401 carries a JSON-RPC `result` with `isError: true`
(without `resultType` in older captures, with `resultType: "complete"` at
2026-07-28), so only the HTTP status tells it from a tool error.

The grant is a stand-in for the stored sign-in: GoogleMcp asks it for
(access token, scopes in use), forcing a refresh after a 401, and it answers
from a fake token endpoint whose tokens the fake server accepts.
"""
import asyncio
import contextlib
import dataclasses
import json
import socket
import threading
import time
import traceback
from dataclasses import dataclass

import anyio
import httpx2
import mcp_types
import pytest
import uvicorn
from pydantic import BaseModel

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import (UNSUPPORTED_PROTOCOL_VERSION, ElicitRequest,
                       ElicitRequestFormParams, InputRequiredResult)

from casa_google_signin import errors, google_mcp
from casa_google_signin.config import McpConfig, PluginConfig, ToolNames
from casa_google_signin.google_mcp import (ConfirmationRequired, GoogleMcp,
                                           GoogleQuotaExceeded, GoogleSignInNeeded,
                                           GoogleToolError, GoogleUnavailable,
                                           GoogleWriteUnconfirmed)
from casa_google_signin.testing import LeakGuard

USER = "a@example.com"


# ── Two plugin configurations ──────────────────────────────────────────────

@dataclass(frozen=True)
class Profile:
    """A configuration and the names its product's Google server uses for
    the four kinds of tool the tests call."""
    config: PluginConfig
    listing: str     # plain read, no prompt
    write: str       # prompts ALLOW_ONCE / DENY_ONCE; in maybe_done_tools
    remove: str      # prompts ALLOW_ONCE / DENY_ONCE
    read: str        # prompts ALLOW_ONCE / ALLOW_TOOL_ALWAYS / DENY_ONCE


def _no_identity(credentials) -> str:
    raise AssertionError("a call to Google's MCP server never asks whose grant it is")


CALENDAR_LIKE = Profile(
    PluginConfig(
        product="Google Calendar",
        slug="google-calendar",
        env_prefix="GOOGLE_CALENDAR",
        scopes=("https://www.googleapis.com/auth/calendar.calendarlist.readonly",
                "https://www.googleapis.com/auth/calendar.events.freebusy",
                "https://www.googleapis.com/auth/calendar.events.readonly",
                "https://www.googleapis.com/auth/calendar.events",
                "openid",
                "https://www.googleapis.com/auth/userinfo.email"),
        identity=_no_identity,
        tools=ToolNames("setup_google_calendar", "google_calendar_auth_collect",
                        "erase_google_calendar", "erase_google_calendar_data"),
        mcp=McpConfig(
            url="https://calendarmcp.googleapis.com/mcp/v1",
            server_name="Calendar",
            maybe_done_tools=frozenset({"create_event", "update_event", "delete_event",
                                        "respond_to_event"}),
            check_suffix=("Nothing confirms whether the change was made: "
                          "read the entry before trying again."),
            unconfirmed_text=("Google may have made the change, but its answer could not "
                              "be read; read the entry before trying again."))),
    listing="list_events", write="create_event", remove="delete_event", read="get_event")

GMAIL_LIKE = Profile(
    PluginConfig(
        product="Gmail",
        slug="gmail",
        env_prefix="GMAIL",
        scopes=("https://www.googleapis.com/auth/gmail.modify",
                "https://www.googleapis.com/auth/gmail.compose",
                "https://www.googleapis.com/auth/gmail.send",
                "https://www.googleapis.com/auth/gmail.settings.basic"),
        identity=_no_identity,
        tools=ToolNames("setup_gmail", "gmail_auth_collect", "erase_gmail",
                        "erase_gmail_data"),
        mcp=McpConfig(
            url="https://gmailmcp.googleapis.com/mcp/v1",
            server_name="Gmail",
            maybe_done_tools=frozenset({"send_message", "reply", "forward"}),
            check_suffix="Nothing confirms whether it went out: check Sent before trying again.",
            unconfirmed_text=("Google may have sent it, but its answer could not be read; "
                              "check Sent before trying again."))),
    listing="list_labels", write="send_message", remove="trash_message", read="get_thread")

PROFILES = {"calendar": CALENDAR_LIKE, "gmail": GMAIL_LIKE}


@pytest.fixture(params=sorted(PROFILES))
def profile(request):
    return PROFILES[request.param]


@pytest.fixture
def texts(profile):
    return profile.config.texts


# ── The fake Google ────────────────────────────────────────────────────────

class _Fault:
    def __init__(self, method, kind, skip=0, **spec):
        self.method, self.kind, self.skip, self.spec = method, kind, skip, spec


class FakeGoogle:
    """State shared by the fake server (uvicorn thread) and the test."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.requests = []          # every HTTP request, in arrival order
        self.sent = []              # completed writes
        self.trashed = []
        self.reads = []
        self.valid_tokens = set()   # bearer tokens tools/call accepts
        self.reject_all = False
        # 401 body: Google's JSON-RPC envelope ("no-resultType" as in older
        # captures, "complete" as at 2026-07-28), or none.
        self.auth_envelope = "complete"
        self.faults = []

    def fault(self, method, kind, skip=0, **spec):
        self.faults.append(_Fault(method, kind, skip, **spec))

    def take_fault(self, method):
        for fault in self.faults:
            if fault.method != method:
                continue
            if fault.skip:
                fault.skip -= 1
                return None
            self.faults.remove(fault)
            return fault
        return None

    def calls(self, tool=None):
        out = [r for r in self.requests if r["method"] == "tools/call"]
        if tool is not None:
            out = [r for r in out if r["payload"]["params"]["name"] == tool]
        return out


class Label(BaseModel):
    labelId: str
    name: str


class Labels(BaseModel):
    labels: list[Label]


class Sent(BaseModel):
    id: str
    threadId: str


class Done(BaseModel):
    ok: bool


def _prompt(message, choices):
    return InputRequiredResult(
        input_requests={"approval_choice": ElicitRequest(params=ElicitRequestFormParams(
            message=message,
            requested_schema={
                "type": "object",
                "properties": {"approval_choice": {
                    "type": "string", "title": "Choice",
                    "enum": list(choices), "enumNames": list(choices)}},
                "required": ["approval_choice"]}))},
        request_state="state-1")


def _choice(ctx):
    responses = ctx.input_responses or {}
    answer = responses.get("approval_choice")
    content = getattr(answer, "content", None)
    if content is None and isinstance(answer, dict):
        content = answer.get("content")
    return (content or {}).get("approval_choice")


def build_server(fake):
    """One server answering under both profiles' tool names."""
    server = MCPServer("fake-google")

    def listing() -> Labels:
        return Labels(labels=[Label(labelId="Label_1", name="Projects")])

    def write(to: str, subject: str, body: str,
              ctx: Context) -> Sent | InputRequiredResult:
        choice = _choice(ctx)
        if choice is None:
            return _prompt("Make this change?", ["ALLOW_ONCE", "DENY_ONCE"])
        if not choice.startswith("ALLOW"):
            raise ToolError("Action canceled")
        fake.sent.append({"to": to, "subject": subject, "choice": choice})
        return Sent(id=f"msg-{len(fake.sent)}", threadId="thr-1")

    def remove(messageId: str, ctx: Context) -> Done | InputRequiredResult:
        choice = _choice(ctx)
        if choice is None:
            return _prompt("Remove this item?", ["ALLOW_ONCE", "DENY_ONCE"])
        if choice != "ALLOW_ONCE":
            raise ToolError("Action canceled")
        fake.trashed.append(messageId)
        return Done(ok=True)

    def read(threadId: str, ctx: Context) -> Done | InputRequiredResult:
        choice = _choice(ctx)
        if choice is None:
            return _prompt("Read content from outside the approved list?",
                           ["ALLOW_ONCE", "ALLOW_TOOL_ALWAYS", "DENY_ONCE"])
        if not choice.startswith("ALLOW"):
            raise ToolError("Action canceled")
        fake.reads.append(choice)
        return Done(ok=True)

    for profile in PROFILES.values():
        server.tool(name=profile.listing)(listing)
        server.tool(name=profile.write)(write)
        server.tool(name=profile.remove)(remove)
        server.tool(name=profile.read)(read)

    @server.tool(structured_output=False)
    def plain_text() -> str:
        return "just text"

    @server.tool()
    def failing_tool() -> Done:
        raise ToolError("Filter already exists")

    @server.tool()
    def two_field_prompt(ctx: Context) -> Done | InputRequiredResult:
        # A form with a second field next to the choice: answering only the
        # choice would accept something the caller was never shown in full.
        if _choice(ctx) is None:
            prompt = _prompt("Change this, and how far?", ["ALLOW_ONCE", "DENY_ONCE"])
            schema = prompt.input_requests["approval_choice"].params.requested_schema
            schema["properties"]["scope_of_change"] = {
                "type": "string", "enum": ["THIS_ONE", "ALL"]}
            return prompt
        fake.reads.append("two-field")
        return Done(ok=True)

    @server.tool()
    def free_text_prompt(ctx: Context) -> Done | InputRequiredResult:
        # One field, but free text: there is no choice to answer with.
        if not (ctx.input_responses or {}):
            prompt = _prompt("Why this change?", ["ALLOW_ONCE"])
            schema = prompt.input_requests["approval_choice"].params.requested_schema
            schema["properties"] = {"reason": {"type": "string", "title": "Reason"}}
            schema["required"] = ["reason"]
            return prompt
        fake.reads.append("free-text")
        return Done(ok=True)

    return server


_ENVELOPES = ["complete", "no-resultType", "bare"]


def _401_body(request_id, result_type="complete"):
    result = {"content": [{"type": "text", "text":
                           "Request had invalid authentication credentials."}],
              "isError": True}
    if result_type is not None:
        result["resultType"] = result_type
    return json.dumps({"jsonrpc": "2.0", "id": request_id,
                       "result": result}).encode()


class Wire:
    """ASGI wrapper: records each request and injects the faults."""

    def __init__(self, app, fake, name):
        self.app, self.fake, self.name = app, fake, name

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        chunks = []
        while True:
            message = await receive()
            chunks.append(message.get("body", b""))
            if not message.get("more_body"):
                break
        body = b"".join(chunks)
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        try:
            payload = json.loads(body) if body else None
        except ValueError:
            payload = None
        method = headers.get("mcp-method")
        self.fake.requests.append({"server": self.name,
                                   "method": method, "http": scope["method"],
                                   "auth": headers.get("authorization"),
                                   "payload": payload})
        replayed = False

        async def replay():
            nonlocal replayed
            if replayed:
                return await receive()
            replayed = True
            return {"type": "http.request", "body": body, "more_body": False}

        request_id = payload.get("id") if isinstance(payload, dict) else None
        if method == "tools/call":
            token = (headers.get("authorization") or "").removeprefix("Bearer ")
            if self.fake.reject_all or token not in self.fake.valid_tokens:
                envelope = self.fake.auth_envelope
                out = (b"" if envelope == "bare" else _401_body(
                    request_id, None if envelope == "no-resultType" else envelope))
                return await _respond(send, 401, out, [
                    (b"www-authenticate", b'Bearer error="invalid_token"')])
        fault = self.fake.take_fault(method)
        if fault is None:
            return await self.app(scope, replay, send)
        if fault.kind == "status":
            out = fault.spec.get("body", b"")
            if callable(out):
                out = out(request_id)
            eol = fault.spec.get("sse_eol")
            if eol is not None:     # the same body, as one event of a stream
                return await _respond(send, fault.spec["status"],
                                      _sse([json.loads(out)], eol),
                                      content_type=b"text/event-stream")
            return await _respond(send, fault.spec["status"], out)
        start, parts = {}, []

        async def capture(message):
            if message["type"] == "http.response.start":
                start.update(message)
            elif message["type"] == "http.response.body":
                parts.append(message.get("body", b""))

        await self.app(scope, replay, capture)
        out = b"".join(parts)
        if fault.kind == "delay":
            await asyncio.sleep(fault.spec["seconds"])
        elif fault.kind == "body":
            out = fault.spec["body"]
        elif fault.kind == "rewrite":
            out = json.dumps(fault.spec["fn"](json.loads(out))).encode()
        drop, added = {b"content-length"}, []
        if fault.kind == "sse":     # the same answer, framed as an event stream
            out = _sse([json.loads(out), *fault.spec.get("then", ())],
                       fault.spec.get("eol", "\r\n"))
            drop.add(b"content-type")
            added.append((b"content-type", b"text/event-stream"))
        kept = [(k, v) for k, v in start.get("headers", [])
                if k.lower() not in drop] + added
        try:
            await send({"type": "http.response.start", "status": start["status"],
                        "headers": kept + [(b"content-length", str(len(out)).encode())]})
            await send({"type": "http.response.body", "body": out})
        except Exception:
            pass    # the client gave up first (timeout test)


def _sse(messages, eol):
    """An SSE body carrying each message as one event, lines ended by `eol`."""
    return "".join(f"event: message{eol}data: {json.dumps(m)}{eol}{eol}"
                   for m in messages).encode()


async def _respond(send, status, body, extra=(), content_type=b"application/json"):
    headers = [(b"content-type", content_type),
               (b"content-length", str(len(body)).encode()), *extra]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def _serve(app):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]},
                              daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "fake Google did not start"
        time.sleep(0.01)
    return server, thread, f"http://127.0.0.1:{port}/mcp"


@pytest.fixture(scope="module")
def _servers():
    fake = FakeGoogle()
    started = {}
    for name, json_response in (("json", True), ("sse", False)):
        app = build_server(fake).streamable_http_app(
            json_response=json_response, stateless_http=True)
        started[name] = _serve(Wire(app, fake, name))
    yield fake, {name: url for name, (_, _, url) in started.items()}
    for server, thread, _ in started.values():
        server.should_exit = True
        thread.join(5)


@pytest.fixture
def google(_servers):
    fake, urls = _servers
    fake.reset()
    fake.urls = urls
    fake.url = urls["json"]
    return fake


# ── The grant ──────────────────────────────────────────────────────────────

_REFUSALS = {
    "invalid_grant": errors.RefreshTerminal,
    "invalid_client": errors.RefreshConfigError,
    "invalid_scope": errors.RefreshScopeError,
    "temporarily_unavailable": errors.RefreshRetryable,
}


class TokenEndpoint:
    """The OAuth token endpoint. Every access token it mints is registered as
    valid at the fake Google, the way Google accepts what its own token
    endpoint issued. `refuse` queues OAuth error codes for the next
    refreshes; each is raised as the library's refresh error for it."""

    def __init__(self, google):
        self.google = google
        self.minted = []
        self.bodies = []
        self.refuse = []

    def refresh(self, refresh_token):
        self.bodies.append({"grant_type": "refresh_token", "refresh_token": refresh_token})
        if self.refuse:
            code = self.refuse.pop(0)
            raise _REFUSALS[code](f"{code}: refused")
        token = f"at-{len(self.minted) + 1}"
        self.minted.append(token)
        self.google.valid_tokens.add(token)
        return token


class Grant:
    """Stands in for the stored sign-in. As the real one: no access token
    until the first call (a just-activated sign-in has none), a refresh when
    asked to force one, and no refresh at all for a grant that lacks a
    configured scope (the caller refuses it before sending anything)."""

    def __init__(self, endpoint, config, scopes=None, refresh_token="rt-full"):
        self.endpoint, self.config = endpoint, config
        self.scopes = tuple(config.scopes if scopes is None else scopes)
        self.refresh_token = refresh_token
        self.token = None
        self.asked = []             # force_refresh of every call, in order

    def __call__(self, force_refresh=False):
        self.asked.append(force_refresh)
        if self.config.missing_scopes(self.scopes):
            return self.token, self.scopes
        if force_refresh or self.token is None:
            self.token = self.endpoint.refresh(self.refresh_token)
        return self.token, self.scopes


@pytest.fixture
def endpoint(google):
    return TokenEndpoint(google)


def _at(config, url):
    return dataclasses.replace(config, mcp=dataclasses.replace(config.mcp, url=url))


def _client(profile, endpoint, url, *, scopes=None, timeout=5.0):
    config = _at(profile.config, url)
    return GoogleMcp(Grant(endpoint, config, scopes), config, timeout=timeout)


@pytest.fixture
def client(profile, google, endpoint):
    return _client(profile, endpoint, google.url)


def run(coro):
    return anyio.run(lambda: coro)


def _answers(request):
    return (request["payload"]["params"].get("inputResponses") or {})


# ── Plain calls ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("framing", ["json", "sse"])
def test_plain_call_returns_structured_content(profile, google, endpoint, framing):
    client = _client(profile, endpoint, google.urls[framing])
    result = run(client.call(profile.listing, {}))
    assert result == {"labels": [{"labelId": "Label_1", "name": "Projects"}]}
    assert len(google.calls()) == 1


@pytest.mark.parametrize("kind", ["read", "write"])
def test_an_answer_only_the_sdk_could_read_is_still_the_outcome(profile, google, client,
                                                                kind):
    """An event stream whose lines end in a bare CR is valid SSE, and its
    result is Google's answer. (0.1.0's response record could not read that
    framing and the SDK's reading was the outcome; the record reads it now,
    and the test after this one keeps the SDK's reading covered.)"""
    if kind == "read":
        google.fault("tools/call", "sse", eol="\r")
        result = run(client.call(profile.listing, {}))
        assert result == {"labels": [{"labelId": "Label_1", "name": "Projects"}]}
    else:
        google.fault("tools/call", "sse", skip=1, eol="\r")
        result = run(client.call(profile.write, dict(_SEND), confirm="once"))
        assert result == {"id": "msg-1", "threadId": "thr-1"}
        assert len(google.sent) == 1


@pytest.mark.parametrize("kind", ["read", "write"])
def test_a_result_the_response_record_could_not_read_is_the_sdks(profile, google, client,
                                                                 monkeypatch, kind):
    """Whatever keeps the record from reading an answer the SDK reads: the
    SDK's result is Google's answer."""
    decisions = []
    decide = GoogleMcp._decide

    def recording(self, tool, arguments, state, sdk_result, sdk_error):
        decisions.append((sdk_result, sdk_error))
        return decide(self, tool, arguments, state, sdk_result, sdk_error)
    monkeypatch.setattr(GoogleMcp, "_decide", recording)
    monkeypatch.setattr(google_mcp, "_parse_body", lambda body, content_type: None)
    if kind == "read":
        result = run(client.call(profile.listing, {}))
        assert result == {"labels": [{"labelId": "Label_1", "name": "Projects"}]}
    else:
        result = run(client.call(profile.write, dict(_SEND), confirm="once"))
        assert result == {"id": "msg-1", "threadId": "thr-1"}
        assert len(google.sent) == 1
    sdk_result, sdk_error = decisions[-1]
    assert sdk_result is not None and sdk_error is None


def test_result_without_structured_content_returns_text(google, client):
    assert run(client.call("plain_text", {})) == {"text": "just text"}


def test_is_error_result_raises_tool_error(google, client):
    with pytest.raises(GoogleToolError) as info:
        run(client.call("failing_tool", {}))
    assert "Filter already exists" in str(info.value)
    assert isinstance(info.value, ValueError)
    assert len(google.calls()) == 1


def test_exceptions_are_value_errors():
    for cls in (ConfirmationRequired, GoogleSignInNeeded, GoogleQuotaExceeded,
                GoogleUnavailable, GoogleWriteUnconfirmed, GoogleToolError):
        assert issubclass(cls, ValueError)
        assert getattr(errors, cls.__name__) is cls
    assert google_mcp.PROTOCOL == "2026-07-28"


def test_the_call_goes_to_the_configured_server(profile, google, endpoint):
    """No server address is built in: the URL is the configuration's."""
    run(_client(profile, endpoint, google.urls["sse"]).call(profile.listing, {}))
    run(_client(profile, endpoint, google.urls["json"]).call(profile.listing, {}))
    calls = google.calls()
    assert [c["server"] for c in calls] == ["sse", "json"]
    assert all(c["auth"] and c["auth"].startswith("Bearer ") for c in calls)


# ── Confirmations ──────────────────────────────────────────────────────────

_SEND = {"to": USER, "subject": "plugin test", "body": "synthetic"}


def test_prompt_without_confirm_raises_and_sends_no_answer(profile, texts, google, client):
    with pytest.raises(ConfirmationRequired) as info:
        run(client.call(profile.write, dict(_SEND)))
    assert info.value.tool == profile.write
    assert info.value.arguments == _SEND
    assert info.value.choices == ["ALLOW_ONCE", "DENY_ONCE"]
    assert str(info.value) == texts.confirmation
    calls = google.calls()
    assert len(calls) == 1
    assert _answers(calls[0]) == {}
    assert google.sent == []


def test_confirm_once_answers_allow_once(profile, google, client):
    result = run(client.call(profile.write, dict(_SEND), confirm="once"))
    assert result == {"id": "msg-1", "threadId": "thr-1"}
    calls = google.calls()
    assert len(calls) == 2
    assert _answers(calls[0]) == {}
    assert _answers(calls[1])["approval_choice"]["content"] == {
        "approval_choice": "ALLOW_ONCE"}
    assert [s["choice"] for s in google.sent] == ["ALLOW_ONCE"]


def test_confirm_always_answers_allow_tool_always(profile, google, client):
    assert run(client.call(profile.read, {"threadId": "t1"},
                           confirm="always")) == {"ok": True}
    calls = google.calls()
    assert len(calls) == 2
    assert _answers(calls[1])["approval_choice"]["content"] == {
        "approval_choice": "ALLOW_TOOL_ALWAYS"}
    assert google.reads == ["ALLOW_TOOL_ALWAYS"]


def test_always_not_offered_raises(profile, google, client):
    with pytest.raises(ConfirmationRequired) as info:
        run(client.call(profile.remove, {"messageId": "m1"}, confirm="always"))
    assert info.value.choices == ["ALLOW_ONCE", "DENY_ONCE"]
    calls = google.calls()
    assert len(calls) == 1 and _answers(calls[0]) == {}
    assert google.trashed == []


def test_concurrent_calls_keep_their_own_confirm_mode(profile, google, client):
    async def both():
        async def trash():
            with pytest.raises(ConfirmationRequired):
                await client.call(profile.remove, {"messageId": "m1"})
        async with anyio.create_task_group() as tg:
            tg.start_soon(trash)
            tg.start_soon(lambda: client.call(profile.write, dict(_SEND),
                                              confirm="once"))
    run(both())
    assert [s["choice"] for s in google.sent] == ["ALLOW_ONCE"]
    assert google.trashed == []
    assert all(_answers(c) == {} for c in google.calls(profile.remove))


def test_confirm_mode_does_not_leak_into_the_next_call(profile, google, client):
    run(client.call(profile.write, dict(_SEND), confirm="once"))
    with pytest.raises(ConfirmationRequired):
        run(client.call(profile.write, dict(_SEND)))
    assert len(google.sent) == 1


def test_a_prompt_with_more_than_the_choice_is_never_answered(google, client):
    with pytest.raises(ConfirmationRequired):
        run(client.call("two_field_prompt", {}, confirm="once"))
    calls = google.calls()
    assert len(calls) == 1 and _answers(calls[0]) == {}
    assert google.reads == []


def test_a_free_text_prompt_is_never_answered(google, client):
    with pytest.raises(ConfirmationRequired) as info:
        run(client.call("free_text_prompt", {}, confirm="once"))
    assert info.value.choices == []
    calls = google.calls()
    assert len(calls) == 1 and _answers(calls[0]) == {}
    assert google.reads == []


def test_unknown_confirm_mode_is_refused(profile, google, client):
    with pytest.raises(ValueError):
        run(client.call(profile.listing, {}, confirm="yes"))
    assert google.requests == []


# ── A completed write is the outcome, whatever follows ─────────────────────

def _break_output(message):
    message["result"]["structuredContent"].pop("threadId")
    return message


_NOTIFICATION = {"jsonrpc": "2.0", "method": "notifications/message",
                 "params": {"level": "info", "data": "done"}}


@pytest.mark.parametrize("framing,after", [
    ("json", "tools_list_401"), ("sse", "tools_list_401"),
    ("json", "invalid_output"), ("json", "sse_notification_then_tools_list_500")])
def test_completed_send_survives_post_call_failure(profile, google, endpoint,
                                                    monkeypatch, framing, after):
    """Only the hook's record can return the id here: the SDK raised."""
    decisions = []
    decide = GoogleMcp._decide

    def spy(self, tool, arguments, state, sdk_result, sdk_error):
        decisions.append((sdk_result, sdk_error))
        return decide(self, tool, arguments, state, sdk_result, sdk_error)
    monkeypatch.setattr(GoogleMcp, "_decide", spy)
    client = _client(profile, endpoint, google.urls[framing])
    if after == "tools_list_401":
        google.fault("tools/list", "status", status=401,
                     body=lambda request_id: _401_body(request_id))
    elif after == "sse_notification_then_tools_list_500":
        # One event stream: the completed result, then a notification.
        google.fault("tools/call", "sse", skip=1, then=[_NOTIFICATION])
        google.fault("tools/list", "status", status=500)
    else:
        google.fault("tools/call", "rewrite", skip=1, fn=_break_output)
    result = run(client.call(profile.write, dict(_SEND), confirm="once"))
    assert result["id"] == "msg-1"
    sdk_result, sdk_error = decisions[-1]
    assert sdk_result is None and sdk_error is not None   # not the safety net
    assert len(google.sent) == 1
    assert len(google.calls()) == 2          # prompt round + answered round
    assert len(endpoint.minted) == 1         # no refresh, no retry


def test_a_completed_write_without_result_type_is_the_outcome(profile, google, endpoint,
                                                              client):
    """A result with no `resultType` is a completed one, as on a 401 envelope
    from older captures; the write is done, never "Google refused"."""
    def done_without_result_type(message):
        message["result"] = {"content": [{"type": "text", "text": "done"}]}
        return message
    google.fault("tools/call", "rewrite", skip=1, fn=done_without_result_type)
    assert run(client.call(profile.write, dict(_SEND), confirm="once")) == {"text": "done"}
    assert len(google.sent) == 1
    assert len(google.calls()) == 2
    assert len(endpoint.minted) == 1


@pytest.mark.parametrize("envelope", _ENVELOPES)
def test_401_on_answered_round_retries_once_and_sends_once(profile, google, endpoint,
                                                           client, envelope):
    """Google refused the ALLOW_ONCE round itself: nothing was done, so the
    whole call is retried once with a fresh token and writes exactly once."""
    body = b"" if envelope == "bare" else (lambda request_id: _401_body(
        request_id, None if envelope == "no-resultType" else envelope))
    google.fault("tools/call", "status", skip=1, status=401, body=body)
    result = run(client.call(profile.write, dict(_SEND), confirm="once"))
    assert result["id"] == "msg-1"
    assert len(google.sent) == 1
    assert len(google.calls()) == 4
    assert len(endpoint.minted) == 2


def test_unparseable_completed_send_is_sent_unconfirmed(profile, google, endpoint, client):
    google.fault("tools/call", "body", skip=1,
                 body=b'{"jsonrpc": "2.0", "id": 2, "result": {"content": [')
    with pytest.raises(GoogleWriteUnconfirmed) as info:
        run(client.call(profile.write, dict(_SEND), confirm="once"))
    assert str(info.value) == profile.config.mcp.unconfirmed_text
    assert len(google.sent) == 1
    assert len(google.calls()) == 2
    assert len(endpoint.minted) == 1


def test_a_completed_send_answered_with_neither_result_nor_error_is_unconfirmed(
        profile, google, endpoint, client):
    """Valid JSON that is not a JSON-RPC answer is still an answer nobody can
    read: the write ran, so it may have been done, never "Google refused"."""
    google.fault("tools/call", "body", skip=1, body=b'{"jsonrpc": "2.0", "id": 2}')
    with pytest.raises(GoogleWriteUnconfirmed) as info:
        run(client.call(profile.write, dict(_SEND), confirm="once"))
    assert str(info.value) == profile.config.mcp.unconfirmed_text
    assert len(google.sent) == 1
    assert len(google.calls()) == 2


# ── The grant ──────────────────────────────────────────────────────────────

def test_first_call_after_promotion_has_a_bearer_token(profile, google, endpoint):
    grant = Grant(endpoint, _at(profile.config, google.url))
    assert grant.token is None                     # as a fresh activation leaves it
    run(GoogleMcp(grant, grant.config).call(profile.listing, {}))
    first = google.requests[0]
    assert first["auth"] == f"Bearer {endpoint.minted[0]}"
    assert len(google.calls()) == 1


def test_legacy_grant_refused_before_dispatch(profile, texts, google, endpoint):
    client = _client(profile, endpoint, google.url, scopes=())
    with pytest.raises(GoogleSignInNeeded) as info:
        run(client.call(profile.listing, {}))
    assert str(info.value) == texts.mcp_permissions
    assert profile.config.tools.setup in str(info.value)
    assert google.requests == []
    assert endpoint.bodies == []             # no OAuth round trip either


def test_a_grant_missing_one_scope_is_refused_before_dispatch(profile, texts, google,
                                                              endpoint):
    """Not only an empty scope list: any configured scope the grant lacks."""
    client = _client(profile, endpoint, google.url, scopes=profile.config.scopes[:-1])
    with pytest.raises(GoogleSignInNeeded) as info:
        run(client.call(profile.listing, {}))
    assert str(info.value) == texts.mcp_permissions
    assert google.requests == []


def test_legacy_grant_with_failing_token_endpoint_still_names_setup(
        profile, texts, google, endpoint, monkeypatch):
    def unreachable(refresh_token):
        raise AssertionError("the token endpoint must not be called")
    monkeypatch.setattr(endpoint, "refresh", unreachable)
    client = _client(profile, endpoint, google.url, scopes=())
    with pytest.raises(GoogleSignInNeeded) as info:
        run(client.call(profile.listing, {}))
    assert str(info.value) == texts.mcp_permissions
    assert google.requests == []


def test_legacy_grant_with_a_token_still_names_setup(profile, texts, google, endpoint):
    """A grant that lacks a scope is refused even while it holds a token
    Google would accept: the refusal comes before anything is sent."""
    grant = Grant(endpoint, _at(profile.config, google.url), scopes=())
    grant.token = "at-valid"
    google.valid_tokens.add("at-valid")
    with pytest.raises(GoogleSignInNeeded) as info:
        run(GoogleMcp(grant, grant.config).call(profile.listing, {}))
    assert str(info.value) == texts.mcp_permissions
    assert google.requests == []


# ── 401: one refresh, one retry ────────────────────────────────────────────

@pytest.mark.parametrize("envelope", _ENVELOPES)
def test_401_refreshes_once_then_retries(profile, google, endpoint, client, envelope):
    google.auth_envelope = envelope
    run(client.call(profile.listing, {}))             # mints at-1
    google.valid_tokens.discard(endpoint.minted[0])   # Google expires it early

    result = run(client.call(profile.listing, {}))
    assert result["labels"][0]["labelId"] == "Label_1"
    calls = google.calls()
    assert [c["auth"] for c in calls[1:]] == ["Bearer at-1", "Bearer at-2"]
    assert len(endpoint.minted) == 2


@pytest.mark.parametrize("envelope", _ENVELOPES)
def test_second_401_raises_sign_in_needed(profile, texts, google, endpoint, client,
                                          envelope):
    google.auth_envelope = envelope
    google.reject_all = True
    with pytest.raises(GoogleSignInNeeded) as info:
        run(client.call(profile.write, dict(_SEND), confirm="once"))
    assert str(info.value) == texts.mcp_refused
    assert profile.config.tools.setup in str(info.value)
    assert len(google.calls()) == 2
    assert len(endpoint.minted) == 2
    assert google.sent == []


def test_401_then_refused_refresh_gives_sign_in(profile, texts, google, endpoint, client):
    run(client.call(profile.listing, {}))
    google.requests.clear()
    google.valid_tokens.clear()
    endpoint.refuse.append("invalid_grant")
    with pytest.raises(GoogleSignInNeeded) as info:
        run(client.call(profile.listing, {}))
    assert str(info.value) == texts.mcp_dead.format(detail="invalid_grant: refused")
    assert profile.config.tools.setup in str(info.value)
    assert len(google.calls()) == 1


def test_refused_client_gives_sign_in_with_client_hint(profile, texts, google, endpoint,
                                                       client):
    endpoint.refuse.append("invalid_client")
    with pytest.raises(GoogleSignInNeeded) as info:
        run(client.call(profile.listing, {}))
    assert str(info.value) == texts.mcp_client.format(detail="invalid_client: refused")
    assert f"{profile.config.env_prefix}_CLIENT_SECRET" in str(info.value)
    assert isinstance(info.value, ValueError)
    assert google.requests == []


def test_refused_scope_refresh_gives_sign_in(profile, texts, google, endpoint, client):
    endpoint.refuse.append("invalid_scope")
    with pytest.raises(GoogleSignInNeeded) as info:
        run(client.call(profile.listing, {}))
    assert str(info.value) == texts.mcp_dead.format(detail="invalid_scope: refused")
    assert google.requests == []


# ── Quota ──────────────────────────────────────────────────────────────────

def _jsonrpc_exhausted(request_id):
    return json.dumps({"jsonrpc": "2.0", "id": request_id, "error": {
        "code": -32603, "message": "Quota exceeded",
        "data": {"status": "RESOURCE_EXHAUSTED"}}}).encode()


def _result_exhausted(request_id):
    return json.dumps({"jsonrpc": "2.0", "id": request_id, "result": {
        "content": [{"type": "text", "text": "RESOURCE_EXHAUSTED: quota"}],
        "isError": True, "resultType": "complete"}}).encode()


@pytest.mark.parametrize("status,body", [
    (429, b""),
    (200, _jsonrpc_exhausted),
    (200, _result_exhausted),
], ids=["http-429", "jsonrpc-resource-exhausted", "is-error-resource-exhausted"])
def test_quota_exhausted_says_the_limit_was_reached(profile, texts, google, endpoint,
                                                    client, status, body):
    google.fault("tools/call", "status", status=status, body=body)
    with pytest.raises(GoogleQuotaExceeded) as info:
        run(client.call(profile.listing, {}))
    assert str(info.value) == texts.mcp_quota
    assert len(google.calls()) == 1
    assert len(endpoint.minted) == 1


# ── Unavailable: no retry ──────────────────────────────────────────────────

@pytest.mark.parametrize("fault", ["503", "timeout"])
def test_5xx_and_timeout_raise_unavailable_without_retry(profile, google, endpoint, fault):
    client = _client(profile, endpoint, google.url, timeout=0.5)
    if fault == "503":
        google.fault("tools/call", "status", status=503, skip=1)
    else:
        google.fault("tools/call", "delay", skip=1, seconds=1.5)
    with pytest.raises(GoogleUnavailable) as info:
        run(client.call(profile.write, dict(_SEND), confirm="once"))
    assert str(info.value).endswith(" " + profile.config.mcp.check_suffix)
    time.sleep(1.2 if fault == "timeout" else 0)
    assert len(google.calls()) == 2      # prompt round + one answered round
    assert len(endpoint.minted) == 1


def test_connection_refused_is_unavailable(profile, google, endpoint):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    client = _client(profile, endpoint, f"http://127.0.0.1:{port}/mcp", timeout=2.0)
    with pytest.raises(GoogleUnavailable):
        run(client.call(profile.listing, {}))


# ── Each outcome, with its sentence ────────────────────────────────────────

def _jsonrpc_error(message):
    def body(request_id):
        return json.dumps({"jsonrpc": "2.0", "id": request_id, "error": {
            "code": -32001, "message": message}}).encode()
    return body


def test_a_call_google_refuses_says_so_with_its_reason(profile, texts, google, endpoint,
                                                       client):
    google.fault("tools/call", "status", status=403,
                 body=_jsonrpc_error("The caller does not have permission"))
    with pytest.raises(GoogleToolError) as info:
        run(client.call(profile.listing, {}))
    assert str(info.value) == texts.mcp_tool_refused.format(
        tool=profile.listing, status=403, detail="The caller does not have permission")
    assert len(google.calls()) == 1
    assert len(endpoint.minted) == 1     # a refusal is not retried


def test_a_refusal_quoting_resource_exhausted_is_not_a_quota_error(
        profile, texts, google, endpoint, client):
    """Only the JSON-RPC error member can say the quota ran out: a refusal's
    text may quote the item, whatever the item says."""
    quoted = "Cannot update item RESOURCE_EXHAUSTED"

    def body(request_id):
        return json.dumps({"jsonrpc": "2.0", "id": request_id, "result": {
            "content": [{"type": "text", "text": quoted}],
            "isError": True, "resultType": "complete"}}).encode()
    google.fault("tools/call", "status", status=403, body=body)
    with pytest.raises(GoogleToolError) as info:
        run(client.call(profile.listing, {}))
    assert type(info.value) is GoogleToolError
    assert str(info.value) == texts.mcp_tool_refused.format(
        tool=profile.listing, status=403, detail=quoted)
    assert len(google.calls()) == 1
    assert len(endpoint.minted) == 1


def test_an_error_result_without_text_names_the_server(texts, google, client):
    def no_text(message):
        message["result"]["content"] = []
        return message
    google.fault("tools/call", "rewrite", fn=no_text)
    with pytest.raises(GoogleToolError) as info:
        run(client.call("failing_tool", {}))
    assert str(info.value) == texts.mcp_tool_error


def test_an_unreadable_answer_to_a_tool_that_changes_nothing_is_unavailable(
        profile, texts, google, client):
    """Only a tool that may change something gets "may have been done"."""
    assert profile.listing not in profile.config.mcp.maybe_done_tools
    google.fault("tools/call", "body", body=b'{"jsonrpc": "2.0", "id": 1, "result": {')
    with pytest.raises(GoogleUnavailable) as info:
        run(client.call(profile.listing, {}))
    assert str(info.value) == texts.mcp_unreadable
    assert len(google.calls()) == 1


def test_unavailable_for_a_tool_that_changes_nothing_has_no_check_sentence(
        profile, texts, google, client):
    google.fault("tools/call", "status", status=503)
    with pytest.raises(GoogleUnavailable) as info:
        run(client.call(profile.listing, {}))
    assert str(info.value) == texts.mcp_unavailable.format(status=503)


@pytest.mark.parametrize("status", [500, 502])
def test_unavailable_for_a_tool_that_may_change_something_says_what_to_check(
        profile, texts, google, client, status):
    google.fault("tools/call", "status", status=status, skip=1)
    with pytest.raises(GoogleUnavailable) as info:
        run(client.call(profile.write, dict(_SEND), confirm="once"))
    assert str(info.value) == (texts.mcp_unavailable.format(status=status) + " "
                               + profile.config.mcp.check_suffix)


def test_no_answer_to_a_tool_that_changes_nothing_has_no_check_sentence(
        profile, texts, google, endpoint):
    client = _client(profile, endpoint, google.url, timeout=0.5)
    google.fault("tools/call", "delay", seconds=1.5)
    with pytest.raises(GoogleUnavailable) as info:
        run(client.call(profile.listing, {}))
    time.sleep(1.2)
    prefix, _, _ = texts.mcp_no_answer.partition("{detail}")
    assert str(info.value).startswith(prefix)
    assert profile.config.mcp.check_suffix not in str(info.value)


def test_a_refresh_that_fails_for_now_is_unavailable(profile, texts, google, endpoint,
                                                     client):
    endpoint.refuse.append("temporarily_unavailable")
    with pytest.raises(GoogleUnavailable) as info:
        run(client.call(profile.listing, {}))
    assert str(info.value) == texts.mcp_refresh_later.format(
        detail="temporarily_unavailable: refused")
    assert google.requests == []


# ── Every outcome, in one table ────────────────────────────────────────────
#
# What a call answers for what Google did, for a tool that may change
# something (`write`, in `maybe_done_tools`) and one that may not (`read`),
# with `McpConfig.unanswered_write_is_unconfirmed` off and on. A cell marked
# "!" answers differently from 0.1.0 for the same answers of Google; every
# other cell is regression coverage: 0.1.0 answered the same. The mark is in
# the test's id too ("new-in-0.2.0" or "as-0.1.0").

@contextlib.contextmanager
def _listening(answer=b""):
    """A server on this machine that reads each request whole, sends
    `answer` (nothing, when empty) and closes the connection. Yields its
    port and the list of the request lines it read."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    listener.settimeout(0.05)
    read, done = [], threading.Event()

    def serve():
        while not done.is_set():
            try:
                connection, _ = listener.accept()
            except OSError:
                continue                    # nobody yet
            with connection:
                connection.settimeout(5)
                data = b""
                while b"\r\n\r\n" not in data:
                    data += connection.recv(65536)
                head, _, body = data.partition(b"\r\n\r\n")
                lines = head.decode("latin-1").split("\r\n")
                length = next((int(line.split(":", 1)[1]) for line in lines
                               if line.lower().startswith("content-length:")), 0)
                while len(body) < length:
                    body += connection.recv(65536)
                read.append(lines[0])
                if answer:
                    connection.sendall(answer)
    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield listener.getsockname()[1], read
    finally:
        done.set()
        thread.join(5)
        listener.close()


@pytest.fixture
def hangs_up():
    """A server on this machine that reads each request whole and then
    closes the connection without a word. Yields its URL and the list of
    the request lines it read."""
    with _listening() as (port, read):
        yield f"http://127.0.0.1:{port}/mcp", read


@pytest.fixture
def refusing_proxy():
    """`refusing_proxy()`: a proxy on this machine that answers 403 to
    whatever it is asked, a tunnel included. Returns its URL and the list
    of the request lines it read."""
    with contextlib.ExitStack() as stack:
        def start():
            port, read = stack.enter_context(
                _listening(b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n\r\n"))
            return f"http://127.0.0.1:{port}", read
        yield start


@pytest.fixture
def own_server(google):
    """`own_server()`: the fake Google once more, on a port of its own, and
    a `stop()` that returns once that port is closed."""
    stops = []

    def start():
        app = build_server(google).streamable_http_app(json_response=True,
                                                       stateless_http=True)
        server, thread, url = _serve(Wire(app, google, "own"))

        def stop():
            server.should_exit = True
            thread.join(5)
        stops.append(stop)
        return url, stop
    yield start
    for stop in stops:
        stop()


def _closed_port():
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    return f"http://127.0.0.1:{port}/mcp"


_READ_ARGS = {"threadId": "t1"}


@dataclass
class Case:
    """One cell being run: what its arrangement reads, and what it sets."""
    profile: Profile
    kind: str                   # "write" or "read"
    google: FakeGoogle
    endpoint: TokenEndpoint
    grant: Grant
    monkeypatch: object
    hangs_up: tuple
    own_server: object
    refusing_proxy: object
    url: str
    arguments: dict
    confirm: str = "none"
    timeout: float = 5.0
    # What the cell must leave behind, whatever its outcome.
    calls: int = 1                                  # tools/call requests Google received
    grants: tuple = (False,)                        # force_refresh of each grant call
    minted: int = 1                                 # access tokens the token endpoint issued
    sdk_raised: bool | None = None                  # whether the SDK raised in the last attempt
    tool_ran: int | None = None                     # None: once for a result, else never
    received: object = None                         # counts the requests, when not the fake's
    after: object = None                            # run last, whatever happened

    @property
    def tool(self) -> str:
        return self.profile.write if self.kind == "write" else self.profile.read

    @property
    def ran(self) -> int:
        """How many times Google ran the tool."""
        return len(self.google.sent if self.kind == "write" else self.google.reads)


def _reply(**message):
    """A body for a "status" fault: a JSON-RPC answer to the request."""
    def body(request_id):
        return json.dumps({"jsonrpc": "2.0", "id": request_id, **message}).encode()
    return body


def _rpc_error(code):
    return _reply(error={"code": code, "message": "not this time"})


# Each member alone says the request was not run; an answer that holds both
# is no JSON-RPC response, and says nothing.
_RESULT_AND_ERROR = _reply(result={"resultType": "input_required"},
                           error={"code": -32602, "message": "not this time"})

_S401 = dict(kind="status", status=401, body=_401_body)
_S429 = dict(kind="status", status=429)
_S503 = dict(kind="status", status=503)
_LATE = dict(kind="delay", seconds=0.6)             # later than the 0.3 s the client waits
_CR = dict(kind="sse", eol="\r")                    # the fake's own answer, lines ended by a bare CR


def _s200(body, **spec):
    return dict(kind="status", status=200, body=body, **spec)


def _google(*faults, confirm="none", **expected):
    """An arrangement: what Google answers to this call's tools/call
    requests, in order. Each is a fault for `FakeGoogle.fault`, or None
    for the fake's own answer; requests beyond the last get the fake's own.
    `expected` sets what the cell must leave behind (see `Case`)."""
    def arrange(case):
        skip = 0
        for fault in faults:
            if fault is None:
                skip += 1
                continue
            case.google.fault("tools/call", skip=skip, **fault)
            skip = 0
        if _LATE in faults:
            case.timeout = 0.3
            case.after = lambda: time.sleep(0.5)    # the fake has sent its late answer
        case.confirm = confirm
        for name, value in expected.items():
            setattr(case, name, value)
    return arrange


def _nothing_sent(case):
    """The SDK fails before it sends anything: an argument it cannot put
    into JSON."""
    case.arguments = {"unserialisable": object()}
    case.calls = 0


def _reply_dropped(case):
    case.url, read = case.hangs_up
    case.received = lambda: len(read)


def _closed(case):
    case.url, case.calls = _closed_port(), 0


# A name no resolver answers for: what goes to it goes through the proxy.
_BEHIND_A_PROXY = "google.invalid"


def _proxy_refuses(case):
    """Google is reached through a proxy, and the proxy refuses the tunnel:
    the request itself never left this machine."""
    proxy, asked = case.refusing_proxy()
    for name in ("https_proxy", "ALL_PROXY", "all_proxy", "NO_PROXY", "no_proxy"):
        case.monkeypatch.delenv(name, raising=False)
    case.monkeypatch.setenv("HTTPS_PROXY", proxy)
    case.url = f"https://{_BEHIND_A_PROXY}/mcp"
    # What was received is the one tunnel the proxy was asked for.
    case.received = lambda: asked.count(f"CONNECT {_BEHIND_A_PROXY}:443 HTTP/1.1")


def _refresh_fails(code):
    def arrange(case):
        case.grant()                                # the token Google is about to refuse
        case.grant.asked.clear()
        case.endpoint.refuse.append(code)
        case.google.fault("tools/call", **_S401)
        case.grants = (False, True)
    return arrange


def _port_closes_before_the_answer(case):
    """The prompt is answered on a port that has closed since it came."""
    case.url, stop = case.own_server()
    answer = google_mcp._answer_prompt

    async def closing_first(context, params):
        await anyio.to_thread.run_sync(stop)
        return await answer(context, params)
    case.monkeypatch.setattr(google_mcp, "_answer_prompt", closing_first)
    case.confirm = "once"


def _unread(arrange):
    """The same, with a first answer the response record cannot read (the
    SDK still can)."""
    def unread(case):
        parse, bodies = google_mcp._parse_body, []

        def not_the_first(body, content_type):
            bodies.append(body)
            return None if len(bodies) == 1 else parse(body, content_type)
        case.monkeypatch.setattr(google_mcp, "_parse_body", not_the_first)
        arrange(case)
    return unread


def _then_tools_list_401(case):
    """The call completes; the SDK then lists the tools and is refused."""
    case.google.fault("tools/list", "status", status=401, body=_401_body)
    case.confirm, case.calls, case.sdk_raised = "once", 2, True


_RETRIED = dict(grants=(False, True), minted=2)

# (name, arrangement, cells). Cells: one for all four, or
# (write flag off, write flag on, read flag off, read flag on).
_OUTCOMES = [
    # Nothing came back.
    ("nothing-sent", _nothing_sent, "no-answer"),
    ("reply-dropped", _reply_dropped,
     ("no-answer+check", "unconfirmed!", "no-answer", "no-answer")),
    ("reply-late", _google(_LATE),
     ("no-answer+check", "unconfirmed!", "no-answer", "no-answer")),
    ("closed-port", _closed, ("no-answer+check", "no-answer+check", "no-answer", "no-answer")),
    ("proxy-refuses-the-tunnel", _proxy_refuses,
     ("no-answer+check", "no-answer+check", "no-answer", "no-answer")),
    # A 2xx answer that is no result.
    ("2xx-unreadable", _google(_s200(b'{"jsonrpc": "2.0", "id": 1, "result": {')),
     ("unconfirmed", "unconfirmed", "unreadable", "unreadable")),
    ("2xx-result-5", _google(_s200(_reply(result=5))),
     ("unconfirmed!", "unconfirmed!", "refused-200", "refused-200")),
    ("2xx-result-null", _google(_s200(_reply(result=None))),
     ("unconfirmed!", "unconfirmed!", "refused-200", "refused-200")),
    ("2xx-unknown-result-type", _google(_s200(_reply(result={"resultType": "mystery"}))),
     ("unconfirmed!", "unconfirmed!", "refused-200", "refused-200")),
    ("2xx-input-required-nobody-can-use",
     _google(_s200(_reply(result={"resultType": "input_required"}))), "refused-200"),
    ("2xx-jsonrpc-invalid-params", _google(_s200(_rpc_error(-32602))), "refused-200"),
    ("2xx-jsonrpc-internal-error", _google(_s200(_rpc_error(-32603))),
     ("unconfirmed!", "unconfirmed!", "refused-200", "refused-200")),
    ("2xx-jsonrpc-server-defined-error", _google(_s200(_rpc_error(-32001))),
     ("unconfirmed!", "unconfirmed!", "refused-200", "refused-200")),
    ("2xx-jsonrpc-unsupported-protocol-version",
     _google(_s200(_rpc_error(UNSUPPORTED_PROTOCOL_VERSION))), "refused-200"),
    ("2xx-jsonrpc-invalid-params-in-bare-cr-framing",
     _google(_s200(_rpc_error(-32602), sse_eol="\r")), "refused-200!"),
    ("2xx-result-and-error", _google(_s200(_RESULT_AND_ERROR)),
     ("unconfirmed!", "unconfirmed!", "refused-200", "refused-200")),
    ("2xx-result-and-error-in-bare-cr-framing",
     _google(_s200(_RESULT_AND_ERROR, sse_eol="\r")),
     ("unconfirmed", "unconfirmed", "refused-200!", "refused-200!")),
    # 401: one forced refresh, one retry, judged by its own answers.
    ("401-then-refresh-refused", _refresh_fails("invalid_grant"), "sign-in-dead"),
    ("401-then-refresh-fails-for-now", _refresh_fails("temporarily_unavailable"),
     "refresh-later"),
    ("401-then-401", _google(_S401, _S401, calls=2, **_RETRIED), "sign-in-refused"),
    ("401-then-503", _google(_S401, _S503, calls=2, **_RETRIED),
     ("unavailable-503+check", "unconfirmed!", "unavailable-503", "unavailable-503")),
    ("401-then-no-answer", _google(_S401, _LATE, calls=2, **_RETRIED),
     ("no-answer+check", "unconfirmed!", "no-answer", "no-answer")),
    ("401-then-completed", _google(_S401, confirm="once", calls=3, **_RETRIED), "result"),
    # Other statuses.
    ("429", _google(_S429), "quota"),
    ("403", _google(dict(kind="status", status=403,
                          body=_jsonrpc_error("The caller does not have permission"))),
     "refused-403"),
    ("503-no-body", _google(_S503),
     ("unavailable-503+check", "unconfirmed!", "unavailable-503", "unavailable-503")),
    # A 5xx whose body says the request was not run is not "may have been
    # done", with the flag either: nothing was run.
    ("503-jsonrpc-invalid-params", _google(dict(_S503, body=_rpc_error(-32602))),
     ("unavailable-503+check", "unavailable-503+check", "unavailable-503", "unavailable-503")),
    ("503-jsonrpc-internal-error", _google(dict(_S503, body=_rpc_error(-32603))),
     ("unavailable-503+check", "unconfirmed!", "unavailable-503", "unavailable-503")),
    # Prompts.
    ("prompt-unanswered", _google(), "confirmation"),
    ("prompt-answered-completed", _google(confirm="once", calls=2), "result"),
    ("prompt-answered-401-retry-completes",
     _google(None, _S401, confirm="once", calls=4, **_RETRIED), "result"),
    ("prompt-answered-429", _google(None, _S429, confirm="once", calls=2), "quota"),
    ("prompt-answered-503", _google(None, _S503, confirm="once", calls=2),
     ("unavailable-503+check", "unconfirmed!", "unavailable-503", "unavailable-503")),
    ("prompt-answered-connect-failure", _port_closes_before_the_answer,
     ("no-answer+check", "no-answer+check", "no-answer", "no-answer")),
    ("bare-cr-prompt-answered-401",
     _google(_CR, _S401, confirm="once", calls=4, **_RETRIED),
     ("result!", "result!", "result", "result")),
    ("bare-cr-prompt-answered-429", _google(_CR, _S429, confirm="once", calls=2),
     ("quota!", "quota!", "quota", "quota")),
    # An earlier answer the record could not read decides nothing.
    ("unread-prompt-answered-completed",
     _unread(_google(confirm="once", calls=2)), "result"),
    ("unread-prompt-answered-401",
     _unread(_google(None, _S401, confirm="once", calls=4, **_RETRIED)),
     ("result!", "result!", "result", "result")),
    ("unread-prompt-answered-429", _unread(_google(None, _S429, confirm="once", calls=2)),
     ("quota!", "quota!", "quota", "quota")),
    ("unread-prompt-answered-503", _unread(_google(None, _S503, confirm="once", calls=2)),
     ("unavailable-503+check!", "unconfirmed", "unavailable-503", "unavailable-503")),
    ("unread-prompt-answered-403",
     _unread(_google(None, dict(kind="status", status=403,
                                body=_jsonrpc_error("The caller does not have permission")),
                     confirm="once", calls=2)),
     ("refused-403!", "refused-403!", "refused-403", "refused-403")),
    # Google ran the tool and its answer came too late: for a writing tool
    # the sentence says what to check, or (with the flag) unconfirmed.
    ("unread-prompt-answered-no-answer",
     _unread(_google(None, _LATE, confirm="once", calls=2, tool_ran=1)),
     ("no-answer+check!", "unconfirmed", "no-answer", "no-answer")),
    # A completed call is the outcome, whatever the SDK did next.
    ("completed-then-sdk-raises", _then_tools_list_401, "result"),
]

_CELLS = [("write", False), ("write", True), ("read", False), ("read", True)]


def _outcome_cells():
    for name, arrange, cells in _OUTCOMES:
        if isinstance(cells, str):
            cells = (cells,) * 4
        for (kind, flag), cell in zip(_CELLS, cells, strict=True):
            mark = "new-in-0.2.0" if cell.endswith("!") else "as-0.1.0"
            yield pytest.param(arrange, kind, flag, cell.rstrip("!"),
                               id=f"{name}-{kind}-flag-{'on' if flag else 'off'}-{mark}")


def _judge(case, config, outcome, error):
    """`error` is the exception `outcome` names, with its sentence."""
    texts, mcp, said = config.texts, config.mcp, str(error)
    check = " " + mcp.check_suffix
    no_answer = texts.mcp_no_answer.partition("{detail}")[0]
    unavailable = texts.mcp_unavailable.format(status=503)

    def refused(status):
        return said.startswith(texts.mcp_tool_refused.format(
            tool=case.tool, status=status, detail=""))
    kind, holds = {
        "confirmation": (ConfirmationRequired, said == texts.confirmation),
        "unconfirmed": (GoogleWriteUnconfirmed, said == mcp.unconfirmed_text),
        "no-answer": (GoogleUnavailable, said.startswith(no_answer) and check not in said),
        "no-answer+check": (GoogleUnavailable,
                            said.startswith(no_answer) and said.endswith(check)),
        "unavailable-503": (GoogleUnavailable, said == unavailable),
        "unavailable-503+check": (GoogleUnavailable, said == unavailable + check),
        "unreadable": (GoogleUnavailable, said == texts.mcp_unreadable),
        "quota": (GoogleQuotaExceeded, said == texts.mcp_quota),
        "refused-200": (GoogleToolError, refused(200)),
        "refused-403": (GoogleToolError, refused(403)),
        "sign-in-dead": (GoogleSignInNeeded,
                         said == texts.mcp_dead.format(detail="invalid_grant: refused")),
        "sign-in-refused": (GoogleSignInNeeded, said == texts.mcp_refused),
        "refresh-later": (GoogleUnavailable, said == texts.mcp_refresh_later.format(
            detail="temporarily_unavailable: refused")),
    }[outcome]
    assert type(error) is kind and holds, (outcome, type(error).__name__, said)
    if outcome == "confirmation":
        assert error.tool == case.tool and error.arguments == case.arguments
        assert error.choices == (["ALLOW_ONCE", "DENY_ONCE"] if case.kind == "write" else
                                 ["ALLOW_ONCE", "ALLOW_TOOL_ALWAYS", "DENY_ONCE"])


@pytest.mark.parametrize("arrange, kind, flag, outcome", _outcome_cells())
def test_the_outcome_of_a_call(profile, google, endpoint, monkeypatch, hangs_up, own_server,
                               refusing_proxy, arrange, kind, flag, outcome):
    decisions = []
    decide = GoogleMcp._decide

    def recording(self, tool, arguments, state, sdk_result, sdk_error):
        decisions.append((sdk_result, sdk_error))
        return decide(self, tool, arguments, state, sdk_result, sdk_error)
    monkeypatch.setattr(GoogleMcp, "_decide", recording)
    case = Case(profile, kind, google, endpoint, Grant(endpoint, profile.config), monkeypatch,
                hangs_up, own_server, refusing_proxy, url=google.url,
                arguments=dict(_SEND) if kind == "write" else dict(_READ_ARGS))
    arrange(case)
    config = dataclasses.replace(profile.config, mcp=dataclasses.replace(
        profile.config.mcp, url=case.url, unanswered_write_is_unconfirmed=flag))
    client = GoogleMcp(case.grant, config, timeout=case.timeout)
    try:
        if outcome == "result":
            assert run(client.call(case.tool, case.arguments, confirm=case.confirm)) == (
                {"id": "msg-1", "threadId": "thr-1"} if kind == "write" else {"ok": True})
        else:
            with pytest.raises(ValueError) as caught:
                run(client.call(case.tool, case.arguments, confirm=case.confirm))
            _judge(case, config, outcome, caught.value)
    finally:
        if case.after is not None:
            case.after()
    # What the call left behind: the grant calls (a 401 forces one refresh),
    # the requests Google received (a retry among them), the tokens issued,
    # and whether Google ran the tool.
    assert tuple(case.grant.asked) == case.grants
    assert (case.received() if case.received else len(google.calls())) == case.calls
    assert len(endpoint.minted) == case.minted
    assert case.ran == ((1 if outcome == "result" else 0) if case.tool_ran is None
                        else case.tool_ran)
    if case.minted == 2:        # the retry, and only the retry, carried the fresh token
        bearers = [c["auth"] for c in google.calls()]
        refused = bearers.index(f"Bearer {endpoint.minted[1]}")
        assert bearers[:refused] == [f"Bearer {endpoint.minted[0]}"] * refused
        assert bearers[refused:] == [f"Bearer {endpoint.minted[1]}"] * (len(bearers) - refused)
        assert 1 <= refused < len(bearers)
    if case.sdk_raised is not None:
        sdk_result, sdk_error = decisions[-1]
        assert (sdk_error is not None and sdk_result is None) is case.sdk_raised


# ── The answers that say a request was not run ─────────────────────────────

@pytest.mark.parametrize("name", ["PARSE_ERROR", "INVALID_REQUEST", "METHOD_NOT_FOUND",
                                  "INVALID_PARAMS", "HEADER_MISMATCH",
                                  "MISSING_REQUIRED_CLIENT_CAPABILITY",
                                  "UNSUPPORTED_PROTOCOL_VERSION"])
def test_a_2xx_error_that_says_the_request_was_not_processed_is_a_refusal(
        profile, texts, google, client, name):
    """The JSON-RPC codes for a request that never reached the tool, and the
    protocol's own for one refused before dispatch, as the installed
    `mcp_types` names them: nothing was done, so a writing tool is refused,
    not unconfirmed. (The SDK itself lists the tools again and sends the
    call once more after a HEADER_MISMATCH: the second one is the answer.)"""
    sends = 2 if name == "HEADER_MISMATCH" else 1
    for _ in range(sends):
        google.fault("tools/call", "status", status=200,
                     body=_rpc_error(getattr(mcp_types, name)))
    with pytest.raises(GoogleToolError) as info:
        run(client.call(profile.write, dict(_SEND)))
    assert str(info.value) == texts.mcp_tool_refused.format(
        tool=profile.write, status=200, detail="not this time")
    assert len(google.calls()) == sends and google.sent == []


@pytest.mark.parametrize("code", [mcp_types.INTERNAL_ERROR, mcp_types.CONNECTION_CLOSED,
                                  mcp_types.REQUEST_TIMEOUT, -32099, 0, 7, True, "-32602",
                                  None])
def test_any_other_2xx_error_leaves_a_write_unconfirmed(profile, google, client, code):
    google.fault("tools/call", "status", status=200, body=_rpc_error(code))
    with pytest.raises(GoogleWriteUnconfirmed) as info:
        run(client.call(profile.write, dict(_SEND)))
    assert str(info.value) == profile.config.mcp.unconfirmed_text


_INPUT_REQUIRED = {"resultType": "input_required"}
_NOT_PROCESSED = {"code": -32602, "message": "not this time"}


@pytest.mark.parametrize("result", [_INPUT_REQUIRED, {"resultType": "mystery"}, {}, 5, None],
                         ids=["input-required", "unknown-type", "empty", "number", "null"])
@pytest.mark.parametrize("error", [_NOT_PROCESSED, {"code": -32603, "message": "internal"},
                                   5, None],
                         ids=["not-processed", "internal", "number", "null"])
def test_an_answer_with_both_a_result_and_an_error_does_not_say_it_was_not_run(result, error):
    """JSON-RPC answers with one or the other. An answer holding both
    members is not one whose word can be taken, whatever each holds."""
    answer = {"jsonrpc": "2.0", "id": 1, "result": result, "error": error}
    assert google_mcp._says_not_run(answer) is False


def test_each_member_alone_says_the_request_was_not_run():
    assert google_mcp._says_not_run({"jsonrpc": "2.0", "id": 1, "result": _INPUT_REQUIRED}) is True
    assert google_mcp._says_not_run({"jsonrpc": "2.0", "id": 1, "error": _NOT_PROCESSED}) is True


def test_a_quota_error_on_a_2xx_is_still_the_quota_for_a_write(profile, texts, google, client):
    """Quota is judged before "may have been done"."""
    google.fault("tools/call", "status", status=200, body=_jsonrpc_exhausted)
    with pytest.raises(GoogleQuotaExceeded) as info:
        run(client.call(profile.write, dict(_SEND)))
    assert str(info.value) == texts.mcp_quota


# ── Was the request ever sent ──────────────────────────────────────────────

def _request():
    return httpx2.Request("POST", "http://127.0.0.1:9/mcp")


def _caused(error, cause):
    error.__cause__ = cause
    return error


@pytest.mark.parametrize("kind", [httpx2.ConnectError, httpx2.ConnectTimeout,
                                  httpx2.PoolTimeout, httpx2.ProxyError])
@pytest.mark.parametrize("shape", ["itself", "a-group-member", "with-a-cause-below",
                                   "a-cause", "a-cause-inside-a-group-member"])
def test_a_failure_to_connect_for_that_request_means_it_was_never_sent(kind, shape):
    """The httpx2 error that carries the request sits anywhere in what the
    SDK raised: alone, as a member of a group, above the transport's own
    error, or below another error as its cause. A proxy error is one of
    them: httpx2 raises it while the way through the proxy is being opened,
    before the request is written."""
    request = _request()
    failed = kind("no connection", request=request)
    error = {
        "itself": lambda: failed,
        "a-group-member": lambda: ExceptionGroup("task group", [ValueError("x"), failed]),
        "with-a-cause-below": lambda: ExceptionGroup(
            "task group", [_caused(failed, OSError("refused"))]),
        "a-cause": lambda: _caused(RuntimeError("the call failed"), failed),
        "a-cause-inside-a-group-member": lambda: ExceptionGroup("outer", [ExceptionGroup(
            "inner", [_caused(RuntimeError("the call failed"), failed)])]),
    }[shape]()
    assert google_mcp._never_sent(error, request) is True


@pytest.mark.parametrize("error", [
    None,
    RuntimeError("anything"),
    httpx2.ReadTimeout("late", request=None),
    httpx2.ConnectError("no connection"),                         # names no request
    httpx2.ConnectError("no connection", request=_request()),     # another request's failure
    ExceptionGroup("task group", [httpx2.ConnectError("no connection", request=_request())]),
], ids=["no-error", "another-error", "read-timeout", "no-request", "another-request",
        "another-request-in-a-group"])
def test_anything_else_does_not_say_the_request_was_never_sent(error):
    assert google_mcp._never_sent(error, _request()) is False


@pytest.mark.parametrize("kind", [httpx2.ReadTimeout, httpx2.WriteTimeout, httpx2.ReadError,
                                  httpx2.WriteError, httpx2.RemoteProtocolError,
                                  httpx2.LocalProtocolError])
def test_a_failure_after_the_connection_was_made_may_have_been_received(kind):
    request = _request()
    error = ExceptionGroup("task group", [kind("failed", request=request)])
    assert google_mcp._never_sent(error, request) is False


def test_a_cycle_of_causes_ends():
    request = _request()
    first, second = RuntimeError("one"), RuntimeError("two")
    first.__cause__, second.__cause__ = second, first
    assert google_mcp._never_sent(first, request) is False


# ── The response record reads every line end an event stream may use ───────

_ANSWER = {"jsonrpc": "2.0", "id": 1, "result": {"content": [], "resultType": "complete"}}


@pytest.mark.parametrize("eol", ["\r\n", "\n", "\r"], ids=["crlf", "lf", "bare-cr"])
def test_an_event_stream_is_read_with_each_line_end(eol):
    body = _sse([_NOTIFICATION, _ANSWER], eol)
    assert google_mcp._parse_body(body, "text/event-stream") == _ANSWER


def test_an_event_stream_that_mixes_line_ends_is_read():
    body = (b"event: message\r\ndata: " + json.dumps(_NOTIFICATION).encode() + b"\r\n\r\n"
            b"event: message\rdata: " + json.dumps(_ANSWER).encode() + b"\r\r")
    assert google_mcp._parse_body(body, "text/event-stream") == _ANSWER


# ── The confirm modes a plugin allows ──────────────────────────────────────

def _allowing(profile, google, endpoint, modes):
    config = dataclasses.replace(profile.config, mcp=dataclasses.replace(
        profile.config.mcp, url=google.url, confirm_modes=frozenset(modes)))
    grant = Grant(endpoint, config)
    return GoogleMcp(grant, config, timeout=5.0), grant


@pytest.mark.parametrize("modes, refused", [
    ((), ["once", "always"]),
    (("once",), ["always"]),
    (("always",), ["once"]),
    (("once", "always"), []),
], ids=["none-allowed", "once-only", "always-only", "both"])
def test_a_confirm_mode_the_plugin_does_not_allow_is_refused_before_anything_is_asked(
        profile, google, endpoint, modes, refused):
    """Before the grant is asked for a token and before anything is sent."""
    client, grant = _allowing(profile, google, endpoint, modes)
    for mode in refused:
        with pytest.raises(ValueError) as info:
            run(client.call(profile.read, dict(_READ_ARGS), confirm=mode))
        assert type(info.value) is ValueError and repr(mode) in str(info.value)
    assert grant.asked == [] and endpoint.bodies == [] and google.requests == []
    for mode in ("once", "always"):
        if mode not in refused:
            assert run(client.call(profile.read, dict(_READ_ARGS), confirm=mode)) == {"ok": True}


def test_no_confirmation_is_always_a_mode(profile, google, endpoint):
    """With no mode allowed, a call still runs, and a prompt goes unanswered."""
    client, grant = _allowing(profile, google, endpoint, ())
    assert run(client.call(profile.listing, {}))["labels"]
    with pytest.raises(ConfirmationRequired):
        run(client.call(profile.read, dict(_READ_ARGS)))
    assert google.reads == [] and grant.asked == [False, False]


def test_an_unknown_mode_is_refused_whatever_the_plugin_allows(profile, google, endpoint):
    client, grant = _allowing(profile, google, endpoint, ("once", "always"))
    for mode in ("yes", "", None, "ONCE"):
        with pytest.raises(ValueError):
            run(client.call(profile.listing, {}, confirm=mode))
    assert grant.asked == [] and google.requests == []


# ── The bearer of the call never reaches a text ────────────────────────────
#
# Google, or the SDK, can quote the access token a call was made with. Every
# such text the client puts into an exception has that exact value replaced.
# The grant is the test's own here: whatever hands the client its token, the
# token of the call is the one replaced. The test's leak guard is told the
# token before the call, so it also reads every log record and all captured
# output of the call for it.

BEARER = "ya29.echoed-by-google"
PLACEHOLDER = "<Google access token>"


def _bearing(profile, google, guard, token=BEARER):
    config = _at(profile.config, google.url)
    google.valid_tokens.add(token)
    guard.remember(token)
    return GoogleMcp(lambda force_refresh=False: (token, config.scopes), config, timeout=5.0)


def _what_a_traceback_says(error) -> str:
    """Every exception a rendered traceback of `error` prints, as it prints
    it: the error, its cause, its context unless suppressed, the members of
    a group, and theirs. Without the source lines, which quote this file."""
    said, seen = [], set()
    pending = [traceback.TracebackException.from_exception(error)]
    while pending:
        printed = pending.pop()
        if printed is None or id(printed) in seen:
            continue
        seen.add(id(printed))
        said.extend(printed.format_exception_only())
        pending.append(printed.__cause__)
        if not printed.__suppress_context__:
            pending.append(printed.__context__)
        pending.extend(printed.exceptions or ())
    return "".join(said)


def _holds_no_bearer(error, guard, token=BEARER):
    guard.check(error)
    for text in (str(error), repr(error), *map(repr, error.args),
                 _what_a_traceback_says(error)):
        assert token not in text
    assert error.__cause__ is None and error.__context__ is None


def _error_result(text):
    return _reply(result={"content": [{"type": "text", "text": text}],
                          "isError": True, "resultType": "complete"})


@pytest.mark.parametrize("read_by", ["the-record", "the-sdk"])
def test_an_error_result_quoting_the_bearer_is_reported_without_it(profile, google, leak_guard,
                                                                   monkeypatch, read_by):
    if read_by == "the-sdk":
        monkeypatch.setattr(google_mcp, "_parse_body", lambda body, content_type: None)
    google.fault("tools/call", "status", status=200,
                 body=_error_result(f"Token {BEARER} may not do this ({BEARER})"))
    with pytest.raises(GoogleToolError) as info:
        run(_bearing(profile, google, leak_guard).call(profile.listing, {}))
    assert str(info.value) == f"Token {PLACEHOLDER} may not do this ({PLACEHOLDER})"
    _holds_no_bearer(info.value, leak_guard)


def test_a_bearer_that_is_part_of_googles_word_for_quota_does_not_hide_the_quota(
        profile, texts, google, leak_guard):
    """What an answer means is judged on the text as Google sent it. The
    bearer is replaced afterwards, in what goes into an exception: replaced
    first, a bearer that happens to be part of `RESOURCE_EXHAUSTED` would
    take the word apart and turn the quota into a tool's error."""
    google.fault("tools/call", "status", status=200, body=_result_exhausted)
    client = _bearing(profile, google, leak_guard, token="EXHAUSTED")
    with pytest.raises(GoogleQuotaExceeded) as info:
        run(client.call(profile.listing, {}))
    assert type(info.value) is GoogleQuotaExceeded and str(info.value) == texts.mcp_quota
    assert [c["auth"] for c in google.calls()] == ["Bearer EXHAUSTED"]
    _holds_no_bearer(info.value, leak_guard, token="EXHAUSTED")


def test_a_refusal_quoting_the_bearer_is_reported_without_it(profile, texts, google,
                                                             leak_guard):
    google.fault("tools/call", "status", status=403,
                 body=_jsonrpc_error(f"Bearer {BEARER} lacks the permission"))
    with pytest.raises(GoogleToolError) as info:
        run(_bearing(profile, google, leak_guard).call(profile.listing, {}))
    assert str(info.value) == texts.mcp_tool_refused.format(
        tool=profile.listing, status=403, detail=f"Bearer {PLACEHOLDER} lacks the permission")
    _holds_no_bearer(info.value, leak_guard)


def test_what_the_sdk_says_about_an_answer_quoting_the_bearer_is_reported_without_it(
        profile, texts, google, leak_guard):
    """An answer the SDK cannot take: its error quotes what Google sent.

    The SDK also logs such an answer itself, with that error: a record the
    client does not write and the library makes no promise about. So the
    test's guard is told the token once the call is over, and reads the
    client's error."""
    google.fault("tools/call", "status", status=200, body=_reply(result=BEARER))
    with pytest.raises(GoogleToolError) as info:
        run(_bearing(profile, google, LeakGuard()).call(profile.listing, {}))
    leak_guard.remember(BEARER)
    assert str(info.value).startswith(texts.mcp_tool_refused.format(
        tool=profile.listing, status=200, detail=""))
    assert PLACEHOLDER in str(info.value)
    _holds_no_bearer(info.value, leak_guard)


def test_a_request_that_could_not_be_sent_is_reported_without_its_bearer(profile, texts,
                                                                        google, leak_guard):
    """A token no header may carry (it ends in a space): the HTTP client
    refuses the request and quotes the header."""
    token = BEARER + " "
    with pytest.raises(GoogleUnavailable) as info:
        run(_bearing(profile, google, leak_guard, token).call(profile.listing, {}))
    prefix, _, _ = texts.mcp_no_answer.partition("{detail}")
    assert str(info.value).startswith(prefix) and PLACEHOLDER in str(info.value)
    _holds_no_bearer(info.value, leak_guard, token)
    assert google.requests == []


def test_a_choice_quoting_the_bearer_is_offered_without_it(profile, texts, google,
                                                           leak_guard):
    def quoting(message):
        prompt = message["result"]["inputRequests"]["approval_choice"]["params"]
        prompt["requestedSchema"]["properties"]["approval_choice"]["enum"] = [
            "ALLOW_ONCE", f"DENY {BEARER}"]
        return message
    google.fault("tools/call", "rewrite", fn=quoting)
    with pytest.raises(ConfirmationRequired) as info:
        run(_bearing(profile, google, leak_guard).call(profile.write, dict(_SEND), confirm="always"))
    assert info.value.choices == ["ALLOW_ONCE", f"DENY {PLACEHOLDER}"]
    assert str(info.value) == texts.confirmation
    _holds_no_bearer(info.value, leak_guard)
    assert google.sent == []


def test_a_result_is_returned_as_google_gave_it(profile, google):
    """Only the texts of errors are touched: a result is Google's answer.
    (It holds the token, so the guard here is one that watches nothing.)"""
    leak_guard = LeakGuard()
    google.fault("tools/call", "status", status=200, body=_reply(result={
        "content": [{"type": "text", "text": f"made with {BEARER}"}],
        "structuredContent": {"note": f"made with {BEARER}"}, "resultType": "complete"}))
    assert run(_bearing(profile, google, leak_guard).call(profile.listing, {})) == {
        "note": f"made with {BEARER}"}


def test_a_grant_that_hands_out_no_token_leaves_the_texts_alone(profile, texts, google,
                                                                leak_guard):
    """Nothing to replace: the text is not rewritten around an empty value.
    (The HTTP client refuses the header of an empty token.)"""
    with pytest.raises(GoogleUnavailable) as info:
        run(_bearing(profile, google, leak_guard, "").call(profile.listing, {}))
    assert str(info.value) == texts.mcp_no_answer.format(
        detail="LocalProtocolError: Illegal header value b'Bearer '")


@pytest.mark.parametrize("code, kind", [("invalid_grant", GoogleSignInNeeded),
                                        ("invalid_scope", GoogleSignInNeeded),
                                        ("invalid_client", GoogleSignInNeeded),
                                        ("temporarily_unavailable", GoogleUnavailable)])
def test_a_refresh_failure_is_reported_without_the_error_behind_it(profile, google, endpoint,
                                                                  client, code, kind):
    """The sentence quotes the refresh error's text; the error itself does
    not travel with it, neither as its cause nor as its context."""
    endpoint.refuse.append(code)
    with pytest.raises(kind) as info:
        run(client.call(profile.listing, {}))
    assert f"{code}: refused" in str(info.value)
    assert info.value.__cause__ is None and info.value.__suppress_context__ is True
    assert _what_a_traceback_says(info.value) == "".join(
        traceback.format_exception_only(info.value))
