"""The tools that put two sessions in an exact order.

The tests of the per-call check and of the setup are only as good as the
order of events they claim to run: "the erase finished between this read and
that lock". These pin the tools that make such an order: the other session's
operation runs at the named point and nowhere else, a point that is never
reached fails the test instead of letting it pass on another order, and an
operation held in the middle really holds what it holds.
"""
import contextlib
import fcntl
import os
import urllib.request

import pytest
from google.oauth2.credentials import Credentials

from casa_google_signin import casa_broker, durable, erasure, token_store
from casa_google_signin.auth import TOKEN_URI
from casa_google_signin.auth_flow import start
from casa_google_signin.errors import NotConnected
from casa_google_signin.locks import collect_lock, held
from casa_google_signin.testing import interleave
from casa_google_signin.testing.example import EXAMPLE_CONFIG
from casa_google_signin.testing.fixtures import SignInWorld
from casa_google_signin.token_store import ACTIVE_NAME, EPOCH_NAME, STAGED_NAME
from casa_google_signin.userinfo import USERINFO_URL


def bump(world):
    """Another session raising the sign-in epoch, as a full erase does first."""
    with collect_lock(world.dir):
        return world.store.bump_epoch()


# ── One session's operation in the middle of another's ───────────────────────

def test_the_other_operation_runs_just_before_the_call_at_the_point(signin_world):
    world = signin_world
    with world.interleave("epoch", lambda: bump(world)) as there:
        seen = world.store.epoch()
    assert seen == 1                    # the read came after the other session's write
    assert there.acted and there.reached == 1 and there.result == 1


def test_with_after_it_runs_once_the_call_has_returned(signin_world):
    world = signin_world
    with world.interleave("epoch", lambda: bump(world), after=True) as there:
        seen = world.store.epoch()
    assert seen == 0 and world.store.epoch() == 1      # read first, then the other session wrote
    assert there.selected and there.acted


def disk_error(*args, **kwargs):
    raise OSError(5, "Input/output error")


def test_with_after_a_call_that_fails_at_the_point_fails_the_block(signin_world):
    """`after=True` runs the other operation once the call at the point has
    returned. A call that raises there never returns, and code under test
    that takes the error for an answer carries on: the other session never
    ran, so the block may not pass as if it had."""
    world = signin_world
    world.active("rt-A")
    ran = []
    with pytest.raises(AssertionError, match="'write' was reached.*did not return.*never ran"):
        with world.patched(os, "replace", disk_error):
            with world.interleave("write", lambda: ran.append("ran"), after=True) as there:
                # The erase's first write, the raised epoch, fails; the erase answers.
                assert world.erase()["erasure"] == "incomplete"
    assert ran == [] and world.store.epoch() == 0
    assert there.selected and not there.acted and there.reached == 1


def test_with_after_a_failure_at_the_point_is_reported_as_the_cause(signin_world):
    world = signin_world
    with pytest.raises(AssertionError, match="'write' was reached.*did not return.*OSError") as failed:
        with world.patched(os, "replace", disk_error):
            with world.interleave("write", lambda: None, after=True):
                with collect_lock(world.dir):
                    world.store.bump_epoch()
    assert isinstance(failed.value.__cause__, OSError)
    assert str(failed.value.__cause__) == "[Errno 5] Input/output error"


def test_it_runs_once_however_often_the_point_is_reached_again(signin_world):
    world = signin_world
    ran = []
    with world.interleave("epoch", lambda: ran.append(world.store.epoch())) as there:
        for _ in range(3):
            world.store.epoch()
    # Once, and what it ran crossed the same point itself without setting it off.
    assert ran == [0] and there.reached == 1


def test_a_block_is_entered_once(signin_world):
    """A block keeps what happened while it was open. Entered a second time
    it would pass on its first run, for an operation in which the other
    session never ran: refused instead."""
    world = signin_world
    ran = []
    block = world.interleave("epoch", lambda: ran.append(world.store.epoch()))
    with block:
        world.store.epoch()
    second = []
    with pytest.raises(AssertionError, match="entered once.*world.interleave"):
        with block:
            second.append(world.store.epoch())
    assert ran == [0] and second == [] and block.reached == 1


def test_nth_picks_which_time(signin_world):
    world = signin_world
    seen = []
    with world.interleave("epoch", lambda: bump(world), nth=3) as there:
        for _ in range(4):
            seen.append(world.store.epoch())
    assert seen == [0, 0, 1, 1] and there.reached == 3


# ── A block observes the operation it is opened around, not the other one ────

@pytest.mark.parametrize("opened", ["before-the-interleaving-block", "after-it"])
@pytest.mark.parametrize("point", ["refresh", "exchange", "write"])
def test_what_the_other_session_does_at_a_point_is_not_this_operations(signin_world, point, opened):
    """A block on "refresh" around one session's call says: this session
    asked Google to refresh. Here it does not: it is in service and is
    served as it is, while the other session, run in the middle of that
    call, exchanges a code, refreshes and writes. None of that is the call
    under test's, so the block fails as never reached."""
    world = signin_world
    world.active("rt-A")
    mine = world.service()
    mine.require()
    other = world.restart()
    world.attempt("rt-B")                               # for the other session to collect
    asked = (len(world.google.refreshes), len(world.google.exchanges))
    ran = []
    watching = lambda: world.interleave(point, lambda: ran.append(point))
    the_other_session = lambda: world.interleave("active", lambda: world.collect(other), after=True)
    first, second = ((watching, the_other_session) if opened == "before-the-interleaving-block"
                     else (the_other_session, watching))

    with pytest.raises(AssertionError, match=f"{point!r} was reached 0 time"):
        with contextlib.ExitStack() as blocks:
            opened_blocks = {make: blocks.enter_context(make()) for make in (first, second)}
            with world.writes() as written:
                mine.require()

    # The other session did all three, in the middle of this one's call.
    assert opened_blocks[the_other_session].result["promoted"]
    assert (len(world.google.refreshes), len(world.google.exchanges)) == (asked[0] + 1, asked[1] + 1)
    assert ACTIVE_NAME in [write.name for write in written]
    # This one did none of them, and its block neither counted nor ran.
    assert ran == [] and opened_blocks[watching].reached == 0
    assert mine.auth.active_refresh_token == "rt-A" and other.active_refresh_token == "rt-B"


def test_nth_counts_the_crossings_of_this_operation_only(signin_world):
    """The other session's operation reads the epoch three times at this
    operation's first read. This operation's second read is still its
    second."""
    world = signin_world
    seen = []
    the_other_session = lambda: [world.store.epoch() for _ in range(3)]
    with world.interleave("epoch", the_other_session) as first, \
            world.interleave("epoch", lambda: seen.append("at the second read"), nth=2) as second:
        world.store.epoch()
        assert first.acted and second.reached == 1 and seen == []
        world.store.epoch()
    assert seen == ["at the second read"] and second.reached == 2


def test_a_block_opened_inside_the_other_operation_observes_that_operation(signin_world):
    """The other session's operation can be given an order of its own: a
    block it opens is around what it does, and counts that."""
    world = signin_world
    seen = []

    def the_other_session():
        with world.interleave("write", lambda: seen.append(world.store.epoch())) as inner:
            bump(world)
        return inner.reached

    with world.interleave("epoch", the_other_session) as there, \
            world.interleave("write", lambda: seen.append("this operation's write")) as outer:
        world.store.epoch()
        assert there.result == 1 and seen == [0] and outer.reached == 0
        bump(world)                                     # this operation's own write
    assert seen == [0, "this operation's write"] and outer.reached == 1


def test_what_a_suspended_operation_does_while_it_starts_is_not_this_operations(signin_world):
    """An operation started in the middle of this one runs up to its point
    there: the epoch it raised on the way is the other session's write."""
    world = signin_world
    world.active("rt-A")
    erase = world.suspended(lambda: world.erase(), at="unlink")
    ran = []
    with pytest.raises(AssertionError, match="'write' was reached 0 time"):
        with world.interleave("write", lambda: ran.append("ran")), \
                world.interleave("lock", erase.start):
            with collect_lock(world.dir) as mine:
                assert mine is False
    assert ran == [] and world.raw("epoch") == 1          # written, by the erase
    assert erase.finish()["erasure"] == "complete"


def test_a_point_that_is_never_reached_fails_the_test(signin_world):
    world = signin_world
    ran = []
    with pytest.raises(AssertionError, match="'lock' was reached 0 time"):
        with world.interleave("lock", lambda: ran.append(1)):
            world.store.epoch()
    with pytest.raises(AssertionError, match="'epoch' was reached 1 time.*never a second"):
        with world.interleave("epoch", lambda: ran.append(1), nth=2):
            world.store.epoch()
    assert ran == []


def test_a_failure_of_the_code_under_test_is_not_hidden_by_that(signin_world):
    world = signin_world
    with pytest.raises(AssertionError, match="'lock' was reached 0 time.*RuntimeError") as failed:
        with world.interleave("lock", lambda: None):
            raise RuntimeError("the code under test")
    assert isinstance(failed.value.__cause__, RuntimeError)          # reported, as the cause
    assert str(failed.value.__cause__) == "the code under test"


def test_a_block_left_by_an_exception_before_the_other_operation_ran_fails(signin_world):
    """The operation raises before the point is reached. A test that
    expects that exception outside the block would pass without the order
    it names: the block fails instead, with the exception as its cause. A
    test that expects the operation to raise catches it inside the block."""
    world = signin_world
    service = world.service()                             # nothing is stored: no refresh comes
    ran = []
    with pytest.raises(AssertionError, match="'refresh' was reached 0 time") as failed:
        with pytest.raises(NotConnected):
            with world.interleave("refresh", lambda: ran.append("erase")):
                service.require()
    assert isinstance(failed.value.__cause__, NotConnected)
    assert ran == []


def test_an_exception_after_the_other_operation_ran_leaves_the_block_as_it_is(signin_world):
    world = signin_world
    with pytest.raises(RuntimeError, match="the code under test") as raised:
        with world.interleave("epoch", lambda: bump(world)) as there:
            world.store.epoch()
            raise RuntimeError("the code under test")
    assert there.acted and raised.value.__cause__ is None


@pytest.mark.parametrize("stop", [KeyboardInterrupt, SystemExit])
def test_a_stop_of_the_run_leaves_the_block_as_it_is(signin_world, stop):
    """Not a failure of the test: the run being stopped goes through as it
    is, whether or not the other operation ran."""
    world = signin_world
    with pytest.raises(stop):
        with world.interleave("lock", lambda: None):
            raise stop()


def test_what_the_other_operation_raises_reaches_the_test_not_the_interrupted_code(signin_world):
    """The interrupted session's code may catch everything: an error of the
    other session's operation would vanish in it."""
    world = signin_world

    def other():
        raise RuntimeError("the other session failed")

    swallowed = []
    with pytest.raises(RuntimeError, match="the other session failed"):
        with world.interleave("epoch", other):
            try:
                world.store.epoch()
            except Exception as exc:        # what code under test may do
                swallowed.append(exc)
    assert swallowed == []


def test_the_stores_own_reads_are_not_the_callers(signin_world):
    """Reading the stored sign-in makes the store look at the epoch itself.
    That is not a read its caller asked for: the caller's second "epoch" is
    its own second read."""
    world = signin_world
    world.active("rt-A")
    with world.interleave("active", lambda: None) as active, \
            world.interleave("epoch", lambda: None, nth=2) as epoch:
        world.store.epoch()
        world.store.load_active()           # reads the epoch inside
        assert epoch.reached == 1
        world.store.is_current(0)           # and so does this
        assert epoch.reached == 1
        world.store.epoch()
    assert active.reached == 1 and epoch.reached == 2


def test_the_lock_point_is_an_attempt_on_this_data_directory(signin_world, tmp_path):
    world = signin_world
    with contextlib.ExitStack() as other_holder:
        take = lambda: other_holder.enter_context(collect_lock(world.dir))
        with world.interleave("lock", take) as there:
            with collect_lock(tmp_path / "another-directory") as elsewhere:
                assert elsewhere and there.reached == 0
            with collect_lock(world.dir) as mine:
                # The other session took it at the point, just before this attempt.
                assert mine is False
        assert there.result is True
    with collect_lock(world.dir) as free:
        assert free


def test_when_narrows_a_point_to_the_calls_it_names(signin_world):
    world = signin_world
    files = []
    staged_file = lambda path, *args: path.name == STAGED_NAME
    with world.interleave("write", lambda: files.append(sorted(world.files())), when=staged_file):
        world.active("rt-A")                # a write of the stored sign-in: not this point
        world.stage("rt-B")
    assert files == [["collect.lock", ACTIVE_NAME]]


def reach(world, point):
    """A small operation of the real code that crosses `point`."""
    if point == "epoch":
        world.store.epoch()
    elif point == "active":
        world.store.load_active()
    elif point == "staged":
        world.store.load_staged()
    elif point == "lock":
        with collect_lock(world.dir):
            pass
    elif point == "write":
        world.active("rt-A")
    elif point == "unlink":
        world.active("rt-A")
        with collect_lock(world.dir):
            world.store.remove_active()
    elif point == "refresh":
        world.active("rt-A")
        world.recover()
    elif point in ("exchange", "identity", "ack"):
        world.connect("rt-A")
    elif point == "mint":
        start(world.auth, world.cb)
    elif point == "deposit":
        casa_broker.deposit_link("auth_url", "https://accounts.google.com/x", label="Sign in",
                                 caption="Open it")


@pytest.mark.parametrize("point", interleave.POINTS)
def test_every_named_point_is_one_the_real_code_crosses(signin_world, point):
    world = signin_world
    with world.interleave(point, lambda: "ran") as there:
        reach(world, point)
    assert there.acted and there.result == "ran"


# What Google's account side counted for each of the three points that
# stand for a request to it.
SENT = {"refresh": lambda google: len(google.refreshes),
        "exchange": lambda google: len(google.exchanges),
        "identity": lambda google: len(google.identity_calls)}


@pytest.mark.parametrize("point", sorted(SENT))
def test_each_request_to_google_crosses_its_point_once(signin_world, point):
    """A sign-in asks Google three things, each once: the exchange, a
    refresh, whose grant it is. The n-th crossing of a point is the n-th
    such request, just before it is sent, and there is no crossing without
    one: a point crossed twice for one request would put the other session
    one request too early, and the order a test names would not be the one
    that ran."""
    world = signin_world
    sent = lambda: SENT[point](world.google)
    seen = []

    with world.interleave(point, lambda: seen.append(sent())):
        world.connect("rt-A")
    assert seen == [0] and sent() == 1                  # before the first request reached Google

    with world.interleave(point, lambda: seen.append(sent()), nth=2):
        world.connect("rt-B")
        world.connect("rt-C")
    assert seen == [0, 2] and sent() == 3               # before the second of these two

    with world.interleave(point, lambda: seen.append(sent()), nth=2, after=True):
        world.connect("rt-D")
        world.connect("rt-E")
    assert seen == [0, 2, 5] and sent() == 5            # right after it was answered

    with pytest.raises(AssertionError, match=f"{point!r} was reached 2 time.*never a third"):
        with world.interleave(point, lambda: seen.append("a third"), nth=3):
            world.connect("rt-F")
            world.connect("rt-G")
    assert seen == [0, 2, 5] and sent() == 7            # two requests, two crossings


def test_a_refresh_google_auth_repeats_is_one_crossing(signin_world, refresh_answered):
    """google-auth asks a busy token endpoint again by itself. That is one
    refresh of the library's, and one point."""
    world = signin_world
    world.active("rt-A")
    tokens = {"access_token": "at-repeated", "expires_in": 3600}
    posted = refresh_answered((503, {"error": "server_error"}), (200, tokens))
    seen = []
    with pytest.raises(AssertionError, match="'refresh' was reached 1 time.*never a second"):
        with world.interleave("refresh", lambda: seen.append(len(posted)), nth=2), \
                world.interleave("refresh", lambda: seen.append(len(posted))):
            assert world.recover() == "none" and world.auth.in_service
    assert seen == [0] and len(posted) == 2


@pytest.mark.parametrize("point, url", [("exchange", TOKEN_URI), ("identity", USERINFO_URL)],
                         ids=["exchange", "identity"])
@pytest.mark.parametrize("form", ["positional", "keyword"])
def test_a_point_on_urlopen_tells_its_request_in_either_form(signin_world, no_network, point, url,
                                                             form):
    """`urlopen` takes its url positionally or by keyword. A point that
    could read only one form would raise inside the code under test for the
    other, where a handler may swallow it, and with it a request the
    network guard has to see."""
    world = signin_world

    def ask(address):
        request = urllib.request.Request(address, data=b"token=rt-A")
        try:
            if form == "keyword":
                urllib.request.urlopen(url=request, timeout=1)
            else:
                urllib.request.urlopen(request, timeout=1)
        except Exception:
            pass                            # what code under test may do

    revoke = "https://oauth2.googleapis.com/revoke"
    with world.interleave(point, lambda: "ran") as there:
        ask(revoke)                         # not this point's request, and not lost
        assert there.reached == 0 and no_network.revokes == [revoke]
        ask(url)
    assert there.reached == 1 and there.result == "ran"
    no_network.revokes.clear()              # seen, as it must be: not this test's failure


def test_the_erases_own_deletions_are_removals_too(signin_world):
    world = signin_world
    world.active("rt-A")
    seen = []
    with world.interleave("unlink", lambda: seen.append(world.store.epoch())):
        world.erase()
    assert seen == [1]                      # the first deletion comes after the epoch was raised


def test_a_name_that_is_no_point_is_refused(signin_world):
    with pytest.raises(ValueError, match="no point is called 'lok'"):
        signin_world.interleave("lok", lambda: None).__enter__()


def test_blocks_may_end_in_any_order(signin_world):
    """Each block only stops listening when it ends. Nothing is left
    watching, and the watched call works as before."""
    world = signin_world
    ran = []
    first = world.interleave("epoch", lambda: ran.append("first"))
    second = world.interleave("epoch", lambda: ran.append("second"), nth=2)
    first.__enter__()
    second.__enter__()
    world.store.epoch()
    first.__exit__(None, None, None)        # the one opened first ends first
    world.store.epoch()
    second.__exit__(None, None, None)
    assert ran == ["first", "second"]
    assert world.store.epoch() == 0 and ran == ["first", "second"]


def test_a_replaced_call_hides_its_point_and_the_block_fails(signin_world):
    """A test that replaces a watched call outright does not cross the
    point any more. That is a failed block, never a passed one."""
    world = signin_world
    with pytest.raises(AssertionError, match="'epoch' was reached 0 time"):
        with world.patched(token_store.TokenStore, "epoch", lambda store: 0):
            with world.interleave("epoch", lambda: None):
                world.store.epoch()


def test_nothing_is_left_replaced_after_a_test(tmp_path):
    """The watched calls are put back with everything else the test world
    replaced: a later test meets the real ones."""
    watched = lambda: (token_store.TokenStore.epoch, token_store.TokenStore.load_active,
                       durable.durable_write, durable.unlink_durably, erasure._remove,
                       fcntl.flock, Credentials.refresh, urllib.request.urlopen)
    before = watched()
    patch = pytest.MonkeyPatch()
    world = SignInWorld(EXAMPLE_CONFIG, tmp_path / "second", patch)
    assert not any(now is then for now, then in zip(watched(), before))
    with world.interleave("epoch", lambda: None), world.interleave("unlink", lambda: None):
        world.active("rt-A")
        world.erase()
    world.close()
    patch.undo()
    assert watched() == before


# ── An operation held in the middle ──────────────────────────────────────────

def test_a_suspended_operation_is_held_at_its_point_with_what_it_holds(signin_world):
    world = signin_world
    world.active("rt-A")
    erase = world.suspended(lambda: world.erase(), at="unlink")
    assert erase.start() is erase and not erase.finished
    # Held at its first deletion: the epoch is raised, nothing is deleted
    # yet, and the lock is the erase's.
    assert world.store.epoch() == 1 and ACTIVE_NAME in world.files()
    with collect_lock(world.dir) as mine:
        assert mine is False
    assert erase.finish()["erasure"] == "complete" and erase.finished
    assert set(world.files()) == {"collect.lock", EPOCH_NAME}
    with collect_lock(world.dir) as mine:
        assert mine is True
    assert not held(world.dir)
    assert erase.finish()["erasure"] == "complete"      # asked again: the same answer


def test_a_suspended_operation_can_start_in_the_middle_of_another(signin_world):
    """The two tools together: this session read, the other began its erase
    and is still in it when this one tries the lock."""
    world = signin_world
    world.active("rt-A")
    erase = world.suspended(lambda: world.erase(), at="unlink")
    with world.interleave("lock", erase.start):
        read_before = world.store.epoch()
        with collect_lock(world.dir) as mine:
            got_the_lock = mine
    assert (read_before, got_the_lock) == (0, False)
    assert erase.finish()["erasure"] == "complete"


def test_as_a_block_it_is_started_on_entry_and_finished_on_exit(signin_world):
    world = signin_world
    world.active("rt-A")
    with world.suspended(lambda: world.erase(), at="write", after=True) as erase:
        # Held right after its first write, the raised epoch.
        assert world.raw("epoch") == 1 and ACTIVE_NAME in world.files() and not erase.finished
    assert erase.finished and ACTIVE_NAME not in world.files()


def test_an_operation_that_never_reaches_its_point_fails_the_test(signin_world):
    world = signin_world
    with pytest.raises(AssertionError, match="ended before it was held.*'refresh' was reached 0"):
        world.suspended(lambda: world.erase(), at="refresh").start()
    with collect_lock(world.dir) as mine:
        assert mine                          # and it ended: nothing is left running


def test_an_operation_whose_call_at_the_point_fails_is_not_held_after_it(signin_world):
    """Held `after=True` means held once the call has returned. If it
    raises and the operation carries on to its end, it was never held, and
    the failure says why."""
    world = signin_world
    world.active("rt-A")
    erase = world.suspended(lambda: world.erase(), at="write", after=True)
    with world.patched(os, "replace", disk_error):
        with pytest.raises(AssertionError, match="ended before it was held.*'write' was reached"
                                                 ".*did not return"):
            erase.start()
    assert erase.finished and erase.selected and not erase.acted


def test_what_a_suspended_operation_raises_is_raised_by_the_step_that_meets_it(signin_world):
    world = signin_world

    def fails_at_once():
        raise RuntimeError("before the point")

    def fails_later():
        world.store.epoch()
        raise RuntimeError("after the point")

    with pytest.raises(RuntimeError, match="before the point"):
        world.suspended(fails_at_once, at="epoch").start()
    later = world.suspended(fails_later, at="epoch").start()
    with pytest.raises(RuntimeError, match="after the point"):
        later.finish()


def test_an_operation_still_held_when_the_test_ends_is_let_go(signin_world):
    world = signin_world
    world.active("rt-A")
    erase = world.suspended(lambda: world.erase(), at="unlink").start()
    world.close()
    assert erase.finished and set(world.files()) == {"collect.lock", EPOCH_NAME}
    with collect_lock(world.dir) as mine:
        assert mine
