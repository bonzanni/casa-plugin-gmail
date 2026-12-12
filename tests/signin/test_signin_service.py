"""Which grant a call is served with, decided across the sessions that share
one data directory.

A process in service holds its grant in memory. Any other process can erase
the sign-in or replace it at any moment, and nothing at Google ends an
erased grant, so a wrong decision here does not fail: the call succeeds, on
a sign-in the user erased or on one that is no longer the stored one. Every
test below therefore asserts which refresh token a call was served with, or
that it was refused, and what Google was asked meanwhile; none is satisfied
by a call merely succeeding.

The real `Service`, `GoogleAuth`, `TokenStore` and `CasaCallback` run in the
`signin_world` fixture. Where the order of two sessions' steps matters, the
test states it: `world.interleave(point, run)` runs the other session's
whole operation when this one reaches the named point, and
`world.suspended(operation, at=point)` holds the other session in the middle
of its operation.
"""
import contextlib
import json
import shutil
from pathlib import Path

import pytest
from google.oauth2.credentials import Credentials

from casa_google_signin import erasure
from casa_google_signin import service as service_module
from casa_google_signin.errors import NotConnected, SignInUnreadable
from casa_google_signin.locks import collect_lock, held
from casa_google_signin.records import Owner
from casa_google_signin.service import RECOVERY_WAIT_S, Service, Settle, Settled
from casa_google_signin.testing.example import EXAMPLE_CONFIG
from casa_google_signin.token_store import ACTIVE_NAME, EPOCH_NAME, STAGED_NAME

OP = "operator@example.com"
JO = "jo@example.org"
CLIENT = "client-example"
SCOPES = EXAMPLE_CONFIG.scopes
T = EXAMPLE_CONFIG.texts

# Another session's owner key, by what differs from this one's.
THEIRS = {"address": Owner(JO, CLIENT), "client": Owner(OP, "client-other")}
THEIR_TEXT = {"address": T.other_session_address.format(address=JO, configured=OP),
              "client": T.other_session_client}


@pytest.fixture
def world(signin_world):
    return signin_world


def refreshed(world, since: int = 0) -> list[str]:
    """The refresh tokens Google was asked to refresh, in order, from the
    `since`-th refresh on."""
    return [token for token, _client in world.google.refreshes[since:]]


def asked(world) -> int:
    """How many refreshes Google has been asked for so far."""
    return len(world.google.refreshes)


def lock_is_free(world) -> bool:
    if held(world.dir):
        return False
    with collect_lock(world.dir) as mine:
        return mine


def serving(world, token: str = "rt-old", **record) -> Service:
    """The first session, in service on a stored sign-in of its own."""
    world.active(token, **record)
    service = world.service()
    assert service.check() == "none" and service.in_service
    assert service.auth.active_refresh_token == token
    return service


def erased_once(world) -> None:
    """A data directory that was erased before: the epoch file is there."""
    world.recover()
    assert world.erase()["erasure"] == "complete" and world.raw("epoch") == 1
    world.leaves.clear()


def count_activations(auth) -> list[str]:
    """From now on, the refresh token of every activation of `auth`."""
    seen: list[str] = []
    auth.on_activate = lambda: seen.append(auth.active_refresh_token)
    return seen


# Failures of different kinds, none of them a sign-in file that cannot be
# read: that one alone stops a call instead of becoming an answer.
ANY_FAILURE = [RuntimeError("the spool is gone"), OSError(28, "No space left on device"),
               ValueError("callback query is not a list of pairs")]
KIND_OF_FAILURE = [type(failure).__name__ for failure in ANY_FAILURE]


def fails_from(world, point: str, slot: str, stack, nth: int = 1):
    """From the `nth` time `point` is reached, reading the sign-in file
    `slot` fails, until `stack` closes."""
    return world.interleave(point, lambda: stack.enter_context(world.unreadable(slot)), nth=nth)


# ── The check, step 1: a process that is not in service recovers ─────────────

def test_a_process_not_in_service_brings_the_stored_sign_in_into_service(world):
    world.active("rt-A")
    service = world.service()
    assert not service.in_service
    assert service.check() == "none"                      # the outcome of the recovery it ran
    assert service.in_service and service.auth.active_refresh_token == "rt-A"
    assert world.google.refreshes == [("rt-A", CLIENT)] and world.leaves == []


def test_a_process_not_in_service_with_nothing_stored_stays_out(world):
    service = world.service()
    assert service.check() == "none" and not service.in_service
    assert world.google.refreshes == [] and world.leaves == []
    assert set(world.files()) == {"collect.lock"}


# ── Steps 2 and 3: the epoch is the one it was activated in, the record is the one in service ──

def test_a_process_in_service_on_the_stored_sign_in_is_served_as_it_is(world, monkeypatch):
    service = serving(world)
    activations, before = count_activations(service.auth), asked(world)
    live = service.auth.credentials

    def no_lock(*args, **kwargs):
        raise AssertionError("the check took the sign-in lock")
    monkeypatch.setattr(service_module, "collect_lock", no_lock)
    monkeypatch.setattr(service_module, "recover", no_lock)

    assert service.check() is None
    assert service.in_service and service.auth.credentials is live
    assert refreshed(world, before) == [] and activations == [] and world.leaves == []
    assert world.call() == "rt-old"


def test_a_raised_epoch_takes_the_process_out_of_service(world):
    """An erase that got as far as raising the epoch and no further: the
    record file is still there, and this process is the stored sign-in's
    own. Only the epoch says it was erased."""
    service = serving(world)
    before, files = asked(world), world.files()
    with collect_lock(world.dir):
        world.store.bump_epoch()
    assert world.files()[ACTIVE_NAME] == files[ACTIVE_NAME]

    assert service.check() == "none"
    assert not service.in_service and world.leaves == [service.auth]
    assert service.auth.active_epoch is None and service.auth.credentials is None
    assert refreshed(world, before) == []                 # nothing of the earlier epoch is asked for
    with pytest.raises(NotConnected) as refused:
        world.call()
    assert str(refused.value) == T.require_not_connected


def test_an_unreadable_epoch_fails_the_call_and_keeps_the_activation(world):
    """Unreadable for one call, readable again for the next: the first call
    fails with the read-fault sentence and is served by nothing; the next
    one is served by the same activation, with no new refresh."""
    erased_once(world)
    service = serving(world)
    activations, before = count_activations(service.auth), asked(world)
    live = service.auth.credentials

    with world.unreadable("epoch"):
        with pytest.raises(SignInUnreadable) as fault:
            service.check()
        assert str(fault.value) == T.read_fault
        with pytest.raises(SignInUnreadable):
            world.call()
    assert service.in_service and service.auth.active_epoch == 1
    assert service.auth.credentials is live and world.leaves == []
    assert refreshed(world, before) == [] and lock_is_free(world)

    assert service.check() is None and world.call() == "rt-old"
    assert refreshed(world, before) == [] and activations == [] and world.leaves == []


def test_an_epoch_raised_while_it_could_not_be_read_is_seen_by_the_next_call(world):
    erased_once(world)
    service = serving(world)
    before = asked(world)
    with world.unreadable("epoch"), pytest.raises(SignInUnreadable):
        service.check()
    with collect_lock(world.dir):
        world.store.bump_epoch()
    assert service.check() == "none" and not service.in_service
    assert world.leaves == [service.auth] and refreshed(world, before) == []


def test_the_per_call_read_keeps_service_through_an_active_record_fault(world):
    """The record cannot be read just now, and the epoch, read a moment
    before, is the one in service: the call is served."""
    service = serving(world)
    activations, before = count_activations(service.auth), asked(world)
    with world.unreadable("active"):
        assert service.check() is None
        assert world.call() == "rt-old"
    assert service.in_service and world.leaves == [] and activations == []
    assert refreshed(world, before) == []


# ── Step 4: something else is stored ─────────────────────────────────────────

@pytest.mark.parametrize("how", ["removed", "of-another-epoch"])
def test_a_process_whose_sign_in_is_gone_leaves_service(world, how):
    service = serving(world)
    before = asked(world)
    if how == "removed":
        with collect_lock(world.dir):
            world.store.remove_active()
    else:
        world.active("rt-stray", epoch=7)                 # a record the store does not show
        assert world.store.load_active() is None
    assert service.check() == "none"
    assert not service.in_service and world.leaves == [service.auth]
    assert refreshed(world, before) == []


@pytest.mark.parametrize("differs", ["address", "client"])
@pytest.mark.parametrize("lock", ["free", "busy"])
def test_a_running_session_never_adopts_another_sessions_sign_in(world, differs, lock,
                                                                 monkeypatch):
    """The stored sign-in was replaced by one another session made. This
    process neither takes it over nor goes on serving its own grant over
    it, also while another process holds the sign-in lock: whose the stored
    sign-in is is asked before the lock is tried, because a busy lock lets
    the grant in service serve the call."""
    service = serving(world)
    before = asked(world)
    world.active("rt-theirs", owner=THEIRS[differs])
    files = world.files()
    monkeypatch.setattr(service_module, "RECOVERY_WAIT_S", 0.05)

    with collect_lock(world.dir) if lock == "busy" else contextlib.nullcontext():
        assert service.check() == ("busy" if lock == "busy" else "none")
        assert not service.in_service and world.leaves == [service.auth]
        assert refreshed(world, before) == []             # neither theirs nor the old one
        assert world.files() == files
        with pytest.raises(NotConnected) as refused:
            world.call()
        assert str(refused.value) == THEIR_TEXT[differs]
    assert refreshed(world, before) == [] and world.files() == files
    assert world.leaves == [service.auth] and lock_is_free(world)


def test_a_sign_in_removed_by_a_process_still_under_the_lock_serves_no_call(world, monkeypatch):
    """This process serves a sign-in. Its session completes another, Google
    calls that one dead, and the process that heard so has removed it and
    still holds the lock. That nothing is stored is asked before the lock
    is tried, because a busy lock lets the grant in service serve the call:
    here it would be the grant the removed sign-in had replaced."""
    service = serving(world)
    world.active("rt-new")
    world.google.kill("rt-new")
    other = world.restart()
    monkeypatch.setattr(service_module, "RECOVERY_WAIT_S", 0.05)
    before = asked(world)

    removal = world.suspended(lambda: world.recover(other), at="unlink", after=True).start()
    assert ACTIVE_NAME not in world.files() and not lock_is_free(world)
    with pytest.raises(NotConnected) as refused:
        world.call(service.auth)
    assert str(refused.value) == T.require_busy           # its recovery found the lock held
    assert not service.in_service and world.leaves == [service.auth]
    assert not removal.finished and removal.finish() == "none"

    # Google heard of the removed sign-in once, from the process that
    # removed it, and of the one this process was serving not at all.
    assert refreshed(world, before) == ["rt-new"] and lock_is_free(world)
    with pytest.raises(NotConnected) as refused:
        world.call(service.auth)
    assert str(refused.value) == T.require_not_connected


# ── Step 4a: the lock is tried once ──────────────────────────────────────────

def test_a_busy_lock_leaves_the_old_grant_serving_this_call(world, monkeypatch):
    service = serving(world)
    world.active("rt-new")                                # this session's own replacement
    activations, before = count_activations(service.auth), asked(world)
    waits = []
    real = service_module.collect_lock

    def watched(data_dir, wait=0.0):
        waits.append(wait)
        return real(data_dir, wait)
    monkeypatch.setattr(service_module, "collect_lock", watched)

    with collect_lock(world.dir):
        assert service.check() is None
        assert service.auth.active_refresh_token == "rt-old"
    assert waits == [0.0]                                 # tried once, not waited for
    assert refreshed(world, before) == [] and activations == [] and world.leaves == []

    # The next call finds the lock free and moves over.
    assert service.check() is None and service.auth.active_refresh_token == "rt-new"
    assert refreshed(world, before) == ["rt-new"] and world.leaves == []


# ── Step 4b: under the lock, the epoch and the record again ──────────────────

def test_an_unreadable_epoch_under_the_lock_fails_the_call_and_keeps_the_activation(world):
    erased_once(world)
    service = serving(world)
    world.active("rt-new")
    activations, before = count_activations(service.auth), asked(world)
    with contextlib.ExitStack() as fault:
        with fails_from(world, "lock", "epoch", fault):
            with pytest.raises(SignInUnreadable) as raised:
                service.check()
        assert str(raised.value) == T.read_fault
    assert lock_is_free(world)                            # the fault released the lock
    assert service.in_service and service.auth.active_refresh_token == "rt-old"
    assert service.auth.active_epoch == 1
    assert refreshed(world, before) == [] and activations == [] and world.leaves == []


def test_a_sign_in_removed_before_the_lock_takes_the_process_out_of_service(world):
    """The replacement was this session's, and by the time the lock is held
    another process of the session has removed it as dead."""
    service = serving(world)
    world.active("rt-new")
    world.google.kill("rt-new")
    other = world.restart()
    before = asked(world)
    with world.interleave("lock", lambda: world.recover(other)):
        assert service.check() == "none"
    assert ACTIVE_NAME not in world.files()
    assert not service.in_service and world.leaves == [service.auth] and lock_is_free(world)
    assert refreshed(world, before) == ["rt-new"]         # the other process's one refresh


@pytest.mark.parametrize("differs", ["address", "client"])
def test_a_sign_in_replaced_by_another_sessions_before_the_lock_is_not_adopted(world, differs):
    service = serving(world)
    world.active("rt-new")
    before = asked(world)
    with world.interleave("lock", lambda: world.active("rt-theirs", owner=THEIRS[differs])):
        assert service.check() == "none"
    assert not service.in_service and world.leaves == [service.auth] and lock_is_free(world)
    assert refreshed(world, before) == []


def test_the_sign_in_in_service_stored_again_before_the_lock_is_served_as_it_is(world):
    service = serving(world)
    mine = world.files()[ACTIVE_NAME]
    world.active("rt-new")
    activations, before = count_activations(service.auth), asked(world)

    def put_back():
        with collect_lock(world.dir):
            (world.dir / ACTIVE_NAME).write_bytes(mine)
    with world.interleave("lock", put_back):
        assert service.check() is None
    assert service.in_service and service.auth.active_refresh_token == "rt-old"
    assert refreshed(world, before) == [] and activations == [] and world.leaves == []
    assert lock_is_free(world)


def test_a_record_that_cannot_be_read_under_the_lock_keeps_the_old_grant(world):
    service = serving(world)
    world.active("rt-new")
    activations, before = count_activations(service.auth), asked(world)
    with contextlib.ExitStack() as fault:
        with fails_from(world, "lock", "active", fault):
            assert service.check() is None
    assert service.in_service and service.auth.active_refresh_token == "rt-old"
    assert refreshed(world, before) == [] and activations == [] and world.leaves == []
    assert lock_is_free(world)


# ── Step 4c: the stored sign-in is brought into service under the lock ───────

def test_a_server_moves_to_the_sign_in_that_replaced_its_own(world):
    """Two sign-ins can carry the same mint time: what tells them apart is
    the refresh token."""
    service = serving(world, generation=1800000500.0)
    world.active("rt-new", generation=1800000500.0)
    activations, before = count_activations(service.auth), asked(world)
    seen = []
    with world.interleave("refresh", lambda: seen.append(held(world.dir))):
        assert service.check() is None
    assert seen == [True]                                 # refreshed under the lock, once
    assert service.in_service and service.auth.active_refresh_token == "rt-new"
    assert service.auth.active_epoch == world.store.epoch() == 0
    assert refreshed(world, before) == ["rt-new"] and activations == ["rt-new"]
    assert world.leaves == [] and lock_is_free(world)     # moved in place: it never left
    assert world.call() == "rt-new"


def google_fails(world, how: str, token: str = "rt-new") -> None:
    if how == "out-of-reach":
        world.google.unreachable(token)
    elif how == "refused-client":
        world.google.refused_clients.add(CLIENT)
    else:
        world.google.grants[token].scopes = SCOPES[:-1]   # the refresh asks for more than it has


@pytest.mark.parametrize("how", ["out-of-reach", "refused-client", "missing-permission"])
def test_a_replacement_google_does_not_confirm_leaves_the_old_grant_in_its_epoch(world, how):
    service = serving(world)
    world.active("rt-new")
    google_fails(world, how)
    activations, before, files = count_activations(service.auth), asked(world), world.files()
    assert service.check() is None
    assert service.in_service and service.auth.active_refresh_token == "rt-old"
    assert refreshed(world, before) == ["rt-new"] and activations == [] and world.leaves == []
    assert world.files() == files and lock_is_free(world)     # the replacement is kept


def test_a_replacement_google_calls_dead_is_removed_and_the_process_leaves(world):
    service = serving(world)
    world.active("rt-new")
    world.google.kill("rt-new")
    before = asked(world)
    assert service.check() == "none"
    assert ACTIVE_NAME not in world.files()               # removed by its own session's refresh
    assert not service.in_service and world.leaves == [service.auth]
    assert refreshed(world, before) == ["rt-new"] and lock_is_free(world)
    with pytest.raises(NotConnected) as refused:
        world.call()
    assert str(refused.value) == T.require_not_connected and "rt-old" not in refreshed(world, before)


def test_a_replacement_whose_activation_fails_takes_the_process_out_of_service(world):
    service = serving(world)
    world.active("rt-new")
    files = world.files()

    def failing():
        raise RuntimeError("runtime not rebuilt")
    service.auth.on_activate = failing
    assert service.check() == "none"                      # left by the hook, then a recovery that fails the same way
    assert not service.in_service and world.files() == files and lock_is_free(world)
    with pytest.raises(NotConnected) as refused:
        world.call()
    assert str(refused.value) == T.require_kept.format(account=OP)

    service.auth.on_activate = None
    assert world.call() == "rt-new"


def test_a_read_fault_while_taking_over_fails_the_call_and_keeps_the_activation(world):
    service = serving(world)
    world.active("rt-new")
    activations, before = count_activations(service.auth), asked(world)
    with contextlib.ExitStack() as fault:
        # The check's own two reads of the record went well; the third is
        # the takeover's.
        with fails_from(world, "active", "active", fault, nth=3):
            with pytest.raises(SignInUnreadable):
                service.check()
    assert service.in_service and service.auth.active_refresh_token == "rt-old"
    assert refreshed(world, before) == [] and activations == [] and world.leaves == []
    assert lock_is_free(world)


def test_a_record_that_cannot_be_read_after_a_failed_takeover_keeps_the_old_grant(world):
    """Google could not confirm the replacement, and the read that would
    say whether it is still stored fails: the epoch was confirmed under this
    lock, so the old grant serves."""
    service = serving(world)
    world.active("rt-new")
    world.google.unreachable("rt-new")
    activations, before = count_activations(service.auth), asked(world)
    with contextlib.ExitStack() as fault:
        with fails_from(world, "active", "active", fault, nth=4):
            assert service.check() is None
    assert service.in_service and service.auth.active_refresh_token == "rt-old"
    assert refreshed(world, before) == ["rt-new"] and activations == [] and world.leaves == []
    assert lock_is_free(world)


# ── Step 6: the recovery ─────────────────────────────────────────────────────

def test_the_recovery_waits_for_the_lock_and_answers_busy(world, monkeypatch):
    world.active("rt-A")
    service = world.service()
    waits = []
    real = service_module.recover

    def watched(auth, cb, wait=0.0):
        waits.append(wait)
        return real(auth, cb, wait=0.05)
    monkeypatch.setattr(service_module, "recover", watched)
    with collect_lock(world.dir):
        assert service.check() == "busy"
    assert waits == [RECOVERY_WAIT_S] and RECOVERY_WAIT_S == 20.0
    assert not service.in_service and world.google.refreshes == []


@pytest.mark.parametrize("failure", ANY_FAILURE, ids=KIND_OF_FAILURE)
def test_a_recovery_that_fails_answers_error(world, monkeypatch, capsys, failure):
    """Whatever kind of error it is, short of a sign-in file that cannot be
    read: a write that failed, a result Casa handed over malformed. The
    call gets the outcome, never the exception."""
    world.active("rt-A")
    service = world.service()

    def broken(auth, cb, wait=0.0):
        raise failure
    monkeypatch.setattr(service_module, "recover", broken)
    assert service.check() == "error" and not service.in_service
    assert str(failure) in capsys.readouterr().err


def test_a_stage_the_recovery_cannot_finish_answers_error(world):
    world.stage("rt-staged", account=JO)                  # to be dropped, which needs the ack

    def broken(flow):
        raise RuntimeError("casa is away")
    with world.patched(world.cb, "ack", broken):
        assert world.service().check() == "error"


@pytest.mark.parametrize("slot", ["active", "staged", "epoch"])
def test_a_file_the_recovery_cannot_read_stops_the_call(world, slot):
    world.active("rt-A")
    service = world.service()
    with world.unreadable(slot), pytest.raises(SignInUnreadable) as fault:
        service.check()
    assert str(fault.value) == T.read_fault
    # The recovery takes the stored sign-in first and the stage after it:
    # only a fault on the stage comes after the sign-in is in service.
    assert service.in_service == (slot == "staged")
    assert refreshed(world) == (["rt-A"] if slot == "staged" else [])


# ── After a full erase, no grant from before it is served ────────────────────

def test_an_erase_then_a_same_owner_sign_in_moves_the_process_to_the_new_one(world):
    """Erased, then signed in again by the same session elsewhere, while
    this process still holds the grant from before. The record that is
    stored now is this session's own, so only the epoch tells it apart."""
    service = serving(world)
    other = world.restart()
    assert world.erase(auth=other)["erasure"] == "complete"
    assert world.connect("rt-new")["promoted"]
    before = asked(world)

    assert service.check() == "none"                      # left, then recovered: not taken over in place
    assert world.leaves == [other, service.auth]
    assert service.in_service and service.auth.active_refresh_token == "rt-new"
    assert service.auth.active_epoch == 1
    assert world.call(service.auth) == "rt-new"
    assert "rt-old" not in refreshed(world, before)


@pytest.mark.parametrize("meanwhile", ["lock_busy", "retryable", "config_error"])
def test_an_erase_then_same_owner_sign_in_leaves_at_the_next_check(world, meanwhile, monkeypatch):
    """The same, when the new sign-in cannot be brought into service right
    now: the process is then out of service, not back on the old grant."""
    service = serving(world)
    other = world.restart()
    assert world.erase(auth=other)["erasure"] == "complete"
    assert world.connect("rt-new")["promoted"]
    before = asked(world)
    monkeypatch.setattr(service_module, "RECOVERY_WAIT_S", 0.05)

    with contextlib.ExitStack() as still:
        if meanwhile == "lock_busy":
            still.enter_context(collect_lock(world.dir))  # the new sign-in's collect is not done yet
        elif meanwhile == "retryable":
            world.google.unreachable("rt-new")
        else:
            world.google.refused_clients.add(CLIENT)
        outcome = service.check()
        assert outcome == ("busy" if meanwhile == "lock_busy" else "none")
        assert not service.in_service and world.leaves == [other, service.auth]
        with pytest.raises(NotConnected):
            world.call(service.auth)
    assert "rt-old" not in refreshed(world, before)       # no call to Google with the erased grant


def test_an_erase_then_a_record_that_cannot_be_read_does_not_serve_the_old_grant(world):
    """A record that cannot be read keeps a process in service only because
    the epoch was read first. After an erase the epoch has moved, so the
    fault on the record is never reached."""
    service = serving(world)
    other = world.restart()
    assert world.erase(auth=other)["erasure"] == "complete"
    assert world.connect("rt-new")["promoted"]
    before = asked(world)
    with world.unreadable("active"), pytest.raises(SignInUnreadable):
        world.call(service.auth)                          # the recovery stops on the fault
    assert not service.in_service and world.leaves == [other, service.auth]
    assert refreshed(world, before) == []


@pytest.mark.parametrize("then", ["nothing-is-stored", "a-new-sign-in-google-cannot-confirm"])
def test_an_erase_between_the_unlocked_read_and_the_lock_leaves_service(world, then):
    """This process reads: its epoch, and a replacement of its own session.
    Before it holds the lock, the other process erases everything. Neither
    grant from before the erase may serve the call."""
    service = serving(world)
    other = world.restart()
    assert world.connect("rt-new")["promoted"]
    before = asked(world)

    def the_erase():
        assert world.erase(auth=other)["erasure"] == "complete"
        if then != "nothing-is-stored":
            assert world.connect("rt-newest")["promoted"]
            world.google.unreachable("rt-newest")
    with world.interleave("lock", the_erase):
        assert service.check() == "none"

    assert not service.in_service and world.leaves == [other, service.auth]
    assert lock_is_free(world)
    with pytest.raises(NotConnected) as refused:
        world.call(service.auth)
    assert str(refused.value) == (T.require_not_connected if then == "nothing-is-stored"
                                  else T.require_kept.format(account=OP))
    later = refreshed(world, before)
    assert "rt-old" not in later and "rt-new" not in later


def test_an_erase_still_running_when_the_lock_is_tried_is_caught_at_the_next_call(world):
    """The erase begins after this call read the epoch and holds the lock
    when this call tries it. This call is already under way and is served
    as it was; the next one is not."""
    service = serving(world)
    other = world.restart()
    assert world.connect("rt-new")["promoted"]
    before = asked(world)

    erase = world.suspended(lambda: world.erase(auth=other), at="unlink")
    with world.interleave("lock", erase.start):
        assert service.check() is None
    # The erase is in the middle: epoch raised, lock held, files still there.
    assert not erase.finished and world.raw("epoch") == 1 and ACTIVE_NAME in world.files()
    assert service.in_service and service.auth.active_refresh_token == "rt-old"
    assert world.leaves == [other]
    assert erase.finish()["erasure"] == "complete"

    assert service.check() == "none"
    assert not service.in_service and world.leaves == [other, service.auth]
    with pytest.raises(NotConnected) as refused:
        world.call(service.auth)
    assert str(refused.value) == T.require_not_connected
    assert refreshed(world, before) == []


def test_an_unreadable_epoch_after_an_erase_serves_nothing(world):
    """The erase completes, and the next call cannot read the epoch. Served
    from memory, that call would use the erased grant."""
    service = serving(world)
    other = world.restart()
    assert world.erase(auth=other)["erasure"] == "complete"
    before = asked(world)

    with world.unreadable("epoch"), pytest.raises(SignInUnreadable) as fault:
        world.call(service.auth)
    assert str(fault.value) == T.read_fault
    assert refreshed(world, before) == []

    with pytest.raises(NotConnected) as refused:          # readable again: left, nothing to recover
        world.call(service.auth)
    assert str(refused.value) == T.require_not_connected
    assert not service.in_service and world.leaves == [other, service.auth]
    assert refreshed(world, before) == []


def test_a_grant_adopted_across_an_erase_leaves_at_the_next_check(world):
    """A grant that lacks a permission lets a call in progress adopt a newer
    stored sign-in without the lock. If that sign-in was made after an
    erase, the process keeps the epoch it was in service in, so the next
    check sees the erase, leaves, and comes back through a recovery."""
    world.active("rt-partial", scopes=SCOPES[:-1])
    service = world.service()
    assert service.check() == "none" and service.auth.active_epoch == 0
    other = world.restart()
    assert world.erase(auth=other)["erasure"] == "complete"
    assert world.connect("rt-new")["promoted"]

    access, _scopes = service.auth.google_grant()         # a call that was already past its check
    assert world.google.behind(access) == "rt-new" and service.auth.active_epoch == 0

    activations = count_activations(service.auth)
    assert service.check() == "none"
    assert world.leaves == [other, service.auth] and activations == ["rt-new"]
    assert service.in_service and service.auth.active_epoch == 1
    assert world.call(service.auth) == "rt-new"
    assert refreshed(world).count("rt-partial") == 1      # its first activation, before the erase


def test_a_pre_erase_record_left_by_a_failed_delete_is_never_served(world):
    """The erase raised the epoch and could not delete the record. The file
    is there, readable and this session's; it is not a sign-in any more,
    for the process that was serving it or for a new one."""
    service = serving(world)
    other = world.restart()
    remove = erasure._remove

    def refuse_the_sign_in(path):
        if path.name == ACTIVE_NAME:
            raise PermissionError(13, "Permission denied")
        remove(path)
    with world.patched(erasure, "_remove", refuse_the_sign_in):
        assert world.erase(auth=other)["erasure"] == "incomplete"
    assert ACTIVE_NAME in world.files()
    before = asked(world)

    for session in (service.auth, world.restart()):
        with pytest.raises(NotConnected) as refused:
            world.call(session)
        assert str(refused.value) == T.require_not_connected
        assert world.service(session).collect()["promoted"] is False
        assert not world.service(session).in_service
    assert refreshed(world, before) == []


@pytest.mark.parametrize("broken", ["no-owner", "an-earlier-format", "no-epoch"])
def test_a_record_not_in_the_current_format_serves_no_call(world, broken):
    """A file with one key missing or of an earlier format is no sign-in:
    a process in service on what was stored before leaves, a fresh one is
    not connected, and Google is asked about neither."""
    service = serving(world)
    world.active("rt-new")
    raw = world.raw("active")
    if broken == "no-owner":
        del raw["owner"]
    elif broken == "an-earlier-format":
        raw["v"] = raw["v"] - 1
    else:
        del raw["epoch"]
    (world.dir / ACTIVE_NAME).write_text(json.dumps(raw))
    before, files = asked(world), world.files()

    for session in (service.auth, world.restart()):
        assert world.service(session).stored() is None
        with pytest.raises(NotConnected) as refused:
            world.call(session)
        assert str(refused.value) == T.require_not_connected
        assert not world.service(session).in_service
    assert world.leaves == [service.auth]
    assert refreshed(world, before) == [] and world.files() == files


def test_a_replacement_stored_in_other_letter_case_is_adopted_in_place(world):
    """A stored address is compared stripped and lower-cased: a record of
    this session written in another letter case is this session's."""
    service = serving(world)
    world.active("rt-new", account="Operator@Example.COM", owner=Owner("Operator@Example.COM", CLIENT))
    assert world.raw("active")["owner"]["address"] == "Operator@Example.COM"
    assert service.check() is None
    assert service.in_service and service.auth.active_refresh_token == "rt-new"
    assert world.leaves == [] and service.other_session(service.stored()) is None


# ── The gate before every product tool ───────────────────────────────────────

def refusal(service) -> str:
    with pytest.raises(NotConnected) as refused:
        service.require()
    return str(refused.value)


def test_the_gate_lets_a_call_through_when_the_process_is_in_service(world):
    service = serving(world)
    assert service.require() is None


def test_the_gate_brings_a_stored_sign_in_into_service_first(world):
    world.active("rt-A")
    assert world.service().require() is None
    assert world.call() == "rt-A" and world.google.refreshes == [("rt-A", CLIENT)]


@pytest.mark.parametrize("differs", ["address", "client"])
def test_another_sessions_sign_in_is_named(world, differs, monkeypatch):
    """The stored sign-in is another session's. The gate says so, naming the
    other address when that is what differs, also while the lock is busy:
    the sentence that tells the user what to do comes before every other."""
    world.active("rt-theirs", owner=THEIRS[differs])
    service, files = world.service(), world.files()
    assert service.stored().refresh_token == "rt-theirs"          # shown whatever address it names
    assert service.other_session(service.stored()) == THEIR_TEXT[differs]

    assert refusal(service) == THEIR_TEXT[differs]
    monkeypatch.setattr(service_module, "RECOVERY_WAIT_S", 0.05)
    with collect_lock(world.dir):
        assert refusal(service) == THEIR_TEXT[differs]
    assert world.google.refreshes == [] and world.files() == files
    assert not service.in_service


def test_the_gate_says_busy_when_the_recovery_found_the_lock_held(world, monkeypatch):
    world.active("rt-A")
    world.stage("rt-staged")                              # what a later sentence would be about
    monkeypatch.setattr(service_module, "RECOVERY_WAIT_S", 0.05)
    with collect_lock(world.dir):
        assert refusal(world.service()) == T.require_busy
    assert world.google.refreshes == []


def test_the_gate_says_the_check_failed_when_the_recovery_did(world, monkeypatch):
    world.active("rt-A")

    def broken(auth, cb, wait=0.0):
        raise RuntimeError("the spool is gone")
    monkeypatch.setattr(service_module, "recover", broken)
    assert refusal(world.service()) == T.require_error


def test_the_gate_says_a_finished_sign_in_is_waiting(world):
    """Also when an earlier sign-in of this session is stored and Google
    does not confirm it: the waiting one may be its replacement."""
    world.active("rt-A")
    world.google.unreachable("rt-A")
    world.stage("rt-staged")
    world.google.identity_down = True
    service = world.service()
    assert refusal(service) == T.require_waiting
    assert service.sign_in_waiting() and STAGED_NAME in world.files()


def test_the_gate_says_the_stored_sign_in_is_kept_when_google_did_not_confirm_it(world):
    world.active("rt-A")
    world.google.unreachable("rt-A")
    files = world.files()
    assert refusal(world.service()) == T.require_kept.format(account=OP)
    assert world.files() == files


def test_the_gate_says_not_connected_when_nothing_is_stored(world):
    assert refusal(world.service()) == T.require_not_connected


@pytest.mark.parametrize("point, slot, nth", [("active", "active", 1), ("active", "active", 2),
                                              ("staged", "staged", 2)],
                         ids=["in-the-check", "reading-what-is-stored", "reading-what-is-waiting"])
def test_a_file_the_gate_cannot_read_stops_the_call(world, point, slot, nth):
    """Wherever the fault falls: in the check's recovery, in the gate's own
    read of the stored sign-in, or in its read of the stage."""
    service = world.service()
    with contextlib.ExitStack() as fault:
        with fails_from(world, point, slot, fault, nth=nth):
            with pytest.raises(SignInUnreadable) as raised:
                service.require()
    assert str(raised.value) == T.read_fault


# ── What is stored, whose it is, what is waiting ─────────────────────────────

def test_stored_is_the_current_sign_in_whatever_address_it_names(world):
    service = world.service()
    assert service.stored() is None and service.other_session(None) is None
    mine = world.active("rt-mine")
    assert service.stored() == mine and service.other_session(mine) is None
    theirs = world.active("rt-theirs", owner=Owner(JO, CLIENT))
    assert service.stored() == theirs and service.stored().account == JO
    with collect_lock(world.dir):
        world.store.bump_epoch()
    assert service.stored() is None                       # of an earlier epoch: not shown


def test_the_other_session_sentence_names_what_differs(world):
    service = world.service()
    assert service.other_session(world.active("rt-1", owner=THEIRS["address"])) == (
        "A Example sign-in for jo@example.org was left as it is: it belongs to a session "
        "configured for that address, and this one is configured for operator@example.com. "
        "If EXAMPLE_USER_EMAIL changed after this session started, start a new session; "
        "otherwise sign in again to replace it.")
    assert service.other_session(world.active("rt-2", owner=THEIRS["client"])) == (
        "A Example sign-in was left as it is: it was made with a different EXAMPLE_CLIENT_ID "
        "than this session's. If EXAMPLE_CLIENT_ID changed after this session started, start a "
        "new session; otherwise sign in again to replace it.")
    # Both differ: the address is what the user recognises.
    assert service.other_session(world.active("rt-3", owner=Owner(JO, "client-other"))) == \
        THEIR_TEXT["address"]


def test_a_sign_in_is_waiting_only_while_this_sessions_stage_is_unsettled(world):
    service = world.service()
    assert service.sign_in_waiting() is False             # nothing staged
    flow = world.stage("rt-staged")
    assert service.sign_in_waiting() is True              # staged, nothing stored
    world.active("rt-A")
    assert service.sign_in_waiting() is True              # staged, another sign-in stored
    world.active("rt-staged", flow=flow)
    assert service.sign_in_waiting() is False             # the stage is the stored sign-in: settled
    their_session = world.configure(JO)
    world.stage("rt-theirs")
    assert service.sign_in_waiting() is False             # another session's stage
    assert world.service(their_session).sign_in_waiting() is True


# ── Settle: is the record still the stored one, under the lock ───────────────

def test_settle_brings_the_record_it_confirmed_into_service(world):
    world.active("rt-A")
    service = world.service()
    cred = service.stored()
    under_lock = []
    with world.writes() as written, world.interleave("active", lambda: under_lock.append(held(world.dir))):
        settled = service.settle(cred, live=True)
    assert settled == Settled(Settle.OK, cred) and under_lock == [True]
    assert service.in_service and service.auth.active_refresh_token == "rt-A"
    assert service.auth.active_epoch == 0
    assert world.google.refreshes == [] and written == [] and lock_is_free(world)
    assert world.call() == "rt-A"


def test_settle_leaves_a_process_already_in_service_on_the_record_alone(world):
    service = serving(world)
    activations, live = count_activations(service.auth), service.auth.credentials
    assert service.settle(service.stored(), live=True).result is Settle.OK
    assert activations == [] and service.auth.credentials is live


def test_settle_only_compares_when_the_record_is_not_known_to_work(world):
    world.active("rt-A")
    service = world.service()
    assert service.settle(service.stored(), live=False) == Settled(Settle.OK, service.stored())
    assert not service.in_service


def test_settle_moves_a_process_serving_another_grant_with_the_same_mint_time(world):
    """In service means on this record: two sign-ins can share a mint time."""
    service = serving(world, generation=1800000500.0)
    world.active("rt-new", generation=1800000500.0)
    assert service.settle(service.stored(), live=True).result is Settle.OK
    assert service.in_service and service.auth.active_refresh_token == "rt-new"


def test_settle_moves_a_process_serving_the_same_grant_with_other_scopes(world):
    """In service on this record means with its scopes too: the same
    refresh token can be stored again under the same mint time with more
    granted, and a process left on the fewer would refuse what the record
    allows."""
    service = serving(world, "rt-A", scopes=SCOPES[:-1], generation=1800000500.0)
    now = world.active("rt-A", generation=1800000500.0)
    assert now.scopes == SCOPES and service.auth.active_scopes == SCOPES[:-1]
    activations = count_activations(service.auth)
    assert service.settle(now, live=True) == Settled(Settle.OK, now)
    assert activations == ["rt-A"] and service.in_service
    assert service.auth.active_scopes == SCOPES
    _access, granted = service.auth.google_grant()
    assert granted == SCOPES


def test_settle_answers_busy_after_waiting_for_the_lock(world, monkeypatch):
    world.active("rt-A")
    service = world.service()
    cred = service.stored()
    waits = []
    real = service_module.collect_lock

    def watched(data_dir, wait=0.0):
        waits.append(wait)
        return real(data_dir, 0.05)
    monkeypatch.setattr(service_module, "collect_lock", watched)
    with collect_lock(world.dir):
        assert service.settle(cred, live=True) == Settled(Settle.BUSY)
    assert waits == [RECOVERY_WAIT_S] and not service.in_service


@pytest.mark.parametrize("meanwhile", ["erased", "replaced", "removed"])
def test_settle_answers_changed_when_the_record_is_no_longer_the_stored_one(world, meanwhile):
    """Read without the lock, then changed by another process: nothing of
    the earlier read is brought into service."""
    world.active("rt-A")
    service = world.service()
    cred = service.stored()
    other = world.restart()
    if meanwhile == "erased":
        assert world.erase(auth=other)["erasure"] == "complete"
    elif meanwhile == "replaced":
        assert world.connect("rt-B")["promoted"]
    else:
        with collect_lock(world.dir):
            world.store.remove_active()
    now, before = service.stored(), asked(world)

    assert service.settle(cred, live=True) == Settled(Settle.CHANGED, now)
    assert (now is None) == (meanwhile != "replaced")
    assert not service.in_service and refreshed(world, before) == [] and lock_is_free(world)


def test_settle_answers_changed_when_only_the_scopes_changed(world):
    """The same refresh token under a new flow and with more scopes is
    another sign-in: what was decided about the earlier record is void."""
    world.active("rt-A", scopes=SCOPES[:-1])
    service = world.service()
    cred = service.stored()
    world.active("rt-A", scopes=SCOPES)
    now = service.stored()
    assert now.refresh_token == cred.refresh_token and now != cred
    assert service.settle(cred, live=True) == Settled(Settle.CHANGED, now)
    assert not service.in_service


@pytest.mark.parametrize("key", ["refresh_token", "flow", "generation", "account", "scopes",
                                 "epoch", "owner-address", "owner-address-letter-case",
                                 "owner-client", "committed_ts"])
def test_settle_compares_every_stored_key(world, key):
    """One key differs and nothing else, the refresh token and the owner's
    address among them: a probe that answered for another token, or a
    record of another address, says nothing about the stored one. An
    address is stored as it was written, so its letter case alone is a
    difference too."""
    import dataclasses
    world.active("rt-A")
    service = world.service()
    stored = service.stored()
    activations, before = count_activations(service.auth), asked(world)
    other = {"refresh_token": "rt-other", "flow": "0" * 64, "generation": stored.generation + 1,
             "account": JO, "scopes": SCOPES[:-1], "epoch": 9,
             "owner-address": Owner(JO, CLIENT),
             "owner-address-letter-case": Owner("Operator@Example.COM", CLIENT),
             "owner-client": Owner(OP, "client-other"),
             "committed_ts": stored.committed_ts + 1}[key]
    earlier = dataclasses.replace(stored, **{key.split("-")[0]: other})
    assert service.settle(earlier, live=True) == Settled(Settle.CHANGED, stored)
    assert not service.in_service and activations == [] and refreshed(world, before) == []


@pytest.mark.parametrize("failure", ANY_FAILURE, ids=KIND_OF_FAILURE)
def test_settle_answers_error_when_the_record_cannot_be_brought_into_service(world, failure):
    """A plugin's own hook can fail with any kind of error."""
    world.active("rt-A")
    service, files = world.service(), world.files()

    def failing():
        raise failure
    service.auth.on_activate = failing
    settled = service.settle(service.stored(), live=True)
    assert settled.result is Settle.ERROR
    assert settled.detail == f"the on_activate hook raised {type(failure).__name__}"
    assert not service.in_service and world.files() == files and lock_is_free(world)


def test_settle_keeps_the_text_of_a_failure_of_the_librarys_own_activation(world, monkeypatch):
    """Only what comes out of the plugin's hook is reduced to its type: a
    failure of the activation itself says what it is."""
    world.active("rt-A")
    service = world.service()

    def credentials_for(*args):
        raise RuntimeError("the credentials could not be built")
    monkeypatch.setattr(service.auth, "credentials_for", credentials_for)
    settled = service.settle(service.stored(), live=True)
    assert settled.result is Settle.ERROR and settled.detail == "the credentials could not be built"
    assert not service.in_service


@pytest.mark.parametrize("differs", ["address", "client"])
def test_settle_never_brings_another_sessions_sign_in_into_service(world, differs):
    world.active("rt-theirs", owner=THEIRS[differs])
    service = world.service()
    settled = service.settle(service.stored(), live=True)
    assert settled.result is Settle.ERROR and settled.detail == THEIR_TEXT[differs]
    assert not service.in_service and service.auth.credentials is None
    assert world.google.refreshes == []


@pytest.mark.parametrize("slot", ["active", "epoch"])
def test_a_file_settle_cannot_read_stops_it(world, slot):
    world.active("rt-A")
    service = world.service()
    cred = service.stored()
    with world.unreadable(slot), pytest.raises(SignInUnreadable) as fault:
        service.settle(cred, live=True)
    assert str(fault.value) == T.read_fault
    assert not service.in_service and lock_is_free(world)


# ── The probe: one question to Google, nothing changed ───────────────────────

def probe_case(world, case: str):
    """Make Google answer the stored sign-in "rt-A" that way; returns the
    kind the probe must report."""
    if case == "live":
        return None
    if case == "dead":
        world.google.kill("rt-A")
        return "terminal"
    if case == "out-of-reach":
        world.google.unreachable("rt-A")
        return "retryable"
    if case == "refused-client":
        world.google.refused_clients.add(CLIENT)
        return "configuration"
    if case == "missing-permission":
        world.google.grants["rt-A"].scopes = SCOPES[:-1]
        return "scope"
    raise AssertionError(case)


@pytest.mark.parametrize("case", ["live", "dead", "out-of-reach", "refused-client",
                                  "missing-permission"])
def test_the_probe_reports_what_google_answered(world, case):
    world.active("rt-A")
    service = world.service()
    cred = service.stored()
    kind = probe_case(world, case)
    files = world.files()

    free = []
    with world.writes() as written, world.interleave("refresh", lambda: free.append(lock_is_free(world))):
        answer = service.probe(cred)

    assert free == [True]                                 # Google was asked without the lock
    assert world.google.refreshes == [("rt-A", CLIENT)]   # once
    # The kind, and what the token endpoint answered as the sentences say it.
    detail = {"dead": "the token endpoint answered 400: invalid_grant — Bad Request",
              "out-of-reach": "no answer from the token endpoint "
                              "(Google's token endpoint could not be reached)",
              "refused-client": "the token endpoint answered 401: invalid_client — Unauthorized",
              "missing-permission": "the token endpoint answered 400: invalid_scope — Bad Request"}
    assert answer == (None if kind is None else (kind, detail[case]))
    # It decides nothing: no file written or removed (a dead sign-in is
    # removed by a recovery, not here), nothing brought into service.
    assert written == [] and world.files() == files and not service.in_service


# What the token endpoint answered the probe's refresh, and the kind the
# probe must report: the class of that answer, read from its status and its
# body. Only Google's own exact word for the grant, in a refusal, is "dead".
GRANT_REFUSED = {"error": "invalid_grant", "error_description": "Bad Request"}
PROBE_ANSWERS = [
    ("the-grant-refused", (400, GRANT_REFUSED), "terminal"),
    ("the-token-refused", (401, {"error": "invalid_token"}), "terminal"),
    ("a-code-that-only-resembles-it", (400, {"error": " Invalid_Grant "}), "configuration"),
    ("the-client-refused", (401, {"error": "invalid_client"}), "configuration"),
    ("another-refusal", (400, {"error": "unauthorized_client"}), "configuration"),
    ("a-scope-refused", (400, {"error": "invalid_scope"}), "scope"),
    ("a-refusal-that-names-no-code", (400, {"error_description": "Bad Request"}), "retryable"),
    ("a-refusal-that-is-not-an-object", (400, b"invalid_grant: Bad Request"), "retryable"),
    ("a-failing-endpoint-naming-the-grant", (502, GRANT_REFUSED), "retryable"),
    ("a-busy-endpoint-naming-the-grant", (429, GRANT_REFUSED), "retryable"),
    ("a-redirect-naming-the-grant", (302, GRANT_REFUSED), "retryable"),
    ("no-answer", None, "retryable"),
    ("an-answer-without-a-token", (200, {"access_token": " ", "expires_in": 3600}), "retryable"),
    ("a-token", (200, {"access_token": "at-probe", "expires_in": 3600}), None),
]


@pytest.mark.parametrize("answer, kind", [row[1:] for row in PROBE_ANSWERS],
                         ids=[row[0] for row in PROBE_ANSWERS])
def test_the_probe_reports_the_class_of_the_token_endpoints_answer(world, refresh_answered,
                                                                  answer, kind):
    """The probe tells setup "dead" for nothing but a refusal that names the
    grant: a link handed over on any other answer is a second sign-in over
    one that works."""
    world.active("rt-A")
    service = world.service()
    files = world.files()
    posted = refresh_answered(answer)

    with world.writes() as written:
        result = service.probe(service.stored())

    assert (result is None) if kind is None else (result[0] == kind and result[1])
    assert posted and {form["refresh_token"] for form in posted} == {"rt-A"}
    assert world.google.refreshes == []                   # answered here, not by the stand-in
    assert written == [] and world.files() == files and not service.in_service


def test_a_probe_failure_that_cannot_be_classified_is_retryable(world):
    world.active("rt-A")
    service = world.service()

    def odd(refresh_token, scopes=()):
        raise KeyError("an answer nobody expected")
    with world.patched(service.auth, "probe_refresh", odd):
        kind, detail = service.probe(service.stored())
    assert kind == "retryable" and "an answer nobody expected" in detail


def test_the_probe_changes_nothing_in_a_process_in_service(world):
    service = serving(world)
    live, access = service.auth.credentials, service.auth.credentials.token
    world.google.kill("rt-old")
    assert service.probe(service.stored())[0] == "terminal"
    assert service.in_service and service.auth.credentials is live and live.token == access
    assert ACTIVE_NAME in world.files()


@pytest.mark.parametrize("differs", ["address", "client"])
def test_the_probe_never_refreshes_another_sessions_sign_in(world, differs):
    world.active("rt-theirs", owner=THEIRS[differs])
    service, files = world.service(), world.files()
    assert service.probe(service.stored()) == ("other_session", THEIR_TEXT[differs])
    assert world.google.refreshes == [] and world.files() == files


def test_a_probe_that_read_before_an_erase_puts_nothing_into_service(world):
    """The record is read, the erase completes, and only then does the
    probe's refresh go out. Google still honours the erased grant, so the
    probe says it works; settle, under the lock, sees it is gone."""
    world.active("rt-A")
    service = world.service()
    cred = service.stored()
    other = world.restart()
    with world.interleave("refresh", lambda: world.erase(auth=other)) as erase:
        assert service.probe(cred) is None
    assert erase.result["erasure"] == "complete"

    with world.writes() as written:
        assert service.settle(cred, live=True) == Settled(Settle.CHANGED, None)
    assert not service.in_service and written == []
    assert set(world.files()) == {"collect.lock", EPOCH_NAME}
    assert refreshed(world) == ["rt-A"]                   # the probe's one refresh, serving nothing


# ── Leaving service, the collect, the erase ──────────────────────────────────

def test_leave_takes_the_grant_out_first_then_runs_the_plugins_hook(world):
    world.active("rt-A")
    seen = []
    service = Service(world.auth, world.cb)
    service.on_leave = lambda: seen.append(world.auth.in_service)
    assert service.check() == "none" and service.in_service
    files = world.files()
    service.leave()
    assert seen == [False] and not service.in_service and world.auth.credentials is None
    assert world.files() == files                         # nothing on disk changes


def test_leave_without_a_hook_only_takes_the_grant_out(world):
    world.active("rt-A")
    service = Service(world.auth, world.cb)
    service.check()
    service.leave()
    assert not service.in_service


def test_leave_logs_a_hook_that_fails_and_returns(world, capsys):
    """What leaves service goes on with its own work afterwards (a
    recovery, an erase): a plugin's hook that raises must not end it. The
    line names the exception's type only: its text is whatever the plugin
    put there, here the refresh token it kept."""
    world.active("rt-secret-value")

    def failing():
        raise KeyError("rt-secret-value")
    service = Service(world.auth, world.cb, on_leave=failing)
    assert service.check() == "none" and service.in_service
    capsys.readouterr()
    assert service.leave() is None
    assert not service.in_service and world.auth.credentials is None
    logged = capsys.readouterr().err
    assert logged == (
        f"{EXAMPLE_CONFIG.log_prefix}: the on_leave hook failed (KeyError); "
        "the process is out of service all the same.\n")
    assert "rt-secret-value" not in logged


@pytest.mark.parametrize("stop", [KeyboardInterrupt, SystemExit])
def test_leave_does_not_hold_back_a_stop_of_the_process(world, stop):
    world.active("rt-A")

    def stopping():
        raise stop()
    service = Service(world.auth, world.cb, on_leave=stopping)
    assert service.check() == "none"
    with pytest.raises(stop):
        service.leave()
    assert not service.in_service                         # the grant was out before the hook ran


def test_the_collect_recovers_first_then_collects(world):
    """A process that was not in service: the stored sign-in comes into
    service, then the waiting link is collected and replaces it."""
    world.active("rt-A")
    world.attempt("rt-B")
    service = world.service()
    answer = service.collect()
    assert answer == {"status": "ok", "messages": [T.connected.format(account=OP)], "promoted": True}
    assert refreshed(world)[0] == "rt-A"                  # the recovery came first
    assert service.in_service and service.auth.active_refresh_token == "rt-B"


def test_the_collect_checks_the_epoch_before_it_collects(world):
    """A process still holding a grant from before an erase collects a
    sign-in made after it: it leaves first, and ends in service on the new
    one only."""
    service = serving(world)
    other = world.restart()
    assert world.erase(auth=other)["erasure"] == "complete"
    world.attempt("rt-new", owner=service.auth.owner)
    before = asked(world)
    assert service.collect()["promoted"] is True
    assert world.leaves == [other, service.auth]
    assert service.auth.active_refresh_token == "rt-new" and service.auth.active_epoch == 1
    assert "rt-old" not in refreshed(world, before)


def test_the_collect_stops_on_a_file_it_cannot_read(world):
    world.active("rt-A")
    with world.unreadable("active"), pytest.raises(SignInUnreadable):
        world.service().collect()


def test_the_collect_answers_busy_while_another_process_holds_the_lock(world, monkeypatch):
    world.active("rt-A")
    monkeypatch.setattr(service_module, "RECOVERY_WAIT_S", 0.05)
    with collect_lock(world.dir):
        assert world.service().collect() == {"status": "busy", "messages": [], "promoted": False}


def test_the_full_erase_takes_the_erasing_process_out_through_its_service(world):
    service = serving(world)
    assert erasure.erase(service, keep_sign_in=True)["erasure"] == "complete"
    assert service.in_service and world.leaves == []      # the data-only erase leaves it serving
    assert erasure.erase(service, keep_sign_in=False)["erasure"] == "complete"
    assert not service.in_service and world.leaves == [service.auth]


# ── A data directory written by 0.1.0 ────────────────────────────────────────

GOLDEN = Path(__file__).with_name("golden") / "v4-0.1.0"
A = "a@example.com"


@pytest.fixture
def golden_world(signin_world):
    """`golden_world(name)`: the test world on a copy of that directory, in
    the session that made it, with Google still holding its grants."""
    def make(name: str):
        shutil.copytree(GOLDEN / name, signin_world.dir)
        signin_world.configure(A)
        for token, account in [("rt-golden-fresh", A), ("rt-golden-erased", A),
                               ("rt-golden-erased-other", "b@example.com"), ("rt-golden-staged", A)]:
            signin_world.google.issue(token, account, client=CLIENT, scopes=SCOPES)
        return signin_world
    return make


@pytest.mark.parametrize("name", ["fresh", "erased", "staged"])
def test_the_first_call_on_a_0_1_0_data_directory_is_served(golden_world, name):
    world = golden_world(name)
    assert world.call() == f"rt-golden-{name}"
    assert set(refreshed(world)) == {f"rt-golden-{name}"}     # that grant and no other was asked for
    assert world.service().check() is None and world.leaves == []


def test_a_0_1_0_directory_holding_only_a_refused_sign_in_is_not_connected(golden_world):
    world = golden_world("dropped")
    with pytest.raises(NotConnected) as refused:
        world.call()
    assert str(refused.value) == T.require_not_connected
    assert world.google.refreshes == [] and STAGED_NAME not in world.files()


@pytest.mark.parametrize("name", ["fresh", "erased", "staged"])
def test_setup_on_a_0_1_0_data_directory_says_connected_and_hands_over_nothing(golden_world, name):
    """A sign-in written by 0.1.0 is a sign-in to every later release: the
    setup tool finds it working and asks the user for nothing."""
    world = golden_world(name)
    assert world.service().setup() == {
        "auth_url": None, "status": "already_connected", "account": A,
        "instructions": T.setup_already_connected.format(account=A)}
    assert world.casa.mints == [] and world.casa.broker.deposits == []
    assert set(refreshed(world)) == {f"rt-golden-{name}"}
    assert world.call() == f"rt-golden-{name}"


def test_setup_on_a_0_1_0_directory_holding_only_a_refused_sign_in_hands_over_a_plain_link(
        golden_world):
    world = golden_world("dropped")
    answer = world.service().setup()
    assert set(answer) == {"auth_url", "redirect_uri", "instructions"}
    assert answer["auth_url"] == "casa-cap-%032x" % 1
    assert len(world.casa.mints) == 1 and len(world.casa.broker.deposits) == 1
    assert world.google.refreshes == [] and STAGED_NAME not in world.files()


def test_credentials_are_never_refreshed_by_the_check_itself(world, monkeypatch):
    """The check reads files; it asks Google only where it brings a stored
    sign-in into service. A process in service on the stored sign-in makes
    no call to Google however often it is checked."""
    service = serving(world)
    asked_google = []

    def no_refresh(credentials, request):
        # Recorded as well as raised: the library answers whatever a refresh
        # raises as "could not be refreshed now", and goes on.
        asked_google.append(credentials.refresh_token)
        raise AssertionError("the check asked Google")
    monkeypatch.setattr(Credentials, "refresh", no_refresh)
    for _ in range(3):
        assert service.check() is None
    assert asked_google == []
