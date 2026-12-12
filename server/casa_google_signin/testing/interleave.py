"""Two sessions on one data directory, step by step.

What the sign-in has to get right is an order of events between two
processes: one reads, the other erases or signs in, the first goes on with
what it read. A test of that states the order exactly. Nothing here waits
for a moment to pass: a session is stopped at a point it names, and the
other one runs there.

Two tools, both reached through the test world:

- `world.interleave(point, run)`: while open, the first time the code under
  test reaches `point`, `run()` is called right there, on the same thread:
  another session's whole operation, start to finish, in the middle of this
  one's. The block fails if the point was never reached, so a test cannot
  pass without the order it names having happened.

- `world.suspended(operation, at=point)`: `start()` runs `operation` on a
  thread of its own until it reaches `point` and holds it there, with
  everything it holds at that moment (the sign-in lock included); `finish()`
  lets it run to its end and returns its result. For "the other session is
  still in the middle of it". Exactly one of the two threads runs at any
  time: `start()` returns only once the operation is held, `finish()` only
  once it has ended.

A point is a boundary the real code crosses, named by one word:

    "epoch"     the store is asked for the sign-in epoch
    "active"    the store is asked for the stored sign-in
    "staged"    the store is asked for the stage
    "lock"      an attempt to take the sign-in lock of this data directory
    "write"     a file of the data directory is written
    "unlink"    a file of the data directory is removed
    "refresh"   Google's token endpoint is asked to refresh a grant
    "exchange"  Google's token endpoint is asked to exchange a code
    "identity"  Google's userinfo endpoint is asked whose grant it is
    "mint"      Casa is asked to mint a link
    "ack"       Casa is told an attempt is finished
    "deposit"   Casa's broker is handed a link for the user's chat

The three store points count a read some other module asked the store for,
not the reads the store makes for itself while answering one: the second
"epoch" of a per-call check is the check's own second read, however many
times the store looked at the file in between.

Each of the three Google points is crossed once for each refresh, exchange
or identity request the library makes, just before it is sent. A refresh is
one crossing however often google-auth repeats its request to a busy
endpoint; the exchange leaves through the library's own opener, which the
Google stand-in hands to `urlopen`, where its point is.

A block observes the operation it is opened around, and nothing else. What
`run()` does, the other session's operation, crosses the same boundaries: a
block opened around the first session's operation neither counts those
crossings nor acts on them, so "this session refreshed" cannot be satisfied
by the other session's refresh. A block opened inside `run()` observes what
`run()` does. An operation started with `start()` inside `run()` belongs to
`run()` until it is held; what it does after `finish()` belongs to where
`finish()` is called.

`nth` picks the n-th time the point is reached, counted from when the block
opens (or `start()` is called); `after=True` acts right after the call at the
point returned instead of just before it; `when(*args, **kwargs)` narrows
the point to the calls it answers True for (a write of one file, say).

A block is entered once; a second `with` on the same block is refused.

Reaching the point is not enough: the block fails unless `run()` was called,
and `start()` unless the operation is held. With `after=True` a call that
raises at the point never returns, so nothing runs after it; code under test
that takes the error for an answer and carries on would otherwise pass a
test in which the other session never ran. `selected` says the point was
reached, `acted` that the other operation ran there.

The same holds when the block is left by an exception before the other
operation ran: the block fails, with that exception as the cause, so a
`pytest.raises` around the block cannot pass on an order that did not
happen. A test that expects the operation to raise catches it inside the
block. An exception that leaves the block after the other operation ran goes
through unchanged.
"""
from __future__ import annotations

import contextlib
import fcntl
import functools
import os
import queue
import sys
import threading
import urllib.request
from dataclasses import dataclass
from typing import Callable

from google.oauth2.credentials import Credentials

from .. import casa_broker, durable, erasure, token_store
from ..auth import TOKEN_URI
from ..locks import LOCK_NAME
from ..userinfo import USERINFO_URL

__all__ = ["Interleave", "Suspended", "POINTS"]

POINTS = ("epoch", "active", "staged", "lock", "write", "unlink", "refresh", "exchange",
          "identity", "mint", "ack", "deposit")

# How long `start()` and `finish()` wait for the other thread before they
# fail the test. Nothing in a test takes this long; it only turns a hang
# into a failure.
HANDOVER_LIMIT_S = 30.0


@dataclass(frozen=True)
class _Place:
    """One callable a point stands for."""
    target: object
    name: str
    when: Callable[..., bool] | None = None
    not_from: str | None = None         # calls made from this module are not counted


def _places(world) -> dict[str, list[_Place]]:
    """What each point stands for in `world`."""
    store = token_store.TokenStore
    lock_file = world.dir / LOCK_NAME

    def this_lock(fd, operation) -> bool:
        if not operation & fcntl.LOCK_EX:
            return False
        try:
            return os.path.samestat(os.fstat(fd), os.stat(lock_file))
        except OSError:
            return False

    def asks(url: str):
        # urlopen's own signature: `url` positionally or by keyword.
        def asked(*args, **kwargs) -> bool:
            request = args[0] if args else kwargs.get("url")
            return str(getattr(request, "full_url", request)) == url
        return asked

    return {
        "epoch": [_Place(store, "epoch", not_from=token_store.__name__)],
        "active": [_Place(store, "load_active", not_from=token_store.__name__)],
        "staged": [_Place(store, "load_staged", not_from=token_store.__name__)],
        "lock": [_Place(fcntl, "flock", when=this_lock)],
        "write": [_Place(durable, "durable_write")],
        "unlink": [_Place(durable, "unlink_durably"), _Place(erasure, "_remove")],
        "refresh": [_Place(Credentials, "refresh")],
        "exchange": [_Place(urllib.request, "urlopen", when=asks(TOKEN_URI))],
        "identity": [_Place(urllib.request, "urlopen", when=asks(USERINFO_URL))],
        "mint": [_Place(world.cb, "mint")],
        "ack": [_Place(world.cb, "ack")],
        "deposit": [_Place(casa_broker, "deposit_link")],
    }


class Hooks:
    """The calls a world watches for its points.

    Each one is replaced when the world is made, for the life of the test,
    by a function that tells every listener of that moment and then makes
    the real call; with nobody listening it only makes the real call. So a
    listener comes and goes without replacing anything, in any order, and
    whatever a test replaces later is put back in the usual order, around
    this.

    A test that replaces one of these calls outright hides the point for as
    long as its replacement is in place. The block then fails as "never
    reached"; it does not pass.
    """

    def __init__(self, world, monkeypatch):
        self._places = _places(world)
        assert tuple(self._places) == POINTS
        self._listeners: dict[tuple[int, str], list] = {}
        # The blocks whose `run()` is running now, the innermost last: an
        # operation of another session, in the middle of the one a block
        # was opened around.
        self._running: list = []
        for places in self._places.values():
            for place in places:
                key = (id(place.target), place.name)
                if key not in self._listeners:
                    self._listeners[key] = []
                    monkeypatch.setattr(place.target, place.name, self._watched(
                        getattr(place.target, place.name), self._listeners[key]))

    def inside(self):
        """The block whose `run()` is running now (the innermost one), or
        None: whose operation a call made at this moment belongs to."""
        return self._running[-1] if self._running else None

    @contextlib.contextmanager
    def running(self, block):
        """While open, every watched call is part of what `block` runs."""
        self._running.append(block)
        try:
            yield
        finally:
            self._running.remove(block)

    def _watched(self, real, listeners: list):
        @functools.wraps(real)
        def watched(*args, **kwargs):
            if not listeners:
                return real(*args, **kwargs)
            caller = sys._getframe(1).f_globals.get("__name__", "")
            # A listener is told only of the calls of the operation it was
            # opened around. What another session does while it runs at a
            # point is that session's: counted there, a test of "this
            # session refreshed" would pass when only the other one did.
            inside = self.inside()
            due = [listener for place, listener in list(listeners)
                   if listener.around is inside and listener.due(place, caller, args, kwargs)]
            for listener in due:
                if not listener.after:
                    listener.act()
            result = real(*args, **kwargs)
            for listener in due:
                if listener.after:
                    listener.act()
            return result
        return watched

    def add(self, point: str, listener) -> None:
        if point not in self._places:
            raise ValueError(f"no point is called {point!r}; the points are {', '.join(POINTS)}")
        for place in self._places[point]:
            self._listeners[(id(place.target), place.name)].append((place, listener))

    def remove(self, listener) -> None:
        for listeners in self._listeners.values():
            listeners[:] = [pair for pair in listeners if pair[1] is not listener]


class _Listener:
    """Waits for the n-th time its point is reached, then acts once."""

    def __init__(self, world, point, *, nth: int, after: bool, when):
        self._world = world
        self.point = point
        self.nth = nth
        self.after = after
        self._when = when
        self.around = None          # the block whose `run()` this was opened in; None: the test itself
        self.reached = 0            # how many times its own operation reached the point
        self.selected = False       # the n-th time came: this is where it acts
        self.acted = False          # it did act there: the other operation ran, or this one is held

    def _listen(self) -> None:
        self.around = self._world.hooks.inside()
        self._world.hooks.add(self.point, self)

    def _stop_listening(self) -> None:
        self._world.hooks.remove(self)

    def due(self, place: _Place, caller: str, args, kwargs) -> bool:
        if self.selected:
            return False
        if place.not_from is not None and caller == place.not_from:
            return False
        if place.when is not None and not place.when(*args, **kwargs):
            return False
        if self._when is not None and not self._when(*args, **kwargs):
            return False
        self.reached += 1
        if self.reached != self.nth:
            return False
        # Set before acting: whatever runs at the point crosses the same
        # boundaries itself, and must pass straight through. It says only
        # that this is the place: with `after`, the call at the point comes
        # first, and if it raises nothing acts here at all.
        self.selected = True
        return True

    def _never_acted(self) -> str:
        """Why nothing acted at the point."""
        if not self.selected:
            return (f"the point {self.point!r} was reached {self.reached} time(s), "
                    f"never a {self._ordinal()} time: the order this test names did not happen")
        return (f"the point {self.point!r} was reached a {self._ordinal()} time, and the call "
                "there did not return: what comes after it never ran, so the order this test "
                "names did not happen")

    def _ordinal(self) -> str:
        return {1: "first", 2: "second", 3: "third"}.get(self.nth, f"{self.nth}th")


class Interleave(_Listener):
    """`with world.interleave(point, run) as there:` runs `run()` the first
    time the block reaches `point`. `there.result` is what it returned."""

    def __init__(self, world, point, run, *, nth: int = 1, after: bool = False, when=None):
        super().__init__(world, point, nth=nth, after=after, when=when)
        self._run = run
        self.result = None
        self._error: BaseException | None = None
        self._entered = False

    def act(self) -> None:
        self.acted = True
        # What `run` raises is the test's to see, not the interrupted
        # session's: raised here it would arrive inside that session's code,
        # which may well catch it and carry on.
        try:
            with self._world.hooks.running(self):
                self.result = self._run()
        except BaseException as exc:
            self._error = exc

    def __enter__(self) -> "Interleave":
        # A block keeps what happened while it was open: entered again, its
        # first run would stand for one that never came.
        if self._entered:
            raise AssertionError("an interleave block is entered once: open a new one with "
                                 "world.interleave(...) for each operation it is around")
        self._entered = True
        self._listen()
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        self._stop_listening()
        if self._error is not None:
            raise self._error
        if self.acted:
            return False
        if exc_type is None:
            raise AssertionError(self._never_acted())
        # Left by an exception before the other operation ran: a
        # `pytest.raises` outside the block would pass on an order that did
        # not happen. The exception is the cause. A stop of the run (not an
        # Exception) goes through as it is.
        if issubclass(exc_type, Exception):
            raise AssertionError(
                f"{self._never_acted()}; the block was left by {exc_type.__name__} first "
                "(an operation expected to raise is caught inside the block)") from exc
        return False


class Suspended(_Listener):
    """An operation of another session, held in the middle.

    `start()` runs it on its own thread up to the point and returns once it
    is held there. `finish()` lets it go on and returns its result, or
    raises what it raised. Also a context manager: started on entry,
    finished on exit.
    """

    def __init__(self, world, operation, at, *, nth: int = 1, after: bool = False, when=None):
        super().__init__(world, at, nth=nth, after=after, when=when)
        self._operation = operation
        self._handover: queue.Queue = queue.Queue()
        self._go_on = threading.Event()
        self._thread: threading.Thread | None = None
        self._result = None
        self._error: BaseException | None = None
        self.finished = False

    def act(self) -> None:
        # On the operation's thread, at the point: hand over, and wait.
        self.acted = True
        self._handover.put("held")
        self._go_on.wait()

    def _work(self) -> None:
        try:
            self._result = self._operation()
        except BaseException as exc:        # handed to the test's thread by finish()
            self._error = exc
        finally:
            self._handover.put("ended")

    def _wait_for(self, what: str) -> str:
        try:
            return self._handover.get(timeout=HANDOVER_LIMIT_S)
        except queue.Empty:
            raise AssertionError(
                f"the suspended operation {what} within {HANDOVER_LIMIT_S:.0f} s") from None

    def start(self) -> "Suspended":
        assert self._thread is None, "a suspended operation is started once"
        self._listen()
        self._world.suspended_operations.append(self)
        self._thread = threading.Thread(target=self._work, daemon=True)
        self._thread.start()
        if self._wait_for(f"did not reach {self.point!r}") == "ended":
            self._close()
            if self._error is not None:
                raise self._error
            raise AssertionError("the operation ended before it was held: " + self._never_acted())
        return self

    def finish(self):
        assert self._thread is not None, "finish() comes after start()"
        if not self.finished:
            self._go_on.set()
            self._wait_for("did not end")
            self._close()
        if self._error is not None:
            raise self._error
        return self._result

    def _close(self) -> None:
        self.finished = True
        self._go_on.set()
        self._thread.join(HANDOVER_LIMIT_S)
        self._stop_listening()

    def release(self) -> None:
        """Let the operation end and forget how it went: for the end of a
        test that failed before its `finish()`."""
        if self._thread is not None and not self.finished:
            self._go_on.set()
            self._thread.join(HANDOVER_LIMIT_S)
            self.finished = True
        self._stop_listening()

    def __enter__(self) -> "Suspended":
        return self.start()

    def __exit__(self, exc_type, exc, tb) -> bool:
        if exc_type is None:
            self.finish()
        else:
            self.release()
        return False
