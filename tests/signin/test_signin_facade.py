"""`SignIn`: the one object a plugin's server holds.

A plugin builds it once from its configuration, calls `startup()` when the
server starts, `require()` at the top of every product tool, and serves its
four sign-in tools as `setup()`, `collect()` and the two `erase(...)`. What
it builds from the grant (its Google client) it builds in `on_activate` and
drops in `on_leave`.

These tests build the object as a plugin does, on the test world's
directories, and use nothing but its public members.
"""
import datetime
import fcntl
import json
import os
import re
import subprocess
import sys
from types import SimpleNamespace

import pytest

import casa_google_signin
from casa_google_signin import AccessToken, SignIn, casa_broker
from casa_google_signin.casa_callback import CasaCallback
from casa_google_signin.errors import (ActivationHookFailed, GoogleSignInNeeded,
                                       GoogleUnavailable, NotConnected)
from casa_google_signin.google_mcp import GoogleMcp
from casa_google_signin.locks import collect_lock, held
from casa_google_signin.service import Service
from casa_google_signin.testing.example import EXAMPLE_CONFIG
from casa_google_signin.token_store import ACTIVE_NAME, EPOCH_NAME, STAGED_NAME

OP = "operator@example.com"
CLIENT = "client-example"
SCOPES = EXAMPLE_CONFIG.scopes
T = EXAMPLE_CONFIG.texts


@pytest.fixture
def world(signin_world):
    return signin_world


def build(world, **hooks) -> SignIn:
    """A SignIn as a plugin's server builds it: its configuration, its data
    directory, its own root (where Casa finds its callback), its hooks."""
    return SignIn(EXAMPLE_CONFIG, data_dir=str(world.dir), plugin_root=str(world.casa.plugin_root),
                  spool_root=str(world.casa.spool_root), **hooks)


def started(world, **hooks) -> SignIn:
    signin = build(world, **hooks)
    signin.startup()
    return signin


def refusal(signin) -> str:
    with pytest.raises(NotConnected) as refused:
        signin.require()
    return str(refused.value)


def served_with(world, signin) -> str:
    """The refresh token of the grant a call through this object's Google
    client is made with."""
    access_token, _scopes = signin.auth.google_grant()
    return world.google.behind(access_token)


# ── Building it ──────────────────────────────────────────────────────────────

def test_building_it_reads_nothing_and_creates_nothing(world, monkeypatch):
    """A plugin builds it when its module is imported: no configuration is
    read yet, no directory made, nothing asked of Casa or Google."""
    for name in ("EXAMPLE_CLIENT_ID", "EXAMPLE_CLIENT_SECRET", "EXAMPLE_USER_EMAIL"):
        monkeypatch.delenv(name)
    world.casa.close_route()

    def activated():
        pass

    def left():
        pass
    signin = build(world, on_activate=activated, on_leave=left)

    assert not world.dir.exists()
    assert signin.config is EXAMPLE_CONFIG
    assert signin.store is signin.auth.store and str(signin.store.dir) == str(world.dir)
    assert isinstance(signin.cb, CasaCallback) and isinstance(signin.service, Service)
    assert signin.service.auth is signin.auth and signin.service.cb is signin.cb
    assert signin.auth.on_activate is activated and signin.service.on_leave is left
    assert signin.auth.subject_email is None and not signin.auth.in_service
    assert world.google.refreshes == []


def test_the_hooks_and_the_spool_are_optional_and_everything_else_is_named(world):
    signin = SignIn(EXAMPLE_CONFIG, data_dir=str(world.dir), plugin_root=str(world.casa.plugin_root))
    assert signin.auth.on_activate is None and signin.service.on_leave is None
    with pytest.raises(TypeError):
        SignIn(EXAMPLE_CONFIG, str(world.dir), str(world.casa.plugin_root))


def test_what_it_was_built_with_is_read_back_and_cannot_be_set(world, monkeypatch):
    """The data directory and the plugin's root as the server gave them,
    and the configured address as the library compares it: stripped and
    lower-cased, and None until `startup()` read it."""
    signin = build(world)
    assert signin.data_dir == str(world.dir) and signin.plugin_root == str(world.casa.plugin_root)
    assert signin.account is None

    monkeypatch.setenv("EXAMPLE_USER_EMAIL", "  Operator@Example.COM ")
    signin.startup()
    assert signin.account == OP == signin.auth.owner.address
    for name in ("account", "data_dir", "plugin_root"):
        with pytest.raises(AttributeError):
            setattr(signin, name, "b@example.com")
    assert signin.account == OP


def test_no_read_only_fact_on_it_holds_a_secret(world):
    """In service, with a grant: the facts it offers by name are three,
    and none of them is a token, the client secret or the credentials."""
    world.active("rt-A")
    signin = started(world)
    signin.require()
    properties = {name for name, value in vars(SignIn).items()
                  if isinstance(value, property) and not name.startswith("_")}
    assert properties == {"account", "data_dir", "plugin_root"}
    secrets_held = {"rt-A", world.SECRET, signin.auth.credentials.token}
    for name in properties:
        value = getattr(signin, name)
        assert isinstance(value, str) and not any(secret in value for secret in secrets_held)


def test_its_callback_client_is_the_plugins_own(world):
    """Built from the plugin's root and product: it finds the route Casa
    opened for that plugin, and a link it makes is listed there."""
    signin = started(world)
    assert signin.cb.resolve().redirect_uri == world.casa.redirect_uri
    assert signin.setup()["auth_url"] == "casa-cap-%032x" % 1
    assert len(world.casa.mints) == 1 and len(world.casa.waiting()) == 1

    world.casa.close_route()                              # and it names the product when it cannot
    answer = signin.setup()
    assert answer["status"] == "unavailable" and len(world.casa.mints) == 1
    assert "The Example authorization callback route is not open" in answer["instructions"]


# ── Start-up: settings only ──────────────────────────────────────────────────

def test_startup_makes_the_data_directory_and_reads_the_settings_and_nothing_else(world, monkeypatch):
    """Casa starts the server to list its tools as well as to use them,
    often at the same moment as a session's own. Start-up therefore reads
    no sign-in file, takes no lock and asks neither Google nor Casa: the
    sign-in is looked at when a tool first needs it."""
    world.active("rt-A")                      # a stored sign-in, a stage and an epoch to leave alone
    world.stage("rt-staged")
    with collect_lock(world.dir):
        world.store.bump_epoch()
    before = world.files()
    monkeypatch.setenv("EXAMPLE_USER_EMAIL", "  Operator@Example.COM ")
    signin = build(world)

    # Everything start-up could do beyond its two steps is recorded, not
    # refused: a refusal can be swallowed on the way, a record cannot.
    locked, asked_casa = [], []
    flock = fcntl.flock

    def recording_flock(fd, operation):
        locked.append(operation)
        return flock(fd, operation)
    monkeypatch.setattr("casa_google_signin.locks.fcntl.flock", recording_flock)
    for name in ("resolve", "mint", "collect", "ack", "held", "attempts"):
        def asking(*args, _name=name, _real=getattr(signin.cb, name), **kwargs):
            asked_casa.append(_name)
            return _real(*args, **kwargs)
        monkeypatch.setattr(signin.cb, name, asking)
    with world.unreadable("active"), world.unreadable("staged"), world.unreadable("epoch"), \
            world.unreadable("notices"):
        assert signin.startup() is None                   # no sign-in file was read

    assert locked == [] and asked_casa == []
    assert signin.auth.subject_email == OP and signin.auth.client_id == CLIENT
    assert not signin.auth.in_service and world.google.refreshes == []
    assert world.files() == before and world.casa.calls == []


def test_startup_makes_a_data_directory_that_does_not_exist_and_leaves_it_empty(world, tmp_path):
    target = tmp_path / "not" / "there" / "yet"
    signin = SignIn(EXAMPLE_CONFIG, data_dir=str(target), plugin_root=str(world.casa.plugin_root),
                    spool_root=str(world.casa.spool_root))
    signin.startup()
    assert target.is_dir() and os.listdir(target) == []
    signin.startup()                                      # and again, on the directory it made
    assert os.listdir(target) == []


@pytest.mark.parametrize("name", ["EXAMPLE_CLIENT_ID", "EXAMPLE_CLIENT_SECRET",
                                  "EXAMPLE_USER_EMAIL"])
def test_startup_exits_when_a_setting_is_missing(world, monkeypatch, name, capsys):
    monkeypatch.delenv(name)
    with pytest.raises(SystemExit) as stopped:
        build(world).startup()
    assert stopped.value.code == 1 and name in capsys.readouterr().err


# ── The four tools and the gate ──────────────────────────────────────────────

def test_a_sign_in_from_the_first_call_to_the_erase(world):
    """What a plugin's server does with it, in order: the gate refuses, the
    setup tool hands over a link, the collect tool connects the sign-in the
    user completed, the gate lets calls through, the erase ends it."""
    runtime = {}
    signin = started(
        world,
        on_activate=lambda: runtime.update(google=signin.google_mcp()),
        on_leave=lambda: runtime.clear())

    assert refusal(signin) == T.require_not_connected and runtime == {}

    answer = signin.setup()
    assert set(answer) == {"auth_url", "redirect_uri", "instructions"}
    world.user_signs_in("rt-A")

    collected = signin.collect()
    assert collected["promoted"] is True and collected["status"] == "ok"
    assert collected["messages"] == [T.connected.format(account=OP)]
    assert isinstance(runtime["google"], GoogleMcp)       # built inside the activation

    assert signin.require() is None
    assert served_with(world, signin) == "rt-A"
    assert signin.setup() == {
        "auth_url": None, "status": "already_connected", "account": OP,
        "instructions": T.setup_already_connected.format(account=OP)}

    assert signin.erase(keep_sign_in=True)["erasure"] == "complete"
    assert signin.require() is None and "google" in runtime     # the data-only erase keeps it

    assert signin.erase(keep_sign_in=False) == {"erasure": "complete", "report": T.erase_done}
    assert runtime == {} and not signin.auth.in_service
    assert refusal(signin) == T.require_not_connected
    assert set(world.files()) == {"collect.lock", EPOCH_NAME}


def test_the_gate_is_the_services(world):
    """`require()` returns nothing when the call can be served and raises
    the service's sentence when it cannot."""
    world.active("rt-A")
    signin = started(world)
    assert signin.require() is None and signin.auth.in_service
    assert served_with(world, signin) == "rt-A"

    world.stage("rt-staged")                              # a finished sign-in, waiting
    world.google.identity_down = True
    with collect_lock(world.dir):
        world.store.remove_active()
    assert refusal(signin) == T.require_waiting and STAGED_NAME in world.files()


def test_setup_and_collect_answer_what_the_service_answers(world, monkeypatch):
    signin = started(world)
    setup_answer, collect_answer = {"auth_url": None}, {"status": "ok"}
    monkeypatch.setattr(signin.service, "setup", lambda: setup_answer)
    monkeypatch.setattr(signin.service, "collect", lambda: collect_answer)
    assert signin.setup() is setup_answer and signin.collect() is collect_answer


def test_the_erase_is_the_librarys_with_the_plugins_last_step_before_deleting(world):
    """`before_delete` is the plugin's own last step (closing a database,
    say): it runs under the sign-in lock, after the epoch was raised and
    this process left service, before anything is deleted."""
    world.active("rt-A")
    left = []
    signin = started(world, on_leave=lambda: left.append("left"))
    signin.require()
    (world.dir / "items.db").write_text("the plugin's own data")
    seen = {}

    def before_delete():
        seen.update(held=held(world.dir), epoch=world.raw("epoch"), left=list(left),
                    files=set(world.files()))
    result = signin.erase(keep_sign_in=False, before_delete=before_delete)

    assert result["erasure"] == "complete"
    assert seen == {"held": True, "epoch": 1, "left": ["left"],
                    "files": {"collect.lock", EPOCH_NAME, ACTIVE_NAME, "items.db"}}
    assert set(world.files()) == {"collect.lock", EPOCH_NAME}


def test_the_data_only_erase_keeps_the_sign_in_in_service(world):
    world.active("rt-A")
    left = []
    signin = started(world, on_leave=lambda: left.append("left"))
    signin.require()
    (world.dir / "items.db").write_text("the plugin's own data")

    assert signin.erase(keep_sign_in=True) == {"erasure": "complete", "report": T.erase_data_done}
    assert left == [] and signin.auth.in_service and served_with(world, signin) == "rt-A"
    assert set(world.files()) == {"collect.lock", ACTIVE_NAME}


def test_the_kind_of_erase_is_always_named(world):
    signin = started(world)
    with pytest.raises(TypeError):
        signin.erase()
    with pytest.raises(TypeError):
        signin.erase(True)


# ── The Google client ────────────────────────────────────────────────────────

def test_the_google_client_asks_for_the_grant_at_each_call(world):
    """It holds no grant, only the way to get the one in service. So one
    client, built once, serves the sign-in that replaced the one it was
    built on."""
    world.active("rt-A")
    signin = started(world)
    signin.require()
    google = signin.google_mcp()
    assert isinstance(google, GoogleMcp)
    assert world.google.behind(google._token(False)) == "rt-A"

    world.active("rt-B")                                  # replaced by this same session
    signin.require()
    assert world.google.behind(google._token(False)) == "rt-B"


def test_the_google_client_takes_the_plugins_configuration_and_a_timeout(world):
    signin = started(world)
    google = signin.google_mcp()
    assert google._config is EXAMPLE_CONFIG and google._timeout == 60.0
    assert signin.google_mcp(timeout=5.0)._timeout == 5.0
    with pytest.raises(TypeError):
        signin.google_mcp(5.0)


# ── The access token ─────────────────────────────────────────────────────────

def refreshes_during(world, call) -> int:
    """How many times Google was asked for a refresh while `call()` ran."""
    before = len(world.google.refreshes)
    try:
        call()
    finally:
        asked = len(world.google.refreshes) - before
    return asked


def test_the_access_token_is_the_one_of_the_grant_in_service(world):
    """Wrapped: the value comes out through `reveal()` alone. A second call
    gives the same token without asking Google again."""
    world.active("rt-A")
    signin = started(world)
    signin.require()
    token = signin.access_token()
    assert type(token) is AccessToken and str(token) == "<Google access token>"
    assert world.google.behind(token.reveal()) == "rt-A"
    assert token.reveal() == signin.auth.google_grant()[0]
    again = []
    assert refreshes_during(world, lambda: again.append(signin.access_token())) == 0
    assert again[0].reveal() == token.reveal() and again[0] is not token


def test_the_access_token_runs_the_check_every_product_tool_starts_with(world):
    """So the first call of a process brings the stored sign-in into
    service, exactly as `require()` does."""
    world.active("rt-A")
    signin = started(world)
    assert not signin.auth.in_service
    assert world.google.behind(signin.access_token().reveal()) == "rt-A"
    assert signin.auth.in_service


def test_no_access_token_with_nothing_stored(world):
    signin = started(world)
    for refresh in (False, True):
        with pytest.raises(NotConnected) as refused:
            signin.access_token(refresh=refresh)
        assert str(refused.value) == T.require_not_connected
    assert world.google.refreshes == []


def test_no_access_token_after_another_session_erased_everything(world):
    """The grant this process serves with is still good at Google, and the
    process still holds it: the check is what refuses."""
    world.active("rt-A")
    signin = started(world)
    assert world.google.behind(signin.access_token().reveal()) == "rt-A"
    other = world.restart()
    assert world.erase(keep_sign_in=False, auth=other)["erasure"] == "complete"
    before = len(world.google.refreshes)
    with pytest.raises(NotConnected) as refused:
        signin.access_token()
    assert str(refused.value) == T.require_not_connected
    assert len(world.google.refreshes) == before and not signin.auth.in_service
    with pytest.raises(NotConnected):
        signin.access_token(refresh=True)
    assert len(world.google.refreshes) == before


def test_no_access_token_from_another_sessions_sign_in(world):
    """Stored by a session configured with another address: this one never
    asks Google with it, and its own grant is out of service."""
    world.active("rt-A")
    signin = started(world)
    signin.require()
    mine = world.auth
    theirs = world.configure("b@example.com")
    world.active("rt-B", owner=theirs.owner)
    world.auth = mine
    before = len(world.google.refreshes)
    with pytest.raises(NotConnected) as refused:
        signin.access_token()
    assert str(refused.value) == signin.service.other_session(signin.service.stored())
    assert "b@example.com" in str(refused.value)
    with pytest.raises(NotConnected):
        signin.access_token(refresh=True)
    assert len(world.google.refreshes) == before
    assert ("rt-B", CLIENT) not in world.google.refreshes


def test_an_expired_access_token_is_refreshed_once(world):
    world.active("rt-A")
    signin = started(world)
    first = signin.access_token().reveal()
    signin.auth.credentials.expiry = datetime.datetime(2020, 1, 1)
    second = []
    assert refreshes_during(world, lambda: second.append(signin.access_token().reveal())) == 1
    assert second[0] != first and world.google.behind(second[0]) == "rt-A"
    assert refreshes_during(world, signin.access_token) == 0


def test_a_refresh_can_be_asked_for(world):
    """Once, after Google answered 401 to the token: another value."""
    world.active("rt-A")
    signin = started(world)
    first = signin.access_token().reveal()
    second = []
    assert refreshes_during(
        world, lambda: second.append(signin.access_token(refresh=True).reveal())) == 1
    assert second[0] != first and world.google.behind(second[0]) == "rt-A"
    assert signin.access_token().reveal() == second[0]


def test_refresh_is_named(world):
    signin = started(world)
    with pytest.raises(TypeError):
        signin.access_token(True)


def test_a_refresh_of_a_grant_google_ended_says_to_sign_in_again(world):
    world.active("rt-A")
    signin = started(world)
    first = signin.access_token()
    world.google.kill("rt-A")
    assert signin.access_token().reveal() == first.reveal()      # not asked: still in its hour
    with pytest.raises(GoogleSignInNeeded) as refused:
        signin.access_token(refresh=True)
    assert str(refused.value).startswith(T.mcp_dead.split("{detail}")[0])
    assert refused.value.__cause__ is None and refused.value.__suppress_context__ is True


def test_a_refresh_google_cannot_be_reached_for_says_to_try_later(world):
    world.active("rt-A")
    signin = started(world)
    signin.access_token()
    world.google.unreachable("rt-A")
    with pytest.raises(GoogleUnavailable) as refused:
        signin.access_token(refresh=True)
    assert str(refused.value).startswith(T.mcp_refresh_later.split("{detail}")[0])
    world.google.unreachable("rt-A", down=False)
    assert world.google.behind(signin.access_token(refresh=True).reveal()) == "rt-A"


@pytest.mark.parametrize("answer", [
    (429, {"error": "rate_limited"}), (503, {"error": "backend_error"}),
    (400, {"note": "no error is named"}), (200, b"no object"),
], ids=["429", "503", "400-naming-no-error", "200-unreadable"])
def test_a_refresh_whose_answer_settles_nothing_says_to_try_later(world, refresh_answered,
                                                                  answer):
    """The token endpoint answered, and its answer says nothing about the
    grant: it was busy or failing, or it named no error. That is "try
    later", as when it gave no answer. Its 429 is not the quota of Google's
    MCP server."""
    world.active("rt-A")
    signin = started(world)
    signin.access_token()
    refresh_answered(answer)
    for take in (lambda: signin.access_token(refresh=True),
                 lambda: signin.google_mcp()._token(True)):
        with pytest.raises(ValueError) as refused:
            take()
        assert type(refused.value) is GoogleUnavailable
        assert str(refused.value).startswith(T.mcp_refresh_later.split("{detail}")[0])
        assert refused.value.__cause__ is None and refused.value.__suppress_context__ is True


@pytest.mark.parametrize("refresh", [False, True])
def test_no_access_token_from_a_grant_that_lacks_a_configured_scope(world, refresh):
    """Refused before Google is asked for anything: Google would refuse the
    transfer, and the agent needs the instruction to grant access again."""
    world.active("rt-A", scopes=SCOPES[:-1])
    signin = started(world)
    signin.require()                                     # in service, with what was granted
    assert signin.auth.in_service
    before = len(world.google.refreshes)
    with pytest.raises(GoogleSignInNeeded) as refused:
        signin.access_token(refresh=refresh)
    assert str(refused.value) == T.mcp_permissions
    assert len(world.google.refreshes) == before


def test_the_access_token_is_not_kept_by_the_facade(world):
    """Each call wraps the grant's value anew; the object holds nothing
    that outlives the caller's own reference."""
    import gc

    from casa_google_signin import access_token as module

    def kept(value) -> int:
        gc.collect()
        return list(module._VALUES.values()).count(value)
    world.active("rt-A")
    signin = started(world)
    token = signin.access_token()
    value = token.reveal()
    assert kept(value) == 1
    del token
    assert kept(value) == 0


# ── The tool call being served ───────────────────────────────────────────────

def served_call(call_id) -> SimpleNamespace:
    """The `mcp` server's Context for a tool call, as far as the library
    reads it: the request's `_meta`, where Claude Code puts the call's id."""
    return SimpleNamespace(request_context=SimpleNamespace(meta={"claudecode/toolUseId": call_id}))


def test_serving_names_the_call_being_served_while_the_block_runs(world):
    """A server's tool wrapper enters `serving(ctx)` around every call, so a
    link handed to Casa during the call carries that call's id."""
    signin = started(world)
    assert casa_broker.call_id() is None
    with signin.serving(served_call("toolu_one")):
        assert casa_broker.call_id() == "toolu_one"
        with signin.serving(served_call("toolu_two")):
            assert casa_broker.call_id() == "toolu_two"
        assert casa_broker.call_id() == "toolu_one"
    assert casa_broker.call_id() is None


def test_serving_forgets_the_call_when_the_tool_raises(world):
    signin = started(world)
    with pytest.raises(NotConnected):
        with signin.serving(served_call("toolu_one")):
            signin.require()
    assert casa_broker.call_id() is None


# ── The plugin's runtime: built on activation, dropped on leaving ────────────

def test_the_activation_hook_runs_with_the_grant_in_place_before_the_process_is_in_service(world):
    world.active("rt-A")
    seen = []
    signin = started(world, on_activate=lambda: seen.append(
        (signin.auth.credentials is not None, signin.auth.active_refresh_token,
         signin.auth.in_service)))
    signin.require()
    assert seen == [(True, "rt-A", False)] and signin.auth.in_service


def test_a_runtime_that_cannot_be_built_keeps_the_process_out_of_service(world):
    """The hook raises: the sign-in is kept, no call is served, and the
    next call tries again."""
    world.active("rt-A")
    broken = [True]

    def rebuild():
        if broken:
            raise RuntimeError("runtime not rebuilt")
    signin = started(world, on_activate=rebuild)

    assert refusal(signin) == T.require_kept.format(account=OP)
    assert not signin.auth.in_service and ACTIVE_NAME in world.files()
    assert signin.setup()["status"] == "unavailable"

    broken.clear()
    assert signin.require() is None and served_with(world, signin) == "rt-A"


def test_the_leave_hook_runs_whenever_the_process_stops_serving(world):
    """After the grant is out of service: an erase by another process, seen
    at this one's next call; and a sign-in that is gone."""
    world.active("rt-A")
    left = []
    signin = started(world, on_leave=lambda: left.append(signin.auth.credentials))
    signin.require()
    assert left == []

    other = started(world)
    assert other.erase(keep_sign_in=False)["erasure"] == "complete"
    assert left == []                                     # not this process's doing
    assert refusal(signin) == T.require_not_connected
    assert left == [None]                                 # the grant was already taken out

    world.active("rt-B")
    signin.require()
    with collect_lock(world.dir):
        world.store.remove_active()
    assert refusal(signin) == T.require_not_connected and left == [None, None]


def leave_hook_failed(kind: str) -> str:
    """The line logged for an `on_leave` hook that raised: the exception's
    type, never its text, which is whatever the plugin put there."""
    return (f"{EXAMPLE_CONFIG.log_prefix}: the on_leave hook failed ({kind}); "
            "the process is out of service all the same.\n")


class Unprintable(Exception):
    """An exception whose text cannot even be produced."""
    def __str__(self):
        raise RuntimeError("no text for this one")
    __repr__ = __str__


# What a failing hook raises: an ordinary error, and one that cannot be printed.
HOOK_FAILURES = ["KeyError", "Unprintable"]


def failing_leave_hook(left: list, raises: str = "KeyError"):
    """A plugin's `on_leave` that fails each time it runs: there is nothing
    to drop, and it did not expect that."""
    def drop_runtime():
        left.append("left")
        if raises == "Unprintable":
            raise Unprintable()
        {}.pop("runtime")
    return drop_runtime


class ClosedPipe:
    """A standard error whose reader has gone: every write fails."""
    def write(self, text):
        raise BrokenPipeError(32, "Broken pipe")

    def flush(self):
        raise BrokenPipeError(32, "Broken pipe")


@pytest.mark.parametrize("raises", HOOK_FAILURES)
@pytest.mark.parametrize("tool", ["setup", "require"])
def test_a_leave_hook_that_fails_does_not_keep_the_call_from_recovering(world, capsys, tool,
                                                                         raises):
    """This process serves a sign-in; another one erases it and connects a
    new one. The next call here leaves service first, and the plugin's hook
    raises. That is the plugin's failure and is logged; the same call goes
    on to recover and is served on the new sign-in."""
    world.active("rt-A")
    left = []
    signin = started(world, on_leave=failing_leave_hook(left, raises))
    signin.require()
    assert started(world).erase(keep_sign_in=False)["erasure"] == "complete"
    world.active("rt-B")
    capsys.readouterr()

    if tool == "setup":
        assert signin.setup() == {
            "auth_url": None, "status": "already_connected", "account": OP,
            "instructions": T.setup_already_connected.format(account=OP)}
    else:
        assert signin.require() is None
    assert left == ["left"]                               # once, for the one time it left
    assert signin.auth.in_service and signin.auth.active_epoch == 1
    assert served_with(world, signin) == "rt-B"
    logged = capsys.readouterr().err
    assert logged.count("on_leave") == 1 and leave_hook_failed(raises) in logged


@pytest.mark.parametrize("raises", HOOK_FAILURES)
@pytest.mark.parametrize("process", ["in-service", "not-in-service"])
def test_a_leave_hook_that_fails_does_not_stop_a_full_erase(world, capsys, process, raises):
    """The erase has raised the epoch when it takes the process out of
    service. Stopped there by the plugin's hook, it would leave the sign-in
    file on disk and Casa without an answer."""
    world.active("rt-A")
    left = []
    signin = started(world, on_leave=failing_leave_hook(left, raises))
    if process == "in-service":
        signin.require()
    (world.dir / "items.db").write_text("the plugin's own data")

    assert signin.erase(keep_sign_in=False) == {"erasure": "complete", "report": T.erase_done}
    assert set(world.files()) == {"collect.lock", EPOCH_NAME} and world.raw("epoch") == 1
    assert left == ["left"] and not signin.auth.in_service
    assert signin.auth.credentials is None
    logged = capsys.readouterr().err
    assert logged.count("on_leave") == 1 and leave_hook_failed(raises) in logged
    with collect_lock(world.dir) as free:
        assert free
    assert refusal(signin) == T.require_not_connected


@pytest.mark.parametrize("process", ["in-service", "not-in-service"])
def test_a_full_erase_completes_when_a_failing_leave_hook_cannot_be_logged(world, monkeypatch,
                                                                           process):
    """Standard error is a pipe whose reader has gone. Writing the line
    about the failed hook fails too, and the erase still deletes and
    reports: a log line is never a reason to stop."""
    world.active("rt-A")
    left = []
    signin = started(world, on_leave=failing_leave_hook(left))
    if process == "in-service":
        signin.require()
    (world.dir / "items.db").write_text("the plugin's own data")

    monkeypatch.setattr(sys, "stderr", ClosedPipe())
    assert signin.erase(keep_sign_in=False) == {"erasure": "complete", "report": T.erase_done}
    monkeypatch.undo()
    assert set(world.files()) == {"collect.lock", EPOCH_NAME} and world.raw("epoch") == 1
    assert left == ["left"] and not signin.auth.in_service
    assert signin.auth.credentials is None


# What a failing `on_activate` says is its own: it must not reach the agent or
# the log, wherever the activation ran.
HOOK_TEXT = "hook-said-this"


def failing_activate_hook(raises: str, broken: list):
    """A plugin's `on_activate` that fails while `broken` holds anything."""
    def build_runtime():
        if broken:
            if raises == "Unprintable":
                raise Unprintable()
            raise KeyError(HOOK_TEXT)
    return build_runtime


def activate_hook_failed(kind: str) -> str:
    return f"the on_activate hook raised {kind}"


def not_brought_into_service_line(kind: str) -> str:
    return (f"{EXAMPLE_CONFIG.log_prefix}: could not bring the stored sign-in into service "
            f"({activate_hook_failed(kind)}); it is kept.\n")


@pytest.mark.parametrize("raises", HOOK_FAILURES)
@pytest.mark.parametrize("path", ["require", "setup", "collect", "takeover", "google_grant"])
def test_an_activate_hook_that_fails_is_named_by_its_type_alone(world, capsys, path, raises):
    """Every place an activation runs: the recovery of a call, setup's
    settle, the collect's promotion, the in-place takeover of the per-call
    check, and a newer grant adopted when Google is asked. What the agent
    is answered and what is logged name the type of what the hook raised,
    never its text, as for `on_leave`."""
    kind = raises
    broken = [] if path in ("takeover", "google_grant") else [True]
    signin = started(world, on_activate=failing_activate_hook(raises, broken))
    said = []
    if path == "require":
        world.active("rt-A")
        said.append(refusal(signin))
        assert said == [T.require_kept.format(account=OP)]
    elif path == "setup":
        world.active("rt-A")
        answer = signin.setup()
        said.append(json.dumps(answer))
        assert answer["status"] == "unavailable" and answer["instructions"] == \
            T.setup_not_in_service.format(account=OP, detail=activate_hook_failed(kind))
    elif path == "collect":
        signin.setup()
        world.user_signs_in("rt-A")
        answer = signin.collect()
        said.append(json.dumps(answer))
        assert answer == {"status": "retry_later", "promoted": False,
                          "messages": [T.activation_failed.format(detail=activate_hook_failed(kind))]}
    elif path == "takeover":
        world.active("rt-A")
        signin.require()
        world.active("rt-B")                              # replaced by this same session
        broken.append(True)
        said.append(refusal(signin))
        assert said == [T.require_kept.format(account=OP)]
    else:
        world.active("rt-A", scopes=SCOPES[:-1])
        signin.require()                                  # in service on a grant that lacks a scope
        world.active("rt-B")                              # a newer, complete one is stored
        broken.append(True)
        with pytest.raises(ActivationHookFailed) as failed:
            signin.auth.google_grant()
        said.append(str(failed.value))
        assert said == [activate_hook_failed(kind)]
    assert not signin.auth.in_service and ACTIVE_NAME in world.files()
    logged = capsys.readouterr().err
    if path in ("require", "setup", "takeover"):          # each recovered, or took over, first
        assert not_brought_into_service_line(kind) in logged
    assert HOOK_TEXT not in logged and not any(HOOK_TEXT in text for text in said)
    assert "no text for this one" not in logged


@pytest.mark.parametrize("how", ["recovery", "takeover"])
def test_an_activate_hook_that_fails_half_way_is_followed_by_on_leave(world, how):
    """The hook built part of the plugin's runtime and then raised. The
    process is out of service, and `on_leave` runs after each such
    activation, so the plugin drops what it built. The stored sign-in is
    untouched, and the next call recovers once the hook works again."""
    runtime, events, broken = {}, [], [True] if how == "recovery" else []

    def build_runtime():
        runtime["google"] = signin.auth.active_refresh_token
        events.append("built")
        if broken:
            raise RuntimeError("half way")

    def drop_runtime():
        events.append("dropped")
        runtime.clear()
    world.active("rt-A")
    signin = started(world, on_activate=build_runtime, on_leave=drop_runtime)
    if how == "takeover":
        signin.require()                                  # in service on rt-A
        world.active("rt-B")                              # replaced by this same session
        broken.append(True)
        events.clear()
    stored = world.files()

    assert refusal(signin) == T.require_kept.format(account=OP)
    # Each failed activation is followed by one leave: the recovery tries
    # once; a takeover that fails leaves service, and its recovery tries again.
    assert events == ["built", "dropped"] * (1 if how == "recovery" else 2)
    assert runtime == {} and not signin.auth.in_service and signin.auth.credentials is None
    assert world.files() == stored

    broken.clear()
    events.clear()
    assert signin.require() is None and events == ["built"]
    assert runtime == {"google": served_with(world, signin)}
    assert served_with(world, signin) == ("rt-A" if how == "recovery" else "rt-B")


@pytest.mark.parametrize("raises", HOOK_FAILURES)
def test_a_leave_hook_that_fails_after_a_failed_activation_is_logged_by_its_type(world, capsys, raises):
    world.active("rt-A")
    left = []
    signin = started(world, on_activate=failing_activate_hook("KeyError", [True]),
                     on_leave=failing_leave_hook(left, raises))
    assert refusal(signin) == T.require_kept.format(account=OP)
    assert left == ["left"] and not signin.auth.in_service
    logged = capsys.readouterr().err
    assert leave_hook_failed(raises) in logged and not_brought_into_service_line("KeyError") in logged
    assert HOOK_TEXT not in logged


@pytest.mark.parametrize("leave", ["drops", "raises"])
def test_an_activation_interrupted_in_its_hook_leaves_as_every_failed_one_does(world, capsys, leave):
    """What is not an Exception (an interrupt) goes through unchanged, and
    the process leaves service the same way: `on_leave` runs, so a runtime
    the hook had half built does not keep the grant's credentials. Also
    when `on_leave` itself fails during that leave."""
    runtime, events, interrupted = {}, [], [True]

    def build_runtime():
        runtime["credentials"] = signin.auth.credentials
        events.append("built")
        if interrupted:
            raise KeyboardInterrupt()

    def drop_runtime():
        events.append("dropped")
        runtime.clear()
        if leave == "raises":
            raise KeyError("nothing to drop")
    world.active("rt-A")
    signin = started(world, on_activate=build_runtime, on_leave=drop_runtime)
    stored = world.files()

    with pytest.raises(KeyboardInterrupt):
        signin.require()
    assert events == ["built", "dropped"] and runtime == {}
    assert not signin.auth.in_service and signin.auth.credentials is None
    assert world.files() == stored
    if leave == "raises":
        assert leave_hook_failed("KeyError") in capsys.readouterr().err

    interrupted.clear()
    events.clear()
    assert signin.require() is None and events == ["built"]
    assert runtime["credentials"] is signin.auth.credentials and served_with(world, signin) == "rt-A"


def test_two_processes_of_one_plugin_each_serve_the_stored_sign_in(world):
    """Two servers on one data directory, as Casa runs them: both serve the
    stored sign-in, and both move to the one that replaces it."""
    world.active("rt-A")
    first, second = started(world), started(world)
    first.require(), second.require()
    assert served_with(world, first) == served_with(world, second) == "rt-A"

    assert second.setup()["status"] == "already_connected"
    world.active("rt-B")
    first.require(), second.require()
    assert served_with(world, first) == served_with(world, second) == "rt-B"


# ── What the package offers by name ──────────────────────────────────────────

def test_the_package_names_what_a_plugin_builds_and_catches():
    from casa_google_signin import access_token, config, errors, google_mcp
    for name, home in [("PluginConfig", config), ("ToolNames", config), ("McpConfig", config),
                       ("EraseConfig", config), ("Texts", config), ("GoogleMcp", google_mcp),
                       ("AccessToken", access_token),
                       ("NotConnected", errors), ("SignInUnreadable", errors),
                       ("ConfirmationRequired", errors), ("GoogleSignInNeeded", errors),
                       ("GoogleQuotaExceeded", errors), ("GoogleUnavailable", errors),
                       ("GoogleWriteUnconfirmed", errors), ("GoogleToolError", errors),
                       ("ActivationHookFailed", errors)]:
        assert getattr(casa_google_signin, name) is getattr(home, name), name
        assert name in casa_google_signin.__all__
    assert "SignIn" in casa_google_signin.__all__ and "__version__" in casa_google_signin.__all__
    assert set(casa_google_signin.__all__) <= set(dir(casa_google_signin))


def test_a_server_that_imports_the_package_loads_no_test_support(signin_home):
    """The test package (the stand-ins, pytest fixtures) is never part of a
    running server."""
    paths = [str(signin_home.package.parent)]
    if signin_home.vendor is not None:
        paths.append(str(signin_home.vendor))
    code = ("import sys\n"
            f"sys.path[:0] = {paths!r}\n"
            "import casa_google_signin\n"
            "from casa_google_signin import SignIn\n"
            "loaded = [name for name in sys.modules if name.startswith('casa_google_signin.testing')"
            " or name == 'pytest']\n"
            "print(loaded)\n")
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    assert out.stdout.strip() == "[]"


# The calls of `SignIn`, in the order the README's table lists them.
FACADE_CALLS = ("startup", "serving", "require", "setup", "collect", "erase", "google_mcp",
                "access_token")
CALLS_HEADING = "| Call | Where the plugin makes it | What it does |"


def readme_calls(readme: str) -> list[str]:
    """The calls named in the first column of the README's table of calls,
    in its order, up to the end of the table."""
    table = readme.split(CALLS_HEADING, 1)[1].split("\n\n", 1)[0]
    return [match.group(1) for match in re.finditer(r"^\| `(\w+)\(", table, re.MULTILINE)]


def test_the_facade_has_eight_calls_and_the_readme_lists_exactly_those(signin_home):
    """Every public method of `SignIn` is one of them, and nothing else is
    public on it but the three read-only facts."""
    public = {name: member for name, member in vars(SignIn).items() if not name.startswith("_")}
    calls = {name for name, member in public.items() if callable(member)}
    assert calls == set(FACADE_CALLS) and len(FACADE_CALLS) == 8
    assert {name for name in public if name not in calls} == {"account", "data_dir", "plugin_root"}
    assert "behind eight calls" in SignIn.__doc__
    for name in FACADE_CALLS:
        assert f"signin.{name}(" in casa_google_signin.__doc__, name
    if signin_home.in_plugin:
        return                      # the README stays in the library's repository
    readme = (signin_home.package.parent.parent / "README.md").read_text(encoding="utf-8")
    assert readme_calls(readme) == list(FACADE_CALLS)
    assert "eight calls" in readme


# What a server may import besides `SignIn`, with the README's list beside it.
SUPPORTED_IMPORTS = {
    "casa_google_signin.casa_broker.deposit_file",
    "casa_google_signin.casa_broker.DepositFailed",
    "casa_google_signin.casa_broker.call_id",
    "casa_google_signin.casa_broker.serving",
    "casa_google_signin.durable.durable_write",
    "casa_google_signin.userinfo.account_email",
    "casa_google_signin.AccessToken",
    "signin.auth.credentials",
}
SUPPORTED_HEADING = "### What a server may import besides `SignIn`"


def readme_supported_imports(readme: str) -> set[str]:
    """The names in the first column of the README's table under the
    heading, up to the next heading."""
    section = readme.split(SUPPORTED_HEADING, 1)[1].split("\n#", 1)[0]
    return {match.group(1) for match in re.finditer(r"^\| `([^`]+)` \|", section, re.MULTILINE)}


def test_what_a_server_may_import_besides_the_facade_is_these_names_and_the_readme_says_so(
        world, signin_home):
    """A server needs a few things that are not calls of `SignIn`: handing
    Casa a file of its own, writing its own files the way the sign-in's are
    written, the identity function, the type of the access token it is
    handed, and the grant's credentials inside `on_activate` for a Google
    client library run in process. Exactly these exist, and the README
    lists exactly these."""
    import importlib

    from casa_google_signin.auth import GoogleAuth
    for name in SUPPORTED_IMPORTS - {"signin.auth.credentials"}:
        module, attribute = name.rsplit(".", 1)
        assert callable(getattr(importlib.import_module(module), attribute)), name
    assert isinstance(build(world).auth, GoogleAuth)
    assert isinstance(vars(GoogleAuth)["credentials"], property)
    if signin_home.in_plugin:
        return                      # the README stays in the library's repository
    readme = (signin_home.package.parent.parent / "README.md").read_text(encoding="utf-8")
    assert readme_supported_imports(readme) == SUPPORTED_IMPORTS
