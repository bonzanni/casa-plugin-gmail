"""Shared test helpers.

`FakeGoogleMcp` stands in for Google's Gmail MCP server. It is built with the
vendored mcp 2.x server API and served over a real local streamable-HTTP
endpoint (uvicorn on 127.0.0.1), so the bearer header, the 2026-07-28 request
path and the SDK's input-required loop all run for real under the server's
tools. Faults Google can produce but an SDK server cannot (it validates its
own output) are injected at the HTTP boundary by an ASGI wrapper around the
app (`Wire`): a status before the tool runs, or a rewritten, garbled or late
answer after it ran, or (`then`) a status of the fault's choosing, or a
dropped connection, after it ran. A status before the tool runs, and an
answer after it, can be framed as an event stream whose lines end as the
fault says (CRLF, LF or a bare CR), and the stream can open with a
comment line of bytes the fault gives. Every fixture is synthetic; the shapes
follow live captures. Google's 401 carries a JSON-RPC `result` with `isError: true`, so
only the HTTP status tells it from a tool error.

The client that talks to it (`GoogleMcp`) is the shared sign-in library's
and is tested there, in `tests/signin/`. What the plugin's suites check with
this stand-in is what the server's tools ask Google for and what they make
of its answers.
"""
import asyncio
import functools
import json
import socket
import threading
import time

import anyio
import uvicorn
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import (ElicitRequest, ElicitRequestFormParams,
                       InputRequiredResult)

OP = "operator@example.com"


def run(fn, /, **kwargs):
    """Run an async tool function to its result."""
    return anyio.run(functools.partial(fn, **kwargs))


# The leak guard of the running test, set by conftest's `no_leaks`. What a
# served tool answers, and what it fails with, is what the agent reads: both
# are handed to the guard, which fails the test on a token its Google issued.
GUARD = None


def _read_by_the_agent(thing):
    if GUARD is not None:
        GUARD.check(thing)
    return thing


def call(name: str, arguments: dict):
    """One call of a served tool, as the SDK makes it: the parsed result."""
    import server
    result = asyncio.run(server.mcp.call_tool(name, arguments))
    assert not result.is_error, result
    _read_by_the_agent([block.text for block in result.content])
    return json.loads(result.content[0].text)


def call_error(name: str, arguments: dict) -> str:
    """One call of a served tool that fails: the text the agent reads."""
    import pytest
    import server
    with pytest.raises(ToolError) as info:
        asyncio.run(server.mcp.call_tool(name, arguments))
    _read_by_the_agent(info.value)
    return str(info.value)


def answers(request) -> dict:
    """What a tools/call request answered Google's prompt with."""
    return (request["payload"]["params"].get("inputResponses") or {})


# ── Google's Gmail MCP server, on this machine ─────────────────────────────

class _Fault:
    def __init__(self, method, kind, skip=0, **spec):
        self.method, self.kind, self.skip, self.spec = method, kind, skip, spec


class FakeGoogleMcp:
    """Google's Gmail MCP server as a test sees it: the state shared by the
    stand-in server (a uvicorn thread) and the test."""

    def __init__(self):
        self.reset()

    def reset(self):
        self.requests = []          # every HTTP request, in arrival order
        self.sent = []              # completed sends
        self.trashed = []
        # Whether a bearer token is one Google's token endpoint issued for a
        # grant that still works; a tools/call with any other gets 401.
        self.accepts = lambda token: False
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


def prompt(message, choices):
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


def choice(ctx):
    responses = ctx.input_responses or {}
    answer = responses.get("approval_choice")
    content = getattr(answer, "content", None)
    if content is None and isinstance(answer, dict):
        content = answer.get("content")
    return (content or {}).get("approval_choice")


def unauthorized_body(request_id, result_type="complete"):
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
            if self.fake.reject_all or not self.fake.accepts(token):
                envelope = self.fake.auth_envelope
                out = (b"" if envelope == "bare" else unauthorized_body(
                    request_id, None if envelope == "no-resultType" else envelope))
                return await respond(send, 401, out, [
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
                return await respond(send, fault.spec["status"], sse([json.loads(out)], eol),
                                     content_type=b"text/event-stream")
            return await respond(send, fault.spec["status"], out)
        start, parts = {}, []

        async def capture(message):
            if message["type"] == "http.response.start":
                start.update(message)
            elif message["type"] == "http.response.body":
                parts.append(message.get("body", b""))

        await self.app(scope, replay, capture)
        out = b"".join(parts)
        if fault.kind == "then":
            # The tool ran; Google's answer is lost or replaced after it.
            if fault.spec.get("close"):
                return await close(send)
            body = fault.spec.get("body", b"")
            if callable(body):
                body = body(request_id)
            return await respond(send, fault.spec["status"], body)
        if fault.kind == "delay":
            await asyncio.sleep(fault.spec["seconds"])
        elif fault.kind == "body":
            out = fault.spec["body"]
        elif fault.kind == "rewrite":
            out = json.dumps(fault.spec["fn"](json.loads(out))).encode()
        drop, added = {b"content-length"}, []
        if fault.kind == "sse":     # the same answer, framed as an event stream
            out = sse([json.loads(out)], fault.spec.get("eol", "\r\n"),
                      fault.spec.get("comment"))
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


def sse(messages, eol: str, comment: bytes | None = None) -> bytes:
    """An event-stream body carrying each message as one event, every line
    ended by `eol`. With `comment`, the stream opens with a comment line of
    those bytes, which no reader takes for part of an event."""
    lead = b"" if comment is None else b": " + comment + eol.encode()
    return lead + "".join(f"event: message{eol}data: {json.dumps(m)}{eol}{eol}"
                          for m in messages).encode()


async def close(send):
    """Drop the connection without a status line. ASGI has no message for
    that, so the server's own connection is closed (uvicorn's `send` is a
    method of the request's cycle, which holds the transport); the loop then
    turns once or twice, so the server sees the connection gone and sends
    no 500 of its own."""
    send.__self__.transport.close()
    for _ in range(3):
        await asyncio.sleep(0)


async def respond(send, status, body, extra=(), content_type=b"application/json"):
    headers = [(b"content-type", content_type),
               (b"content-length", str(len(body)).encode()), *extra]
    await send({"type": "http.response.start", "status": status, "headers": headers})
    await send({"type": "http.response.body", "body": body})


def serve(app):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(app, log_level="warning", lifespan="on"))
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]},
                              daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline, "the stand-in server did not start"
        time.sleep(0.01)
    return server, thread, f"http://127.0.0.1:{port}/mcp"
