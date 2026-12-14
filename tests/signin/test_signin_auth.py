"""One session's sign-in: its configuration, the owner gate, the rule for
removing a stored sign-in, what "in service" means, and the OAuth protocol.

Three rules decide whether a sign-in is deleted or served by the wrong
session, and each fails silently when it is wrong:

- A session refreshes, activates, adopts and removes only records it owns:
  made with its OAuth client, for its configured address. Another client's
  `invalid_grant` says nothing about a token.
- A stored sign-in is removed only after a refresh by the session that owns
  it answered that the grant is dead. No other failure removes it.
- A process is in service only once the activation hook of its last
  activation returned.

The tests run the real `GoogleAuth` and `TokenStore`; Google's account side is
`FakeGoogleAccounts`, which answers at google-auth's own boundary. The rule
for what the token endpoint answered is tested as one table, and then row by
row through the library's real HTTP clients, against a server on this
machine.
"""
import io
import json
import socket
import traceback
import urllib.error
import urllib.parse
import urllib.request
from unittest.mock import MagicMock

import pytest
from google.auth import _exponential_backoff
from google.auth.exceptions import RefreshError, TransportError
from google.auth.transport.requests import AuthorizedSession
from google.auth.transport.requests import Request as AuthRequest
from google.oauth2.credentials import Credentials

from casa_google_signin import auth as auth_module
from casa_google_signin import userinfo
from casa_google_signin.auth import (EXCHANGE, REFRESH, GoogleAuth, classify_token_answer,
                                     missing_scopes, owner_of)
from casa_google_signin.errors import (ActivationHookFailed, ExchangeConfigError, ExchangeRetryable, ExchangeTerminal,
                                       RefreshConfigError, RefreshRetryable, RefreshScopeError,
                                       RefreshTerminal, SignInUnreadable)
from casa_google_signin.locks import collect_lock
from casa_google_signin.records import Owner
from casa_google_signin.testing.example import EXAMPLE_CONFIG
from casa_google_signin.token_store import ACTIVE_NAME

OP = "operator@example.com"
JO = "jo@example.org"
CLIENT = "client-example"
SCOPES = EXAMPLE_CONFIG.scopes
ENV = {"EXAMPLE_CLIENT_ID": CLIENT, "EXAMPLE_CLIENT_SECRET": "client-secret",
       "EXAMPLE_USER_EMAIL": OP}
REDIRECT = "https://casa.example.com/callback/plg-example--oauth"


def _set_env(monkeypatch, **changes):
    for name, value in {**ENV, **changes}.items():
        if value is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, value)


@pytest.fixture
def auth(tmp_path, monkeypatch) -> GoogleAuth:
    """A configured session on an empty data directory, with nothing standing
    in for Google: a test that reaches Google patches what it needs."""
    _set_env(monkeypatch)
    session = GoogleAuth(EXAMPLE_CONFIG, str(tmp_path))
    session.read_env()
    return session


def _load(world, auth=None) -> bool:
    """`load_active` as its callers run it: under the sign-in lock."""
    with collect_lock(world.dir):
        return (auth or world.auth).load_active()


# ── The configuration ────────────────────────────────────────────────────────

@pytest.mark.parametrize("name", list(ENV))
def test_a_missing_variable_exits_and_is_named(name, monkeypatch, tmp_path, capsys):
    _set_env(monkeypatch, **{name: None})
    with pytest.raises(SystemExit):
        GoogleAuth(EXAMPLE_CONFIG, str(tmp_path)).read_env()
    err = capsys.readouterr().err
    assert name in err and err.startswith("Example plugin misconfigured: missing env var(s)")


@pytest.mark.parametrize("name", list(ENV))
def test_an_empty_variable_is_missing(name, monkeypatch, tmp_path, capsys):
    _set_env(monkeypatch, **{name: ""})
    with pytest.raises(SystemExit):
        GoogleAuth(EXAMPLE_CONFIG, str(tmp_path)).read_env()
    assert name in capsys.readouterr().err


@pytest.mark.parametrize("address", [" ", "   ", "\t\n"], ids=["one-space", "spaces", "tab-and-newline"])
def test_an_all_spaces_address_is_a_configuration_error(address, monkeypatch, tmp_path, capsys):
    """Stripped first, then checked: an address of spaces would otherwise be
    an owner key that matches no record and no account."""
    _set_env(monkeypatch, EXAMPLE_USER_EMAIL=address)
    with pytest.raises(SystemExit):
        GoogleAuth(EXAMPLE_CONFIG, str(tmp_path)).read_env()
    assert "missing env var(s): EXAMPLE_USER_EMAIL" in capsys.readouterr().err


@pytest.mark.parametrize("name", list(ENV))
def test_an_unexpanded_placeholder_exits_and_is_named(name, monkeypatch, tmp_path, capsys):
    """The host passed the `${VAR}` template through without resolving it.
    That is missing configuration, not a credential."""
    _set_env(monkeypatch, **{name: "${%s}" % name})
    with pytest.raises(SystemExit):
        GoogleAuth(EXAMPLE_CONFIG, str(tmp_path)).read_env()
    err = capsys.readouterr().err
    assert name in err and "unexpanded" in err and "missing env var" not in err


def test_an_unexpanded_address_is_caught_with_spaces_around_it(monkeypatch, tmp_path, capsys):
    _set_env(monkeypatch, EXAMPLE_USER_EMAIL="  ${EXAMPLE_USER_EMAIL} ")
    with pytest.raises(SystemExit):
        GoogleAuth(EXAMPLE_CONFIG, str(tmp_path)).read_env()
    assert "unexpanded" in capsys.readouterr().err


def test_a_placeholder_naming_another_variable_is_still_unresolved(monkeypatch, tmp_path, capsys):
    _set_env(monkeypatch, EXAMPLE_CLIENT_SECRET="${SOME_OTHER_SECRET}")
    with pytest.raises(SystemExit):
        GoogleAuth(EXAMPLE_CONFIG, str(tmp_path)).read_env()
    assert "EXAMPLE_CLIENT_SECRET" in capsys.readouterr().err


def test_every_unexpanded_variable_is_named_at_once(monkeypatch, tmp_path, capsys):
    _set_env(monkeypatch, EXAMPLE_CLIENT_ID="${EXAMPLE_CLIENT_ID}",
             EXAMPLE_CLIENT_SECRET="${EXAMPLE_CLIENT_SECRET}")
    with pytest.raises(SystemExit):
        GoogleAuth(EXAMPLE_CONFIG, str(tmp_path)).read_env()
    err = capsys.readouterr().err
    assert "EXAMPLE_CLIENT_ID" in err and "EXAMPLE_CLIENT_SECRET" in err


@pytest.mark.parametrize("value", [
    "not-a-placeholder", "${lowercase}", "prefix${EXAMPLE_CLIENT_ID}", "${EXAMPLE_CLIENT_ID}suffix",
    "${EXAMPLE CLIENT ID}", "${}", "$EXAMPLE_CLIENT_ID", "${EXAMPLE_CLIENT_ID}\n"])
def test_a_secret_that_only_resembles_a_placeholder_is_accepted(value, monkeypatch, tmp_path):
    """A secret is an opaque string: only the exact template form is refused."""
    _set_env(monkeypatch, EXAMPLE_CLIENT_SECRET=value)
    session = GoogleAuth(EXAMPLE_CONFIG, str(tmp_path))
    session.read_env()
    assert session.client_id == CLIENT


def test_the_configured_address_is_stripped_and_lower_cased(monkeypatch, tmp_path):
    _set_env(monkeypatch, EXAMPLE_USER_EMAIL="  Operator@Example.COM ")
    session = GoogleAuth(EXAMPLE_CONFIG, str(tmp_path))
    session.read_env()
    assert session.subject_email == OP
    assert session.owner == owner_of(session) == Owner(OP, CLIENT)


def test_reading_the_configuration_touches_no_file_and_reaches_nobody(auth, tmp_path):
    assert list(tmp_path.iterdir()) == []
    assert not auth.in_service and auth.credentials is None


def test_a_session_that_has_not_read_its_configuration_owns_nothing(signin_world, tmp_path):
    stored = signin_world.active("rt-1")
    unconfigured = GoogleAuth(EXAMPLE_CONFIG, str(signin_world.dir))
    assert unconfigured.owns(stored) is False


# ── Which records are this session's ─────────────────────────────────────────

def test_a_record_of_this_address_and_client_is_this_sessions(signin_world):
    assert signin_world.auth.owns(signin_world.active("rt-1"))


@pytest.mark.parametrize("owner, account", [
    (Owner(JO, CLIENT), JO),                    # made by a session configured for another address
    (Owner(OP, "client-other"), OP),            # made with another OAuth client
    (Owner(JO, "client-other"), JO),
    (Owner(OP, CLIENT), JO),                    # this session's key, but Google verified another account
], ids=["another-address", "another-client", "both", "another-account"])
def test_a_record_of_another_session_is_not_this_sessions(signin_world, owner, account):
    assert not signin_world.auth.owns(signin_world.active("rt-1", owner=owner, account=account))


def test_owns_compares_stored_addresses_normalised(signin_world):
    """A record is never another session's for the letter case of its
    addresses alone: both stored addresses are compared stripped and
    lower-cased, and such a sign-in is brought into service."""
    world = signin_world
    stored = world.active("rt-1", owner=Owner("Operator@Example.COM", CLIENT),
                          account=" Operator@Example.COM")
    assert stored.account == " Operator@Example.COM"            # read back as stored
    assert world.auth.owns(stored)
    assert _load(world) is True and world.auth.active_refresh_token == "rt-1"


def test_a_client_id_is_compared_exactly(signin_world):
    stored = signin_world.active("rt-1", owner=Owner(OP, CLIENT.upper()))
    assert not signin_world.auth.owns(stored)


def test_a_stage_is_judged_by_its_owner_alone(signin_world):
    world = signin_world
    world.stage("rt-S")
    assert world.auth.owns(world.store.load_staged())
    assert not world.configure(JO).owns(world.store.load_staged())


def test_the_other_session_sentence_names_what_differs(signin_world):
    texts = EXAMPLE_CONFIG.texts
    auth = signin_world.auth
    assert auth.other_session_text(Owner("Jo@Example.org", CLIENT)) == \
        texts.other_session_address.format(address=JO, configured=OP)
    assert auth.other_session_text(Owner(OP, "client-other")) == texts.other_session_client
    # Both differ: the address is what the user can recognise.
    assert JO in auth.other_session_text(Owner(JO, "client-other"))


# ── Bringing the stored sign-in into service ─────────────────────────────────

def test_no_stored_sign_in_is_not_in_service(signin_world):
    assert _load(signin_world) is False
    assert not signin_world.auth.in_service and signin_world.google.refreshes == []


def test_an_owned_sign_in_is_refreshed_once_and_brought_into_service(signin_world):
    world = signin_world
    stored = world.active("rt-1")
    assert _load(world) is True
    assert world.google.refreshes == [("rt-1", CLIENT)]
    auth = world.auth
    assert auth.in_service and auth.active_refresh_token == "rt-1"
    assert auth.active_scopes == SCOPES and auth.active_generation == stored.generation
    assert auth.credentials.token is not None        # the refreshed object is the one in service


@pytest.mark.parametrize("owner, account", [
    (Owner(JO, CLIENT), JO), (Owner(OP, "client-other"), OP), (Owner(OP, CLIENT), JO),
], ids=["another-address", "another-client", "another-account"])
def test_another_sessions_sign_in_is_neither_refreshed_nor_touched(signin_world, owner, account, capsys):
    """The owner gate. Google would answer this session's client
    `invalid_grant` for another client's token, which says nothing about the
    token: it must not even be asked."""
    world = signin_world
    world.active("rt-N", owner=owner, account=account)
    before = world.files()
    assert _load(world) is False
    assert world.google.refreshes == [] and world.files() == before
    assert not world.auth.in_service
    assert "was left as it is" in capsys.readouterr().err


def test_a_dead_sign_in_is_removed_by_its_own_client(signin_world):
    world = signin_world
    world.active("rt-1")
    world.google.kill("rt-1")
    assert _load(world) is False
    assert ACTIVE_NAME not in world.files() and not world.auth.in_service
    assert world.google.refreshes == [("rt-1", CLIENT)]


def test_a_session_on_another_client_never_removes_the_sign_in(signin_world):
    """A session started before the client ID changed still has the old one.
    The new client's token would answer it `invalid_grant`; the sign-in stays,
    byte for byte, and its own session still serves it."""
    world = signin_world
    new = world.configure(OP, client="client-new")
    world.active("rt-N")
    old = world.configure(OP, client=CLIENT)
    before = world.files()
    assert _load(world, old) is False
    assert world.files() == before and world.google.refreshes == []
    assert _load(world, new) is True and new.active_refresh_token == "rt-N"


@pytest.mark.parametrize("failure", ["retryable", "config", "scope", "unknown"])
def test_only_a_dead_answer_removes(signin_world, monkeypatch, failure, capsys):
    """Every refresh failure but "the grant is dead" keeps the stored
    sign-in, byte for byte."""
    world = signin_world
    world.active("rt-1")
    if failure == "retryable":
        world.google.unreachable("rt-1")
    elif failure == "config":
        world.google.refused_clients.add(CLIENT)
    elif failure == "scope":
        world.google.grants["rt-1"].scopes = SCOPES[:-1]       # Google no longer grants one of them
    else:
        monkeypatch.setattr(Credentials, "refresh", MagicMock(side_effect=ValueError("no route")))
    before = world.files()
    assert _load(world) is False
    assert world.files() == before and not world.auth.in_service
    assert "kept" in capsys.readouterr().err


def test_a_sign_in_whose_activation_fails_is_kept_and_not_in_service(signin_world, capsys):
    world = signin_world
    world.active("rt-1")
    before = world.files()

    def hook():
        raise RuntimeError("runtime not rebuilt")
    world.auth.on_activate = hook
    assert _load(world) is False
    assert world.files() == before and not world.auth.in_service
    logged = capsys.readouterr().err
    assert (f"{EXAMPLE_CONFIG.log_prefix}: could not bring the stored sign-in into service "
            "(the on_activate hook raised RuntimeError); it is kept.\n") in logged
    assert "runtime not rebuilt" not in logged          # the hook's text is the plugin's


def test_an_unreadable_sign_in_is_not_an_absent_one(signin_world):
    world = signin_world
    world.active("rt-1")
    with world.unreadable("active"), pytest.raises(SignInUnreadable):
        _load(world)
    assert world.google.refreshes == []


# ── In service ───────────────────────────────────────────────────────────────

def test_the_activation_hook_runs_with_the_grant_already_in_place(signin_world):
    world = signin_world
    stored = world.active("rt-1")
    seen = []
    world.auth.on_activate = lambda: seen.append(
        (world.auth.active_refresh_token, world.auth.credentials is not None, world.auth.in_service))
    world.auth.activate(stored)
    assert seen == [("rt-1", True, False)]        # the grant is there; not yet in service
    assert world.auth.in_service


def test_a_failed_activation_hook_leaves_service(signin_world):
    """A sign-in whose runtime could not be built is not connected: the
    error reaches the caller, and nothing of an earlier activation is left."""
    world = signin_world
    first = world.active("rt-1")
    world.auth.activate(first)
    assert world.auth.in_service

    def hook():
        raise RuntimeError("runtime not rebuilt")
    world.auth.on_activate = hook
    with pytest.raises(ActivationHookFailed) as failed:
        world.auth.activate(world.active("rt-2"))
    # Only the type of what the hook raised leaves the activation: its text
    # is whatever the plugin put there, and none of it is chained along.
    assert str(failed.value) == "the on_activate hook raised RuntimeError"
    assert failed.value.__cause__ is None and failed.value.__context__ is None
    auth = world.auth
    assert not auth.in_service and auth.credentials is None
    assert auth.active_refresh_token is None and auth.active_epoch is None
    assert auth.active_scopes == () and auth.active_generation is None


def test_activation_without_a_hook_is_in_service(signin_world):
    world = signin_world
    world.auth.activate(world.active("rt-1"))
    assert world.auth.in_service and world.auth.credentials.refresh_token == "rt-1"


def test_an_activation_records_the_epoch_it_read(signin_world):
    """A caller that holds the lock passes no epoch: the one in force is
    read and kept with the grant."""
    world = signin_world
    with collect_lock(world.dir):
        world.store.bump_epoch()
        world.store.bump_epoch()
    stored = world.active("rt-1")
    world.auth.activate(stored)
    assert world.auth.active_epoch == 2 == stored.epoch


def test_an_activation_keeps_the_epoch_it_is_given(signin_world):
    """A caller that read without the lock passes the epoch it trusts; a
    newer one on disk is not picked up behind its back."""
    world = signin_world
    stored = world.active("rt-1")
    with collect_lock(world.dir):
        world.store.bump_epoch()
    world.auth.activate(stored, epoch=0)
    assert world.auth.active_epoch == 0


def test_an_activation_that_cannot_read_the_epoch_changes_nothing(signin_world):
    world = signin_world
    world.auth.activate(world.active("rt-1"))
    with collect_lock(world.dir):
        world.store.bump_epoch()
    with world.unreadable("epoch"), pytest.raises(SignInUnreadable):
        world.auth.activate(world.active("rt-2", epoch=1))
    assert world.auth.active_refresh_token == "rt-1" and world.auth.active_epoch == 0


def test_deactivate_leaves_service_and_touches_no_file(signin_world):
    world = signin_world
    world.active("rt-1")
    assert _load(world)
    before = world.files()
    world.auth.deactivate()
    auth = world.auth
    assert not auth.in_service and auth.credentials is None and auth.active_epoch is None
    assert auth.active_refresh_token is None and auth.active_scopes == ()
    assert auth.active_generation is None
    assert world.files() == before
    with pytest.raises(RefreshTerminal, match="no sign-in is in service"):
        auth.google_grant()


# ── The grant for a call to Google ───────────────────────────────────────────

def test_no_grant_before_anything_is_in_service(signin_world):
    """Out of service, nothing is read and nothing adopted: a stored sign-in
    comes into service through a recovery, under the lock."""
    world = signin_world
    world.active("rt-1")
    with pytest.raises(RefreshTerminal):
        world.auth.google_grant()
    assert world.google.refreshes == [] and not world.auth.in_service


def test_the_first_grant_refreshes_and_the_next_does_not(signin_world):
    world = signin_world
    world.auth.activate(world.active("rt-1"))            # no access token yet
    token, scopes = world.auth.google_grant()
    assert token and scopes == SCOPES and world.google.refreshes == [("rt-1", CLIENT)]
    assert world.auth.google_grant() == (token, SCOPES)
    assert len(world.google.refreshes) == 1


def test_a_forced_grant_refreshes_again(signin_world):
    world = signin_world
    world.auth.activate(world.active("rt-1"))
    first, _ = world.auth.google_grant()
    second, _ = world.auth.google_grant(force_refresh=True)
    assert second != first and len(world.google.refreshes) == 2


def test_a_grant_refresh_failure_removes_nothing(signin_world):
    world = signin_world
    world.auth.activate(world.active("rt-1"))
    world.google.kill("rt-1")
    before = world.files()
    with pytest.raises(RefreshTerminal):
        world.auth.google_grant()
    assert world.files() == before


def test_a_grant_that_lacks_a_configured_scope_is_not_refreshed(signin_world):
    """The caller refuses such a grant before sending anything; a refresh
    would only add a round trip that can fail and hide the reason."""
    world = signin_world
    world.auth.activate(world.active("rt-1", scopes=SCOPES[:-1]))
    token, scopes = world.auth.google_grant(force_refresh=True)
    assert token is None and scopes == SCOPES[:-1]
    assert world.google.refreshes == []


def test_a_newer_complete_sign_in_of_this_session_is_adopted(signin_world):
    """Another process finished the re-consent since this one activated."""
    world = signin_world
    world.auth.activate(world.active("rt-1", scopes=SCOPES[:-1]))
    world.active("rt-2")
    token, scopes = world.auth.google_grant()
    assert token and scopes == SCOPES
    assert world.auth.active_refresh_token == "rt-2" and world.google.refreshes == [("rt-2", CLIENT)]


def test_an_adopted_sign_in_keeps_the_epoch_in_service(signin_world):
    """The adoption reads without the lock, so it does not trust the epoch
    on disk: the one the process was activated in stays, and a caller that
    compares it with the stored epoch before each call sees the erase."""
    world = signin_world
    world.auth.activate(world.active("rt-1", scopes=SCOPES[:-1]))
    with collect_lock(world.dir):
        world.store.bump_epoch()                         # an erase in another process
    world.active("rt-2")                                 # then a new sign-in, in epoch 1
    world.auth.google_grant()
    assert world.auth.active_epoch == 0 != world.store.epoch()


@pytest.mark.parametrize("case", ["another-client", "another-address", "older", "incomplete", "unreadable"])
def test_nothing_else_is_adopted(signin_world, case):
    """Each case but "older" is a newer record, complete unless it says so:
    only the named reason keeps it from being adopted."""
    world = signin_world
    world.auth.activate(world.active("rt-1", scopes=SCOPES[:-1], generation=1800000500.0))
    newer = 1800000600.0
    if case == "another-client":
        world.active("rt-2", owner=Owner(OP, "client-other"), generation=newer)
    elif case == "another-address":
        world.active("rt-2", owner=Owner(JO, CLIENT), generation=newer)
    elif case == "older":
        world.active("rt-2", generation=1800000400.0)
    elif case == "incomplete":
        world.active("rt-2", scopes=SCOPES[1:], generation=newer)
    else:
        world.active("rt-2", generation=newer)
    if case == "unreadable":
        with world.unreadable("active"):
            world.auth.google_grant()
    else:
        world.auth.google_grant()
    assert world.auth.active_refresh_token == "rt-1" and world.google.refreshes == []


# ── What the token endpoint answered ─────────────────────────────────────────

def _body(**fields) -> bytes:
    return json.dumps(fields).encode()


_GRANT_REFUSED = _body(error="invalid_grant", error_description="Bad Request")
_TOKENS = _body(access_token="at-1", refresh_token="rt-new", expires_in=3600, token_type="Bearer")

# One rule for both requests the library sends to the token endpoint. Each row:
# (id, the endpoint's final answer as (status, body) or None for no answer,
# its class for a code exchange, its class for a refresh). Only "dead" removes
# a stored sign-in; only "terminal" and "dead" give up an authorization code.
TOKEN_ANSWERS = [
    # No answer at all.
    ("no-answer", None, "retryable", "retryable"),
    ("nothing-after-a-503", None, "retryable", "retryable"),        # the final answer counts
    # 2xx, an object holding what the request needs.
    ("200-tokens", (200, _TOKENS), "success", "success"),
    ("201-tokens", (201, _TOKENS), "success", "success"),
    ("200-access-token-only", (200, _body(access_token="at-1", expires_in=3600)),
     "terminal", "success"),
    ("200-empty-refresh-token", (200, _body(access_token="at-1", refresh_token="")),
     "terminal", "success"),
    ("200-refresh-token-not-text", (200, _body(access_token="at-1", refresh_token=5)),
     "terminal", "success"),
    # 2xx, an object without it: the code is spent; a refresh may be asked again.
    ("200-empty-object", (200, b"{}"), "terminal", "retryable"),
    ("200-no-access-token", (200, _body(refresh_token="rt-new")), "terminal", "retryable"),
    ("200-blank-access-token", (200, _body(access_token="  ", refresh_token="rt-new")),
     "terminal", "retryable"),
    ("200-access-token-not-text", (200, _body(access_token=5, refresh_token="rt-new")),
     "terminal", "retryable"),
    ("200-names-invalid_grant", (200, _GRANT_REFUSED), "terminal", "retryable"),
    # 2xx, not an object: nothing was said.
    ("200-json-list", (200, b'["invalid_grant"]'), "retryable", "retryable"),
    ("200-json-string", (200, b'"invalid_grant"'), "retryable", "retryable"),
    ("200-empty-body", (200, b""), "retryable", "retryable"),
    ("200-html", (200, b"<html>invalid_grant</html>"), "retryable", "retryable"),
    ("200-not-utf8", (200, b'\xff\xfe{"error": "invalid_grant"}'), "retryable", "retryable"),
    ("204-empty-body", (204, b""), "retryable", "retryable"),
    # Not a 2xx and not a 4xx, or a 429: the endpoint did not decide, whatever its body says.
    ("301-invalid_grant", (301, _GRANT_REFUSED), "retryable", "retryable"),
    ("302-invalid_grant", (302, _GRANT_REFUSED), "retryable", "retryable"),
    ("307-invalid_grant", (307, _GRANT_REFUSED), "retryable", "retryable"),
    ("429-invalid_grant", (429, _GRANT_REFUSED), "retryable", "retryable"),
    ("500-invalid_grant", (500, _GRANT_REFUSED), "retryable", "retryable"),
    ("502-invalid_grant", (502, _GRANT_REFUSED), "retryable", "retryable"),
    ("503-invalid_grant", (503, _GRANT_REFUSED), "retryable", "retryable"),
    ("504-invalid_grant", (504, _GRANT_REFUSED), "retryable", "retryable"),
    ("600-invalid_grant", (600, _GRANT_REFUSED), "retryable", "retryable"),
    # 4xx, an object whose error is exactly a code that names the grant.
    ("400-invalid_grant", (400, _GRANT_REFUSED), "dead", "dead"),
    ("401-invalid_grant", (401, _GRANT_REFUSED), "dead", "dead"),
    ("403-invalid_grant", (403, _GRANT_REFUSED), "dead", "dead"),
    ("400-invalid_token", (400, _body(error="invalid_token")), "dead", "dead"),
    ("400-invalid_grant-with-subtype",
     (400, _body(error="invalid_grant", error_subtype="invalid_rapt")), "dead", "dead"),
    ("400-invalid_scope", (400, _body(error="invalid_scope")), "scope", "scope"),
    # 4xx, any other code: the client or the request was refused, not the grant.
    ("400-invalid_client", (400, _body(error="invalid_client")), "configuration", "configuration"),
    ("401-invalid_client", (401, _body(error="invalid_client", error_description="Unauthorized")),
     "configuration", "configuration"),
    ("400-unauthorized_client", (400, _body(error="unauthorized_client")),
     "configuration", "configuration"),
    ("400-redirect_uri_mismatch", (400, _body(error="redirect_uri_mismatch")),
     "configuration", "configuration"),
    ("400-server_error", (400, _body(error="server_error")), "configuration", "configuration"),
    ("400-code-with-spaces-in-capitals", (400, _body(error=" INVALID_GRANT ")),
     "configuration", "configuration"),
    ("400-code-in-mixed-case", (400, _body(error="Invalid_Grant")), "configuration", "configuration"),
    ("400-scope-code-with-spaces", (400, _body(error=" invalid_scope ")),
     "configuration", "configuration"),
    ("400-empty-code", (400, _body(error="")), "configuration", "configuration"),
    # 4xx without an object, or without a code that is text: nothing was said.
    ("400-code-in-a-list", (400, _body(error=["invalid_grant"])), "retryable", "retryable"),
    ("400-code-is-a-number", (400, _body(error=17)), "retryable", "retryable"),
    ("400-code-is-null", (400, _body(error=None)), "retryable", "retryable"),
    ("400-no-code", (400, b"{}"), "retryable", "retryable"),
    ("400-json-list", (400, b'["invalid_grant"]'), "retryable", "retryable"),
    ("400-json-string", (400, b'"invalid_grant"'), "retryable", "retryable"),
    ("400-plain-text", (400, b"invalid_grant: upstream response could not be verified"),
     "retryable", "retryable"),
    ("400-empty-body", (400, b""), "retryable", "retryable"),
    ("403-empty-body", (403, b""), "retryable", "retryable"),
    ("404-html", (404, b"<html>invalid_grant</html>"), "retryable", "retryable"),
]


@pytest.mark.parametrize("answer, exchange, refresh", [row[1:] for row in TOKEN_ANSWERS],
                         ids=[row[0] for row in TOKEN_ANSWERS])
def test_one_rule_classifies_what_the_token_endpoint_answered(answer, exchange, refresh):
    assert classify_token_answer(EXCHANGE, answer) == exchange
    assert classify_token_answer(REFRESH, answer) == refresh


def test_the_rule_reads_a_body_handed_over_as_text_the_same_way():
    assert classify_token_answer(REFRESH, (400, _GRANT_REFUSED.decode())) == "dead"
    assert classify_token_answer(REFRESH, (200, _TOKENS.decode())) == "success"


# ── How a refresh is judged ──────────────────────────────────────────────────

class _AnsweringEndpoint:
    """The token endpoint giving its answers in order, the last one again to
    every further request, so google-auth's parsing and retries run for
    real; counts the requests. An answer is (status, body), or None for a
    request that gets none."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.requests = 0

    def __call__(self, *args, **kwargs):
        answer = self.answers[min(self.requests, len(self.answers) - 1)]
        self.requests += 1
        if answer is None:
            raise TransportError("the connection was reset")
        status, body = answer
        return MagicMock(status=status, data=body, headers={})


@pytest.fixture
def answering(monkeypatch):
    """`answering(answer, ...)`: from now on the token endpoint gives these
    answers, in google-auth's own transport. A request for any other URL is
    not answered: it goes on to the transport that was installed before.
    google-auth's waits between its own retries are skipped."""
    monkeypatch.setattr(_exponential_backoff.time, "sleep", lambda _seconds: None)

    def install(*answers) -> _AnsweringEndpoint:
        endpoint = _AnsweringEndpoint(answers)
        installed = AuthRequest.__call__

        def transport(request, *args, **kwargs):
            url = args[0] if args else kwargs.get("url")
            if url == auth_module.TOKEN_URI:
                return endpoint(*args, **kwargs)
            return installed(request, *args, **kwargs)
        monkeypatch.setattr(AuthRequest, "__call__", transport)
        return endpoint
    return install


_REFRESH_ERROR = {"dead": RefreshTerminal, "retryable": RefreshRetryable,
                  "scope": RefreshScopeError, "configuration": RefreshConfigError}

# google-auth, which sends the refresh, takes a 200 only as a refreshed grant
# and raises on every other 2xx. A usable answer under another 2xx status is
# therefore not a refreshed grant here: it is asked for again.
_ONLY_A_200_REFRESHES = {"201-tokens": "retryable"}


@pytest.fixture
def token_endpoint(serve, monkeypatch):
    """`token_endpoint(answer, ...)`: from now on the token endpoint is an
    HTTP server on this machine that gives these answers (see `serve`), so
    the library's real HTTP clients run against it. Returns the list of
    what it was asked. google-auth's waits between its own retries are
    skipped."""
    monkeypatch.setattr(_exponential_backoff.time, "sleep", lambda _seconds: None)

    def start(*answers, **options) -> list:
        url, asked = serve(*answers, **options)
        monkeypatch.setattr(auth_module, "TOKEN_URI", url)
        return asked
    return start


def test_the_token_endpoint_is_googles():
    assert auth_module.TOKEN_URI == "https://oauth2.googleapis.com/token"


@pytest.mark.parametrize("owned", [True, False], ids=["owned", "not-owned"])
@pytest.mark.parametrize("name, answer, refresh", [(row[0], row[1], row[3]) for row in TOKEN_ANSWERS],
                         ids=[row[0] for row in TOKEN_ANSWERS])
def test_a_refresh_is_judged_by_the_token_endpoints_answer_alone(signin_world, token_endpoint, name,
                                                                answer, refresh, owned):
    """Every row of the rule, through google-auth and over real HTTP: only
    the dead class removes the stored sign-in, and a record this session
    does not own is never sent to Google at all."""
    world = signin_world
    world.active("rt-1", owner=None if owned else Owner(OP, "client-other"))
    before = world.files()
    asked = token_endpoint(answer)
    expected = _ONLY_A_200_REFRESHES.get(name, refresh)
    loaded = _load(world)
    if not owned:
        assert loaded is False and asked == [] and world.files() == before
        return
    assert len(asked) >= 1 and asked[0][2]["refresh_token"] == "rt-1"
    if expected == "success":
        assert loaded is True and world.auth.in_service and world.files() == before
        world.auth.probe_refresh("rt-1", SCOPES)
        return
    assert loaded is False and not world.auth.in_service
    if expected == "dead":
        assert ACTIVE_NAME not in world.files()
    else:
        assert world.files() == before
    with pytest.raises(_REFRESH_ERROR[expected]) as caught:
        world.auth.probe_refresh("rt-1", SCOPES)
    assert type(caught.value) is _REFRESH_ERROR[expected]
    assert "at-1" not in str(caught.value) and "rt-new" not in str(caught.value)   # no token in a message


def _what_a_traceback_says(error) -> str:
    """Every exception a rendered traceback of `error` prints, as it prints
    it: the error, its cause, its context unless suppressed, the members of
    a group, and theirs. Without the source lines, which quote this file."""
    said, seen = [], set()
    pending = [traceback.TracebackException.from_exception(error)]
    while pending:
        printed = pending.pop()
        if printed is None or id(printed) in seen:
            continue
        seen.add(id(printed))
        said.extend(printed.format_exception_only())
        pending.append(printed.__cause__)
        if not printed.__suppress_context__:
            pending.append(printed.__context__)
        pending.extend(printed.exceptions or ())
    return "".join(said)


def _travels_alone(error, *secrets):
    """A library error raised in place of another's: nothing of that one
    travels with it, neither as its cause nor as its context, so no
    rendered traceback prints what it held."""
    assert error.__cause__ is None and error.__suppress_context__ is True
    said = _what_a_traceback_says(error)
    assert said == "".join(traceback.format_exception_only(error))
    for secret in secrets:
        assert secret not in said and secret not in repr(error)


@pytest.mark.parametrize("name, answer", [
    (row[0], row[1]) for row in TOKEN_ANSWERS
    if _ONLY_A_200_REFRESHES.get(row[0], row[3]) != "success"],
    ids=[row[0] for row in TOKEN_ANSWERS
         if _ONLY_A_200_REFRESHES.get(row[0], row[3]) != "success"])
def test_a_failed_refresh_carries_nothing_of_what_google_auth_raised(signin_world, token_endpoint,
                                                                    name, answer):
    """google-auth's error can hold the token endpoint's whole answer, the
    tokens in it included (the 201 row: a usable answer it refuses to
    take), and a rendered traceback prints a cause. Every row that fails a
    refresh, through google-auth and over real HTTP."""
    world = signin_world
    world.active("rt-1")
    for issued in ("at-1", "rt-new", world.SECRET):      # what the answers here hold
        world.leak_guard.remember(issued)
    token_endpoint(answer)
    with pytest.raises((RefreshTerminal, RefreshRetryable, RefreshConfigError)) as caught:
        world.auth.probe_refresh("rt-1", SCOPES)
    world.leak_guard.check(caught.value)
    _travels_alone(caught.value, "at-1", "rt-new", "rt-1", world.SECRET)


def test_a_usable_answer_google_auth_refuses_is_named_by_the_type_of_its_error(signin_world,
                                                                             token_endpoint):
    """What google-auth says about the answer may quote the tokens, so only
    the type of its error is kept, in the text."""
    world = signin_world
    world.active("rt-1")
    token_endpoint((201, _TOKENS))
    with pytest.raises(RefreshRetryable) as caught:
        world.auth.probe_refresh("rt-1", SCOPES)
    assert str(caught.value) == ("the token endpoint's answer (201) could not be taken as a "
                                 "refreshed grant (RefreshError)")


@pytest.mark.parametrize("answers, asked, kind", [
    ([(503, _GRANT_REFUSED), (400, _GRANT_REFUSED)], 2, RefreshTerminal),
    ([(400, _body(error="server_error")), (502, _GRANT_REFUSED)], 2, RefreshRetryable),
    ([(503, _GRANT_REFUSED), None], 2, RefreshRetryable),
    ([(400, _body(error="server_error")), None], 2, RefreshRetryable),
    ([(408, _GRANT_REFUSED), None], 2, RefreshRetryable),
    ([(500, _GRANT_REFUSED), (500, _GRANT_REFUSED), (500, _GRANT_REFUSED), (400, _GRANT_REFUSED)],
     3, RefreshRetryable),
    ([(429, b""), (408, b""), (401, _body(error="invalid_client"))], 3, RefreshConfigError),
    ([(400, _GRANT_REFUSED), (200, _TOKENS)], 1, RefreshTerminal),
    ([(503, _GRANT_REFUSED), (200, _TOKENS)], 2, None),
], ids=["503-then-a-refusal", "server_error-then-502-naming-the-grant", "503-then-nothing",
        "server_error-then-nothing", "408-naming-the-grant-then-nothing",
        "three-500s-and-no-fourth-request", "429-then-408-then-a-refused-client",
        "a-refusal-is-not-asked-again", "503-then-tokens"])
def test_the_last_answer_of_a_refresh_decides(signin_world, answering, answers, asked, kind):
    """google-auth asks again, up to three times in all, after a 500, 503,
    504, 408 or 429 and after a body naming `server_error`. Whatever came
    before, the answer it stopped at is the token endpoint's answer, and a
    request that got none leaves nothing of the one before it."""
    world = signin_world
    world.active("rt-1")
    before = world.files()
    endpoint = answering(*answers)
    loaded = _load(world)
    assert endpoint.requests == asked
    if kind is None:
        assert loaded is True and world.auth.in_service and world.files() == before
        return
    assert loaded is False
    if kind is RefreshTerminal:
        assert ACTIVE_NAME not in world.files()
    else:
        assert world.files() == before
    endpoint.requests = 0
    with pytest.raises(kind) as caught:
        world.auth.probe_refresh("rt-1", SCOPES)
    assert type(caught.value) is kind and endpoint.requests == asked


@pytest.mark.parametrize("status", [None, 301, 302, 303, 307, 308],
                         ids=["refused-by-the-endpoint", "301-to-a-refusal", "302-to-a-refusal",
                              "303-to-a-refusal", "307-to-a-refusal", "308-to-a-refusal"])
def test_a_refresh_does_not_follow_a_redirect_from_the_token_endpoint(signin_world, serve,
                                                                      token_endpoint, status):
    """A refusal by the token endpoint removes the sign-in. A redirect to a
    host that would refuse it does not: that host's answer would not be the
    token endpoint's, and it is never asked."""
    world = signin_world
    world.active("rt-1")
    before = world.files()
    if status is None:
        asked = token_endpoint((400, _GRANT_REFUSED))
        assert _load(world) is False
        assert len(asked) == 1 and ACTIVE_NAME not in world.files()
        return
    elsewhere, elsewhere_asked = serve((400, _GRANT_REFUSED), host="localhost")
    asked = token_endpoint((status, _GRANT_REFUSED, elsewhere))
    assert _load(world) is False
    assert world.files() == before
    with pytest.raises(RefreshRetryable):
        world.auth.probe_refresh("rt-1", SCOPES)
    assert [call[:2] for call in asked] == [("POST", "/token")] * 2 and elsewhere_asked == []


def _refresh_raising(monkeypatch, exc):
    monkeypatch.setattr(Credentials, "refresh", MagicMock(side_effect=exc))


class _NotGoogleAuths(Exception):
    """An error of another kind, carrying what a refusal would."""


@pytest.mark.parametrize("exc", [
    RefreshError("invalid_grant: Bad Request", {"error": "invalid_grant"}),
    RefreshError("invalid_grant: Bad Request", {"error": "invalid_grant"}, retryable=True),
    RefreshError("invalid_scope: Bad Request", {"error": "invalid_scope"}),
    RefreshError("invalid_client: Unauthorized", {"error": "invalid_client"}),
    RefreshError("The credentials do not contain the necessary fields need to refresh the "
                 "access token."),
    _NotGoogleAuths("invalid_grant", {"error": "invalid_grant"}),
    OSError("connection reset"),
    ValueError("anything else"),
], ids=["invalid_grant", "invalid_grant-marked-retryable", "invalid_scope", "invalid_client",
        "before-any-request", "another-kind-of-error", "transport", "unclassified"])
def test_an_error_with_no_answer_from_the_token_endpoint_behind_it_is_retryable(auth, monkeypatch, exc):
    """What an error says, or what kind it is, decides nothing: without an
    answer from the token endpoint, nothing is known about the grant."""
    _refresh_raising(monkeypatch, exc)
    with pytest.raises(RefreshRetryable) as caught:
        auth.probe_refresh("rt-1", SCOPES)
    assert type(caught.value) is RefreshRetryable
    assert str(caught.value) == f"no answer from the token endpoint ({exc})"
    _travels_alone(caught.value)


def test_a_refused_scope_is_on_the_configuration_side(auth, answering):
    answering((400, _body(error="invalid_scope")))
    with pytest.raises(RefreshConfigError) as caught:
        auth.probe_refresh("rt-1")
    assert type(caught.value) is RefreshScopeError


def test_a_refresh_answered_without_a_usable_token_leaves_none_in_service(signin_world, answering):
    """google-auth takes a 200 whose access token is blank. The grant in
    service must not keep it as a token that is good for an hour."""
    world = signin_world
    world.active("rt-1")
    assert _load(world) is True and world.auth.credentials.token
    endpoint = answering((200, _body(access_token="  ", expires_in=3600)))
    with pytest.raises(RefreshRetryable):
        world.auth.google_grant(force_refresh=True)
    assert world.auth.credentials.token is None and world.auth.in_service
    with pytest.raises(RefreshRetryable):
        world.auth.google_grant()                        # asked again, not served from the blank one
    assert endpoint.requests == 2


def test_a_programmed_answer_is_given_at_the_token_endpoint_only(answering, no_network):
    """A refresh sent anywhere else is not answered here: it goes on to the
    transport that was installed before, where the network guard sees it."""
    endpoint = answering((400, _GRANT_REFUSED))
    with pytest.raises(OSError):
        AuthRequest()(url="https://oauth2.googleapis.com/revoke", method="POST", body=b"token=rt-1")
    assert endpoint.requests == 0 and len(no_network.revokes) == 1
    no_network.revokes.clear()                           # recorded as it must be: not this test's failure
    assert AuthRequest()(url=auth_module.TOKEN_URI, method="POST", body=b"").status == 400
    assert endpoint.requests == 1


def test_the_fake_answers_as_google_auth_classifies(signin_world):
    """The stand-in raises google-auth's own errors, so the library's
    classification runs for real above it."""
    world = signin_world
    world.active("rt-1")
    probe = world.auth.probe_refresh
    probe("rt-1", SCOPES)
    with pytest.raises(RefreshScopeError):
        world.google.grants["rt-1"].scopes = SCOPES[:1]
        probe("rt-1", SCOPES)
    world.google.unreachable("rt-1")
    with pytest.raises(RefreshRetryable):
        probe("rt-1")
    world.google.kill("rt-1")
    with pytest.raises(RefreshTerminal):
        probe("rt-1")
    with pytest.raises(RefreshTerminal):
        probe("rt-never-issued")
    world.google.refused_clients.add(CLIENT)
    with pytest.raises(RefreshConfigError):
        probe("rt-1")


def test_a_probe_writes_nothing_and_changes_nothing_in_service(signin_world):
    world = signin_world
    world.active("rt-1")
    before = world.files()
    world.auth.probe_refresh("rt-1", SCOPES)
    world.google.kill("rt-1")
    with pytest.raises(RefreshTerminal):
        world.auth.probe_refresh("rt-1", SCOPES)
    assert world.files() == before and not world.auth.in_service


# ── Whose grant it is ────────────────────────────────────────────────────────

def test_a_verified_address_is_stored_lower_cased(signin_world):
    """Google's spelling of the address is normalised where it enters the
    library, and that is what a sign-in is compared and stored with."""
    world = signin_world
    world.google.issue("rt-1", " Operator@Example.COM ", client=CLIENT, scopes=SCOPES)
    assert world.auth.refresh_and_verify("rt-1") == OP
    out = world.connect("rt-2", account="Operator@Example.COM")
    assert out["promoted"] and world.raw("active")["account"] == OP
    assert world.raw("active")["owner"] == {"address": OP, "client": CLIENT}


def test_the_identity_refresh_carries_no_scope_parameter(signin_world):
    """It asks only whose grant it is, so it works for a grant that lacks a
    configured scope."""
    world = signin_world
    world.google.issue("rt-1", OP, client=CLIENT, scopes=SCOPES[:1])
    assert world.auth.refresh_and_verify("rt-1") == OP
    assert world.google.identity_calls == ["rt-1"]


def test_no_verified_address_is_empty(signin_world):
    world = signin_world
    world.google.issue("rt-1", OP, client=CLIENT, scopes=SCOPES)
    world.google.withholds_account = True
    assert world.auth.refresh_and_verify("rt-1") == ""


def test_a_dead_grant_is_dead_before_anybody_is_asked_whose_it_is(signin_world):
    with pytest.raises(RefreshTerminal):
        signin_world.auth.refresh_and_verify("rt-never-issued")
    assert signin_world.google.identity_calls == []


def _with_identity(world, identity):
    import dataclasses
    world.config = dataclasses.replace(EXAMPLE_CONFIG, identity=identity)
    return world.configure(OP)


@pytest.mark.parametrize("raised", [ValueError("profile answered 403"), OSError("timed out"),
                                    KeyError("emailAddress")])
def test_an_error_of_the_plugins_identity_call_is_retryable(signin_world, raised):
    """The grant has just refreshed: whatever the identity call raises says
    nothing about it."""
    world = signin_world
    world.google.issue("rt-1", OP, client=CLIENT, scopes=SCOPES)

    def identity(credentials):
        raise raised
    auth = _with_identity(world, identity)
    with pytest.raises(RefreshRetryable) as caught:
        auth.refresh_and_verify("rt-1")
    assert str(caught.value) == f"the identity check failed ({type(raised).__name__})"
    _travels_alone(caught.value)


def test_an_identity_failure_carries_nothing_of_what_the_plugin_raised(signin_world):
    """What the identity call raised can have the access token just made
    below it (a client library's error that quotes the request), and a
    rendered traceback prints a cause and its causes."""
    world = signin_world
    world.google.issue("rt-1", OP, client=CLIENT, scopes=SCOPES)
    made = []

    def identity(credentials):
        made.append(credentials.token)
        try:
            raise ConnectionError(f"GET /profile with Bearer {credentials.token} failed")
        except ConnectionError as below:
            raise ValueError("profile answered 403") from below
    auth = _with_identity(world, identity)
    with pytest.raises(RefreshRetryable) as caught:
        auth.refresh_and_verify("rt-1")
    assert str(caught.value) == "the identity check failed (ValueError)"
    assert made and made[0]
    world.leak_guard.check(caught.value)                 # it knows the token just made
    with pytest.raises(AssertionError):
        world.leak_guard.check(made[0])
    _travels_alone(caught.value, made[0], "rt-1", world.SECRET)


def test_an_identity_failure_is_named_by_its_type_whatever_it_says(signin_world):
    """The text of what the identity call raised is the plugin's, or a
    client library's: it is never quoted."""
    world = signin_world
    world.google.issue("rt-1", OP, client=CLIENT, scopes=SCOPES)

    for raised in (TimeoutError(), TimeoutError("GET /profile timed out")):
        def identity(credentials):
            raise raised
        with pytest.raises(RefreshRetryable) as caught:
            _with_identity(world, identity).refresh_and_verify("rt-1")
        assert str(caught.value) == "the identity check failed (TimeoutError)"
        assert caught.value.args == ("the identity check failed (TimeoutError)",)


_ROTATED = _body(access_token="at-second", refresh_token="rt-rotated", expires_in=3600,
                token_type="Bearer")


def _asking_through_google_auth(world, token_endpoint, serve):
    """A session whose identity call goes through google-auth's own session,
    against two servers on this machine: the product answers 401, so
    google-auth refreshes by itself, and the token endpoint answers that
    second refresh with tokens under a status google-auth refuses. Returns
    the session, what the token endpoint was asked and what the product was
    asked."""
    refreshes = token_endpoint((200, _TOKENS), (201, _ROTATED))
    profile, asked = serve((401, b"{}"))
    for issued in ("at-1", "rt-new", "at-second", "rt-rotated"):
        world.leak_guard.remember(issued)

    def identity(credentials):
        response = AuthorizedSession(credentials).get(profile, timeout=5)
        response.raise_for_status()
        return response.json()["emailAddress"]
    return _with_identity(world, identity), refreshes, asked


def test_an_identity_call_google_auth_refreshed_for_leaves_no_token_in_the_error(
        signin_world, token_endpoint, serve):
    """google-auth's error for a token answer it refuses holds that answer,
    tokens included, in its text and in its arguments. The identity call
    raises it; what is raised here says the type and nothing else."""
    world = signin_world
    auth, refreshes, asked = _asking_through_google_auth(world, token_endpoint, serve)
    with pytest.raises(RefreshRetryable) as caught:
        auth.refresh_and_verify("rt-1")
    assert len(refreshes) == 2 and len(asked) == 1          # google-auth refreshed by itself
    error = caught.value
    assert str(error) == "the identity check failed (RefreshError)"
    assert error.args == ("the identity check failed (RefreshError)",)
    rendered = "".join(traceback.format_exception(error))
    for token in ("at-second", "rt-rotated"):
        assert token not in str(error) and token not in repr(error.args)
        assert token not in rendered
    world.leak_guard.check(error)
    _travels_alone(error, "at-second", "rt-rotated", "at-1", "rt-1", world.SECRET)


def test_a_sign_in_whose_identity_call_failed_that_way_is_kept_for_later(
        signin_world, token_endpoint, serve):
    """What the sign-in flow reports does not quote the failure: the stage
    is kept and the sentence says to try later."""
    world = signin_world
    world.stage("rt-1")
    _asking_through_google_auth(world, token_endpoint, serve)
    before = world.files()
    out = world.collect()
    assert out == {"status": "retry_later", "messages": [EXAMPLE_CONFIG.texts.stage_retry],
                   "promoted": False}
    assert world.files() == before and world.casa.acked == []
    world.leak_guard.check(out)


@pytest.mark.parametrize("kind", [RefreshTerminal, RefreshRetryable, RefreshConfigError, RefreshScopeError])
def test_a_refresh_error_of_the_identity_call_is_passed_on_as_it_is(signin_world, kind):
    world = signin_world
    world.google.issue("rt-1", OP, client=CLIENT, scopes=SCOPES)

    def identity(credentials):
        raise kind("from the product")
    with pytest.raises(kind) as caught:
        _with_identity(world, identity).refresh_and_verify("rt-1")
    assert type(caught.value) is kind


def test_an_identity_that_is_not_an_address_is_retryable(signin_world):
    world = signin_world
    world.google.issue("rt-1", OP, client=CLIENT, scopes=SCOPES)
    with pytest.raises(RefreshRetryable):
        _with_identity(world, lambda credentials: None).refresh_and_verify("rt-1")


def test_the_plugins_identity_gets_the_refreshed_credentials(signin_world):
    """A plugin without the userinfo scopes asks its own product; the fake
    answers that way too."""
    world = signin_world
    world.google.issue("rt-1", "Operator@Example.com", client=CLIENT, scopes=SCOPES)
    seen = []

    def identity(credentials):
        seen.append((credentials.refresh_token, credentials.token is not None))
        return world.google.identity(credentials)
    assert _with_identity(world, identity).refresh_and_verify("rt-1") == OP
    assert seen == [("rt-1", True)]


# ── userinfo ─────────────────────────────────────────────────────────────────

class _Userinfo:
    def __init__(self):
        self.request = None
        self.timeout = None
        self.respond()

    def respond(self, body=None, status=200, exc=None):
        self._body = ({"email": " Operator@Example.com ", "email_verified": True}
                      if body is None else body)
        self._status, self._exc = status, exc

    def __call__(self, request, timeout=None):
        self.request, self.timeout = request, timeout
        if self._exc is not None:
            raise self._exc
        if self._status >= 400:
            raise urllib.error.HTTPError(request.full_url, self._status, "err", {}, io.BytesIO(b"{}"))
        return io.BytesIO(json.dumps(self._body).encode())


@pytest.fixture
def endpoint(monkeypatch):
    stub = _Userinfo()
    monkeypatch.setattr(urllib.request, "urlopen", stub)
    return stub


def _granted(token="at-1"):
    return MagicMock(token=token)


def test_userinfo_names_the_verified_address(endpoint):
    assert userinfo.account_email(_granted("at-1")) == OP
    assert endpoint.request.full_url == "https://openidconnect.googleapis.com/v1/userinfo"
    assert endpoint.request.get_header("Authorization") == "Bearer at-1"
    assert endpoint.request.get_method() == "GET" and endpoint.timeout == 15.0


@pytest.mark.parametrize("body", [
    {}, {"email": OP}, {"email": OP, "email_verified": False}, {"email": OP, "email_verified": "true"},
    {"email": None, "email_verified": True}, {"email": 5, "email_verified": True},
], ids=["nothing", "no-verdict", "unverified", "verdict-not-a-bool", "null", "not-text"])
def test_an_address_google_does_not_call_verified_is_no_address(endpoint, body):
    endpoint.respond(body=body)
    assert userinfo.account_email(_granted()) == ""


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_a_refusal_of_userinfo_is_retryable(endpoint, status):
    """Also a 401 or 403: the access token has just been made, so a refusal
    says nothing about the refresh token behind it."""
    endpoint.respond(status=status)
    with pytest.raises(RefreshRetryable):
        userinfo.account_email(_granted())


@pytest.mark.parametrize("exc", [TimeoutError(), urllib.error.URLError("no route"), ValueError("not JSON")])
def test_no_answer_from_userinfo_is_retryable(endpoint, exc):
    endpoint.respond(exc=exc)
    with pytest.raises(RefreshRetryable):
        userinfo.account_email(_granted())


@pytest.mark.parametrize("exc, text", [
    (TimeoutError(), "TimeoutError"),
    (urllib.error.URLError("no route"), "<urlopen error no route>"),
    (ValueError("not JSON"), "not JSON"),
], ids=["says-nothing", "url-error", "not-json"])
def test_a_userinfo_failure_keeps_its_text_and_not_the_error(endpoint, exc, text):
    """The error is not chained: a traceback would print it and whatever is
    below it. One that says nothing is named by its type."""
    endpoint.respond(exc=exc)
    with pytest.raises(RefreshRetryable) as caught:
        userinfo.account_email(_granted("at-1"))
    assert str(caught.value) == text
    _travels_alone(caught.value, "at-1")


def test_a_userinfo_body_that_is_not_an_object_is_retryable(endpoint):
    endpoint.respond(body=["operator@example.com"])
    with pytest.raises(RefreshRetryable):
        userinfo.account_email(_granted())


def test_the_example_configuration_asks_userinfo(signin_world):
    world = signin_world
    world.google.issue("rt-1", OP, client=CLIENT, scopes=SCOPES)
    assert world.auth.refresh_and_verify("rt-1") == OP and world.google.identity_calls == ["rt-1"]


# ── Scopes ───────────────────────────────────────────────────────────────────

def test_missing_scopes_names_what_a_grant_lacks_in_configured_order(auth):
    assert missing_scopes(SCOPES, SCOPES) == [] == auth.missing_scopes(SCOPES)
    assert auth.missing_scopes(SCOPES[:-1]) == [SCOPES[-1]]
    assert auth.missing_scopes((SCOPES[2],)) == [SCOPES[0], SCOPES[1]]
    assert auth.missing_scopes(()) == list(SCOPES)
    # A grant may carry more than was asked for; extras never count.
    assert auth.missing_scopes((*SCOPES, "https://example.com/auth/not-asked")) == []
    assert missing_scopes(("a", "b"), ("b",)) == ["a"]


class _TokenEndpoint:
    """A google-auth transport that answers the token endpoint itself and
    keeps every request body it was sent."""

    def __init__(self):
        self.bodies = []

    def __call__(self, url, method="GET", body=None, headers=None, **kwargs):
        raw = body.decode() if isinstance(body, bytes) else body
        self.bodies.append(dict(urllib.parse.parse_qsl(raw)))
        response = MagicMock()
        response.status = 200
        response.headers = {}
        response.data = json.dumps({"access_token": "at", "expires_in": 3600}).encode()
        return response


def test_a_refresh_asks_only_for_recorded_scopes_that_are_configured(auth):
    """What google-auth really sends: the recorded scopes narrowed to the
    configured ones, and no scope parameter at all when there are none."""
    endpoint = _TokenEndpoint()
    auth.credentials_for("rt-1", (*SCOPES, "https://example.com/auth/not-asked")).refresh(endpoint)
    assert endpoint.bodies[-1]["grant_type"] == "refresh_token"
    assert endpoint.bodies[-1]["scope"].split() == list(SCOPES)
    assert endpoint.bodies[-1]["client_id"] == CLIENT
    assert endpoint.bodies[-1]["client_secret"] == "client-secret"

    auth.credentials_for("rt-1", SCOPES[:1]).refresh(endpoint)
    assert endpoint.bodies[-1]["scope"].split() == [SCOPES[0]]

    auth.credentials_for("rt-1", ()).refresh(endpoint)
    assert "scope" not in endpoint.bodies[-1]
    auth.credentials_for("rt-1", ("https://example.com/auth/not-asked",)).refresh(endpoint)
    assert "scope" not in endpoint.bodies[-1]


def test_the_stored_sign_in_is_refreshed_with_its_recorded_scopes(signin_world):
    world = signin_world
    world.active("rt-1", scopes=SCOPES[:2])
    assert _load(world) is True
    assert world.auth.credentials.scopes == list(SCOPES[:2]) and world.auth.active_scopes == SCOPES[:2]


# ── The authorization URL ────────────────────────────────────────────────────

def test_the_authorization_url_carries_exactly_these_parameters(auth):
    url = urllib.parse.urlsplit(auth.build_auth_url(REDIRECT, "state-xyz"))
    assert f"{url.scheme}://{url.netloc}{url.path}" == "https://accounts.google.com/o/oauth2/auth"
    query = urllib.parse.parse_qs(url.query, strict_parsing=True)
    assert query == {
        "client_id": [CLIENT], "redirect_uri": [REDIRECT], "response_type": ["code"],
        "scope": [" ".join(SCOPES)], "access_type": ["offline"], "prompt": ["consent"],
        "state": ["state-xyz"]}


def test_the_authorization_url_never_asks_for_earlier_grants_to_be_included(auth):
    assert "include_granted_scopes" not in auth.build_auth_url(REDIRECT, "s")


# ── The code exchange ────────────────────────────────────────────────────────

_EXCHANGE_ERROR = {"dead": ExchangeTerminal, "terminal": ExchangeTerminal,
                   "retryable": ExchangeRetryable,
                   "scope": ExchangeConfigError, "configuration": ExchangeConfigError}


def test_an_exchange_posts_the_code_and_returns_the_answer(auth, token_endpoint):
    answer = {"access_token": "at-123", "refresh_token": "rt-persisted", "expires_in": 3600,
              "token_type": "Bearer", "scope": "openid"}
    asked = token_endpoint((200, _body(**answer)))
    assert auth.exchange_code("code-1", REDIRECT) == answer
    assert asked == [("POST", "/token", {
        "code": "code-1", "client_id": CLIENT, "client_secret": "client-secret",
        "redirect_uri": REDIRECT, "grant_type": "authorization_code"})]


@pytest.mark.parametrize("answer, exchange", [(row[1], row[2]) for row in TOKEN_ANSWERS],
                         ids=[row[0] for row in TOKEN_ANSWERS])
def test_an_exchange_is_judged_by_the_token_endpoints_answer_alone(auth, token_endpoint, tmp_path,
                                                                  answer, exchange):
    """Every row of the rule, over real HTTP. The code is given up only on
    the dead and the terminal class; whatever the answer, the exchange asks
    once, writes nothing and puts nothing in service."""
    asked = token_endpoint(answer)
    if exchange == "success":
        token = auth.exchange_code("code-1", REDIRECT)
        assert token["refresh_token"] == "rt-new" and token["access_token"] == "at-1"
    else:
        with pytest.raises(_EXCHANGE_ERROR[exchange]) as caught:
            auth.exchange_code("code-1", REDIRECT)
        assert type(caught.value) is _EXCHANGE_ERROR[exchange]
        assert "at-1" not in str(caught.value) and "rt-new" not in str(caught.value)
    assert len(asked) == 1
    assert list(tmp_path.iterdir()) == [] and not auth.in_service


@pytest.mark.parametrize("elsewhere_answer", [(400, _GRANT_REFUSED), (200, _TOKENS)],
                         ids=["to-a-refusal", "to-tokens"])
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_an_exchange_does_not_follow_a_redirect_from_the_token_endpoint(auth, serve, token_endpoint,
                                                                        status, elsewhere_answer):
    """Whatever the host a redirect points at would answer, it is not the
    token endpoint's answer: the code is kept, and that host is never
    asked."""
    elsewhere, elsewhere_asked = serve(elsewhere_answer, host="localhost")
    asked = token_endpoint((status, _GRANT_REFUSED, elsewhere))
    with pytest.raises(ExchangeRetryable):
        auth.exchange_code("code-1", REDIRECT)
    assert [call[:2] for call in asked] == [("POST", "/token")] and elsewhere_asked == []


def test_no_connection_to_the_token_endpoint_is_retryable(auth, monkeypatch):
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        port = taken.getsockname()[1]                    # free again once closed: nothing listens
    monkeypatch.setattr(auth_module, "TOKEN_URI", f"http://127.0.0.1:{port}/token")
    with pytest.raises(ExchangeRetryable) as caught:
        auth.exchange_code("code-1", REDIRECT)
    assert str(caught.value).startswith("Token exchange transport failure: ")
    _travels_alone(caught.value, "code-1", "client-secret")


@pytest.mark.parametrize("kind, judged", [(ExchangeTerminal, "terminal"),
                                          (ExchangeRetryable, "retryable"),
                                          (ExchangeConfigError, "configuration")])
def test_an_exchange_failure_carries_nothing_of_the_transports_error(auth, monkeypatch, kind,
                                                                    judged):
    """Whichever of its three errors an exchange raises: the failure of the
    transport is in its text and does not travel with it."""
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        port = taken.getsockname()[1]
    monkeypatch.setattr(auth_module, "TOKEN_URI", f"http://127.0.0.1:{port}/token")
    monkeypatch.setattr(auth_module, "classify_token_answer", lambda asked, answer: judged)
    with pytest.raises(kind) as caught:
        auth.exchange_code("code-1", REDIRECT)
    assert str(caught.value).startswith("Token exchange transport failure: ")
    _travels_alone(caught.value, "code-1", "client-secret")


def test_no_answer_to_an_exchange_is_judged_by_the_one_rule_too(auth, monkeypatch):
    """With no answer the exchange asks the same function as for every
    answer, and does what it says."""
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        port = taken.getsockname()[1]
    monkeypatch.setattr(auth_module, "TOKEN_URI", f"http://127.0.0.1:{port}/token")
    judged = []

    def judge(asked, answer):
        judged.append((asked, answer))
        return auth_module.TERMINAL

    monkeypatch.setattr(auth_module, "classify_token_answer", judge)
    with pytest.raises(ExchangeTerminal):
        auth.exchange_code("code-1", REDIRECT)
    assert judged == [(auth_module.EXCHANGE, None)]


def test_an_exchange_does_not_wait_for_ever(auth, token_endpoint, monkeypatch):
    """The exchange runs while the collect lock is held: a token endpoint
    that never answers must not hold every session up."""
    token_endpoint((200, _TOKENS))
    waits = []
    real_open = urllib.request.OpenerDirector.open

    def open_(opener, fullurl, data=None, timeout=None):
        waits.append(timeout)
        return real_open(opener, fullurl, data, timeout)

    monkeypatch.setattr(urllib.request.OpenerDirector, "open", open_)
    auth.exchange_code("code-1", REDIRECT)
    assert waits and waits[0] == auth_module.EXCHANGE_TIMEOUT_S and 0 < waits[0] <= 60


@pytest.mark.parametrize("answer, kind, text", [
    ((400, _GRANT_REFUSED), ExchangeTerminal, "Token exchange failed (400): invalid_grant — Bad Request"),
    ((200, _body(access_token="at-1")), ExchangeTerminal,
     "Token exchange failed (200): no usable refresh_token"),
    ((401, _body(error="invalid_client", error_description="Unauthorized")), ExchangeConfigError,
     "Token exchange refused this OAuth client (401): invalid_client — Unauthorized"),
    ((503, b"<html>busy</html>"), ExchangeRetryable, "Token exchange retryable (503): unparseable body"),
    ((400, b"{}"), ExchangeRetryable, "Token exchange retryable (400): unknown — "),
], ids=["dead", "terminal", "configuration", "retryable", "retryable-without-a-code"])
def test_an_exchange_failure_says_what_the_token_endpoint_answered(auth, token_endpoint, answer,
                                                                  kind, text):
    token_endpoint(answer)
    with pytest.raises(kind) as caught:
        auth.exchange_code("code-1", REDIRECT)
    assert str(caught.value) == text


def test_the_fake_token_endpoint_answers_each_code_once(signin_world):
    world = signin_world
    world.google.code("code-1", "rt-1", OP, SCOPES)
    token = world.auth.exchange_code("code-1", REDIRECT)
    assert token["refresh_token"] == "rt-1" and token["scope"].split() == list(SCOPES)
    assert world.google.grants["rt-1"].client == CLIENT          # bound to the client that posted
    with pytest.raises(ExchangeTerminal):
        world.auth.exchange_code("code-1", REDIRECT)
    with pytest.raises(ExchangeTerminal):
        world.auth.exchange_code("code-unknown", REDIRECT)
    world.google.exchange_down = True
    with pytest.raises(ExchangeRetryable):
        world.auth.exchange_code("code-1", REDIRECT)
    world.google.exchange_down = False
    world.google.refused_clients.add(CLIENT)
    with pytest.raises(ExchangeConfigError):
        world.auth.exchange_code("code-1", REDIRECT)
    assert world.google.exchanges == [(code, CLIENT) for code in (
        "code-1", "code-1", "code-unknown", "code-1", "code-1")]
