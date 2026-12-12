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
import dataclasses
import json
import socket
import threading
import time
from dataclasses import dataclass

import anyio
import pytest
import uvicorn
from pydantic import BaseModel

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import (ElicitRequest, ElicitRequestFormParams,
                       InputRequiredResult)

from casa_google_signin import errors, google_mcp
from casa_google_signin.config import McpConfig, PluginConfig, ToolNames
from casa_google_signin.google_mcp import (ConfirmationRequired, GoogleMcp,
                                           GoogleQuotaExceeded, GoogleSignInNeeded,
                                           GoogleToolError, GoogleUnavailable,
                                           GoogleWriteUnconfirmed)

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


async def _respond(send, status, body, extra=()):
    headers = [(b"content-type", b"application/json"),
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

    def __call__(self, force_refresh=False):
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
    """An event stream whose lines end in a bare CR is valid SSE: the SDK
    reads it even where the response record cannot, and its result is
    Google's answer."""
    if kind == "read":
        google.fault("tools/call", "sse", eol="\r")
        result = run(client.call(profile.listing, {}))
        assert result == {"labels": [{"labelId": "Label_1", "name": "Projects"}]}
    else:
        google.fault("tools/call", "sse", skip=1, eol="\r")
        result = run(client.call(profile.write, dict(_SEND), confirm="once"))
        assert result == {"id": "msg-1", "threadId": "thr-1"}
        assert len(google.sent) == 1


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
