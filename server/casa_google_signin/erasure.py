"""The two erases Casa runs when a plugin is uninstalled with an erase choice.

Casa removes the plugin only when the erase reports `{"erasure": "complete"}`,
so "complete" is a promise: nothing of the kind the user chose is left in the
data directory. Anything short of that is `incomplete` with a report that
says what is left, and the plugin stays installed so the erase can be run
again.

Neither erase asks Google to revoke anything. Google's revoke endpoint works
on the Google Cloud project, not on one client, so in a project several
plugins share it would end their sign-ins too. Casa holds the only copy of
the sign-in and the full erase deletes it; its report says how to withdraw
the access at Google by hand.

Two kinds, one walk over the data directory:

- The full erase first raises the sign-in epoch, so nothing from before it
  connects or is served again, in this process or any other: a link, a
  stage, a stored sign-in and a notice of an earlier epoch are never used.
  Then it takes this process out of service and deletes everything but the
  epoch and the lock files, the sign-in files included, whether or not they
  can be read: a delete needs only the directory.
- The data-only erase deletes everything except the sign-in files and the
  epoch. It raises no epoch, so what it keeps is exactly as usable afterwards
  as it was before.

No erase deletes the sign-in lock (other processes may hold or wait on it;
unlinking it would let one lock a fresh file while another still believes it
holds the lock) or the epoch (an epoch back at 0 would bring every link from
before the erase back into use).

Deletion is by a list of what to keep, never a list of what to delete: a
file a later version adds is erased by default. The walk lists the directory
under the lock, so nothing read before the lock decides what is deleted. The
erase deletes whatever sign-in is stored, whichever session made it.

A plugin with data of its own adds to this through `EraseConfig`: lock files
to keep, a context to enter first (work that must not be interrupted), and a
context to hold around the walk. The order is always: the plugin's outer
context, the sign-in lock, the plugin's walk context.
"""
from __future__ import annotations

import os
import shutil
import stat
import sys
from contextlib import ExitStack
from pathlib import Path

from .config import PERMISSIONS_PAGE
from .locks import LOCK_NAME, collect_lock
from .token_store import ACTIVE_NAME, EPOCH_NAME, NOTICE_NAME, STAGED_NAME

__all__ = ["ERASE_LOCK_WAIT_S", "PERMISSIONS_PAGE", "SIGN_IN_FILES", "erase"]

# How long an erase waits for a sign-in step in another process (a collect
# pass or a recovery: a Google answer or two) before it gives up. Read when
# `erase` runs.
ERASE_LOCK_WAIT_S = 5.0

# What a data-only erase keeps of the store: what a reinstall needs to carry
# on signed in, and the notices that report a sign-in's outcome. It also
# keeps the epoch.
SIGN_IN_FILES = frozenset({ACTIVE_NAME, STAGED_NAME, NOTICE_NAME})


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _result(complete: bool, report: str, note: str = "") -> dict:
    return {"erasure": "complete" if complete else "incomplete",
            "report": f"{report} {note}" if note else report}


def erase(service, *, keep_sign_in: bool, before_delete=None) -> dict:
    """Run one erase over the data directory of `service`; the result Casa
    reads. `keep_sign_in` True is the data-only erase.

    `service` is the session: `service.auth` is its `GoogleAuth`, and
    `service.leave()` takes the process out of service. `before_delete` runs
    under every lock just before the walk, for in-memory state that would
    otherwise write deleted files back.

    The sign-in lock is held from the epoch to the end of the walk, so no
    collect pass or recovery stages or promotes a grant in between. It is
    waited for ERASE_LOCK_WAIT_S; a lock still held then is an incomplete
    erase that changed nothing.
    """
    auth = service.auth
    config, texts, store = auth.config, auth.config.texts, auth.store
    hooks = config.erase
    data_dir = Path(store.dir)

    # 1. Without any lock: is there a directory at all? Only a directory
    # that does not exist holds nothing. One that cannot be inspected may
    # hold a sign-in, so that is not "nothing held".
    try:
        mode = os.stat(data_dir).st_mode
    except FileNotFoundError:
        return _result(True, texts.nothing_held, hooks.report_note)
    except OSError as exc:
        return _result(False, texts.erase_uninspectable.format(detail=exc.strerror or exc))
    if not stat.S_ISDIR(mode):
        return _result(False, texts.erase_uninspectable.format(detail="it is not a directory"))

    # 2. The plugin's own work that must not be interrupted, tried once. A
    # context that cannot be entered (its own lock file unreadable) fails
    # here, before anything was changed.
    with ExitStack() as outer:
        try:
            free = _enter(outer, hooks.outer_context, data_dir, True)
        except OSError as exc:
            return _result(False, texts.erase_uninspectable.format(detail=exc.strerror or exc))
        if not free:
            return _result(False, texts.erase_outer_busy.format(reason=hooks.outer_busy_text))
        # 3. The sign-in lock. A directory that is there but cannot be
        # opened fails here, before anything was changed.
        with ExitStack() as locked:
            try:
                held = locked.enter_context(collect_lock(data_dir, wait=ERASE_LOCK_WAIT_S))
            except OSError as exc:
                return _result(False, texts.erase_uninspectable.format(detail=exc.strerror or exc))
            if not held:
                return _result(False, texts.erase_busy)
            keep = {LOCK_NAME, EPOCH_NAME} | hooks.extra_keep
            if keep_sign_in:
                keep |= SIGN_IN_FILES
            else:
                # 4. The epoch first: from here nothing older connects or is
                # served. Then this process stops serving.
                try:
                    store.bump_epoch()
                except OSError as exc:
                    # Not "nothing was erased": the epoch may have been
                    # written before the error, and a raised epoch already
                    # hides the current sign-in.
                    print(f"{config.log_prefix}: the erase could not raise the sign-in epoch "
                          f"({exc}).", file=sys.stderr)
                    return _result(False, texts.erase_epoch_failed)
                service.leave()
            # 5. The walk, under the plugin's own lock on its files. A lock
            # that cannot be taken deletes nothing; in a full erase the epoch
            # is raised already, so that is an incomplete erase, not one
            # that changed nothing.
            try:
                _enter(locked, hooks.walk_context, data_dir, None)
            except OSError as exc:
                errors, left = [f"any file ({exc.strerror or exc})"], []
            else:
                if before_delete is not None:
                    before_delete()
                errors, left = _delete_all_but(data_dir, keep)

    # 6. The report.
    if errors or left:
        text = texts.erase_data_incomplete if keep_sign_in else texts.erase_incomplete
        return _result(False, text.format(items=", ".join(errors or left)), hooks.report_note)
    return _result(True, texts.erase_data_done if keep_sign_in else texts.erase_done,
                   hooks.report_note)


def _enter(stack: ExitStack, hook, data_dir: Path, default):
    """Enter the context the plugin's `hook` makes for `data_dir` on `stack`
    and return what it yields; `default` when the plugin has no such hook.
    Only making and entering it is inside a caller's handler: what runs in
    the context is not."""
    if hook is None:
        return default
    return stack.enter_context(hook(data_dir))


def _delete_all_but(data_dir: Path, keep) -> tuple[list[str], list[str]]:
    """Delete every entry of `data_dir` not named in `keep`. Returns (errors,
    left): the deletions that failed, each with its reason, and what is
    still there that should not be."""
    errors = []
    try:
        for entry in sorted(data_dir.iterdir()):
            if entry.name in keep:
                continue
            try:
                _remove(entry)
            except OSError as exc:
                errors.append(f"{entry.name} ({exc.strerror or exc})")
        left = sorted(entry.name for entry in data_dir.iterdir() if entry.name not in keep)
    except OSError as exc:
        # The directory could not be listed, so nothing says what is left.
        return [*errors, f"what the data directory holds ({exc.strerror or exc})"], []
    return errors, left
