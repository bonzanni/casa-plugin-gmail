"""Google's account side, for tests: the token endpoint and OpenID userinfo.

The fake sits at the two boundaries the library reaches Google's accounts
through, so the library's own code runs unchanged above it:

- google-auth's HTTP transport (`google.auth.transport.requests.Request`),
  which every refresh of a stored grant is sent through. A refresh is
  answered from the refresh token and client ID it posts, with the status
  and body Google's token endpoint answers, so google-auth's own parsing and
  the library's classification both run above it. A grant Google cannot be
  reached for fails in the transport, as a connection does.
- `urllib.request.urlopen`, for the code exchange (a POST to the token
  endpoint) and the userinfo request (a GET). Any other URL goes on to
  whatever `urlopen` was installed before, which under the `no_network`
  fixture records it and refuses. The library sends the exchange through
  an opener of its own, which follows no redirect; while the fake is
  installed, that request is handed to `urlopen`, so it is answered here
  and a test's own hook on `urlopen` sees it like every other request.

A grant belongs to the OAuth client it was issued to: the same refresh token
used by another client is answered `invalid_grant`, exactly as a dead one is.
That is what a session still running on an old client ID sees, and why such
a session must never take the answer as a dead sign-in.

Nothing here knows a revoke endpoint: a request to one falls through to the
network guard, which fails the test.

Every refresh token and access token the fake issues is registered with its
leak guard (`leak_guard`, the one it was given or one of its own), so a test
can ask whether any of them reached a text.
"""
from __future__ import annotations

import io
import json
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass

from google.auth.exceptions import TransportError
from google.auth.transport.requests import Request as AuthRequest

from ..auth import TOKEN_URI
from ..userinfo import USERINFO_URL
from .leak_guard import LeakGuard

LIVE, DEAD, RETRYABLE = "live", "dead", "retryable"


@dataclass
class Grant:
    account: str                # the address Google verified for it
    client: str                 # the OAuth client it was issued to
    scopes: tuple[str, ...]
    state: str = LIVE           # LIVE, DEAD or RETRYABLE (Google cannot be reached for it)


class _Response:
    def __init__(self, payload: dict):
        self._body = io.BytesIO(json.dumps(payload).encode())
        self.status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *args):
        return self._body.read(*args)


class _Answer:
    """A token endpoint answer as google-auth's transport hands it over."""

    def __init__(self, status: int, payload: dict):
        self.status = status
        self.data = json.dumps(payload).encode()
        self.headers = {}


def _http_error(url: str, status: int, payload: dict) -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, status, "error", {}, io.BytesIO(json.dumps(payload).encode()))


class FakeGoogleAccounts:
    def __init__(self, leak_guard: LeakGuard | None = None):
        self.leak_guard = LeakGuard() if leak_guard is None else leak_guard
        self.grants: dict[str, Grant] = {}
        self.refused_clients: set[str] = set()     # clients Google answers `invalid_client`
        self.exchange_down = False                 # the token endpoint answers 503 to an exchange
        self.withholds_account = False             # userinfo answers without a verified address
        self.identity_down = False                 # userinfo answers 503
        self.refreshes: list[tuple[str, str]] = []     # (refresh token, client) of every refresh asked
        self.exchanges: list[tuple[str, str]] = []     # (code, client) of every exchange asked
        self.identity_calls: list[str] = []            # the refresh token behind every identity asked
        self._codes: dict[str, tuple[str, str, tuple[str, ...] | None]] = {}
        self._spent: set[str] = set()
        self._access: dict[str, str] = {}              # access token -> refresh token
        self._count = 0

    # ── What Google holds ────────────────────────────────────────────────────

    def issue(self, token: str, account: str, *, client: str, scopes) -> None:
        """A live grant: `token`, issued to `client` for `account`."""
        self.grants[token] = Grant(account, client, tuple(scopes))
        if isinstance(token, str):
            self.leak_guard.remember(token)

    def kill(self, token: str) -> None:
        """The user removed the access: every refresh answers invalid_grant."""
        self.grants[token].state = DEAD

    def unreachable(self, token: str, down: bool = True) -> None:
        """Google cannot be reached for this token (a retryable failure)."""
        self.grants[token].state = RETRYABLE if down else LIVE

    def code(self, code: str, token: str, account: str, scopes) -> None:
        """An authorization code: its exchange, once, issues `token` for
        `account` to the client that posts it. `scopes` None answers without
        a scope field."""
        self._codes[code] = (token, account, None if scopes is None else tuple(scopes))

    def spend(self, code: str) -> None:
        """The code was exchanged already: Google answers invalid_grant."""
        self._spent.add(code)

    def works(self, token: str) -> bool:
        """Whether the grant is still valid at Google."""
        grant = self.grants.get(token)
        return grant is not None and grant.state != DEAD

    def behind(self, access_token: str) -> str | None:
        """The refresh token of the grant an access token was issued for:
        which grant a call carrying that access token is served with."""
        return self._access.get(access_token)

    # ── The two boundaries ───────────────────────────────────────────────────

    def install(self, monkeypatch) -> "FakeGoogleAccounts":
        previous = urllib.request.urlopen
        previous_transport = AuthRequest.__call__
        fake = self

        def transport(request, *args, **kwargs):
            # google-auth passes everything by keyword; any other URL goes on.
            url = args[0] if args else kwargs.get("url")
            if url == TOKEN_URI:
                return fake._refresh(kwargs.get("body"))
            return previous_transport(request, *args, **kwargs)

        def urlopen(*args, **kwargs):
            # urlopen's own signature: `url` positionally or by keyword. What
            # is not Google's account side goes on exactly as it was passed,
            # so the network guard below sees every form.
            request = args[0] if args else kwargs.get("url")
            url = str(getattr(request, "full_url", request))
            if url == TOKEN_URI:
                return fake._exchange(request)
            if url == USERINFO_URL:
                return fake._userinfo(request)
            return previous(*args, **kwargs)

        previous_open = urllib.request.OpenerDirector.open

        def open_(opener, fullurl, *args, **kwargs):
            # The code exchange, sent through the library's own opener: on
            # to `urlopen`, as it is installed now. Everything else an
            # opener is asked for is `urlopen`'s own work, and goes on.
            if str(getattr(fullurl, "full_url", fullurl)) == TOKEN_URI:
                return urllib.request.urlopen(fullurl, *args, **kwargs)
            return previous_open(opener, fullurl, *args, **kwargs)

        monkeypatch.setattr(AuthRequest, "__call__", transport)
        monkeypatch.setattr(urllib.request, "urlopen", urlopen)
        monkeypatch.setattr(urllib.request.OpenerDirector, "open", open_)
        return self

    def _refresh(self, body) -> _Answer:
        """The token endpoint's answer to a refresh posted with `body`."""
        raw = body.decode() if isinstance(body, bytes) else body or ""
        form = dict(urllib.parse.parse_qsl(raw))
        token, client = form.get("refresh_token", ""), form.get("client_id", "")
        scopes = form.get("scope", "").split()
        self.refreshes.append((token, client))
        if client in self.refused_clients:
            return _Answer(401, {"error": "invalid_client", "error_description": "Unauthorized"})
        grant = self.grants.get(token)
        if grant is None or grant.state == DEAD or grant.client != client:
            return _Answer(400, {"error": "invalid_grant", "error_description": "Bad Request"})
        if grant.state == RETRYABLE:
            raise TransportError("Google's token endpoint could not be reached")
        if scopes and set(scopes) - set(grant.scopes):
            return _Answer(400, {"error": "invalid_scope", "error_description": "Bad Request"})
        return _Answer(200, {"access_token": self._access_token(token), "expires_in": 3600,
                             "token_type": "Bearer"})

    def _access_token(self, refresh_token: str) -> str:
        self._count += 1
        access = f"at-{self._count}"
        self._access[access] = refresh_token
        self.leak_guard.remember(access)
        return access

    def _exchange(self, request):
        form = dict(urllib.parse.parse_qsl((request.data or b"").decode()))
        code, client = form.get("code", ""), form.get("client_id", "")
        self.exchanges.append((code, client))
        if self.exchange_down:
            raise _http_error(TOKEN_URI, 503, {"error": "server_error"})
        if client in self.refused_clients:
            raise _http_error(TOKEN_URI, 401, {"error": "invalid_client",
                                               "error_description": "Unauthorized"})
        if code not in self._codes or code in self._spent:
            raise _http_error(TOKEN_URI, 400, {"error": "invalid_grant",
                                               "error_description": "Bad Request"})
        self._spent.add(code)
        token, account, scopes = self._codes[code]
        self.issue(token, account, client=client, scopes=scopes or ())
        answer = {"access_token": self._access_token(token), "refresh_token": token,
                  "expires_in": 3600, "token_type": "Bearer"}
        if scopes is not None:
            answer["scope"] = " ".join(scopes)
        return _Response(answer)

    def _userinfo(self, request):
        bearer = request.get_header("Authorization", "")
        refresh_token = self._access.get(bearer.removeprefix("Bearer "))
        self.identity_calls.append(refresh_token)
        if self.identity_down:
            raise _http_error(USERINFO_URL, 503, {})
        if refresh_token is None:
            raise _http_error(USERINFO_URL, 401, {})
        if self.withholds_account:
            return _Response({"sub": "1"})
        return _Response({"sub": "1", "email": self.grants[refresh_token].account,
                          "email_verified": True})

    def identity(self, credentials) -> str:
        """Whose grant, for a plugin whose identity is not userinfo: pass it
        as `PluginConfig.identity`. Answers as userinfo would."""
        refresh_token = self._access.get(credentials.token)
        self.identity_calls.append(refresh_token)
        if self.identity_down or refresh_token is None:
            raise OSError("the identity service is unavailable")
        return "" if self.withholds_account else self.grants[refresh_token].account
