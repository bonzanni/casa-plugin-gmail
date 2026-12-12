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
every decision below reads that record, never the SDK's exception:

- only a 2xx `tools/call` can carry a completed result (Google's 401 carries a
  JSON-RPC `result` with `isError: true`; it is a 401, not a tool error);
- a completed result is the outcome, whatever the SDK raised afterwards;
- an unreadable 2xx `tools/call` of a tool in `McpConfig.maybe_done_tools`
  may be a change Google made;
- otherwise the last `tools/call` status decides: 401 → one refresh and one
  retry, 429 or `RESOURCE_EXHAUSTED` → quota, 5xx/timeout/no answer →
  unavailable, never retried.

Confirmations: Google asks through the SDK's elicitation callback. The callback
answers only what the call's `confirm` mode allows (`once` → ALLOW_ONCE,
`always` → ALLOW_TOOL_ALWAYS, and only when Google offers that choice);
otherwise it returns ErrorData, the SDK stops without sending any answer, and
the call raises ConfirmationRequired with the choices Google offered.
"""
from __future__ import annotations

import contextvars
import json
from dataclasses import dataclass, field
from typing import Any, Callable, Literal

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp_types import INVALID_REQUEST, ElicitResult, ErrorData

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


def _usable_token(grant: Grant, config: PluginConfig, *, force_refresh: bool) -> str:
    """An access token this sign-in may use for a call to Google, or the
    error that says why not. A grant that lacks a configured scope is refused
    here, before anything is sent: Google would refuse the call anyway, and
    the agent needs the re-consent instruction, not Google's error."""
    texts = config.texts
    try:
        token, scopes = grant(force_refresh=force_refresh)
    except (RefreshTerminal, RefreshScopeError) as exc:
        raise GoogleSignInNeeded(texts.mcp_dead.format(detail=exc)) from exc
    except RefreshConfigError as exc:
        raise GoogleSignInNeeded(texts.mcp_client.format(detail=exc)) from exc
    except RefreshRetryable as exc:
        raise GoogleUnavailable(texts.mcp_refresh_later.format(detail=exc)) from exc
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
    """The JSON-RPC response in a JSON or SSE body, or None."""
    if content_type.startswith("text/event-stream"):
        found = None
        for event in body.decode("utf-8").replace("\r\n", "\n").split("\n\n"):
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
        if confirm not in ("none", "once", "always"):
            raise ValueError(f"confirm must be none, once or always, not {confirm!r}")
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
        state = _CallState(confirm=confirm)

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

    def _outcome(self, result: dict) -> dict:
        texts = self._config.texts
        if result.get("isError"):
            text = _text(result) or texts.mcp_tool_error
            if "RESOURCE_EXHAUSTED" in text:
                raise GoogleQuotaExceeded(texts.mcp_quota)
            raise GoogleToolError(text)
        structured = result.get("structuredContent")
        if isinstance(structured, dict):
            return structured
        return {"text": _text(result)}

    def _decide(self, tool, arguments, state, sdk_result, sdk_error):
        texts, mcp = self._config.texts, self._config.mcp
        calls = [e for e in state.exchanges if e.method == "tools/call"]
        completed = [result for result in map(_completed, calls) if result is not None]
        if completed:
            return self._outcome(completed[-1])
        if sdk_error is None and sdk_result is not None:
            # The SDK read a result the hook could not: it is still Google's.
            return self._outcome(sdk_result.model_dump(by_alias=True, mode="json"))
        if state.offered is not None:
            raise ConfirmationRequired(tool, arguments, state.offered, texts.confirmation)
        maybe_done = tool in mcp.maybe_done_tools
        if maybe_done and any(_ok(e) and e.message is None for e in calls):
            raise GoogleWriteUnconfirmed(mcp.unconfirmed_text)
        check = " " + mcp.check_suffix
        if not calls or calls[-1].status is None:
            raise GoogleUnavailable(
                texts.mcp_no_answer.format(detail=_describe(sdk_error))
                + (check if maybe_done and calls else ""))
        last = calls[-1]
        if last.status == 401:
            return _UNAUTHORIZED
        # The JSON-RPC error member only: a result can quote the item itself.
        error = (last.message or {}).get("error")
        if last.status == 429 or "RESOURCE_EXHAUSTED" in json.dumps(error or {}):
            raise GoogleQuotaExceeded(texts.mcp_quota)
        if last.status >= 500:
            raise GoogleUnavailable(
                texts.mcp_unavailable.format(status=last.status)
                + (check if maybe_done else ""))
        if last.message is None and _ok(last):
            raise GoogleUnavailable(texts.mcp_unreadable)
        detail = _message_text(last.message) or _describe(sdk_error)
        raise GoogleToolError(texts.mcp_tool_refused.format(
            tool=tool, status=last.status, detail=detail))


def _describe(exc: BaseException | None) -> str:
    if exc is None:
        return "no answer"
    if isinstance(exc, BaseExceptionGroup):
        return "; ".join(_describe(e) for e in exc.exceptions)
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
