"""Every exception type the library raises.

Text that reaches the agent or the user is the plugin's (it arrives through
the plugin's configuration), so the types that carry such text take it as an
argument instead of holding a wording of their own.
"""
from __future__ import annotations


# ── The token endpoint: exchanging an authorization code ─────────────────────

class ExchangeTerminal(RuntimeError):
    """The authorization code is dead or spent: the token endpoint said the
    grant is invalid, or answered 2xx with an object that holds no usable
    tokens. The flow must be acked and restarted."""


class ExchangeRetryable(RuntimeError):
    """The exchange settled nothing: no answer, a busy or failing endpoint, a
    redirect, or an answer that names no error. The flow may still succeed:
    do not ack."""


class ExchangeConfigError(RuntimeError):
    """The token endpoint refused the client or the request, not the code.

    A sibling of ExchangeTerminal, never a subclass. Every `except
    ExchangeTerminal` acts on a dead code: it acks the attempt and moves on to
    the next one. Neither is right here. The code is untouched and would
    exchange the moment the client credentials are corrected, and every other
    attempt would be exchanged against the same rejected client. Nor is it
    retryable: waiting changes nothing until the configuration does.
    """


# ── The token endpoint: refreshing a stored sign-in ──────────────────────────

class RefreshTerminal(RuntimeError):
    """The refresh token is dead (invalid_grant / invalid_token)."""


class RefreshRetryable(RuntimeError):
    """The refresh settled nothing: no answer, a busy or failing endpoint, or
    an answer that names no error. The token may still be good: keep it."""


class RefreshConfigError(RuntimeError):
    """The token endpoint refused the client or the request, not the grant.

    A sibling of RefreshTerminal, never a subclass: every `except
    RefreshTerminal` treats the sign-in as dead (removes it, offers a new
    sign-in, settles a staged flow). The refresh token is untouched and works
    again the moment the configuration is corrected, and a new sign-in could
    not complete either, because its code exchange uses the same client.
    """


class RefreshScopeError(RefreshConfigError):
    """The token endpoint answered `invalid_scope`: the refresh asked for a
    scope this grant does not carry. Still not a dead sign-in (a refresh
    without that scope works), so it stays on the configuration side; the
    subclass lets a caller ask for a new consent instead of reporting a broken
    client."""


# ── The store ────────────────────────────────────────────────────────────────

class StagedFlowMismatch(RuntimeError):
    """The staged slot no longer holds the flow the caller verified."""


class SignInUnreadable(OSError):
    """A sign-in file is there and could not be read. Not "no sign-in": the
    step that needed it stops instead of starting a new sign-in over it.
    `str()` is the plugin's read-fault sentence, whatever caused the fault."""

    def __init__(self, text: str):
        super().__init__(text)


# ── The plugin's activation hook ─────────────────────────────────────────────

class ActivationHookFailed(RuntimeError):
    """The plugin's `on_activate` hook raised. The text names the type of
    what it raised and nothing else: its text is whatever the plugin put
    there (a token included), so it reaches neither the agent nor the log,
    as for `on_leave`. Nothing of the hook's exception travels with it,
    neither as its cause nor as its context."""

    def __init__(self, kind: str):
        self.kind = kind
        super().__init__(f"the on_activate hook raised {kind}")


# ── Casa's authorization callback ────────────────────────────────────────────

class MalformedCallback(ValueError):
    """The provider's query is not a usable single code or single error."""


class CallbackUnavailable(RuntimeError):
    """The callback route is not open. The library cannot tell which of Casa's
    reasons applies, so its text names them all and points at Casa's health
    report."""


# ── The gate before every product tool ───────────────────────────────────────

class NotConnected(ValueError):
    """This call cannot be served by the stored sign-in; the text says why and
    what to do."""


# ── Google's MCP server ──────────────────────────────────────────────────────

class ConfirmationRequired(ValueError):
    """Google asked for a confirmation this call may not give."""

    def __init__(self, tool: str, arguments: dict, choices, text: str):
        self.tool = tool
        self.arguments = arguments
        self.choices = list(choices)
        super().__init__(text)


class GoogleSignInNeeded(ValueError):
    """The sign-in cannot serve this call; `hint` says what to do."""

    def __init__(self, hint: str):
        self.hint = hint
        super().__init__(hint)


class GoogleQuotaExceeded(ValueError):
    """Google's request limit is reached."""


class GoogleUnavailable(ValueError):
    """Google did not answer: 5xx, timeout or no connection. Not retried."""


class GoogleWriteUnconfirmed(ValueError):
    """Google may have made the change: its answer does not say, or (when
    the plugin's configuration asks for it) there was none."""


class GoogleToolError(ValueError):
    """Google answered the call with an error."""
