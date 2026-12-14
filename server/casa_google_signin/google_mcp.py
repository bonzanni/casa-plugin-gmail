"""Client for Google's hosted MCP server of one product.

One `GoogleMcp.call` is one tool call: a fresh `mcp.Client` at protocol
2026-07-28 (stateless, no discovery probe) over streamable HTTP, with the
bearer token `grant()` returns. Which server, which tools may change
something, and every sentence come from the plugin's `PluginConfig`.

The SDK is not the record of what Google did. It turns HTTP 401, 429 and 503
into one generic error, and after a completed `tools/call` it still lists the
tools and validates the result, either of which can fail after Google has
already made the change. So an httpx2 response hook keeps, per call, each
response's `Mcp-Method`, its HTTP status and its parsed JSON-RPC message, and
the decision reads that record. The record reads an event stream the way the
SDK's transport does (see `_parse_body`). When a call's stream ends without
an answer, the SDK resumes it with a GET that names the stream's last event,
and takes the answer there; the record keeps that answer as the call's (see
`_read_resumed`). No other GET is read. "A writing tool" below is one in
`McpConfig.maybe_done_tools`; "the flag" is
`McpConfig.unanswered_write_is_unconfirmed`.

1. A completed result in any `tools/call` answer is the outcome, whatever
   the SDK raised afterwards, except as in 2. A completed result is an
   answer with HTTP status 200 that holds a `result` and no `error`; that
   `result` is an object with the `content` list every tool result carries
   (it may be empty), an `isError` that is absent or a boolean, and a
   `resultType` that is absent or `complete`. What a result must hold beyond
   that is the plugin's to judge. A 202, any other 2xx, or a result beside
   an `error` is no completed result. When the answer came on the GET that
   resumed the call's stream, both the POST and that GET must be a 200.
   (Google's 401 carries a JSON-RPC `result` with `isError: true`; it is a
   401, not a tool error.)
2. A writing tool one of whose `tools/call` exchanges holds an
   input-required result that asks for nothing (see 10): unconfirmed, with
   the flag or without, unless a completed result that is no error result
   (`isError` true) settles it. Google said the request may be under way,
   and nothing that came after can say it was not run: not a result only
   the SDK read, not a prompt nobody answered, and none of the answers the
   rules below judge (a 401, a 429, a quota error, an error result, a
   refusal of the state posted back). Nor is the call made again with a
   fresh token after a 401.
3. A result only the SDK read: for a writing tool, unconfirmed, with the
   flag or without. For any other tool it is the outcome when no
   `tools/call` exchange was recorded, or the last one has status 200 and a
   message the record could not read; otherwise the rules below decide.
   (The SDK raises when a prompt goes unanswered, so it read no result then.)
4. A prompt that went unanswered: ConfirmationRequired.

From here the last `tools/call` exchange of the attempt decides alone:

5. No exchange: unavailable.
6. No status (a timeout, a dropped connection): unavailable, for a writing
   tool with the sentence saying what to check. With the flag, a writing
   tool is unconfirmed instead, unless the failure of that very request says
   it was never sent: an httpx2 connect error, connect timeout, pool timeout
   or proxy error that carries the request, anywhere in what the SDK raised.
7. 401: one forced refresh and one retry, judged by its own exchanges.
8. 429, or a JSON-RPC error alone (no `result` beside it) whose `data.status`
   is exactly `RESOURCE_EXHAUSTED`: quota. Nothing else in the error counts:
   its message and the rest of its `data` can quote what the request held.
9. 5xx: unavailable, as in 6; with the flag a writing tool is unconfirmed,
   unless the answer says the request was not run (as in 10).
10. 2xx or 3xx for a writing tool, unless the answer says the request was not
    run (an input-required result that carries input requests, or a JSON-RPC
    error alone whose code is one of `_NOT_RUN_CODES`): unconfirmed. An
    input-required result that carries only the state to post back asks for
    nothing; the request may be under way. An unreadable body, a 2xx other
    than 200, a redirect, a `result` that is no completed result, an unknown
    `resultType`, an internal or server-defined error, an answer that holds
    an `error` beside a `result`: none of them says whether Google made the
    change.
11. 2xx for any other tool, unless the answer is a JSON-RPC error alone or
    says the request was not run: unavailable, the answer could not be read.
12. Anything else: Google refused the call. A redirect answered to a tool
    that is not a writing one is among them.

This client retries nothing but the 401, and posts a call again only where
Google asked for it. The SDK would post a call again on its own: after a
header-mismatch error, on the call or on the tools/list that validates its
result (a write already done included), and to follow a redirect. So the
request hook refuses a `tools/call` POST, before anything of it is sent,
unless it is the attempt's first, or follows an input-required result alone
(the SDK answers its input requests, or posts its state back after a short
wait when it carries nothing else), or carries the answer the elicitation
callback just gave. The refused POST is no exchange of the record: the
attempt is judged by the exchanges before it, by the rules above, and the
refusal is quoted in no text.

Redirects are never followed. The SDK's transport follows a 307 or 308 that
stays on the endpoint's origin, or that only upgrades it from http to https
on the same host and the default ports, by posting the request again; it
counts those against the httpx2 client's `max_redirects`. The client is made
with `max_redirects=0`, which stops every one of them. So a redirect is the
last answer of its call, judged by the rules above; the request hook would
refuse a second POST of it anyway.

Confirmations: Google asks through the SDK's elicitation callback. The callback
answers only what the call's `confirm` mode allows (`once` → ALLOW_ONCE,
`always` → ALLOW_TOOL_ALWAYS, and only when Google offers that choice);
otherwise it returns ErrorData, the SDK stops without sending any answer, and
the call raises ConfirmationRequired with the choices Google offered, unless
the write is already under way (rule 2): then it is unconfirmed.

The bearer of the call never reaches a text. Google or the SDK can quote the
access token a call was made with, so every text of theirs that goes into an
exception has that exact value replaced by `AccessToken.PLACEHOLDER`: the text of an
error result, what the SDK raised, the detail of a refusal, and each choice
of a prompt. What an answer means is judged on the text as Google sent it,
before the value is replaced. A result is returned as Google gave it. What
a failed refresh says goes into the sentence as it is, and the refresh error
does not travel with the one raised here.
"""
from __future__ import annotations

import contextvars
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

import httpx2
from mcp import Client
from mcp.client.streamable_http import DEFAULT_MAX_SSE_EVENT_SIZE, streamable_http_client
from mcp_types import (HEADER_MISMATCH, INVALID_PARAMS, INVALID_REQUEST, METHOD_NOT_FOUND,
                       MISSING_REQUIRED_CLIENT_CAPABILITY, PARSE_ERROR,
                       UNSUPPORTED_PROTOCOL_VERSION, ElicitResult, ErrorData,
                       InputRequiredResult, JSONRPCError, JSONRPCResponse,
                       jsonrpc_message_adapter)

from .access_token import AccessToken
from .config import PluginConfig
from .errors import (ConfirmationRequired, GoogleQuotaExceeded, GoogleSignInNeeded,
                     GoogleToolError, GoogleUnavailable, GoogleWriteUnconfirmed,
                     RefreshConfigError, RefreshRetryable, RefreshScopeError,
                     RefreshTerminal)

__all__ = ["PROTOCOL", "GoogleMcp", "ConfirmationRequired", "GoogleSignInNeeded",
           "GoogleQuotaExceeded", "GoogleUnavailable", "GoogleWriteUnconfirmed",
           "GoogleToolError"]

PROTOCOL = "2026-07-28"

# What a grant gives: (access token, the scopes it carries). Called with
# force_refresh=True once after Google answered 401.
Grant = Callable[..., "tuple[str, tuple[str, ...]]"]

_ANSWERS = {"once": "ALLOW_ONCE", "always": "ALLOW_TOOL_ALWAYS"}

# Never shown to anyone: the SDK stops on it without sending anything.
_NOT_ANSWERED = "This call may not answer Google's confirmation."

# The JSON-RPC error codes that say a request was not run: the four of
# JSON-RPC for a request that never reached the tool, and the protocol's own
# for one refused before dispatch.
_NOT_RUN_CODES = frozenset({PARSE_ERROR, INVALID_REQUEST, METHOD_NOT_FOUND, INVALID_PARAMS,
                            HEADER_MISMATCH, MISSING_REQUIRED_CLIENT_CAPABILITY,
                            UNSUPPORTED_PROTOCOL_VERSION})

# `resultType` of a result that asks for input before anything is run.
_INPUT_REQUIRED = InputRequiredResult.model_fields["result_type"].default

# The httpx2 failures of a request that never left this machine: no
# connection was made, none could be had from the pool, or a proxy on the
# way did not open one to Google (it refused the tunnel, or its handshake
# failed).
_NEVER_SENT = (httpx2.ConnectError, httpx2.ConnectTimeout, httpx2.PoolTimeout,
               httpx2.ProxyError)


def _usable_token(grant: Grant, config: PluginConfig, *, force_refresh: bool) -> str:
    """An access token this sign-in may use for a call to Google, or the
    error that says why not. A grant that lacks a configured scope is refused
    here, before anything is sent: Google would refuse the call anyway, and
    the agent needs the re-consent instruction, not Google's error."""
    texts = config.texts
    try:
        token, scopes = grant(force_refresh=force_refresh)
    except (RefreshTerminal, RefreshScopeError) as exc:
        raise GoogleSignInNeeded(texts.mcp_dead.format(detail=exc)) from None
    except RefreshConfigError as exc:
        raise GoogleSignInNeeded(texts.mcp_client.format(detail=exc)) from None
    except RefreshRetryable as exc:
        raise GoogleUnavailable(texts.mcp_refresh_later.format(detail=exc)) from None
    if config.missing_scopes(scopes):
        raise GoogleSignInNeeded(texts.mcp_permissions)
    return token


@dataclass
class _Exchange:
    """One POST as the hooks saw it. `status` stays None while no response
    came (timeout, dropped connection); `message` is the parsed JSON-RPC
    response, or None when the body could not be read as one. The answer
    to a call can also come on a GET that resumes its stream; `message` is
    then that GET's answer, and `status` the GET's when the POST's was
    200."""
    request: Any
    method: str | None
    status: int | None = None
    message: dict | None = None


@dataclass
class _CallState:
    confirm: str
    token: str = ""                     # the bearer this attempt is made with
    offered: list[str] | None = None    # set when a prompt went unanswered
    answering: bool = False             # a prompt was answered; its POST comes next
    exchanges: list[_Exchange] = field(default_factory=list)
    # Each GET that resumes a call's stream, with the exchange it answers.
    resumptions: list[tuple[Any, _Exchange]] = field(default_factory=list)


_CALL: contextvars.ContextVar[_CallState | None] = contextvars.ContextVar(
    "google_mcp_call", default=None)

_UNAUTHORIZED = object()

# The header of a GET that resumes a stream (the SDK's `LAST_EVENT_ID`).
_LAST_EVENT_ID = "last-event-id"

# What the request hook raises to keep a call from being posted a second
# time; the attempt is judged by the exchanges before it.
_POSTED_ONCE = "This call was posted once already."


class _PostedOnce(Exception):
    pass


def _choice_field(params: Any) -> tuple[str | None, list[str]]:
    """(the prompt's single property, its enum choices); (None, []) when the
    prompt is not a one-choice form."""
    schema = getattr(params, "requested_schema", None)
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if not isinstance(properties, dict) or len(properties) != 1:
        return None, []
    name, spec = next(iter(properties.items()))
    choices = spec.get("enum") if isinstance(spec, dict) else None
    if not isinstance(choices, list):
        return None, []
    return name, [c for c in choices if isinstance(c, str)]


async def _answer_prompt(context: Any, params: Any) -> ElicitResult | ErrorData:
    """The elicitation callback: answer only what this call's mode allows."""
    state = _CALL.get()
    name, choices = _choice_field(params)
    wanted = _ANSWERS.get(state.confirm) if state is not None else None
    if name is not None and wanted in choices:
        if state is not None:
            state.answering = True
        return ElicitResult(action="accept", content={name: wanted})
    if state is not None:
        state.offered = choices
    # ErrorData makes the SDK stop here: no inputResponses reach Google.
    return ErrorData(code=INVALID_REQUEST, message=_NOT_ANSWERED)


def _parse_body(response: httpx2.Response) -> dict | None:
    """The JSON-RPC response in a read JSON or SSE body, or None; a body
    that cannot be read raises.

    An event stream is read with the reader the SDK's transport runs on it,
    `httpx2.EventSource` with the SDK's limit on the size of one event: it
    decodes the body in the response's charset, replacing what does not
    decode, and splits it into events, the one the stream ends on included.
    An event over the limit fails the reading, as it fails the SDK's. Then
    the SDK's rule for which event is the answer: an event whose type is not
    `message`, or that carries no data, is passed over, and so is a request
    or a notification. The first response or error is the answer: the hook
    has read the whole body before the SDK reads it, but nothing after the
    first answer counts. An event the SDK cannot take as a JSON-RPC message
    ends the SDK's reading with a parse error, so it makes the body
    unreadable here too."""
    if response.headers.get("content-type", "").lower().startswith("text/event-stream"):
        for event in httpx2.EventSource(response, max_event_size=DEFAULT_MAX_SSE_EVENT_SIZE):
            if event.event != "message" or not event.data:
                continue
            message = jsonrpc_message_adapter.validate_json(event.data, by_name=False)
            if isinstance(message, JSONRPCResponse | JSONRPCError):
                return json.loads(event.data)
        return None
    message = json.loads(response.content)
    if isinstance(message, dict) and ("result" in message or "error" in message):
        return message
    return None


async def _read_resumed(exchange: _Exchange, response: httpx2.Response) -> None:
    """The answer on a GET that resumes a call's stream, read into the
    call's exchange. The SDK's transport sends that GET, with the id of the
    stream's last event, when the POST's stream ends without an answer, and
    takes the first answer on it as the answer to the call. It reads only a
    2xx with an event stream; any other answer leaves the call unanswered,
    and so it leaves the record. A POST answered 200 takes the status of
    the GET that carried the answer; any other keeps its own. So a completed
    result needs a 200 on both."""
    media_type = response.headers.get("content-type", "").partition(";")[0]
    if not response.is_success or media_type.strip().lower() != "text/event-stream":
        return
    try:
        await response.aread()
        message = _parse_body(response)
    except Exception:
        return
    if message is not None:
        exchange.message = message
        if exchange.status == 200:
            exchange.status = response.status_code


def _without(token: str, text: str) -> str:
    """`text` with every occurrence of the call's bearer replaced. A grant
    that handed out no token leaves nothing to replace."""
    if not isinstance(token, str) or not token:
        return text
    return text.replace(token, AccessToken.PLACEHOLDER)


def _ok(exchange: _Exchange) -> bool:
    return exchange.status is not None and 200 <= exchange.status < 300


def _completed(exchange: _Exchange) -> dict | None:
    """The completed result of a tools/call answered 200, else None: a
    `result` with no `error` beside it, that holds the `content` list every
    tool result carries, an `isError` that is absent or a boolean, and is
    complete."""
    if exchange.method != "tools/call" or exchange.status != 200:
        return None
    message = exchange.message or {}
    result = message.get("result")
    if ("error" not in message and isinstance(result, dict)
            and isinstance(result.get("content"), list)
            and type(result.get("isError", False)) is bool
            and result.get("resultType", "complete") == "complete"):
        return result
    return None


def _error_alone(message: dict | None) -> dict | None:
    """The JSON-RPC `error` member of an answer that holds no `result`."""
    if not isinstance(message, dict) or "result" in message:
        return None
    error = message.get("error")
    return error if isinstance(error, dict) else None


def _quota(error: dict | None) -> bool:
    """Whether a JSON-RPC error carries Google's quota status in its `data`."""
    data = error.get("data") if isinstance(error, dict) else None
    return isinstance(data, dict) and data.get("status") == "RESOURCE_EXHAUSTED"


def _input_required(message: dict | None) -> dict | None:
    """The input-required result of a tools/call answer that holds no
    `error` beside it, else None."""
    if not isinstance(message, dict) or "error" in message:
        return None
    result = message.get("result")
    if isinstance(result, dict) and result.get("resultType") == _INPUT_REQUIRED:
        return result
    return None


def _says_not_run(message: dict | None) -> bool:
    """Whether a tools/call answer says the request was not run: it asks for
    input before anything is run, or it is a JSON-RPC error of a request
    that was not processed. An input-required result that carries only the
    state to post back asks for nothing, and says nothing: the request may
    be under way. An answer that holds both a `result` and an `error` member
    is neither, and says nothing."""
    if not isinstance(message, dict) or ("result" in message and "error" in message):
        return False
    result = message.get("result")
    if isinstance(result, dict) and result.get("resultType") == _INPUT_REQUIRED:
        requests = result.get("inputRequests")
        return isinstance(requests, dict) and bool(requests)
    error = message.get("error")
    code = error.get("code") if isinstance(error, dict) else None
    return type(code) is int and code in _NOT_RUN_CODES


def _never_sent(error: BaseException | None, request: Any) -> bool:
    """Whether what the SDK raised says `request` never left this machine:
    one of the `_NEVER_SENT` failures carrying that very request. Every
    exception on the way down is looked at (each one, the members of a
    group, each one's cause), not only the last: the error that carries the
    request has the transport's own error below it."""
    seen: set[int] = set()
    pending = [error]
    while pending:
        exc = pending.pop()
        if exc is None or id(exc) in seen:
            continue
        seen.add(id(exc))
        if isinstance(exc, _NEVER_SENT) and _request_of(exc) is request:
            return True
        if isinstance(exc, BaseExceptionGroup):
            pending.extend(exc.exceptions)
        pending.append(exc.__cause__)
    return False


def _request_of(exc: httpx2.RequestError) -> Any:
    try:
        return exc.request
    except RuntimeError:        # httpx2: no request was set on this error
        return None


def _text(result: dict) -> str:
    content = result.get("content")
    if not isinstance(content, list):
        return ""
    return "\n".join(block["text"] for block in content
                     if isinstance(block, dict) and isinstance(block.get("text"), str))


def _message_text(message: dict | None) -> str:
    if not isinstance(message, dict):
        return ""
    error = message.get("error")
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        return error["message"]
    result = message.get("result")
    return _text(result) if isinstance(result, dict) else ""


class GoogleMcp:
    def __init__(self, grant: Grant, config: PluginConfig, *, timeout: float = 60.0):
        self._grant = grant
        self._config = config
        self._timeout = timeout

    async def call(self, tool: str, arguments: dict, *,
                   confirm: Literal["none", "once", "always"] = "none") -> dict:
        # Both checks come before the grant is asked for a token.
        if confirm not in ("none", "once", "always"):
            raise ValueError(f"confirm must be none, once or always, not {confirm!r}")
        if confirm != "none" and confirm not in self._config.mcp.confirm_modes:
            raise ValueError(f"this plugin's configuration does not allow confirm={confirm!r}")
        outcome = await self._attempt(self._token(False), tool, arguments, confirm)
        if outcome is _UNAUTHORIZED:
            outcome = await self._attempt(self._token(True), tool, arguments, confirm)
            if outcome is _UNAUTHORIZED:
                raise GoogleSignInNeeded(self._config.texts.mcp_refused)
        return outcome

    def _token(self, force_refresh: bool) -> str:
        return _usable_token(self._grant, self._config, force_refresh=force_refresh)

    async def _attempt(self, token: str, tool: str, arguments: dict, confirm: str):
        """One call to Google. Returns the outcome dict or _UNAUTHORIZED, or
        raises; see the module docstring for the rules."""
        state = _CallState(confirm=confirm, token=token)

        async def sent(request: httpx2.Request) -> None:
            if request.method == "GET" and _LAST_EVENT_ID in request.headers:
                waiting = next((e for e in reversed(state.exchanges)
                                if e.method == "tools/call"), None)
                if waiting is not None and waiting.message is None:
                    state.resumptions.append((request, waiting))
                return
            if request.method != "POST":
                return
            method = request.headers.get("mcp-method")
            if method == "tools/call":
                calls = [e for e in state.exchanges if e.method == "tools/call"]
                if (calls and not state.answering
                        and _input_required(calls[-1].message) is None):
                    raise _PostedOnce(_POSTED_ONCE)
                state.answering = False
            state.exchanges.append(_Exchange(request, method))

        async def answered(response: httpx2.Response) -> None:
            resumed = next((e for request, e in state.resumptions
                            if request is response.request), None)
            if resumed is not None:
                await _read_resumed(resumed, response)
                return
            exchange = next((e for e in reversed(state.exchanges)
                             if e.request is response.request), None)
            if exchange is None:
                return
            exchange.status = response.status_code
            try:
                await response.aread()
                exchange.message = _parse_body(response)
            except Exception:
                exchange.message = None

        reset = _CALL.set(state)
        sdk_result, sdk_error = None, None
        try:
            async with httpx2.AsyncClient(
                    headers={"Authorization": f"Bearer {token}"},
                    event_hooks={"request": [sent], "response": [answered]},
                    timeout=self._timeout, max_redirects=0) as http:
                async with Client(streamable_http_client(self._config.mcp.url,
                                                         http_client=http),
                                  mode=PROTOCOL,
                                  elicitation_callback=_answer_prompt) as client:
                    sdk_result = await client.call_tool(tool, arguments)
        except Exception as exc:   # judged from the record below
            sdk_error = exc
        finally:
            _CALL.reset(reset)
        return self._decide(tool, arguments, state, sdk_result, sdk_error)

    def _outcome(self, result: dict, token: str) -> dict:
        texts = self._config.texts
        if result.get("isError"):
            # Judged on Google's own text; the bearer is replaced after, in
            # what goes into the exception.
            said = _text(result)
            if "RESOURCE_EXHAUSTED" in said:
                raise GoogleQuotaExceeded(texts.mcp_quota)
            raise GoogleToolError(_without(token, said) or texts.mcp_tool_error)
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        return {"text": _text(result)}

    def _decide(self, tool, arguments, state, sdk_result, sdk_error):
        texts, mcp = self._config.texts, self._config.mcp
        calls = [e for e in state.exchanges if e.method == "tools/call"]
        completed = [result for result in map(_completed, calls) if result is not None]
        token = state.token
        writes = tool in mcp.maybe_done_tools
        # Google said a write may be under way: only a completed result that
        # is no error result settles it.
        under_way = writes and any(_input_required(e.message) is not None
                                   and not _says_not_run(e.message) for e in calls)
        if completed and not (under_way and completed[-1].get("isError") is True):
            return self._outcome(completed[-1], token)
        if under_way:
            # Nothing settled it: whatever came after (a result only the
            # SDK read, a prompt nobody answered, any later answer) cannot
            # undo that.
            raise GoogleWriteUnconfirmed(mcp.unconfirmed_text)
        if sdk_error is None and sdk_result is not None:
            # A result only the SDK read. Nothing on record confirms a write;
            # for any other tool it is Google's answer to a 200 the record
            # could not read.
            if writes:
                raise GoogleWriteUnconfirmed(mcp.unconfirmed_text)
            if not calls or (calls[-1].status == 200 and calls[-1].message is None):
                return self._outcome(sdk_result.model_dump(by_alias=True, mode="json"), token)
        if state.offered is not None:
            raise ConfirmationRequired(
                tool, arguments, [_without(token, choice) for choice in state.offered],
                texts.confirmation)
        # From here the last tools/call exchange decides alone. What the SDK
        # raised is quoted in two of the sentences below.
        no_answer = texts.mcp_no_answer.format(detail=_without(token, _describe(sdk_error)))
        if not calls:
            raise GoogleUnavailable(no_answer)
        last = calls[-1]
        check = " " + mcp.check_suffix if writes else ""
        unanswered = writes and mcp.unanswered_write_is_unconfirmed
        if last.status is None:
            # The exchange is recorded before the connection is made, so it
            # is no proof that the request left.
            if unanswered and not _never_sent(sdk_error, last.request):
                raise GoogleWriteUnconfirmed(mcp.unconfirmed_text)
            raise GoogleUnavailable(no_answer + check)
        if last.status == 401:
            return _UNAUTHORIZED
        if last.status == 429 or _quota(_error_alone(last.message)):
            raise GoogleQuotaExceeded(texts.mcp_quota)
        if last.status >= 500:
            if unanswered and not _says_not_run(last.message):
                raise GoogleWriteUnconfirmed(mcp.unconfirmed_text)
            raise GoogleUnavailable(texts.mcp_unavailable.format(status=last.status) + check)
        if last.status < 400 and writes and not _says_not_run(last.message):
            raise GoogleWriteUnconfirmed(mcp.unconfirmed_text)
        if (_ok(last) and _error_alone(last.message) is None
                and not _says_not_run(last.message)):
            raise GoogleUnavailable(texts.mcp_unreadable)
        detail = _without(token, _message_text(last.message) or _describe(sdk_error))
        raise GoogleToolError(texts.mcp_tool_refused.format(
            tool=tool, status=last.status, detail=detail))


def _describe(exc: BaseException | None) -> str:
    """What the SDK raised, as a text. The request hook's own refusal of a
    second post is the client's, not Google's or the SDK's: it is left out."""
    if exc is None:
        return "no answer"
    if isinstance(exc, _PostedOnce):
        return ""
    if isinstance(exc, BaseExceptionGroup):
        return "; ".join(filter(None, map(_describe, exc.exceptions)))
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
