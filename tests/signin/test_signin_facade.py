"""`SignIn`: the one object a plugin's server holds.

A plugin builds it once from its configuration, calls `startup()` when the
server starts, `require()` at the top of every product tool, and serves its
four sign-in tools as `setup()`, `collect()` and the two `erase(...)`. What
it builds from the grant (its Google client) it builds in `on_activate` and
drops in `on_leave`.

These tests build the object as a plugin does, on the test world's
directories, and use nothing but its public members.
"""
import fcntl
import os
import subprocess
import sys

import pytest

import casa_google_signin
from casa_google_signin import SignIn
from casa_google_signin.casa_callback import CasaCallback
from casa_google_signin.errors import NotConnected
from casa_google_signin.google_mcp import GoogleMcp
from casa_google_signin.locks import collect_lock, held
from casa_google_signin.service import Service
from casa_google_signin.testing.example import EXAMPLE_CONFIG
from casa_google_signin.testing.fake_casa import state_hash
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


def use_the_link(world, token: str) -> str:
    """The user opens the newest link and grants access: Casa has a result
    for it. Returns the flow."""
    state, _meta = world.casa.mints[-1]
    flow = state_hash(state)
    world.google.code(f"code-{flow}", token, OP, SCOPES)
    world.casa.redirect(flow, [["code", f"code-{flow}"]])
    return flow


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
    use_the_link(world, "rt-A")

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
    from casa_google_signin import config, errors, google_mcp
    for name, home in [("PluginConfig", config), ("ToolNames", config), ("McpConfig", config),
                       ("EraseConfig", config), ("Texts", config), ("GoogleMcp", google_mcp),
                       ("NotConnected", errors), ("SignInUnreadable", errors),
                       ("ConfirmationRequired", errors), ("GoogleSignInNeeded", errors),
                       ("GoogleQuotaExceeded", errors), ("GoogleUnavailable", errors),
                       ("GoogleWriteUnconfirmed", errors), ("GoogleToolError", errors)]:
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
