"""Client for Google's hosted Gmail MCP server.

One `GoogleMcp.call` is one tool call: a fresh `mcp.Client` at protocol
2026-07-28 (stateless, no discovery probe) over streamable HTTP, with the
bearer token `grant()` returns.

The SDK is not the record of what Google did. It turns HTTP 401, 429 and 503
into one generic error, and after a completed `tools/call` it still lists the
tools and validates the result, either of which can fail after Google has
already sent the mail. So an httpx2 response hook keeps, per call, each
response's `Mcp-Method`, its HTTP status and its parsed JSON-RPC message, and
every decision below reads that record, never the SDK's exception:

- only a 2xx `tools/call` can carry a completed result (Google's 401 carries a
  JSON-RPC `result` with `isError: true`; it is a 401, not a tool error);
- a completed result is the outcome, whatever the SDK raised afterwards;
- an unreadable 2xx `tools/call` of a sending tool may be a sent message;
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

from auth import (RefreshConfigError, RefreshRetryable, RefreshScopeError,
                  RefreshTerminal,
                  missing_scopes)

GOOGLE_MCP_URL = "https://gmailmcp.googleapis.com/mcp/v1"
PROTOCOL = "2026-07-28"

# Tools whose completed call may have put a message in someone's inbox.
SENDING_TOOLS = frozenset({"send_message", "reply", "forward"})

_ANSWERS = {"once": "ALLOW_ONCE", "always": "ALLOW_TOOL_ALWAYS"}

_SIGN_IN_PERMISSIONS = (
    "Gmail needs a permission this sign-in does not include yet. Run "
    "setup_gmail and approve the link once.")
_SIGN_IN_REFUSED = (
    "Google refused the Gmail sign-in, even with a fresh token. Run "
    "setup_gmail to sign in again. If that does not help, the OAuth client "
    "may lack the AI-agent setting or the Gmail MCP API may be disabled in "
    "its Google Cloud project.")
_SIGN_IN_DEAD = (
    "The Gmail sign-in is no longer valid ({detail}). Run setup_gmail to "
    "sign in again.")
_SIGN_IN_CLIENT = (
    "Google refused the plugin's OAuth client ({detail}). Check "
    "GMAIL_CLIENT_ID and GMAIL_CLIENT_SECRET; the stored sign-in is kept.")
_QUOTA = (
    "Google's daily limit for Gmail requests is used up (5,000 a day per "
    "Google Cloud project). Try again tomorrow.")
_CHECK_SENT = " Nothing confirms whether it went out: check Sent before trying again."


class ConfirmationRequired(ValueError):
    """Google asked for a confirmation this call may not give."""

    def __init__(self, tool: str, arguments: dict, choices: list[str]):
        self.tool = tool
        self.arguments = arguments
        self.choices = list(choices)
        super().__init__(
            f"Google asks for confirmation before {tool} "
            f"(choices offered: {', '.join(self.choices) or 'none'}).")


class GoogleSignInNeeded(ValueError):
    """The sign-in cannot serve this call; `hint` says what to do."""

    def __init__(self, hint: str):
        self.hint = hint
        super().__init__(hint)


class GoogleQuotaExceeded(ValueError):
    """Google's daily request cap is reached."""


class GoogleUnavailable(ValueError):
    """Google did not answer: 5xx, timeout or no connection. Not retried."""


class GoogleSentUnconfirmed(ValueError):
    """Google may have sent the message, but its answer could not be read."""


class GoogleToolError(ValueError):
    """Google answered the call with an error."""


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
    return ErrorData(code=INVALID_REQUEST,
                     message="This call may not answer Google's confirmation.")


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


def _outcome(result: dict) -> dict:
    if result.get("isError"):
        text = _text(result) or "Google's Gmail server reported an error."
        if "RESOURCE_EXHAUSTED" in text:
            raise GoogleQuotaExceeded(_QUOTA)
        raise GoogleToolError(text)
    structured = result.get("structuredContent")
    if isinstance(structured, dict):
        return structured
    return {"text": _text(result)}


def _message_text(message: dict | None) -> str:
    if not isinstance(message, dict):
        return ""
    error = message.get("error")
    if isinstance(error, dict) and isinstance(error.get("message"), str):
        return error["message"]
    result = message.get("result")
    return _text(result) if isinstance(result, dict) else ""


class GoogleMcp:
    def __init__(self, grant: Callable[..., tuple[str, tuple[str, ...]]],
                 url: str = GOOGLE_MCP_URL, *, timeout: float = 60.0):
        self._grant = grant
        self._url = url
        self._timeout = timeout

    async def call(self, tool: str, arguments: dict, *,
                   confirm: Literal["none", "once", "always"] = "none") -> dict:
        if confirm not in ("none", "once", "always"):
            raise ValueError(f"confirm must be none, once or always, not {confirm!r}")
        outcome = await self._attempt(self._token(False), tool, arguments, confirm)
        if outcome is _UNAUTHORIZED:
            outcome = await self._attempt(self._token(True), tool, arguments, confirm)
            if outcome is _UNAUTHORIZED:
                raise GoogleSignInNeeded(_SIGN_IN_REFUSED)
        return outcome

    def _token(self, force_refresh: bool) -> str:
        try:
            token, scopes = self._grant(force_refresh=force_refresh)
        except (RefreshTerminal, RefreshScopeError) as exc:
            raise GoogleSignInNeeded(_SIGN_IN_DEAD.format(detail=exc)) from exc
        except RefreshConfigError as exc:
            raise GoogleSignInNeeded(_SIGN_IN_CLIENT.format(detail=exc)) from exc
        except RefreshRetryable as exc:
            raise GoogleUnavailable(
                f"Could not refresh the Gmail sign-in right now ({exc}). "
                "Try again shortly.") from exc
        if missing_scopes(scopes):
            raise GoogleSignInNeeded(_SIGN_IN_PERMISSIONS)
        return token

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
                async with Client(streamable_http_client(self._url, http_client=http),
                                  mode=PROTOCOL,
                                  elicitation_callback=_answer_prompt) as client:
                    sdk_result = await client.call_tool(tool, arguments)
        except Exception as exc:   # judged from the record below
            sdk_error = exc
        finally:
            _CALL.reset(reset)
        return self._decide(tool, arguments, state, sdk_result, sdk_error)

    def _decide(self, tool, arguments, state, sdk_result, sdk_error):
        calls = [e for e in state.exchanges if e.method == "tools/call"]
        completed = [result for result in map(_completed, calls) if result is not None]
        if completed:
            return _outcome(completed[-1])
        if sdk_error is None and sdk_result is not None:
            # The SDK read a result the hook could not: it is still Google's.
            return _outcome(sdk_result.model_dump(by_alias=True, mode="json"))
        if state.offered is not None:
            raise ConfirmationRequired(tool, arguments, state.offered)
        sending = tool in SENDING_TOOLS
        if sending and any(_ok(e) and e.message is None for e in calls):
            raise GoogleSentUnconfirmed(
                "Google may have sent it, but its answer could not be read; "
                "check Sent before trying again.")
        if not calls or calls[-1].status is None:
            raise GoogleUnavailable(
                f"Google's Gmail server did not answer ({_describe(sdk_error)})."
                + (_CHECK_SENT if sending and calls else ""))
        last = calls[-1]
        if last.status == 401:
            return _UNAUTHORIZED
        # The JSON-RPC error member only: a result can quote the mail itself.
        error = (last.message or {}).get("error")
        if last.status == 429 or "RESOURCE_EXHAUSTED" in json.dumps(error or {}):
            raise GoogleQuotaExceeded(_QUOTA)
        if last.status >= 500:
            raise GoogleUnavailable(
                f"Google's Gmail server is unavailable (HTTP {last.status})."
                + (_CHECK_SENT if sending else ""))
        if last.message is None and _ok(last):
            raise GoogleUnavailable("Google's answer could not be read. Try again.")
        detail = _message_text(last.message) or _describe(sdk_error)
        raise GoogleToolError(f"Google refused {tool} (HTTP {last.status}): {detail}")


def _describe(exc: BaseException | None) -> str:
    if exc is None:
        return "no answer"
    if isinstance(exc, BaseExceptionGroup):
        return "; ".join(_describe(e) for e in exc.exceptions)
    return f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
