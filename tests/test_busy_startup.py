"""A server that starts while another Gmail process holds the sign-in lock
must not stay signed out.

Casa starts this server more than once at the same moment: a session's own
server, and a short-lived one that only lists the tools. If the loser of that
race skipped the stored sign-in at start-up and nothing ever tried again,
every Gmail tool would say "not authenticated" for the life of the process
while a good sign-in sat on disk. So start-up reads settings only, and the
stored sign-in comes into service at the first call that needs it.

The lock here is held by a real second process (fcntl.flock is per open file
description, and the defect is between processes). That process is five
lines that take the lock and wait: it imports nothing of the plugin, holds
no sign-in and opens no connection, so it needs no network guard of its own.
"""
import json
import subprocess
import sys
import threading
from contextlib import contextmanager

import pytest

import server
from casa_google_signin import NotConnected
from casa_google_signin import service as signin_service
from helpers import OP
from signin_config import CONFIG

T = CONFIG.texts
# What search_emails returns for the one message the Gmail API client finds.
FOUND = {"content_origin": server.CONTENT_ORIGIN, "messages": [{"id": "m1"}], "more": False}


def _search():
    return json.loads(server.search_emails("x"))

_HOLDER = r"""
import fcntl, os, sys
fd = os.open(os.path.join(sys.argv[1], "collect.lock"), os.O_CREAT | os.O_RDWR, 0o600)
fcntl.flock(fd, fcntl.LOCK_EX)
print("held", flush=True)
sys.stdin.readline()
"""


@contextmanager
def lock_held_by_another_process(directory):
    """Yields a `release()`; the lock is held from entry until it is called
    (or the block ends)."""
    child = subprocess.Popen([sys.executable, "-c", _HOLDER, str(directory)],
                             stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert child.stdout.readline().strip() == "held"

    def release():
        if child.poll() is None:
            child.stdin.write("\n")
            child.stdin.flush()
            child.wait(timeout=10)

    try:
        yield release
    finally:
        release()


@pytest.fixture
def stored(server_world):
    """A sign-in of the server's own session on disk; the server has just
    been started and has served no call. Returns the sign-in world."""
    server_world.rest.search_emails.return_value = {"messages": [{"id": "m1"}], "more": False}
    server_world.world.active("rt-1")
    return server_world.world


@pytest.fixture
def short_wait(monkeypatch):
    """A lock held elsewhere is given up on after a moment, not after 20
    seconds."""
    monkeypatch.setattr(signin_service, "RECOVERY_WAIT_S", 0.3)


def _refreshed(world) -> list[str]:
    return [token for token, _client in world.google.refreshes]


def test_a_busy_lock_at_start_up_does_not_leave_the_server_signed_out(server_world, stored):
    """The reproduction: another process holds the lock while this one
    starts, then lets go. The first Gmail call works."""
    with lock_held_by_another_process(stored.dir) as release:
        server._signin.startup()
        release()

    assert _search() == FOUND
    assert server_world.auth.in_service and _refreshed(stored) == ["rt-1"]


def test_start_up_reads_the_settings_and_does_no_sign_in_work(server_world, stored):
    """Casa starts a server just to list its tools: that start must not
    wait on Google, nor on the lock a session's own server holds."""
    files = stored.files()
    with lock_held_by_another_process(stored.dir):
        server._signin.startup()                    # returns while the lock is held elsewhere

    assert _refreshed(stored) == [] and stored.files() == files
    assert not server_world.auth.in_service and server._client is None
    assert server_world.auth.subject_email == OP


def test_start_up_makes_the_data_directory_and_nothing_in_it(server_world):
    world = server_world.world
    assert not world.dir.exists()
    server._signin.startup()
    assert world.dir.is_dir() and world.files() == {}


@pytest.mark.parametrize("setting", [CONFIG.client_id_env, CONFIG.client_secret_env, CONFIG.user_email_env])
def test_start_up_refuses_a_missing_setting(server_world, monkeypatch, setting):
    monkeypatch.delenv(setting)
    with pytest.raises(SystemExit):
        server._signin.startup()


def test_a_call_while_the_lock_stays_held_says_the_plugin_is_starting(server_world, stored, short_wait):
    """Past the bounded wait the call fails, but it does not send the agent
    to sign in again, and the next call after the holder lets go works."""
    with lock_held_by_another_process(stored.dir):
        server._signin.startup()
        with pytest.raises(NotConnected) as refused:
            _search()
    assert str(refused.value) == T.require_busy
    assert "still starting up" in T.require_busy and "setup_gmail" not in T.require_busy
    assert server_world.rest.method_calls == []

    assert _search() == FOUND


def test_a_call_waits_for_the_other_process_to_let_go(server_world, stored):
    """The holder is another process's recovery: a Google answer or two.
    The call that needs the sign-in waits it out instead of failing."""
    with lock_held_by_another_process(stored.dir) as release:
        server._signin.startup()
        threading.Timer(0.3, release).start()
        assert _search() == FOUND


def test_a_refresh_google_could_not_answer_heals_at_the_next_call(server_world, stored):
    stored.google.unreachable("rt-1")
    server._signin.startup()

    with pytest.raises(NotConnected) as refused:
        _search()
    assert str(refused.value) == T.require_kept.format(account=OP)
    assert "authorization link" not in str(refused.value)
    assert stored.raw("active")["refresh_token"] == "rt-1"                  # kept

    stored.google.unreachable("rt-1", down=False)
    assert _search() == FOUND
    assert _refreshed(stored) == ["rt-1", "rt-1"]


def test_a_server_in_service_does_no_sign_in_work_at_a_call(server_world, stored):
    """Once in service a call reads the stored sign-in and nothing more: no
    refresh, no lock, no second Gmail API client."""
    server._signin.startup()
    _search()

    with lock_held_by_another_process(stored.dir), stored.writes() as written:
        _search()
        _search()

    assert _refreshed(stored) == ["rt-1"] and written == []
    assert len(server_world.rest_builds) == 1 and server_world.left == 0


def test_setup_after_a_busy_start_answers_for_the_sign_in_on_disk(server_world, stored):
    with lock_held_by_another_process(stored.dir) as release:
        server._signin.startup()
        release()

    result = json.loads(server.setup_gmail())

    assert result["status"] == "already_connected" and result["account"] == OP
    assert stored.casa.mints == [] and server_world.auth.in_service


def test_setup_makes_no_link_while_another_process_may_be_finishing_a_sign_in(server_world, short_wait):
    """Nothing on disk yet, but another process holds the lock: it may be
    exchanging a code it collected. A link made now could be a second
    sign-in for the user to complete."""
    world = server_world.world
    server._signin.startup()
    with lock_held_by_another_process(world.dir):
        result = json.loads(server.setup_gmail())

    assert result == {"auth_url": None, "status": "retry_later", "instructions": T.setup_check_busy}
    assert world.casa.mints == [] and world.casa.broker.deposits == []
