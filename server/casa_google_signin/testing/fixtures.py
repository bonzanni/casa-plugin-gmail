"""Pytest fixtures for the library's tests and every plugin's tests.

A plugin's root conftest takes them all with
`from casa_google_signin.testing.fixtures import *`. That also takes the
one pytest hook defined here, which reads the output pytest captured for a
test that uses the `leak_guard` fixture; for every other test it does
nothing.
"""
from __future__ import annotations

import contextlib
import json
import secrets
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

import pytest

from . import network_guard
from .. import SignIn, casa_broker, durable, erasure, locks, records, token_store
from ..auth import GoogleAuth
from ..auth_flow import collect_pass, recover
from ..service import Service
from .example import EXAMPLE_CONFIG
from .fake_casa import FakeCasa, state_hash
from .fake_google_accounts import FakeGoogleAccounts
from .interleave import Hooks, Interleave, Suspended
from .leak_guard import _FOUND, LeakGuard

__all__ = ["no_network", "signin_world", "make_signin_world", "leak_guard",
           "pytest_runtest_makereport"]

# The guard of a test, and whether the test runs under it (the `leak_guard`
# fixture is in use), kept on the test item.
_GUARD = pytest.StashKey[LeakGuard]()
_WATCHED = pytest.StashKey[bool]()


def _guard_of(item) -> LeakGuard:
    """The one guard of a test: the world's and the fixture's are the same."""
    if _GUARD not in item.stash:
        item.stash[_GUARD] = LeakGuard()
    return item.stash[_GUARD]


@pytest.fixture
def leak_guard(request) -> LeakGuard:
    """The test's leak guard, watching: from here to the end of the test a
    log record that reaches the root logger with a remembered value in it
    fails the test at teardown, and so does such a value in the output
    pytest captured (a failure of the phase that printed it). A sign-in
    world of the same test registers its Google's tokens with this guard;
    `remember` adds the test's own, `check` looks into what the test hands
    it.

    A suite runs every test under it with one autouse fixture that asks
    for this one."""
    guard = _guard_of(request.node)
    request.node.stash[_WATCHED] = True
    with guard._watching():
        yield guard
    if guard.leaks:
        raise AssertionError(_FOUND + "; ".join(guard.leaks))


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Reads the stdout and stderr pytest captured in this phase of a test
    that runs under the leak guard, and fails the phase on a remembered
    value. (Output a test read itself with `capsys` is not in the report.)

    A leak fails a test marked xfail too. pytest counts no failure for a
    report that says the failure was expected (`wasxfail`), and it takes
    an error at the teardown of such a test, the `leak_guard` fixture's
    for a log record included, for the expected failure. So a report with
    a leak is made a plain failure: the run ends with a status that is not
    0. Without a leak a report is left as pytest made it."""
    outcome = yield
    report = outcome.get_result()
    if not item.stash.get(_WATCHED, False) or getattr(report, "_leak_guard_read", False):
        return
    report._leak_guard_read = True      # two conftests may both have taken this hook
    guard = _guard_of(item)
    found = [said for name, text in list(report.sections)
             for stream in ("stdout", "stderr") if name == f"Captured {stream} {report.when}"
             for said in [guard._output(f"the captured {stream} of the {report.when}", text)]
             if said]
    # What the fixture raised on at its teardown: the report of that phase
    # already says it, unless pytest took the error for an expected failure.
    logged = report.when == "teardown" and bool(guard.leaks)
    if not found and not logged:
        return
    if hasattr(report, "wasxfail"):
        del report.wasxfail             # an expected failure does not excuse a leak
    if report.outcome == "failed":
        if found:
            report.sections.append(("leak guard", "\n".join(found)))
    else:
        report.outcome = "failed"
        if found or not report.longrepr:
            report.longrepr = "\n".join(found or [_FOUND + "; ".join(guard.leaks)])

_SLOT_FILES = {
    "active": token_store.ACTIVE_NAME,
    "staged": token_store.STAGED_NAME,
    "notices": token_store.NOTICE_NAME,
    "epoch": token_store.EPOCH_NAME,
}

CURRENT = object()      # "as the session and the store are now", as an argument default


@pytest.fixture(autouse=True)
def no_network():
    """No test reaches Google or any other host, and nothing asks Google to
    revoke a token. Yields the guard: `.revokes` and `.attempts` list what was
    refused. Either list non-empty fails the test at teardown, also when the
    code under test caught the error. A test that patches urlopen for its own
    call answers locally and is unaffected."""
    with network_guard() as guard:
        yield guard
    guard.check()


@dataclass
class Write:
    """One write or removal of a file in the data directory."""
    kind: str               # "write" or "unlink"
    name: str               # the file's name
    payload: object         # what was written; None for a removal
    held: bool              # whether this process held the sign-in lock at that moment


class ProcessStopped(BaseException):
    """The process stopped at this point: a kill, a power loss. Not an
    Exception, so no handler in the code under test turns it into an
    ordinary failure; the test catches it and goes on with a new session on
    the same data directory."""


class SignInWorld:
    """One data directory with the sessions that share it, Google's account
    side and Casa, for a test.

    Every session is a `SignIn`, built as a plugin's server builds it. A
    session is named by its `auth`: `auth` is the session a test acts as,
    `signin(auth)` and `service(auth)` are that session's `SignIn` and
    `Service`. `configure` starts another session on the same directory,
    with another address or OAuth client, as a restart with changed values
    does. Earlier sessions keep running with what they were started with:
    hold on to their `auth` to act as them.

    `on_activate` and `on_leave` are a plugin's own hooks, as its server
    passes them. They build and drop the runtime of one process, so they
    are given to one session: the first, the one `signin()` returns before
    any other is started, which the plugin's server holds. Every other
    session is another process and runs none of them; `configure` and
    `restart` take the hooks of the session they start, for a test in
    which the server itself is restarted.
    """

    SECRET = "client-secret"

    def __init__(self, config, root: Path, monkeypatch, *, on_activate=None, on_leave=None,
                 leak_guard: LeakGuard | None = None):
        self.config = config
        # Knows every token `google` issues; `check` looks for them.
        self.leak_guard = LeakGuard() if leak_guard is None else leak_guard
        self.dir = Path(root) / "data"
        self.operator = "operator@example.com"
        self.client = "client-example"
        self._monkeypatch = monkeypatch
        self.google = FakeGoogleAccounts(leak_guard=self.leak_guard).install(monkeypatch)
        self.casa = FakeCasa(Path(root), monkeypatch, product=config.product, plugin=config.slug)
        self.cb = self.casa.cb
        # Every link handed to Casa goes to the stand-in broker, which
        # records it: `casa.broker.deposits`, and `casa.broker.refuse`.
        monkeypatch.setattr(casa_broker, "deposit_link", self.casa.broker)
        self.hooks = Hooks(self, monkeypatch)              # see `interleave`
        self.suspended_operations: list[Suspended] = []
        self._sessions: list[SignIn] = []
        self.leaves: list[GoogleAuth] = []     # each time a session's Service took it out of service
        self.auth = self.configure(self.operator, on_activate=on_activate, on_leave=on_leave)

    @property
    def store(self):
        return self.auth.store

    # ── Sessions ─────────────────────────────────────────────────────────────

    def configure(self, address: str, client: str | None = None, *,
                  on_activate=None, on_leave=None) -> GoogleAuth:
        """A restart with `address` (and `client`) configured: a new session
        on the same data directory, which becomes `auth`.

        The session has read its settings, as `SignIn.startup()` reads
        them, and nothing else: the data directory is not made, so a test
        can begin where the plugin has never run. `on_activate` and
        `on_leave` are this session's own hooks; it runs no other
        session's."""
        config = self.config
        self._monkeypatch.setenv(config.client_id_env, client or self.client)
        self._monkeypatch.setenv(config.client_secret_env, self.SECRET)
        self._monkeypatch.setenv(config.user_email_env, address)

        def left():
            self.leaves.append(session.auth)
            if on_leave is not None:
                on_leave()
        session = SignIn(config, data_dir=str(self.dir), plugin_root=str(self.casa.plugin_root),
                         spool_root=str(self.casa.spool_root),
                         on_activate=on_activate, on_leave=left)
        # One callback client for every session of a world, `cb`: a test
        # that replaces one of its calls replaces it for all of them.
        session.cb = session.service.cb = self.cb
        session.auth.read_env()
        self._sessions.append(session)
        self.auth = session.auth
        return session.auth

    def restart(self, *, on_activate=None, on_leave=None) -> GoogleAuth:
        """The same configuration in a new process: nothing in service, and
        its own hooks."""
        return self.configure(self.auth.subject_email, self.auth.client_id,
                              on_activate=on_activate, on_leave=on_leave)

    def signin(self, auth: GoogleAuth | None = None) -> SignIn:
        """The `SignIn` of a session: what a plugin's server holds."""
        auth = auth or self.auth
        for session in self._sessions:
            if session.auth is auth:
                return session
        raise ValueError("that is not a session of this world")

    def service(self, auth: GoogleAuth | None = None) -> Service:
        """The `Service` of a session. Each time it takes the process out
        of service, the session is appended to `leaves`."""
        return self.signin(auth).service

    def call(self, auth: GoogleAuth | None = None) -> str:
        """One product call by a session: the gate every product tool
        starts with, then the grant for Google. Returns the refresh token of
        the grant the call was served with; raises what the gate raises."""
        auth = auth or self.auth
        self.service(auth).require()
        access_token, _scopes = auth.google_grant()
        return self.google.behind(access_token)

    # ── Casa and Google, for one sign-in ─────────────────────────────────────

    def attempt(self, token: str | None = None, *, account: str | None = None, scopes=CURRENT,
                epoch=CURRENT, owner=None, awaiting: bool = False, claimed: bool = False,
                query=None, minted_ts="next", meta=CURRENT, outcome=None,
                state: str | None = None) -> str:
        """A sign-in link as Casa lists it, minted by this session (or by
        `owner`), and, unless `awaiting`, used: its result is ready, and its
        code exchanges for `token`, granted by `account` with `scopes`.
        `claimed` is a result a collector picked up and never acked.
        Returns the flow's hash."""
        state = state or secrets.token_urlsafe(32)
        h = state_hash(state)
        if meta is CURRENT:
            meta = records.link_meta_payload(
                self.config.slug, self.store.epoch() if epoch is CURRENT else epoch,
                owner or self.auth.owner)
        if not awaiting and outcome is None and query is None:
            query = [["code", f"code-{h}"]]
            self.google.code(f"code-{h}", token or f"rt-{h[:8]}",
                             account or self.auth.subject_email,
                             self.config.scopes if scopes is CURRENT else scopes)
        self.casa.attempt(state, meta, minted_ts=minted_ts, query=query, outcome=outcome)
        if claimed:
            self.cb.collect(h)
            self.casa.claim(h)
        return h

    def user_signs_in(self, token: str, *, account: str | None = None, scopes=CURRENT) -> str:
        """The user opens the newest link handed to Casa (`setup()` made
        it) and grants access, and Google sends them back to Casa's
        callback with a code: Casa publishes the result. The code exchanges
        for `token`, granted by `account` (left out: the address this
        session is configured with) with `scopes` (left out: every
        configured scope). Anything given, an empty address or no scopes
        included, is what Google is told. Returns the flow, the name Casa files the result
        under; a collect then finds it.

        Fails when no link was handed to Casa, or when Casa no longer waits
        on the newest one: a link the user never got cannot be opened."""
        # Raised, not asserted, so the checks hold under `python -O` too.
        if not self.casa.broker.deposits:
            raise AssertionError("no link was handed to Casa")
        _slot, url, _label, _caption = self.casa.broker.deposits[-1]
        states = urllib.parse.parse_qs(urllib.parse.urlsplit(url).query).get("state", [])
        if len(states) != 1:
            raise AssertionError("the newest link carries no single state")
        h = state_hash(states[0])
        if not self.casa.awaits_redirect(h):
            raise AssertionError("Casa no longer waits on the newest link")
        self.google.code(f"code-{h}", token,
                         self.auth.subject_email if account is None else account,
                         self.config.scopes if scopes is CURRENT else scopes)
        self.casa.redirect(h, [["code", f"code-{h}"]])
        return h

    def connect(self, token: str, account: str | None = None, **attempt) -> dict:
        """A complete sign-in by this session: a used link, then a collect."""
        self.attempt(token, account=account, **attempt)
        return collect_pass(self.auth, self.cb)

    def stage(self, token: str = "rt-staged", *, account: str | None = None, scopes=CURRENT,
              age: float = 0.0, flow: str | None = None, minted_ts: float | None = None) -> str:
        """A grant of this session in the staged slot, written `age` seconds
        ago and not yet verified. Returns its flow."""
        flow = flow or secrets.token_hex(32)
        scopes = self.config.scopes if scopes is CURRENT else scopes
        self.google.issue(token, account or self.auth.subject_email,
                          client=self.auth.client_id, scopes=scopes)
        with locks.collect_lock(self.dir):
            self.store.stage(token, flow, minted_ts or self.casa.next_mint_time(), scopes,
                             self.auth.owner)
            if age:
                path = self.dir / token_store.STAGED_NAME
                raw = json.loads(path.read_text())
                durable.durable_write(path, dict(raw, staged_ts=raw["staged_ts"] - age))
        return flow

    def active(self, token: str = "rt-active", *, account: str | None = None, owner=None,
               scopes=CURRENT, flow: str | None = None, generation: float | None = None,
               epoch=CURRENT) -> records.Credential:
        """A stored sign-in, as a completed sign-in of this session (or of
        `owner`) left it; Google holds its grant for that owner's client.
        Returns the record as stored."""
        owner = owner or self.auth.owner
        scopes = self.config.scopes if scopes is CURRENT else scopes
        account = account or owner.address
        self.google.issue(token, account, client=owner.client, scopes=scopes)
        with locks.collect_lock(self.dir):
            self.store.write_active(records.Credential(
                refresh_token=token, flow=flow or secrets.token_hex(32),
                generation=generation or self.casa.next_mint_time(), account=account,
                scopes=tuple(scopes), epoch=self.store.epoch() if epoch is CURRENT else epoch,
                owner=owner))
        return records.parse_active(self.raw("active"))

    def collect(self, auth: GoogleAuth | None = None) -> dict:
        return collect_pass(auth or self.auth, self.cb)

    def recover(self, auth: GoogleAuth | None = None, wait: float = 0.0) -> str:
        return recover(auth or self.auth, self.cb, wait)

    def erase(self, keep_sign_in: bool = False, auth: GoogleAuth | None = None, **kwargs) -> dict:
        """One of the two erases, run by this session."""
        return self.signin(auth).erase(keep_sign_in=keep_sign_in, **kwargs)

    # ── The data directory ───────────────────────────────────────────────────

    def files(self) -> dict[str, bytes]:
        """Every file of the data directory with its bytes. Read with `open`,
        so it still works while `unreadable` is in force."""
        out = {}
        if self.dir.is_dir():
            for path in sorted(self.dir.iterdir()):
                if path.is_file():
                    with open(path, "rb") as handle:
                        out[path.name] = handle.read()
        return out

    def held(self) -> str:
        """Everything in the data directory's files, as one text: a token
        that is not in it is not stored here."""
        return " ".join(data.decode("utf-8", "replace") for data in self.files().values())

    def raw(self, slot: str):
        """The JSON a sign-in file holds, as it is on disk."""
        with open(self.dir / _SLOT_FILES[slot], "rb") as handle:
            return json.loads(handle.read())

    @contextlib.contextmanager
    def unreadable(self, slot: str):
        """While open, reading that sign-in file ("active", "staged",
        "notices" or "epoch") fails as a file the process may not read does.
        The file itself is untouched."""
        name = _SLOT_FILES[slot]
        real = Path.read_bytes

        def read_bytes(path, *args, **kwargs):
            if path.name == name:
                raise PermissionError(13, "Permission denied")
            return real(path, *args, **kwargs)

        with self._monkeypatch.context() as patch:
            patch.setattr(Path, "read_bytes", read_bytes)
            yield

    @contextlib.contextmanager
    def patched(self, target, name: str, value):
        """While open, `target.name` is `value`."""
        with self._monkeypatch.context() as patch:
            patch.setattr(target, name, value)
            yield

    @contextlib.contextmanager
    def stop_at(self, target, name: str, *, after: bool = False, when=None):
        """While open, the process stops (ProcessStopped) when
        `target.name` is called: before the call does anything, or, with
        `after`, right after it returned. `when(*args, **kwargs)` narrows it
        to the calls it answers True for."""
        real = getattr(target, name)

        def stopping(*args, **kwargs):
            if when is not None and not when(*args, **kwargs):
                return real(*args, **kwargs)
            if after:
                real(*args, **kwargs)
            raise ProcessStopped(f"stopped {'after' if after else 'at'} {name}")

        with self._monkeypatch.context() as patch:
            patch.setattr(target, name, stopping)
            yield

    # ── Two sessions, step by step (see the `interleave` module) ─────────────

    def interleave(self, point, run, *, nth: int = 1, after: bool = False, when=None) -> Interleave:
        """`with world.interleave(point, run):` calls `run()`, another
        session's whole operation, the first time the block reaches `point`:
        "epoch", "active", "staged", "lock", "write", "unlink", "refresh",
        "exchange", "identity", "mint", "ack" or "deposit". The block fails
        if the point was never reached."""
        return Interleave(self, point, run, nth=nth, after=after, when=when)

    def suspended(self, operation, at, *, nth: int = 1, after: bool = False, when=None) -> Suspended:
        """An operation to hold in the middle: `.start()` runs it on its
        own thread until it reaches the point `at` and returns once it is
        held there, holding what it holds; `.finish()` lets it end and
        returns its result."""
        return Suspended(self, operation, at, nth=nth, after=after, when=when)

    def close(self) -> None:
        """The end of the test: no operation is left held."""
        for operation in self.suspended_operations:
            operation.release()

    @contextlib.contextmanager
    def writes(self):
        """While open, records every write and removal of a file in the data
        directory (the durable helpers the store writes through, and the
        erase's deletions), with whether this process held the sign-in lock
        at that moment. Yields the list."""
        seen: list[Write] = []
        real_write, real_unlink = durable.durable_write, durable.unlink_durably
        real_remove = erasure._remove
        directory = self.dir.resolve()

        def note(kind, path, payload):
            path = Path(path)
            if path.parent.resolve() == directory:
                seen.append(Write(kind, path.name, payload, locks.held(directory)))

        def durable_write(path, payload):
            note("write", path, payload)
            return real_write(path, payload)

        def unlink_durably(path):
            note("unlink", path, None)
            return real_unlink(path)

        def remove(path):
            note("unlink", path, None)
            return real_remove(path)

        with self._monkeypatch.context() as patch:
            patch.setattr(durable, "durable_write", durable_write)
            patch.setattr(durable, "unlink_durably", unlink_durably)
            patch.setattr(erasure, "_remove", remove)
            yield seen


@pytest.fixture
def make_signin_world(tmp_path, monkeypatch, request):
    """Builds the sign-in world for a plugin's own configuration:
    `make_signin_world(config)`, with the plugin's `on_activate` and
    `on_leave` hooks when it has them. `world.signin()` is then the object
    the plugin's server holds, and the one session the hooks run for. One
    world per test."""
    made: list[SignInWorld] = []

    def make(config, *, on_activate=None, on_leave=None) -> SignInWorld:
        made.append(SignInWorld(config, tmp_path, monkeypatch,
                                on_activate=on_activate, on_leave=on_leave,
                                leak_guard=_guard_of(request.node)))
        return made[-1]
    yield make
    for world in made:
        world.close()


@pytest.fixture
def signin_world(make_signin_world) -> SignInWorld:
    """The sign-in world for the example configuration: a real `SignIn`
    per session on a temporary data directory, the real callback client
    over a temporary spool, and stand-ins for what Google's account side
    and Casa do. A plugin's conftest defines its own with
    `make_signin_world`."""
    return make_signin_world(EXAMPLE_CONFIG)
