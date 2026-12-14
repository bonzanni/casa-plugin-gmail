"""One session's Google sign-in: its configuration, the OAuth protocol, and
the grant it has in service.

A session is one server process with the address and the OAuth client it was
started with. Those two make its owner key. Every stored record names the
owner that made it, and this session refreshes, activates, adopts and removes
only records it owns (`owns`): another client's `invalid_grant` says nothing
about a token, and a session still running on an old configuration must
never delete or serve over the current sign-in.

Nothing here asks Google to revoke a token. Google's revoke endpoint ends
every client of the Google Cloud project, the other plugins' sign-ins
included. A token this plugin lets go of is deleted, and stays valid at
Google until the user removes the app's access there.

`store` owns the files and `auth_flow` the order of a sign-in. This module
takes no lock: `load_active` writes (it removes a dead sign-in), so its
caller holds the sign-in lock.
"""
from __future__ import annotations

import http.client
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

from google.auth.transport.requests import Request as AuthRequest
from google.oauth2.credentials import Credentials

from . import records
from .config import PluginConfig
from .errors import (ActivationHookFailed, ExchangeConfigError, ExchangeRetryable,
                     ExchangeTerminal, RefreshConfigError, RefreshRetryable, RefreshScopeError,
                     RefreshTerminal, SignInUnreadable)
from .records import Credential, Owner
from .token_store import TokenStore

TOKEN_URI = "https://oauth2.googleapis.com/token"
AUTH_URI = "https://accounts.google.com/o/oauth2/auth"

# The `${VAR}` form Casa writes into a plugin's .mcp.json. When the host
# starts the server before the secret is wired, the variable arrives holding
# its own template text: non-empty, so a presence check would pass it, and
# everything built from it (the authorization URL, the code exchange, every
# refresh) would be answered `invalid_client`. An unresolved template is
# missing configuration and fails where absence fails. Anchored and narrow on
# purpose: a real secret is an opaque string, and a looser match would refuse
# one that merely contains these characters.
_UNEXPANDED = re.compile(r"\$\{[A-Z_][A-Z0-9_]*\}")

# The OAuth2 error codes that mean the grant itself is dead: the only answers
# that justify deleting a stored refresh token or discarding an authorization
# code. `invalid_grant` (RFC 6749 §5.2) is what Google returns for a revoked
# or expired refresh token and for a spent, expired or mismatched code;
# `invalid_token` (RFC 6750 §3.1) is the same verdict under another name.
_CREDENTIAL_DEAD_CODES = frozenset({"invalid_grant", "invalid_token"})

# The two requests the library sends to the token endpoint, and the fields a
# usable answer to each must hold.
EXCHANGE, REFRESH = "exchange", "refresh"
_NEEDED = {EXCHANGE: ("refresh_token", "access_token"), REFRESH: ("access_token",)}

# The classes of an answer (`classify_token_answer`).
SUCCESS, RETRYABLE, TERMINAL = "success", "retryable", "terminal"
DEAD, SCOPE, CONFIGURATION = "dead", "scope", "configuration"


def _json_object(body) -> dict | None:
    """`body` parsed as JSON when that gives an object, else None."""
    try:
        parsed = json.loads(body)
    except (TypeError, ValueError, RecursionError):     # no text, not JSON, or nested too deep
        return None
    return parsed if isinstance(parsed, dict) else None


def _missing(asked: str, said: dict) -> list[str]:
    """The fields a usable answer to `asked` must hold that `said` lacks:
    each has to be a string that is not blank."""
    return [field for field in _NEEDED[asked]
            if not (isinstance(said.get(field), str) and said[field].strip())]


def classify_token_answer(asked: str, answer) -> str:
    """The class of the token endpoint's final answer to an `EXCHANGE` or a
    `REFRESH`. `answer` is (HTTP status, body) as the endpoint itself sent
    them, with no redirect followed, or None when it sent nothing (a
    timeout, a connection that failed).

    This is the one place that decides what an answer means. It reads only
    the status and the body: never an exception's text, never what a client
    library made of the answer.

    - no answer: retryable
    - 2xx, an object holding every field the request needs, each a string
      that is not blank: success
    - 2xx, an object without them: terminal for an exchange (the code is
      spent and nothing can be stored), retryable for a refresh
    - 2xx, not an object: retryable
    - 429, or any status that is neither 2xx nor 4xx: retryable
    - 4xx, an object whose `error` is exactly a code that names the grant
      (`invalid_grant`, `invalid_token`): dead
    - 4xx, `error` exactly `invalid_scope`: scope
    - 4xx, `error` any other string: configuration (the client or the
      request was refused: `invalid_client` after a rotated secret,
      `redirect_uri_mismatch`)
    - 4xx, not an object, or `error` not a string: retryable

    Only "dead" justifies removing a stored sign-in, and it needs Google's
    own definite word: a refusal (4xx) whose parsed body names the grant,
    with the code compared as it was sent, neither trimmed nor lower-cased.
    A busy or failing endpoint (429, 5xx), a redirect (3xx) and a body that
    names no code say nothing about the grant, whatever else they hold, and
    are worth asking again. An authorization code is given up on "dead" and
    on "terminal" only.
    """
    if answer is None:
        return RETRYABLE
    status, body = answer
    said = _json_object(body)
    if 200 <= status < 300:
        if said is None:
            return RETRYABLE
        if not _missing(asked, said):
            return SUCCESS
        return TERMINAL if asked == EXCHANGE else RETRYABLE
    if status == 429 or not 400 <= status < 500:
        return RETRYABLE
    code = None if said is None else said.get("error")
    if not isinstance(code, str):
        return RETRYABLE
    if code in _CREDENTIAL_DEAD_CODES:
        return DEAD
    if code == "invalid_scope":
        return SCOPE
    return CONFIGURATION


class _TokenEndpoint:
    """google-auth's HTTP transport for one refresh, keeping the answer to
    the last request it carried: (status, body), or None while that request
    has no answer. google-auth's own error tells neither the status nor,
    always, the body.

    No redirect is followed: an answer from wherever a redirect points is
    not the token endpoint's, and the grant is never sent there.
    """

    def __init__(self):
        self._transport = AuthRequest()
        self.answer: tuple[int, bytes] | None = None

    def __call__(self, *args, **kwargs):
        self.answer = None
        kwargs["allow_redirects"] = False
        response = self._transport(*args, **kwargs)
        self.answer = (response.status, response.data)
        return response


_REFRESH_ERRORS = {DEAD: RefreshTerminal, SCOPE: RefreshScopeError, CONFIGURATION: RefreshConfigError}


def _answer_detail(asked: str, answer) -> str:
    """What a token endpoint answer says went wrong, for a log line or a
    person: the error code and description of a body that names them, or
    the fields a 2xx answer lacks. Never the body itself: a 2xx answer
    holds tokens."""
    status, body = answer
    said = _json_object(body)
    if said is None:
        return "unparseable body"
    if 200 <= status < 300:
        return "no usable " + ", ".join(_missing(asked, said))
    return f"{said.get('error', 'unknown')} — {said.get('error_description', '')}"


# How long the code exchange waits, each time it waits, for the token
# endpoint to connect or to send more. It runs while the collect lock is
# held, so an endpoint that has stopped answering must not hold it.
EXCHANGE_TIMEOUT_S = 30.0


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """urllib answers a 301, 302 or 303 to a POST by asking the address it
    names with a GET. Not for the token endpoint: an answer from anywhere
    else is not its answer. With no request to go on with, urllib raises
    the 3xx as the HTTPError it is, and the other address is never asked."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def owner_of(auth) -> Owner:
    """The owner key of the session `auth`: its configured address and its
    OAuth client ID. A link, a stage, a stored sign-in and a notice carry the
    key of the session that made them."""
    return Owner(auth.subject_email, auth.client_id)


def missing_scopes(wanted, granted) -> list[str]:
    """Every scope of `wanted` that `granted` lacks, in `wanted`'s order. A
    grant may carry more than was asked for; extras never count."""
    return [scope for scope in wanted if scope not in granted]


class GoogleAuth:
    def __init__(self, config: PluginConfig, data_dir: str):
        self.config = config
        self.store = TokenStore(data_dir, read_fault_text=config.texts.read_fault)
        # Run by `activate` once the grant is in place. The plugin's server
        # assigns it and rebuilds there whatever it derives from the grant,
        # so a failure raises inside `activate`, before any caller acks a
        # sign-in on the strength of it. It must not call Google: an
        # activation can run under the sign-in lock. For the same reason it
        # never waits for what another process, or another call in this
        # one, has to do first: a lock (one attempt, and on without it if it
        # is not free), a process ending, a reply from one. (An innermost
        # lock, which nobody waits under, is the one exception: see
        # `EraseConfig`.)
        self.on_activate = None
        # Run instead of `deactivate` when `on_activate` raised: `Service`
        # puts its `leave` here, which takes the process out of service and
        # runs the plugin's `on_leave` the way every leave does, so a hook
        # that built half of the runtime gets to drop it.
        self.leave_after_failed_activation = None
        self._user_email: str | None = None
        self._client_id: str | None = None
        self._client_secret: str | None = None
        self._credentials = None
        self._in_service = False
        self._active_refresh_token: str | None = None
        self._active_scopes: tuple[str, ...] = ()
        self._active_generation: float | None = None
        self._active_epoch: int | None = None

    # ── Configuration ────────────────────────────────────────────────────────

    def read_env(self) -> None:
        """Read the session's three environment variables, once, at start-up.
        Exits the process when one is missing, empty or still an unexpanded
        `${...}` template.

        The address is stripped and lower-cased before anything is checked,
        so an address of spaces only is missing configuration, not an owner
        key that matches nothing.
        """
        config = self.config
        values = {name: os.environ.get(name, "") for name in (
            config.client_id_env, config.client_secret_env, config.user_email_env)}
        values[config.user_email_env] = values[config.user_email_env].strip()
        missing = [name for name, value in values.items() if not value]
        if missing:
            print(f"{config.log_prefix} misconfigured: missing env var(s): {', '.join(missing)}",
                  file=sys.stderr)
            sys.exit(1)
        unexpanded = [name for name, value in values.items() if _UNEXPANDED.fullmatch(value)]
        if unexpanded:
            # Named apart from "missing": the remedy is the host's, which has
            # to resolve the secret and start the server again.
            print(f"{config.log_prefix} misconfigured: unexpanded ${{...}} placeholder(s) in env "
                  f"var(s): {', '.join(unexpanded)}. The host has not resolved them yet: wire "
                  "the secrets and start a new session.", file=sys.stderr)
            sys.exit(1)
        self._client_id = values[config.client_id_env]
        self._client_secret = values[config.client_secret_env]
        self._user_email = records.normalise(values[config.user_email_env])

    @property
    def subject_email(self) -> str | None:
        """The configured address, stripped and lower-cased."""
        return self._user_email

    @property
    def client_id(self) -> str | None:
        return self._client_id

    @property
    def owner(self) -> Owner:
        return owner_of(self)

    def owns(self, cred: Credential) -> bool:
        """Whether a stored record is this session's: made with this OAuth
        client, for this configured address, and (an active record) verified
        by Google for that address.

        Both stored addresses are compared stripped and lower-cased, so a
        record is never another session's for its letter case alone.
        """
        if self._user_email is None or self._client_id is None:
            return False
        return (cred.owner.client == self._client_id
                and records.normalise(cred.owner.address) == self._user_email
                and (cred.account is None or records.normalise(cred.account) == self._user_email))

    def other_session_text(self, owner: Owner) -> str:
        """The sentence for a record `owner` made when it is not this
        session's: it names the other address when that is what differs,
        otherwise the OAuth client."""
        texts = self.config.texts
        if records.normalise(owner.address) != self._user_email:
            return texts.other_session_address.format(
                address=records.normalise(owner.address), configured=self._user_email)
        return texts.other_session_client

    def missing_scopes(self, granted) -> list[str]:
        """Every configured scope `granted` lacks, in configured order."""
        return missing_scopes(self.config.scopes, granted)

    # ── The grant in service ─────────────────────────────────────────────────

    @property
    def in_service(self) -> bool:
        """True only while a grant is active and the activation hook of that
        activation returned."""
        return self._in_service

    @property
    def credentials(self) -> Credentials | None:
        return self._credentials

    @property
    def active_refresh_token(self) -> str | None:
        """The refresh token in service; None when out of service."""
        return self._active_refresh_token

    @property
    def active_scopes(self) -> tuple[str, ...]:
        """The scopes recorded on the grant in service; () when out of service."""
        return self._active_scopes

    @property
    def active_generation(self) -> float | None:
        """The mint time of the sign-in in service; None when out of service."""
        return self._active_generation

    @property
    def active_epoch(self) -> int | None:
        """The sign-in epoch the grant in service was read in; None when out
        of service. A full erase in any process raises the stored epoch, and
        a caller that compares the two before each call stops serving a grant
        from before the erase."""
        return self._active_epoch

    def load_active(self) -> bool:
        """Bring the stored sign-in into service. The caller holds the
        sign-in lock.

        A record that is not this session's is neither refreshed nor touched.
        An owned record gets one refresh: only Google's answer that the grant
        is dead removes it; every other failure keeps it. True when the
        process is in service on it.
        """
        log = self.config.log_prefix
        cred = self.store.load_active()
        if cred is None:
            return False
        if not self.owns(cred):
            # Not refreshed: another client's invalid_grant would say nothing
            # about the token, and no refresh failure here may remove it.
            print(f"{log}: {self.other_session_text(cred.owner)}", file=sys.stderr)
            return False
        try:
            refreshed = self._refresh(cred.refresh_token, cred.scopes)
        except RefreshTerminal as exc:
            print(f"{log}: the stored sign-in is no longer valid ({exc}); it was removed. "
                  f"Run {self.config.tools.setup}.", file=sys.stderr)
            self.store.remove_active()
            return False
        except RefreshScopeError as exc:
            print(f"{log}: the stored sign-in lacks a permission ({exc}); it is kept. "
                  f"Run {self.config.tools.setup}.", file=sys.stderr)
            return False
        except RefreshConfigError as exc:
            # The client was refused, not the grant: the token works again as
            # soon as the configuration is right.
            print(f"{log}: the OAuth client configuration was rejected ({exc}); "
                  "the stored sign-in is kept.", file=sys.stderr)
            return False
        except RefreshRetryable as exc:
            print(f"{log}: could not refresh right now ({exc}); the stored sign-in is kept.",
                  file=sys.stderr)
            return False
        except Exception as exc:
            # Unknown means keep: an unclassified failure may not destroy a
            # working sign-in.
            print(f"{log}: could not verify the stored sign-in right now ({exc}); it is kept.",
                  file=sys.stderr)
            return False
        # The refreshed object is handed through: rebuilding it from the
        # refresh token would throw away the access token just fetched.
        try:
            self.activate(cred, credentials=refreshed)
        except SignInUnreadable:
            raise
        except Exception as exc:
            # The activation hook failed. The sign-in stays on disk and the
            # process is out of service.
            print(f"{log}: could not bring the stored sign-in into service ({exc}); it is kept.",
                  file=sys.stderr)
            return False
        return True

    def activate(self, cred: Credential, credentials=None, *, epoch: int | None = None) -> None:
        """Put `cred` in service, then run `on_activate`.

        `credentials` lets a caller that has just refreshed hand the live
        object through. `epoch` is the sign-in epoch `cred` was read in.
        Omitted, it is read here, which is right only for a caller that read
        `cred` under the sign-in lock and still holds it: an erase raises the
        epoch and deletes under that lock, so the two reads cannot straddle
        one.

        The process is in service only once the hook has returned. A hook
        that raises leaves it out of service (through
        `leave_after_failed_activation`, which runs the plugin's `on_leave`
        when a `Service` set it), and ActivationHookFailed
        reaches the caller, naming the type of what the hook raised and
        nothing else: a sign-in whose runtime could not be built is not
        connected, and its flow must not be acked. What is not an Exception
        (an interrupt, the process being stopped) leaves service the same
        way and then goes through as it is.
        """
        active_epoch = self.store.epoch() if epoch is None else epoch
        live = credentials or self.credentials_for(cred.refresh_token, cred.scopes)
        self._in_service = False
        self._credentials = live
        self._active_refresh_token = cred.refresh_token
        self._active_scopes = tuple(cred.scopes)
        self._active_generation = cred.generation
        self._active_epoch = active_epoch
        if self.on_activate is not None:
            failed = None
            try:
                self.on_activate()
            except Exception as exc:
                failed = type(exc).__name__
            except BaseException:
                # An interrupt goes through unchanged, after the same leave
                # as every failed activation: the plugin drops what its hook
                # built, the grant's credentials included.
                (self.leave_after_failed_activation or self.deactivate)()
                raise
            if failed is not None:
                # The plugin's failure, raised on as its type alone and
                # outside the handler, so nothing of the hook's exception
                # travels with it: every caller puts an activation failure's
                # text in a log line or an answer, and the hook's text is
                # the plugin's to keep.
                (self.leave_after_failed_activation or self.deactivate)()
                raise ActivationHookFailed(failed)
        self._in_service = True

    def deactivate(self) -> None:
        """Leave service. Runs no hook and changes nothing on disk."""
        self._in_service = False
        self._credentials = None
        self._active_refresh_token = None
        self._active_scopes = ()
        self._active_generation = None
        self._active_epoch = None

    def google_grant(self, force_refresh: bool = False) -> tuple[str, tuple[str, ...]]:
        """(access token, scopes in service) for one call to Google.

        Refreshes when there is no access token yet, when it has expired, or
        when `force_refresh` (Google answered 401). When the grant in service
        lacks a configured scope, another process may have finished the
        re-consent since: the stored sign-in is adopted first if it is this
        session's, newer and complete.

        The caller judges the scopes returned. A grant that still lacks a
        scope is not refreshed: the caller refuses it before sending
        anything, and a refresh would only add a round trip whose failure
        hides the re-consent instruction. Refresh failures raise as
        RefreshTerminal, RefreshRetryable or RefreshConfigError; nothing is
        removed from the store here.
        """
        if not self._in_service:
            raise RefreshTerminal("no sign-in is in service")
        if self.missing_scopes(self._active_scopes):
            self._adopt_newer_grant()
        credentials = self._credentials
        if not self._in_service or credentials is None:
            raise RefreshTerminal("no sign-in is in service")
        if self.missing_scopes(self._active_scopes):
            return credentials.token, self._active_scopes
        if force_refresh or not credentials.valid:
            self._refresh_in_place(credentials)
        return credentials.token, self._active_scopes

    def _adopt_newer_grant(self) -> None:
        try:
            cred = self.store.load_active()
        except SignInUnreadable:
            return                      # a read for one call: nothing to adopt
        if cred is None or self.missing_scopes(cred.scopes) or not self.owns(cred):
            return
        if self._active_generation is not None and cred.generation <= self._active_generation:
            return
        # Read without the sign-in lock, so the epoch read now may be newer
        # than the one `cred` was activated under. The epoch in service is
        # kept: if it is no longer current, the next per-call check leaves
        # service and recovers afresh.
        self.activate(cred, epoch=self._active_epoch)

    # ── The OAuth protocol ───────────────────────────────────────────────────

    def credentials_for(self, refresh_token: str, scopes) -> Credentials:
        """google-auth credentials for a stored grant. They ask only for the
        recorded scopes that are also configured: a recorded scope beyond
        those could fail the refresh with `invalid_scope`. With none, the
        refresh carries no scope parameter and Google answers with whatever
        the grant holds."""
        return Credentials(
            token=None,
            refresh_token=refresh_token,
            token_uri=TOKEN_URI,
            client_id=self._client_id,
            client_secret=self._client_secret,
            scopes=[scope for scope in scopes if scope in self.config.scopes] or None,
        )

    def _refresh(self, refresh_token: str, scopes) -> Credentials:
        credentials = self.credentials_for(refresh_token, scopes)
        self._refresh_in_place(credentials)
        return credentials

    def _refresh_in_place(self, credentials: Credentials) -> None:
        """Refresh `credentials`. A failure is raised as RefreshTerminal,
        RefreshScopeError, RefreshConfigError or RefreshRetryable, and which
        one is decided by the token endpoint's final answer alone
        (`classify_token_answer`).

        google-auth sends the request, and repeats it up to three times
        while the endpoint is busy or failing, so the answer that counts is
        the last one. What google-auth raises decides nothing, and it does
        not travel with the error raised here, neither as its cause nor as
        its context: it can hold the endpoint's answer, tokens included, and
        a rendered traceback would print it.
        """
        endpoint = _TokenEndpoint()
        failure = None
        try:
            credentials.refresh(endpoint)
        except Exception as exc:
            failure = exc
        answer = endpoint.answer
        kind = classify_token_answer(REFRESH, answer)
        if kind == SUCCESS and failure is None:
            return
        if failure is None:
            # google-auth took an answer that holds no usable access token.
            # It must not stay behind as one that is good until it expires.
            credentials.token = None
        if answer is None:
            text = "no answer from the token endpoint" + (f" ({failure})" if failure else "")
        elif kind == SUCCESS:
            # A usable answer that google-auth still raised on (it takes a
            # 200 only, and expects `expires_in` to be a number) is not a
            # refreshed grant: retryable, like every answer that settles
            # nothing. What google-auth says about it may quote the tokens,
            # so only the type of its error is named.
            text = (f"the token endpoint's answer ({answer[0]}) could not be taken as a "
                    f"refreshed grant ({type(failure).__name__})")
        else:
            text = f"the token endpoint answered {answer[0]}: {_answer_detail(REFRESH, answer)}"
        raise _REFRESH_ERRORS.get(kind, RefreshRetryable)(text) from None

    def refresh_and_verify(self, refresh_token: str) -> str:
        """Refresh, then ask whose grant it is: the address Google verified,
        stripped and lower-cased, or "" when Google names none.

        The refresh carries no scope parameter: this asks only whose grant
        it is. What the grant covers is judged from its recorded scopes.
        Anything the plugin's identity call raises that is not one of the
        refresh errors is retryable: the grant itself has just refreshed.
        The error raised for it names the type of what the call raised and
        nothing else.
        """
        credentials = self._refresh(refresh_token, ())
        try:
            account = self.config.identity(credentials)
        except (RefreshTerminal, RefreshRetryable, RefreshConfigError):
            raise
        except Exception as exc:
            # Its type, never its text and never the error itself: an
            # identity call that goes through google-auth can raise that
            # library's refresh error, whose text holds the token endpoint's
            # answer, tokens included.
            raise RefreshRetryable(
                f"the identity check failed ({type(exc).__name__})") from None
        if not isinstance(account, str):
            raise RefreshRetryable("the identity check did not answer with an address")
        return records.normalise(account)

    def probe_refresh(self, refresh_token: str, scopes=()) -> None:
        """Refresh once and keep nothing: is this grant still good?

        `scopes` are the grant's recorded scopes, so the probe refreshes it
        as the product's calls will. Raises as `_refresh_in_place` does;
        writes nothing and changes nothing in service.
        """
        self._refresh(refresh_token, scopes)

    def build_auth_url(self, redirect_uri: str, state: str) -> str:
        """The authorization URL for Casa's callback endpoint. `redirect_uri`
        is read from Casa by the caller, never derived: Google matches it
        byte for byte."""
        params = {
            "client_id": self._client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(self.config.scopes),
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
        }
        return f"{AUTH_URI}?{urllib.parse.urlencode(params)}"

    def exchange_code(self, code: str, redirect_uri: str) -> dict:
        """Exchange an authorization code for tokens. Writes nothing and
        changes nothing in service. Raises ExchangeTerminal (the code is
        dead or spent), ExchangeConfigError (the client or the request was
        refused) or ExchangeRetryable, and which one is decided by the token
        endpoint's answer alone (`classify_token_answer`)."""
        body = urllib.parse.urlencode({
            "code": code,
            "client_id": self._client_id,
            "client_secret": self._client_secret,
            "redirect_uri": redirect_uri,
            "grant_type": "authorization_code",
        }).encode()
        request = urllib.request.Request(TOKEN_URI, data=body, method="POST")
        request.add_header("Content-Type", "application/x-www-form-urlencoded")
        # An opener of its own, because `urlopen` cannot be told to leave a
        # redirect alone.
        opener = urllib.request.build_opener(_NoRedirects)
        answer = failure = None
        try:
            try:
                with opener.open(request, timeout=EXCHANGE_TIMEOUT_S) as response:
                    answer = (response.status, response.read())
            except urllib.error.HTTPError as exc:       # every status that is not 2xx
                answer = (exc.code, exc.read())
        except (OSError, http.client.HTTPException) as exc:
            # No answer: no connection, a timeout, a connection cut before
            # the answer was complete. What that means is the classifier's
            # to say, as for every answer.
            failure = exc
        kind = classify_token_answer(EXCHANGE, answer)
        if kind == SUCCESS:
            return _json_object(answer[1])

        def text(what: str) -> str:
            if answer is None:
                return f"Token exchange transport failure: {failure}"
            return f"Token exchange {what} ({answer[0]}): {_answer_detail(EXCHANGE, answer)}"

        if kind in (DEAD, TERMINAL):
            raise ExchangeTerminal(text("failed")) from None
        if kind == RETRYABLE:
            raise ExchangeRetryable(text("retryable")) from None
        # Not every refusal means the code is dead. After a rotated client
        # secret Google answers `invalid_client`, and with a wrong redirect
        # URI `redirect_uri_mismatch`: the code is still good.
        raise ExchangeConfigError(text("refused this OAuth client")) from None
