"""The two erases Casa runs when the plugin is uninstalled.

Casa removes the plugin only when the erase answers "complete", so that word
is a promise about the data directory. What a wrong erase costs, and why it
is silent:

- "complete" while a sign-in file is still there: the user was told the
  sign-in is gone and it is not.
- A link, a stage or a stored sign-in from before the erase used after it:
  the erase is undone without anybody asking for it.
- The lock or the epoch deleted: another process believes it holds a lock
  that no longer exists, or an epoch back at 0 brings every old link back.

The erase runs in the `signin_world` fixture on the real store, lock and
callback client. Its steps are tested in their order: the directory, the
plugin's own context, the sign-in lock, the epoch, the walk, the report.
"""
import dataclasses
import os
import stat
import threading
import time
from contextlib import contextmanager

import pytest

from casa_google_signin import erasure
from casa_google_signin.config import EraseConfig
from casa_google_signin.locks import LOCK_NAME, collect_lock, held
from casa_google_signin.testing.example import EXAMPLE_CONFIG
from casa_google_signin.testing.fixtures import ProcessStopped
from casa_google_signin.token_store import (ACTIVE_NAME, EPOCH_NAME, NOTICE_NAME, STAGED_NAME,
                                            TokenStore)

T = EXAMPLE_CONFIG.texts
OP = "operator@example.com"
KINDS = pytest.mark.parametrize("keep_sign_in", [False, True], ids=["full", "data-only"])


def _populated(world, *, staged=True) -> None:
    """A signed-in directory with a notice, a pending stage and data of the
    plugin's own."""
    world.stage("rt-first")
    assert world.recover() == "promoted"                 # an active record and its notice
    if staged:
        world.stage("rt-staged")
    (world.dir / "cache").mkdir()
    (world.dir / "cache" / "items.json").write_text("{}")
    (world.dir / "items.db").write_text("personal")


def _names(world) -> set[str]:
    return {path.name for path in world.dir.iterdir()}


@contextmanager
def _mode(path, mode: int):
    """While open, `path` has the permission bits `mode`. Skips the test for
    a user whom file permissions do not bind."""
    if os.geteuid() == 0:
        pytest.skip("file permissions do not bind the superuser")
    was = stat.S_IMODE(os.stat(path).st_mode)
    os.chmod(path, mode)
    try:
        yield
    finally:
        os.chmod(path, was)


# ── 1. Is there a directory at all ───────────────────────────────────────────

@KINDS
def test_no_data_directory_is_complete_and_creates_nothing(signin_world, keep_sign_in):
    world = signin_world
    session = world.service()
    result = erasure.erase(session, keep_sign_in=keep_sign_in)
    assert result == {"erasure": "complete", "report": T.nothing_held}
    assert not world.dir.exists() and world.leaves == []


@KINDS
@pytest.mark.parametrize("error", [PermissionError(13, "Permission denied"), OSError(5, "Input/output error")])
def test_an_erase_that_cannot_inspect_the_directory_is_incomplete(signin_world, monkeypatch,
                                                                  keep_sign_in, error):
    """Only a directory that does not exist holds nothing. One that cannot
    be looked at may hold a sign-in: "complete" there would have the plugin
    removed with the sign-in left behind."""
    world = signin_world
    _populated(world)
    before = world.files()
    real = os.stat

    def stat(path, *args, **kwargs):
        if str(path) == str(world.dir):
            raise error
        return real(path, *args, **kwargs)
    with monkeypatch.context() as patch:
        patch.setattr(os, "stat", stat)
        result = world.erase(keep_sign_in)
    assert result == {"erasure": "incomplete",
                      "report": T.erase_uninspectable.format(detail=error.strerror)}
    assert result["report"].startswith("Nothing was erased: ")
    assert world.files() == before and world.store.epoch() == 0


def test_a_data_path_that_is_not_a_directory_is_incomplete(signin_world):
    world = signin_world
    world.dir.write_text("not a directory")
    result = world.erase()
    assert result["erasure"] == "incomplete" and "it is not a directory" in result["report"]
    assert world.dir.read_text() == "not a directory"


@KINDS
def test_a_directory_that_cannot_be_opened_is_incomplete_and_nothing_changed(signin_world, keep_sign_in):
    """The directory is there, so it may hold a sign-in, but nothing in it
    can be reached, not even the lock. That is an answer Casa can read
    ("incomplete, run it again"), not an error raised at it."""
    world = signin_world
    _populated(world)
    before = world.files()
    session = world.service()
    with _mode(world.dir, 0o000):
        result = erasure.erase(session, keep_sign_in=keep_sign_in)
    assert result == {"erasure": "incomplete",
                      "report": T.erase_uninspectable.format(detail="Permission denied")}
    assert world.files() == before and world.store.epoch() == 0
    assert world.leaves == [] and world.auth.in_service


# ── 2. The plugin's own context, entered first ───────────────────────────────

class Hooks:
    """A plugin with data of its own: a lock file it keeps, work that must
    not be interrupted, and a lock on its own files."""

    def __init__(self):
        self.busy = False
        self.events: list[str] = []
        self.world = None
        # ("outer" or "walk", an exception): entering that context raises it,
        # as an unreadable lock file of the plugin's makes it fail.
        self.fault = None

    def _note(self, event: str) -> None:
        self.events.append(f"{event}:{'locked' if held(self.world.dir) else 'unlocked'}")

    @contextmanager
    def outer(self, data_dir):
        assert data_dir == self.world.dir
        self._note("outer-in")
        if self.fault and self.fault[0] == "outer":
            raise self.fault[1]
        try:
            yield not self.busy
        finally:
            self._note("outer-out")

    @contextmanager
    def walk(self, data_dir):
        assert data_dir == self.world.dir
        self._note("walk-in")
        if self.fault and self.fault[0] == "walk":
            raise self.fault[1]
        try:
            yield
        finally:
            self._note("walk-out")

    def config(self):
        return dataclasses.replace(EXAMPLE_CONFIG, erase=EraseConfig(
            extra_keep=frozenset({"items.lock"}), outer_context=self.outer,
            outer_busy_text="an example import is running", walk_context=self.walk,
            report_note="The example items already sent are not affected."))


@pytest.fixture
def hooked(make_signin_world):
    hooks = Hooks()
    hooks.world = make_signin_world(hooks.config())
    return hooks


@KINDS
def test_work_that_must_not_be_interrupted_stops_the_erase_before_anything(hooked, keep_sign_in):
    world = hooked.world
    _populated(world)
    before = world.files()
    hooked.busy = True
    session = world.service()
    result = erasure.erase(session, keep_sign_in=keep_sign_in)
    assert result == {"erasure": "incomplete", "report": T.erase_outer_busy.format(
        reason="an example import is running")}
    assert result["report"].startswith("Nothing was erased: an example import is running; ")
    assert world.files() == before and world.store.epoch() == 0 and world.leaves == []
    assert hooked.events == ["outer-in:unlocked", "outer-out:unlocked"]      # tried once, no lock taken


@KINDS
def test_the_order_is_the_plugins_context_the_sign_in_lock_then_the_walk_lock(hooked, keep_sign_in):
    """One order everywhere, so the plugin's own work, which takes its lock
    first and the sign-in lock later, can never deadlock with an erase."""
    world = hooked.world
    _populated(world)
    seen = []
    result = world.erase(keep_sign_in, before_delete=lambda: seen.append(
        (list(hooked.events), held(world.dir), ACTIVE_NAME in _names(world))))
    assert result["erasure"] == "complete"
    assert hooked.events == ["outer-in:unlocked", "walk-in:locked", "walk-out:locked",
                             "outer-out:unlocked"]
    # `before_delete` ran once, inside all three, before anything was deleted.
    assert seen == [(["outer-in:unlocked", "walk-in:locked"], True, True)]


@KINDS
def test_a_plugins_lock_files_are_never_deleted(hooked, keep_sign_in):
    world = hooked.world
    _populated(world)
    (world.dir / "items.lock").write_text("")
    assert world.erase(keep_sign_in)["erasure"] == "complete"
    assert "items.lock" in _names(world) and "items.db" not in _names(world)


@KINDS
def test_the_plugins_sentence_is_added_to_the_report_of_an_erase_that_ran(hooked, monkeypatch, keep_sign_in):
    world = hooked.world
    note = " The example items already sent are not affected."
    assert world.erase(keep_sign_in)["report"] == T.nothing_held + note
    _populated(world)
    with monkeypatch.context() as patch:
        patch.setattr(erasure, "_remove", _refusing("items.db"))
        report = world.erase(keep_sign_in)["report"]
    assert report.endswith(note) and "items.db (Permission denied)" in report
    done = world.erase(keep_sign_in)
    assert done == {"erasure": "complete",
                    "report": (T.erase_data_done if keep_sign_in else T.erase_done) + note}


# A plugin's context fails on entry with whatever its own files fail with:
# a file it may not read, or a disk that does not answer. Each is a file
# fault, answered with its own reason.
FILE_FAULTS = pytest.mark.parametrize("fault, reason", [
    (PermissionError(13, "Permission denied"), "Permission denied"),
    (OSError(5, "Input/output error"), "Input/output error"),
], ids=["may-not-read", "disk-error"])


@FILE_FAULTS
@KINDS
def test_a_plugins_context_that_cannot_be_entered_changes_nothing(hooked, keep_sign_in, fault, reason):
    """Its own files could not be read: the erase answers as for a directory
    it cannot read, before any lock and any change."""
    world = hooked.world
    _populated(world)
    before = world.files()
    hooked.fault = ("outer", fault)
    session = world.service()
    result = erasure.erase(session, keep_sign_in=keep_sign_in)
    assert result == {"erasure": "incomplete", "report": T.erase_uninspectable.format(detail=reason)}
    assert result["report"].startswith("Nothing was erased: ") and reason in result["report"]
    assert world.files() == before and world.store.epoch() == 0 and world.leaves == []
    assert hooked.events == ["outer-in:unlocked"] and not held(world.dir)


@FILE_FAULTS
@KINDS
def test_a_walk_lock_that_cannot_be_taken_is_incomplete_and_deletes_nothing(hooked, keep_sign_in,
                                                                           fault, reason):
    """After the epoch, in a full erase: the sign-in is already hidden, so
    the answer is not "nothing was erased" but an incomplete erase that says
    nothing could be deleted."""
    world = hooked.world
    _populated(world)
    before = world.files()
    hooked.fault = ("walk", fault)
    called = []
    session = world.service()
    result = erasure.erase(session, keep_sign_in=keep_sign_in, before_delete=lambda: called.append(1))
    text = T.erase_data_incomplete if keep_sign_in else T.erase_incomplete
    assert result == {"erasure": "incomplete", "report": (
        text.format(items=f"any file ({reason})")
        + " The example items already sent are not affected.")}
    assert f"any file ({reason})" in result["report"]
    assert called == [] and not held(world.dir)
    assert hooked.events == ["outer-in:unlocked", "walk-in:locked", "outer-out:unlocked"]
    if keep_sign_in:
        assert world.files() == before and world.store.epoch() == 0 and world.leaves == []
    else:
        assert {name: data for name, data in world.files().items() if name != EPOCH_NAME} == before
        assert world.store.epoch() == 1 and world.leaves == [world.auth]
    hooked.fault = None                                  # run again, it completes
    assert world.erase(keep_sign_in)["erasure"] == "complete"


@pytest.mark.parametrize("where", ["outer", "walk"])
def test_only_a_file_fault_entering_a_plugins_context_is_answered(hooked, monkeypatch, where):
    """Anything else raised entering the plugin's context, and any fault of
    the walk itself once inside, is not turned into an answer."""
    world = hooked.world
    _populated(world)
    hooked.fault = (where, RuntimeError("a mistake in the plugin"))
    with pytest.raises(RuntimeError):
        erasure.erase(world.service(), keep_sign_in=False)
    hooked.fault = None
    monkeypatch.setattr(erasure, "_delete_all_but", lambda *_: (_ for _ in ()).throw(
        OSError(5, "Input/output error")))
    with pytest.raises(OSError):
        erasure.erase(world.service(), keep_sign_in=False)


def test_an_erase_that_changed_nothing_does_not_carry_the_plugins_sentence(hooked, monkeypatch):
    world = hooked.world
    _populated(world)
    monkeypatch.setattr(erasure, "ERASE_LOCK_WAIT_S", 0.1)
    with collect_lock(world.dir):
        assert world.erase()["report"] == T.erase_busy


# ── 3. The sign-in lock ──────────────────────────────────────────────────────

@KINDS
def test_a_busy_lock_changes_nothing(signin_world, monkeypatch, keep_sign_in):
    world = signin_world
    _populated(world)
    monkeypatch.setattr(erasure, "ERASE_LOCK_WAIT_S", 0.1)
    before = world.files()
    session = world.service()
    with collect_lock(world.dir):
        result = erasure.erase(session, keep_sign_in=keep_sign_in)
    assert result == {"erasure": "incomplete", "report": T.erase_busy}
    assert result["report"].startswith("Nothing was erased: ")
    assert world.files() == before and world.store.epoch() == 0 and world.leaves == []


def test_the_erase_waits_for_a_sign_in_step_to_finish(signin_world):
    """A collect pass holds the lock for a Google answer or two: the erase
    waits for it instead of reporting busy at once."""
    world = signin_world
    _populated(world)
    taken = threading.Event()

    def sign_in_step():
        with collect_lock(world.dir):
            taken.set()
            time.sleep(0.4)
    worker = threading.Thread(target=sign_in_step)
    worker.start()
    taken.wait()
    result = world.erase()
    worker.join()
    assert result["erasure"] == "complete" and ACTIVE_NAME not in _names(world)


@KINDS
def test_the_lock_is_held_from_the_epoch_to_the_end_of_the_walk(signin_world, monkeypatch, keep_sign_in):
    """Released between the two, a collect pass could stage a grant after
    the epoch and have it deleted, or promote one the walk then misses."""
    world = signin_world
    _populated(world)
    seen = []
    real_bump, real_remove = TokenStore.bump_epoch, erasure._remove
    monkeypatch.setattr(TokenStore, "bump_epoch",
                        lambda store: (seen.append(("epoch", held(world.dir))), real_bump(store))[1])
    monkeypatch.setattr(erasure, "_remove",
                        lambda path: (seen.append((path.name, held(world.dir))), real_remove(path))[1])
    assert world.erase(keep_sign_in)["erasure"] == "complete"
    assert seen and all(locked for _what, locked in seen)
    assert (seen[0][0] == "epoch") is (not keep_sign_in)
    assert not held(world.dir)


# ── 4. The full erase: the epoch, then out of service ────────────────────────

def test_the_epoch_is_raised_before_anything_is_deleted(signin_world, monkeypatch):
    world = signin_world
    _populated(world)
    seen = []
    real = erasure._remove
    monkeypatch.setattr(erasure, "_remove",
                        lambda path: (seen.append(world.store.epoch()), real(path))[1])
    world.erase()
    assert seen and set(seen) == {1}


def test_each_full_erase_raises_the_epoch_by_one(signin_world):
    world = signin_world
    world.recover()
    for expected in (1, 2, 3):
        assert world.erase()["erasure"] == "complete"
        assert world.store.epoch() == expected and (world.dir / EPOCH_NAME).read_text() == str(expected)


@pytest.mark.parametrize("fault", ["write", "read"])
def test_an_erase_that_cannot_raise_the_epoch_deletes_nothing(signin_world, monkeypatch, fault, capsys):
    """Deleting first would leave the old epoch in force with the files
    gone: every link from before the erase would still connect."""
    world = signin_world
    _populated(world)
    world.erase()                                        # so that an epoch file exists
    _populated(world)
    before = world.files()
    session = world.service()
    world.leaves.clear()                                 # the first erase's
    if fault == "write":
        with monkeypatch.context() as patch:
            patch.setattr(TokenStore, "bump_epoch",
                          lambda store: (_ for _ in ()).throw(OSError(28, "No space left on device")))
            result = erasure.erase(session, keep_sign_in=False)
    else:
        with world.unreadable("epoch"):
            result = erasure.erase(session, keep_sign_in=False)
    assert result == {"erasure": "incomplete", "report": T.erase_epoch_failed}
    assert world.files() == before and world.leaves == []
    assert "could not raise the sign-in epoch" in capsys.readouterr().err


def test_an_erase_stopped_after_the_epoch_was_written_does_not_say_nothing_changed(signin_world, monkeypatch):
    """The write reached the disk and then failed. The current sign-in is
    already hidden, so "nothing was erased" would be untrue."""
    world = signin_world
    _populated(world)
    real = TokenStore.bump_epoch

    def bump_then_fail(store):
        real(store)
        raise OSError(5, "Input/output error")
    monkeypatch.setattr(TokenStore, "bump_epoch", bump_then_fail)
    result = world.erase()
    assert result["erasure"] == "incomplete"
    assert "Nothing was erased" not in result["report"]
    assert "may already have stopped working" in result["report"]
    assert world.store.epoch() == 1 and world.store.load_active() is None
    assert ACTIVE_NAME in _names(world)


def test_the_full_erase_takes_this_process_out_of_service(signin_world, monkeypatch):
    world = signin_world
    _populated(world)
    assert world.auth.in_service
    session = world.service()
    seen = []
    real = session.leave
    monkeypatch.setattr(session, "leave", lambda: (seen.append(
        (world.store.epoch(), held(world.dir), ACTIVE_NAME in _names(world))), real())[1])
    assert erasure.erase(session, keep_sign_in=False)["erasure"] == "complete"
    assert seen == [(1, True, True)]                     # epoch raised, lock held, nothing deleted yet
    assert world.leaves == [world.auth] and not world.auth.in_service


def test_the_data_only_erase_raises_no_epoch_and_stays_in_service(signin_world):
    world = signin_world
    _populated(world)
    session = world.service()
    assert erasure.erase(session, keep_sign_in=True)["erasure"] == "complete"
    assert world.store.epoch() == 0 and EPOCH_NAME not in _names(world)
    assert world.leaves == [] and world.auth.in_service
    assert world.auth.google_grant()[0]                  # and what it kept still works


# ── 5. The walk ──────────────────────────────────────────────────────────────

def test_the_full_erase_leaves_only_the_epoch_and_the_lock(signin_world):
    world = signin_world
    _populated(world)
    result = world.erase()
    assert result == {"erasure": "complete", "report": T.erase_done}
    assert _names(world) == {LOCK_NAME, EPOCH_NAME}
    assert "rt-first" not in world.held() and "rt-staged" not in world.held()


def test_the_data_only_erase_keeps_the_sign_in_files_as_they_are(signin_world):
    world = signin_world
    _populated(world)
    world.erase()                                        # an epoch file to keep
    _populated(world)
    before = world.files()
    del before["items.db"]
    result = world.erase(keep_sign_in=True)
    assert result == {"erasure": "complete", "report": T.erase_data_done}
    assert _names(world) == {LOCK_NAME, EPOCH_NAME, ACTIVE_NAME, STAGED_NAME, NOTICE_NAME}
    assert world.files() == before                       # byte for byte


def test_what_a_data_only_erase_kept_is_as_usable_as_before(signin_world):
    world = signin_world
    _populated(world, staged=False)
    link = world.attempt("rt-next")
    assert world.erase(keep_sign_in=True)["erasure"] == "complete"
    again = world.restart()
    assert world.recover(again) == "none" and again.active_refresh_token == "rt-first"
    out = world.collect(again)
    assert out["promoted"] and world.casa.acked[-1] == link


@KINDS
def test_a_file_a_later_version_adds_is_erased_by_default(signin_world, keep_sign_in):
    """Deletion is by what to keep, never by what to delete."""
    world = signin_world
    _populated(world)
    (world.dir / "something_new.db").write_text("personal")
    (world.dir / ".hidden").write_text("personal")
    assert world.erase(keep_sign_in)["erasure"] == "complete"
    assert not {"something_new.db", ".hidden", "items.db", "cache"} & _names(world)


@KINDS
def test_a_symlink_is_removed_not_followed(signin_world, tmp_path, keep_sign_in):
    world = signin_world
    world.recover()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("not ours")
    (world.dir / "saved").symlink_to(outside)
    assert world.erase(keep_sign_in)["erasure"] == "complete"
    assert (outside / "keep.txt").exists() and "saved" not in _names(world)


def test_a_sign_in_file_that_cannot_be_read_is_deleted_all_the_same(signin_world):
    """A delete needs only the directory. An erase that stopped at an
    unreadable sign-in could never be completed."""
    world = signin_world
    _populated(world)
    with world.unreadable("active"), world.unreadable("staged"), world.unreadable("notices"):
        result = world.erase()
    assert result["erasure"] == "complete" and _names(world) == {LOCK_NAME, EPOCH_NAME}


def test_a_sign_in_file_that_is_not_json_is_deleted_all_the_same(signin_world):
    world = signin_world
    world.recover()
    for name in (ACTIVE_NAME, STAGED_NAME, NOTICE_NAME):
        (world.dir / name).write_text("{not json")
    assert world.erase()["erasure"] == "complete" and _names(world) == {LOCK_NAME, EPOCH_NAME}


def test_the_erase_deletes_another_sessions_sign_in_too(signin_world):
    """The user chose to erase the plugin's sign-in, whichever session made
    it. (Every other step leaves another session's records alone.)"""
    world = signin_world
    theirs = world.configure("jo@example.org", "client-new")
    world.stage("rt-theirs")
    assert world.recover(theirs) == "promoted"
    world.stage("rt-theirs-2")
    mine = world.configure(OP)
    assert world.erase(auth=mine)["erasure"] == "complete"
    assert _names(world) == {LOCK_NAME, EPOCH_NAME}


def _refusing(*names):
    real = erasure._remove

    def remove(path):
        if path.name in names:
            raise PermissionError(13, "Permission denied")
        real(path)
    return remove


@KINDS
def test_a_deletion_that_fails_is_incomplete_and_names_what_is_left(signin_world, monkeypatch, keep_sign_in):
    world = signin_world
    _populated(world)
    monkeypatch.setattr(erasure, "_remove", _refusing("items.db", "cache"))
    result = world.erase(keep_sign_in)
    text = T.erase_data_incomplete if keep_sign_in else T.erase_incomplete
    assert result == {"erasure": "incomplete", "report": text.format(
        items="cache (Permission denied), items.db (Permission denied)")}
    assert {"items.db", "cache"} <= _names(world)
    if not keep_sign_in:                                 # the rest was deleted, and the epoch raised
        assert ACTIVE_NAME not in _names(world) and world.store.epoch() == 1


def test_a_file_that_is_still_there_after_the_walk_is_incomplete(signin_world, monkeypatch):
    """A removal that reports success and removes nothing."""
    world = signin_world
    _populated(world)
    real = erasure._remove
    monkeypatch.setattr(erasure, "_remove", lambda path: None if path.name == ACTIVE_NAME else real(path))
    result = world.erase()
    assert result == {"erasure": "incomplete", "report": T.erase_incomplete.format(items=ACTIVE_NAME)}


def test_a_directory_that_cannot_be_listed_is_incomplete(signin_world):
    """The lock can be taken, the entries cannot be listed: nothing was
    deleted and nothing can be named, and the report says that much."""
    world = signin_world
    _populated(world)
    before = world.files()
    with _mode(world.dir, 0o300):                        # entries can be opened by name, not listed
        result = world.erase(keep_sign_in=True)
    assert result == {"erasure": "incomplete", "report": T.erase_data_incomplete.format(
        items="what the data directory holds (Permission denied)")}
    assert world.files() == before


@KINDS
def test_before_delete_runs_under_the_lock_before_the_walk(signin_world, keep_sign_in):
    """For what the process holds in memory and would write back: it is
    dropped while nothing can run in between."""
    world = signin_world
    _populated(world)
    seen = []
    world.erase(keep_sign_in, before_delete=lambda: seen.append(
        (held(world.dir), "items.db" in _names(world), world.store.epoch())))
    assert seen == [(True, True, 0 if keep_sign_in else 1)]


@KINDS
def test_before_delete_is_not_called_by_an_erase_that_changes_nothing(signin_world, monkeypatch, keep_sign_in):
    world = signin_world
    _populated(world)
    monkeypatch.setattr(erasure, "ERASE_LOCK_WAIT_S", 0.1)
    called = []
    with collect_lock(world.dir):
        world.erase(keep_sign_in, before_delete=lambda: called.append(1))
    assert called == []


# ── 6. The report, and what holds afterwards ─────────────────────────────────

def test_the_full_report_says_how_to_withdraw_the_access_by_hand(signin_world):
    """No erase withdraws anything at Google: the report must not suggest
    it did, and must say where the user can."""
    world = signin_world
    _populated(world)
    report = world.erase()["report"]
    assert "was not withdrawn" in report and erasure.PERMISSIONS_PAGE in report
    assert erasure.PERMISSIONS_PAGE == "https://myaccount.google.com/permissions"


def test_the_data_only_report_says_the_sign_in_is_kept(signin_world):
    world = signin_world
    _populated(world)
    report = world.erase(keep_sign_in=True)["report"]
    assert report.startswith("The Example sign-in files are kept")


def test_after_an_erase_an_old_link_connects_nothing_and_a_new_one_connects(signin_world):
    world = signin_world
    world.connect("rt-A")
    old = world.attempt("rt-B")
    assert world.erase()["erasure"] == "complete"
    out = world.collect()
    assert out == {"status": "ok", "messages": [T.old_sign_in], "promoted": False}
    assert world.casa.acked[-1] == old and ACTIVE_NAME not in _names(world)
    assert world.connect("rt-C")["promoted"]
    assert world.raw("active")["epoch"] == 1 and world.raw("active")["refresh_token"] == "rt-C"


def test_an_erase_stopped_after_the_epoch_leaves_nothing_usable(signin_world):
    """The process stopped between the epoch and the walk: every file is
    still there, and none of it is a sign-in any more. The erase run again
    completes."""
    world = signin_world
    _populated(world)
    link = world.attempt("rt-B")
    with world.stop_at(world.store, "bump_epoch", after=True), pytest.raises(ProcessStopped):
        world.erase()
    assert {ACTIVE_NAME, STAGED_NAME, NOTICE_NAME} <= _names(world)

    again = world.restart()
    asked = len(world.google.refreshes)
    assert world.recover(again) == "none" and not again.in_service
    assert world.collect(again)["messages"] == [T.old_sign_in]
    assert len(world.google.refreshes) == asked and world.casa.acked[-1] == link
    assert world.erase(auth=again)["erasure"] == "complete"
    assert _names(world) == {LOCK_NAME, EPOCH_NAME} and world.store.epoch() == 2


def test_the_sign_in_files_a_data_only_erase_keeps_are_the_stores_own():
    assert erasure.SIGN_IN_FILES == {ACTIVE_NAME, STAGED_NAME, NOTICE_NAME}
    assert erasure.ERASE_LOCK_WAIT_S == 5.0
