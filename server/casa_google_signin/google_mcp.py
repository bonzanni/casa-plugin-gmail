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
the decision reads that record. "A writing tool" below is one in
`McpConfig.maybe_done_tools`; "the flag" is
`McpConfig.unanswered_write_is_unconfirmed`.

1. A completed result in any `tools/call` answer is the outcome, whatever
   the SDK raised afterwards. Only a 2xx can carry one (Google's 401 carries
   a JSON-RPC `result` with `isError: true`; it is a 401, not a tool error).
2. A result the SDK read and the record could not is the outcome too.
3. A prompt that went unanswered: ConfirmationRequired.

From here the last `tools/call` exchange of the attempt decides alone:

4. No exchange: unavailable.
5. No status (a timeout, a dropped connection): unavailable, for a writing
   tool with the sentence saying what to check. With the flag, a writing
   tool is unconfirmed instead, unless the failure of that very request says
   it was never sent: an httpx2 connect error, connect timeout, pool timeout
   or proxy error that carries the request, anywhere in what the SDK raised.
6. 401: one forced refresh and one retry, judged by its own exchanges.
7. 429, or a JSON-RPC error naming `RESOURCE_EXHAUSTED`: quota.
8. 5xx: unavailable, as in 5; with the flag a writing tool is unconfirmed,
   unless the answer says the request was not run (as in 9).
9. 2xx for a writing tool, unless the answer says the request was not run
   (an input-required result, or a JSON-RPC error whose code is one of
   `_NOT_RUN_CODES`): unconfirmed. An unreadable body, a `result` that is
   no object, an unknown `resultType`, an internal or server-defined error,
   an answer that holds an `error` beside a `result` that rule 1 did not
   take: none of them says whether Google made the change.
10. 2xx, unreadable, for any other tool: unavailable.
11. Anything else: Google refused the call.

Nothing but the 401 is ever retried.

Confirmations: Google asks through the SDK's elicitation callback. The callback
answers only what the call's `confirm` mode allows (`once` → ALLOW_ONCE,
`always` → ALLOW_TOOL_ALWAYS, and only when Google offers that choice);
otherwise it returns ErrorData, the SDK stops without sending any answer, and
the call raises ConfirmationRequired with the choices Google offered.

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
from mcp.client.streamable_http import streamable_http_client
from mcp_types import (HEADER_MISMATCH, INVALID_PARAMS, INVALID_REQUEST, METHOD_NOT_FOUND,
                       MISSING_REQUIRED_CLIENT_CAPABILITY, PARSE_ERROR,
                       UNSUPPORTED_PROTOCOL_VERSION, ElicitResult, ErrorData,
                       InputRequiredResult)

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
    response, or None when the body could not be read as one."""
    request: Any
    method: str | None
    status: int | None = None
    message: dict | None = None


@dataclass
class _CallState:
    confirm: str
    token: str = ""                     # the bearer this attempt is made with
    offered: list[str] | None = None    # set when a prompt went unanswered
    exchanges: list[_Exchange] = field(default_factory=list)


_CALL: contextvars.ContextVar[_CallState | None] = contextvars.ContextVar(
    "google_mcp_call", default=None)

_UNAUTHORIZED = object()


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
        return ElicitResult(action="accept", content={name: wanted})
    if state is not None:
        state.offered = choices
    # ErrorData makes the SDK stop here: no inputResponses reach Google.
    return ErrorData(code=INVALID_REQUEST, message=_NOT_ANSWERED)


def _parse_body(body: bytes, content_type: str) -> dict | None:
    """The JSON-RPC response in a JSON or SSE body, or None. An event
    stream ends its lines with CRLF, LF or a bare CR."""
    if content_type.startswith("text/event-stream"):
        found = None
        text = body.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
        for event in text.split("\n\n"):
            data = "\n".join(line[5:].lstrip(" ") for line in event.split("\n")
                             if line.startswith("data:"))
            if not data:
                continue
            message = json.loads(data)
            if isinstance(message, dict) and ("result" in message or "error" in message):
                found = message
        return found
    message = json.loads(body)
    if isinstance(message, dict) and ("result" in message or "error" in message):
        return message
    return None


def _without(token: str, text: str) -> str:
    """`text` with every occurrence of the call's bearer replaced. A grant
    that handed out no token leaves nothing to replace."""
    if not isinstance(token, str) or not token:
        return text
    return text.replace(token, AccessToken.PLACEHOLDER)


def _ok(exchange: _Exchange) -> bool:
    return exchange.status is not None and 200 <= exchange.status < 300


def _completed(exchange: _Exchange) -> dict | None:
    """The completed result of a 2xx tools/call response, else None."""
    if exchange.method != "tools/call" or not _ok(exchange):
        return None
    result = (exchange.message or {}).get("result")
    if isinstance(result, dict) and result.get("resultType", "complete") == "complete":
        return result
    return None


def _says_not_run(message: dict | None) -> bool:
    """Whether a tools/call answer says the request was not run: it asks for
    input first, or it is a JSON-RPC error of a request that was not
    processed. An answer that holds both a `result` and an `error` member
    is neither, and says nothing."""
    if not isinstance(message, dict) or ("result" in message and "error" in message):
        return False
    result = message.get("result")
    if isinstance(result, dict) and result.get("resultType") == _INPUT_REQUIRED:
        return True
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
            if request.method == "POST":
                state.exchanges.append(
                    _Exchange(request, request.headers.get("mcp-method")))

        async def answered(response: httpx2.Response) -> None:
            exchange = next((e for e in reversed(state.exchanges)
                             if e.request is response.request), None)
            if exchange is None:
                return
            exchange.status = response.status_code
            try:
                body = await response.aread()
                exchange.message = _parse_body(
                    body, response.headers.get("content-type", "").lower())
            except Exception:
                exchange.message = None

        reset = _CALL.set(state)
        sdk_result, sdk_error = None, None
        try:
            async with httpx2.AsyncClient(
                    headers={"Authorization": f"Bearer {token}"},
                    event_hooks={"request": [sent], "response": [answered]},
                    timeout=self._timeout) as http:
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
        if completed:
            return self._outcome(completed[-1], token)
        if sdk_error is None and sdk_result is not None:
            # The SDK read a result the hook could not: it is still Google's.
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
        writes = tool in mcp.maybe_done_tools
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
        # The JSON-RPC error member only: a result can quote the item itself.
        error = (last.message or {}).get("error")
        if last.status == 429 or "RESOURCE_EXHAUSTED" in json.dumps(error or {}):
            raise GoogleQuotaExceeded(texts.mcp_quota)
        if last.status >= 500:
            if unanswered and not _says_not_run(last.message):
                raise GoogleWriteUnconfirmed(mcp.unconfirmed_text)
            raise GoogleUnavailable(texts.mcp_unavailable.format(status=last.status) + check)
        if _ok(last) and writes and not _says_not_run(last.message):
            raise GoogleWriteUnconfirmed(mcp.unconfirmed_text)
        if _ok(last) and last.message is None:
            raise GoogleUnavailable(texts.mcp_unreadable)
        detail = _without(token, _message_text(last.message) or _describe(sdk_error))
        raise GoogleToolError(texts.mcp_tool_refused.format(
            tool=tool, status=last.status, detail=detail))


def _describe(exc: BaseException | None) -> str:
    if exc is None:
        return "no answer"
    if isinstance(exc, BaseExceptionGroup):
        return "; ".join(_describe(e) for e in exc.exceptions)
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
