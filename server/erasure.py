"""The two erasers Casa runs when the plugin is uninstalled with an erase choice.

Casa (>= 0.331.0) asks the operator at uninstall, runs the eraser this plugin
declares for the chosen kind, and removes the plugin only when the eraser
reports ``{"erasure": "complete"}``. So "complete" is a promise: nothing of the
kind the operator chose is left. Anything short of that is ``incomplete`` with
a report that says what is left, and the plugin stays installed so the erase
can be run again.

Neither eraser asks Google to revoke anything. Google's revocation works on
the whole Google Cloud project, not on one OAuth client, so in a project the
Gmail, Calendar and Drive plugins share it would sign all of them out (#28).
Casa holds the only copy of the sign-in, and the full erase deletes it; its
report says how to withdraw the access at Google by hand.

Two kinds, one walk over the data directory:

* ``erase_everything`` (``casa.eraseTool``) first raises the sign-in epoch, so
  no sign-in link minted before it connects afterwards, then deletes
  everything in ``CLAUDE_PLUGIN_DATA``, the stored sign-in included, whether
  or not it can be read.
* ``erase_data`` (``casa.eraseDataOnlyTool``) deletes everything EXCEPT the
  sign-in files (the token store), so a reinstall carries on without
  authorizing again.

Both kinds leave the three lock files (the collect lock, the sent log's and
the sends lock): they are empty, and other server processes may be holding
or waiting on them. Both leave the epoch: back at 0 it would let every link
from before an erase connect again. The lock files of the request_ids
(``send-ids/``) are deleted with the rest: a send has one open only while it
holds the sends lock, which the erase holds exclusively for the walk.

Neither runs while an email is being sent, in any server process: every
send holds the sends lock (shared) from before its duplicate check, its
wait for an earlier send with the same request_id included, until its
receipt is written. An erase only tries the lock exclusively; while a send
holds it the erase does nothing and reports ``incomplete``. Erasing under a
send instead would either lose the receipt that stops its retry from
sending twice, or let the receipt come back after "complete".

Neither runs while an attachment is being saved, for the same reason:
``save_attachment`` holds the sends lock (shared) from before it looks at
its destination until the file is written, or the file would come back
after "complete".

Deletion is by an allowlist of what to keep, never a list of what to delete: a
file a future version adds is erased by default.
"""
from __future__ import annotations

import shutil
from pathlib import Path

import sent_log
from auth_flow import LOCK_NAME, collect_lock
from token_store import ACTIVE_NAME, EPOCH_NAME, NOTICE_NAME, STAGED_NAME

PERMISSIONS_PAGE = "https://myaccount.google.com/permissions"

# What a data-only erase keeps: exactly what a reinstall needs to carry on
# signed in, plus the notices that report a sign-in's outcome.
SIGN_IN_FILES = frozenset({ACTIVE_NAME, STAGED_NAME, NOTICE_NAME})

# What no erase deletes: the collect lock, the sent log's lock, the sends lock
# and the sign-in epoch.
LOCK_FILES = frozenset({LOCK_NAME, sent_log.LOCK_NAME, sent_log.SENDS_LOCK_NAME, EPOCH_NAME})

# The sent log, as the server names it. Its lock is found from its place in
# the data directory, so the erase needs the path and no log object.
_SENT_LOG_NAME = "sent_log.json"

# Said by every full erase.
_AT_GOOGLE = (
    "Gmail's access at Google was not withdrawn: Casa held the only copy of the "
    "sign-in, and the erase deletes it. To withdraw it as well, remove the app at "
    f"{PERMISSIONS_PAGE}, which signs out every Casa plugin that shares its "
    "Google Cloud project, or delete Gmail's OAuth client in the Google Cloud "
    "console, which ends Gmail's access only and can be restored within 30 days.")

_HANDOFF_NOTE = (
    "Attachments already handed to Casa's handoff folder are Casa's and expire "
    "there within 7 days. Your mail at Google is not touched, and Home "
    "Assistant backups taken earlier still hold this data.")


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _result(complete: bool, report: str) -> dict:
    return {"erasure": "complete" if complete else "incomplete", "report": report}


def erase(store, *, keep_sign_in: bool, before_delete=None) -> dict:
    """Run one eraser over `store`'s directory; the result Casa reads.

    Holds the collect lock throughout, so no collect pass or startup recovery
    can stage or promote a credential while the walk deletes. A held lock is
    an incomplete erasure, never a wait.

    For the walk it also holds the sent log's lock, from
    `before_delete` to the final look at what is left: no other server
    process, and no cleanup in this one, is then part-way through rewriting
    the log while the walk deletes. That lock is taken by the log's place in
    the directory, so an eraser that never built a log takes it all the same,
    and it is waited for, since its holders only ever do a file operation.
    `before_delete` runs under both locks just before the walk, for in-memory
    state that would otherwise write deleted files back.
    """
    data_dir = store.dir
    if not data_dir.exists():
        return _result(True, "Gmail held no data here. " + _HANDOFF_NOTE)
    with sent_log.no_send_running(str(data_dir / _SENT_LOG_NAME)) as free:
        if not free:
            return _result(False, (
                "Nothing was erased: Gmail is sending an email or saving an "
                "attachment right now. Run the erase again in a moment."))
        return _erase(store, data_dir, keep_sign_in, before_delete)


def _erase(store, data_dir: Path, keep_sign_in: bool, before_delete) -> dict:
    with collect_lock(data_dir) as held:
        if not held:
            return _result(False, (
                "Nothing was erased: a Gmail sign-in is being finished right "
                "now. Run the erase again in a moment."))
        keep = set(SIGN_IN_FILES) if keep_sign_in else set()
        lines = []
        if not keep_sign_in:
            try:
                store.bump_epoch()          # first: from here no older link connects
            except (OSError, ValueError) as exc:
                return _result(False, (
                    f"Nothing was deleted: the erase could not record itself ({exc}). "
                    "Run the erase again."))
        with sent_log.log_lock(str(data_dir / _SENT_LOG_NAME)):
            if before_delete is not None:
                before_delete()
            removed = []
            errors = []
            for entry in sorted(data_dir.iterdir()):
                if entry.name in LOCK_FILES or entry.name in keep:
                    continue
                try:
                    _remove(entry)
                    # The report lists the data deleted; the request_ids'
                    # lock folder is the plugin's own, so it is deleted
                    # without a mention. Left behind, it is named below.
                    if entry.name != sent_log.SEND_IDS_DIR:
                        removed.append(entry.name)
                except OSError as exc:
                    errors.append(f"{entry.name} ({exc.strerror or exc})")
            # The lock files themselves stay: they are empty, and unlinking
            # one while held would let another process lock a fresh inode
            # while this one still believes it holds the lock.
            left = sorted(e.name for e in data_dir.iterdir()
                          if e.name not in LOCK_FILES and e.name not in keep)
    if removed:
        lines.append("Deleted " + ", ".join(removed) + ".")
    else:
        lines.append("There was no stored Gmail data to delete.")
    if keep_sign_in:
        lines.append("The Gmail sign-in is kept, so a reinstall stays connected.")
    else:
        lines.append(_AT_GOOGLE)
    if errors or left:
        lines.append("Could not delete: " + ", ".join(errors or left) + ".")
    lines.append(_HANDOFF_NOTE)
    return _result(not errors and not left, " ".join(lines))
