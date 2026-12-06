"""GoogleMcp against a fake Google Gmail MCP server.

The fake is built with the vendored mcp 2.x server API and served over a real
local streamable-HTTP endpoint (uvicorn on 127.0.0.1), so the bearer header,
the 2026-07-28 request path and the SDK's input-required loop all run for
real. Faults Google can produce but an SDK server cannot (it validates its own
output) are injected at the HTTP boundary by an ASGI wrapper around the app:
a status before the tool runs, or a rewritten, garbled or late answer after it
ran. Every fixture is synthetic; the shapes follow the live captures. Google's
401 carries a JSON-RPC `result` with `isError: true`: without `resultType` in
the handshake-era capture, with `resultType: "complete"` measured live at
2026-07-28 (Task 4 Step 4), so only the HTTP status tells it from a tool error.
"""
import asyncio
import json
import socket
import threading
import time
import urllib.parse
from unittest.mock import MagicMock

import anyio
import pytest
import uvicorn
from pydantic import BaseModel

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import (ElicitRequest, ElicitRequestFormParams,
                       InputRequiredResult)

import google_mcp
from auth import SCOPES
from google_mcp import (ConfirmationRequired, GoogleMcp, GoogleQuotaExceeded,
                        GoogleSentUnconfirmed, GoogleSignInNeeded,
                        GoogleToolError, GoogleUnavailable)
from token_store import Credential, TokenStore

USER = "user@workspace.example.com"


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
        self.sent = []              # completed sends
        self.trashed = []
        self.valid_tokens = set()   # bearer tokens tools/call accepts
        self.reject_all = False
        # 401 body: Google's JSON-RPC envelope ("no-resultType" as captured
        # handshake-era, "complete" as measured live at 2026-07-28), or none.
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
    server = MCPServer("fake-gmail")

    @server.tool()
    def list_labels() -> Labels:
        return Labels(labels=[Label(labelId="Label_1", name="Projects")])

    @server.tool(structured_output=False)
    def plain_text() -> str:
        return "just text"

    @server.tool()
    def failing_tool() -> Done:
        raise ToolError("Filter already exists")

    @server.tool()
    def send_message(to: str, subject: str, body: str,
                     ctx: Context) -> Sent | InputRequiredResult:
        choice = _choice(ctx)
        if choice is None:
            return _prompt("Send this message?", ["ALLOW_ONCE", "DENY_ONCE"])
        if not choice.startswith("ALLOW"):
            raise ToolError("Action canceled")
        fake.sent.append({"to": to, "subject": subject, "choice": choice})
        return Sent(id=f"msg-{len(fake.sent)}", threadId="thr-1")

    @server.tool()
    def trash_message(messageId: str, ctx: Context) -> Done | InputRequiredResult:
        choice = _choice(ctx)
        if choice is None:
            return _prompt("Trash this message?", ["ALLOW_ONCE", "DENY_ONCE"])
        if choice != "ALLOW_ONCE":
            raise ToolError("Action canceled")
        fake.trashed.append(messageId)
        return Done(ok=True)

    @server.tool()
    def get_thread(threadId: str, ctx: Context) -> Done | InputRequiredResult:
        choice = _choice(ctx)
        if choice is None:
            return _prompt("Read content from outside the approved list?",
                           ["ALLOW_ONCE", "ALLOW_TOOL_ALWAYS", "DENY_ONCE"])
        if not choice.startswith("ALLOW"):
            raise ToolError("Action canceled")
        fake.reads = getattr(fake, "reads", []) + [choice]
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

    def __init__(self, app, fake):
        self.app, self.fake = app, fake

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
        self.fake.requests.append({"method": method, "http": scope["method"],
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
        kept = [(k, v) for k, v in start.get("headers", [])
                if k.lower() != b"content-length"]
        try:
            await send({"type": "http.response.start", "status": start["status"],
                        "headers": kept + [(b"content-length", str(len(out)).encode())]})
            await send({"type": "http.response.body", "body": out})
        except Exception:
            pass    # the client gave up first (timeout test)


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
        started[name] = _serve(Wire(app, fake))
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


# ── The grant: the real GmailAuth wiring over a fake token endpoint ────────

class TokenEndpoint:
    """google-auth transport Request answering the OAuth token endpoint.

    Every access token it mints is registered as valid at the fake Google, the
    way Google accepts what its own token endpoint issued. `refuse` queues
    OAuth error codes for the next refreshes."""

    def __init__(self, google):
        self.google = google
        self.minted = []
        self.bodies = []
        self.refuse = []

    def __call__(self, url, method="GET", body=None, headers=None, **kwargs):
        raw = body.decode() if isinstance(body, bytes) else body
        self.bodies.append(dict(urllib.parse.parse_qsl(raw)))
        response = MagicMock()
        response.headers = {}
        if self.refuse:
            code = self.refuse.pop(0)
            response.status = 400
            response.data = json.dumps({"error": code,
                                        "error_description": "refused"}).encode()
            return response
        token = f"at-{len(self.minted) + 1}"
        self.minted.append(token)
        self.google.valid_tokens.add(token)
        response.status = 200
        response.data = json.dumps({"access_token": token,
                                    "expires_in": 3600}).encode()
        return response


def _env(monkeypatch):
    monkeypatch.setenv("GMAIL_CLIENT_ID", "client-id")
    monkeypatch.setenv("GMAIL_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("GMAIL_USER_EMAIL", USER)


@pytest.fixture
def endpoint(google, monkeypatch):
    ep = TokenEndpoint(google)
    monkeypatch.setattr("auth.AuthRequest", lambda: ep)
    _env(monkeypatch)
    return ep


def _auth(tmp_path, cred=None):
    from auth import GmailAuth
    auth = GmailAuth(str(tmp_path))
    auth.read_env()
    if cred is not None:
        auth.store.write_active(cred)
        # Built the way activate() builds it after a promotion: no access token.
        auth.activate(cred)
    return auth


def _full(rt="rt-full", generation=10.0):
    return Credential(refresh_token=rt, flow="f" * 64, generation=generation,
                      account=USER, scopes=tuple(SCOPES))


def _legacy(rt="rt-legacy"):
    return Credential(refresh_token=rt, flow="a" * 64, generation=5.0,
                      account=USER, scopes=())


@pytest.fixture
def client(google, endpoint, tmp_path):
    auth = _auth(tmp_path, _full())
    return GoogleMcp(auth.google_grant, url=google.url, timeout=5.0)


def run(coro):
    return anyio.run(lambda: coro)


def _answers(request):
    return (request["payload"]["params"].get("inputResponses") or {})


# ── Plain calls ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("framing", ["json", "sse"])
def test_plain_call_returns_structured_content(google, endpoint, tmp_path, framing):
    auth = _auth(tmp_path, _full())
    client = GoogleMcp(auth.google_grant, url=google.urls[framing], timeout=5.0)
    result = run(client.call("list_labels", {}))
    assert result == {"labels": [{"labelId": "Label_1", "name": "Projects"}]}
    assert len(google.calls()) == 1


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
                GoogleUnavailable, GoogleSentUnconfirmed, GoogleToolError):
        assert issubclass(cls, ValueError)
    assert google_mcp.GOOGLE_MCP_URL == "https://gmailmcp.googleapis.com/mcp/v1"


# ── Confirmations ──────────────────────────────────────────────────────────

_SEND = {"to": USER, "subject": "plugin test", "body": "synthetic"}


def test_prompt_without_confirm_raises_and_sends_no_answer(google, client):
    with pytest.raises(ConfirmationRequired) as info:
        run(client.call("send_message", dict(_SEND)))
    assert info.value.tool == "send_message"
    assert info.value.arguments == _SEND
    assert info.value.choices == ["ALLOW_ONCE", "DENY_ONCE"]
    calls = google.calls()
    assert len(calls) == 1
    assert _answers(calls[0]) == {}
    assert google.sent == []


def test_confirm_once_answers_allow_once(google, client):
    result = run(client.call("send_message", dict(_SEND), confirm="once"))
    assert result == {"id": "msg-1", "threadId": "thr-1"}
    calls = google.calls()
    assert len(calls) == 2
    assert _answers(calls[0]) == {}
    assert _answers(calls[1])["approval_choice"]["content"] == {
        "approval_choice": "ALLOW_ONCE"}
    assert [s["choice"] for s in google.sent] == ["ALLOW_ONCE"]


def test_confirm_always_answers_allow_tool_always(google, client):
    assert run(client.call("get_thread", {"threadId": "t1"},
                           confirm="always")) == {"ok": True}
    calls = google.calls()
    assert len(calls) == 2
    assert _answers(calls[1])["approval_choice"]["content"] == {
        "approval_choice": "ALLOW_TOOL_ALWAYS"}
    assert google.reads == ["ALLOW_TOOL_ALWAYS"]


def test_always_not_offered_raises(google, client):
    with pytest.raises(ConfirmationRequired) as info:
        run(client.call("trash_message", {"messageId": "m1"}, confirm="always"))
    assert info.value.choices == ["ALLOW_ONCE", "DENY_ONCE"]
    calls = google.calls()
    assert len(calls) == 1 and _answers(calls[0]) == {}
    assert google.trashed == []


def test_concurrent_calls_keep_their_own_confirm_mode(google, client):
    async def both():
        async def trash():
            with pytest.raises(ConfirmationRequired):
                await client.call("trash_message", {"messageId": "m1"})
        async with anyio.create_task_group() as tg:
            tg.start_soon(trash)
            tg.start_soon(lambda: client.call("send_message", dict(_SEND),
                                              confirm="once"))
    run(both())
    assert [s["choice"] for s in google.sent] == ["ALLOW_ONCE"]
    assert google.trashed == []
    assert all(_answers(c) == {} for c in google.calls("trash_message"))


def test_confirm_mode_does_not_leak_into_the_next_call(google, client):
    run(client.call("send_message", dict(_SEND), confirm="once"))
    with pytest.raises(ConfirmationRequired):
        run(client.call("send_message", dict(_SEND)))
    assert len(google.sent) == 1


def test_unknown_confirm_mode_is_refused(google, client):
    with pytest.raises(ValueError):
        run(client.call("list_labels", {}, confirm="yes"))
    assert google.requests == []


# ── A completed send is the outcome, whatever follows ──────────────────────

def _break_output(message):
    message["result"]["structuredContent"].pop("threadId")
    return message


@pytest.mark.parametrize("framing,after", [
    ("json", "tools_list_401"), ("sse", "tools_list_401"),
    ("json", "invalid_output")])
def test_completed_send_survives_post_call_failure(google, endpoint, tmp_path,
                                                    monkeypatch, framing, after):
    """Only the hook's record can return the id here: the SDK raised."""
    decisions = []
    decide = GoogleMcp._decide

    def spy(self, tool, arguments, state, sdk_result, sdk_error):
        decisions.append((sdk_result, sdk_error))
        return decide(self, tool, arguments, state, sdk_result, sdk_error)
    monkeypatch.setattr(GoogleMcp, "_decide", spy)
    auth = _auth(tmp_path, _full())
    client = GoogleMcp(auth.google_grant, url=google.urls[framing], timeout=5.0)
    if after == "tools_list_401":
        google.fault("tools/list", "status", status=401,
                     body=lambda request_id: _401_body(request_id))
    else:
        google.fault("tools/call", "rewrite", skip=1, fn=_break_output)
    result = run(client.call("send_message", dict(_SEND), confirm="once"))
    assert result["id"] == "msg-1"
    sdk_result, sdk_error = decisions[-1]
    assert sdk_result is None and sdk_error is not None   # not the safety net
    assert len(google.sent) == 1
    assert len(google.calls()) == 2          # prompt round + answered round
    assert len(endpoint.minted) == 1         # no refresh, no retry


@pytest.mark.parametrize("envelope", _ENVELOPES)
def test_401_on_answered_round_retries_once_and_sends_once(google, endpoint,
                                                           client, envelope):
    """Google refused the ALLOW_ONCE round itself: nothing was sent, so the
    whole call is retried once with a fresh token and sends exactly once."""
    body = b"" if envelope == "bare" else (lambda request_id: _401_body(
        request_id, None if envelope == "no-resultType" else envelope))
    google.fault("tools/call", "status", skip=1, status=401, body=body)
    result = run(client.call("send_message", dict(_SEND), confirm="once"))
    assert result["id"] == "msg-1"
    assert len(google.sent) == 1
    assert len(google.calls()) == 4
    assert len(endpoint.minted) == 2


def test_unparseable_completed_send_is_sent_unconfirmed(google, endpoint, client):
    google.fault("tools/call", "body", skip=1,
                 body=b'{"jsonrpc": "2.0", "id": 2, "result": {"content": [')
    with pytest.raises(GoogleSentUnconfirmed) as info:
        run(client.call("send_message", dict(_SEND), confirm="once"))
    assert "check Sent" in str(info.value)
    assert len(google.sent) == 1
    assert len(google.calls()) == 2
    assert len(endpoint.minted) == 1


# ── The grant ──────────────────────────────────────────────────────────────

def test_first_call_after_promotion_has_a_bearer_token(google, endpoint, tmp_path):
    auth = _auth(tmp_path, _full())
    assert auth.credentials.token is None          # as activate() leaves it
    run(GoogleMcp(auth.google_grant, url=google.url).call("list_labels", {}))
    first = google.requests[0]
    assert first["auth"] == f"Bearer {endpoint.minted[0]}"
    assert len(google.calls()) == 1


def test_legacy_grant_refused_before_dispatch(google, endpoint, tmp_path):
    auth = _auth(tmp_path, _legacy())
    with pytest.raises(GoogleSignInNeeded) as info:
        run(GoogleMcp(auth.google_grant, url=google.url).call("list_labels", {}))
    assert "setup_gmail" in str(info.value)
    assert google.requests == []
    assert endpoint.bodies == []             # no OAuth round trip either


def test_legacy_grant_with_failing_token_endpoint_still_names_setup(
        google, endpoint, tmp_path, monkeypatch):
    def unreachable():
        raise AssertionError("the token endpoint must not be called")
    monkeypatch.setattr("auth.AuthRequest", unreachable)
    auth = _auth(tmp_path, _legacy())
    with pytest.raises(GoogleSignInNeeded) as info:
        run(GoogleMcp(auth.google_grant, url=google.url).call("list_labels", {}))
    assert "setup_gmail" in str(info.value)
    assert google.requests == []


def test_scope_miss_picks_up_newer_durable_grant(google, endpoint, tmp_path):
    stale = _auth(tmp_path, _legacy())
    fresh = _auth(tmp_path)
    fresh.store.stage("rt-new", "b" * 64, 20.0, tuple(SCOPES))
    fresh.activate(fresh.store.promote("b" * 64, USER))

    result = run(GoogleMcp(stale.google_grant, url=google.url).call("list_labels", {}))
    assert result["labels"][0]["name"] == "Projects"
    assert stale.active_scopes == tuple(SCOPES)
    assert endpoint.bodies[-1]["refresh_token"] == "rt-new"
    assert google.calls()[0]["auth"] == f"Bearer {endpoint.minted[-1]}"


def test_scope_miss_ignores_an_older_durable_grant(google, endpoint, tmp_path):
    stale = _auth(tmp_path, Credential(refresh_token="rt-legacy", flow="a" * 64,
                                       generation=30.0, account=USER, scopes=()))
    stale.store.write_active(_full(generation=20.0))
    with pytest.raises(GoogleSignInNeeded):
        run(GoogleMcp(stale.google_grant, url=google.url).call("list_labels", {}))
    assert google.requests == []


# ── 401: one refresh, one retry ────────────────────────────────────────────

@pytest.mark.parametrize("envelope", _ENVELOPES)
def test_401_refreshes_once_then_retries(google, endpoint, client, envelope):
    google.auth_envelope = envelope
    run(client.call("list_labels", {}))            # mints at-1
    google.valid_tokens.discard(endpoint.minted[0])  # Google expires it early

    result = run(client.call("list_labels", {}))
    assert result["labels"][0]["labelId"] == "Label_1"
    calls = google.calls()
    assert [c["auth"] for c in calls[1:]] == ["Bearer at-1", "Bearer at-2"]
    assert len(endpoint.minted) == 2


@pytest.mark.parametrize("envelope", _ENVELOPES)
def test_second_401_raises_sign_in_needed(google, endpoint, client, envelope):
    google.auth_envelope = envelope
    google.reject_all = True
    with pytest.raises(GoogleSignInNeeded) as info:
        run(client.call("send_message", dict(_SEND), confirm="once"))
    assert "setup_gmail" in str(info.value)
    assert len(google.calls()) == 2
    assert len(endpoint.minted) == 2
    assert google.sent == []


def test_401_then_refused_refresh_gives_sign_in(google, endpoint, client):
    run(client.call("list_labels", {}))
    google.requests.clear()
    google.valid_tokens.clear()
    endpoint.refuse.append("invalid_grant")
    with pytest.raises(GoogleSignInNeeded) as info:
        run(client.call("list_labels", {}))
    assert "setup_gmail" in str(info.value)
    assert len(google.calls()) == 1


def test_refused_client_gives_sign_in_with_client_hint(google, endpoint, client):
    endpoint.refuse.append("invalid_client")
    with pytest.raises(GoogleSignInNeeded) as info:
        run(client.call("list_labels", {}))
    assert "GMAIL_CLIENT_SECRET" in str(info.value)
    assert isinstance(info.value, ValueError)
    assert google.requests == []


def test_refused_scope_refresh_gives_sign_in(google, endpoint, client):
    endpoint.refuse.append("invalid_scope")
    with pytest.raises(GoogleSignInNeeded) as info:
        run(client.call("list_labels", {}))
    assert "setup_gmail" in str(info.value)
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
def test_quota_exhausted_names_daily_cap(google, endpoint, client, status, body):
    google.fault("tools/call", "status", status=status, body=body)
    with pytest.raises(GoogleQuotaExceeded) as info:
        run(client.call("list_labels", {}))
    assert "5,000" in str(info.value)
    assert len(google.calls()) == 1
    assert len(endpoint.minted) == 1


# ── Unavailable: no retry ──────────────────────────────────────────────────

@pytest.mark.parametrize("fault", ["503", "timeout"])
def test_5xx_and_timeout_raise_unavailable_without_retry(google, endpoint, tmp_path, fault):
    auth = _auth(tmp_path, _full())
    client = GoogleMcp(auth.google_grant, url=google.url, timeout=0.5)
    if fault == "503":
        google.fault("tools/call", "status", status=503, skip=1)
    else:
        google.fault("tools/call", "delay", skip=1, seconds=1.5)
    with pytest.raises(GoogleUnavailable) as info:
        run(client.call("send_message", dict(_SEND), confirm="once"))
    assert "check Sent" in str(info.value)
    time.sleep(1.2 if fault == "timeout" else 0)
    assert len(google.calls()) == 2      # prompt round + one answered round
    assert len(endpoint.minted) == 1


def test_connection_refused_is_unavailable(google, endpoint, tmp_path):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    sock.close()
    auth = _auth(tmp_path, _full())
    client = GoogleMcp(auth.google_grant, url=f"http://127.0.0.1:{port}/mcp",
                       timeout=2.0)
    with pytest.raises(GoogleUnavailable):
        run(client.call("list_labels", {}))
