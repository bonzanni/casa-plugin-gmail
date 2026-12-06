"""The two erasers Casa runs when the plugin is uninstalled with an erase choice.

Casa (>= 0.331.0) asks the operator at uninstall, runs the eraser this plugin
declares for the chosen kind, and removes the plugin only when the eraser
reports ``{"erasure": "complete"}``. So "complete" is a promise: nothing of the
kind the operator chose is left, and every revocation Google was asked for was
confirmed. Anything short of that is ``incomplete`` with a report that says
what is left, and the plugin stays installed so the erase can be run again.

Two kinds, one walk over the data directory:

* ``erase_everything`` (``casa.eraseTool``) revokes every stored grant at
  Google, then deletes everything in ``CLAUDE_PLUGIN_DATA``. A grant whose
  revocation is not confirmed keeps its token file, so a second run can still
  revoke it — deleting it would leave the grant live at Google with no way to
  reach it from Casa. A credential file that cannot be read whole (a read
  error, a write cut short) is kept the same way and never offered to Google:
  a fragment's ``invalid_token`` would prove nothing about the real grant.
* ``erase_data`` (``casa.eraseDataOnlyTool``) deletes everything EXCEPT the
  sign-in files (the token store), so a reinstall carries on without
  authorizing again.

Both kinds leave the three lock files (the collect lock, the sent log's and
the sends lock): they are empty, and other server processes may be holding
or waiting on them.

Neither runs while an email is being sent, in any server process: every
send holds the sends lock (shared) from before its duplicate check, its
wait for an earlier send with the same request_id included, until its
receipt is written. An erase only tries the lock exclusively; while a send
holds it the erase does nothing and reports ``incomplete``. Erasing under a
send instead would either lose the receipt that stops its retry from
sending twice, or let the receipt come back after "complete".

Deletion is by an allowlist of what to keep, never a list of what to delete: a
file a future version adds is erased by default.
"""
from __future__ import annotations

import json
import os
import shutil
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import sent_log
from auth_flow import LOCK_NAME, collect_lock
from token_store import ACTIVE_NAME, NOTICE_NAME, STAGED_NAME

REVOKE_URI = "https://oauth2.googleapis.com/revoke"
PERMISSIONS_PAGE = "https://myaccount.google.com/permissions"

# What a data-only erase keeps: exactly what a reinstall needs to carry on
# signed in, plus the notices that report a sign-in's outcome.
SIGN_IN_FILES = frozenset({ACTIVE_NAME, STAGED_NAME, NOTICE_NAME})

# What no erase deletes: the collect lock, the sent log's lock and the sends lock.
LOCK_FILES = frozenset({LOCK_NAME, sent_log.LOCK_NAME, sent_log.SENDS_LOCK_NAME})

# The sent log, as the server names it. Its lock is found from its place in
# the data directory, so the erase needs the path and no log object.
_SENT_LOG_NAME = "sent_log.json"

_HANDOFF_NOTE = (
    "Attachments already handed to Casa's handoff folder are Casa's and expire "
    "there within 7 days. Your mail at Google is not touched, and Home "
    "Assistant backups taken earlier still hold this data.")


def revoke_token(token: str, timeout: float = 15.0) -> tuple[str, str]:
    """Ask Google to revoke `token`: ``(outcome, detail)``.

    ``revoked`` on 200. ``already_invalid`` on 400 ``invalid_token`` — Google's
    answer for a token that is revoked or expired, so no grant is live either
    way. Everything else, transport failures included, is ``failed``: the grant
    may still be live, and only a confirmed answer may say otherwise.
    """
    body = urllib.parse.urlencode({"token": token}).encode()
    req = urllib.request.Request(REVOKE_URI, data=body, method="POST")
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status = resp.status
    except urllib.error.HTTPError as exc:
        try:
            parsed = json.loads(exc.read().decode())
        except Exception:
            parsed = None
        code = parsed.get("error") if isinstance(parsed, dict) else None
        if exc.code == 400 and code == "invalid_token":
            return "already_invalid", ""
        return "failed", f"Google answered {exc.code} {code or ''}".strip()
    except (urllib.error.URLError, OSError) as exc:
        return "failed", f"could not reach Google ({exc})"
    if status == 200:
        return "revoked", ""
    return "failed", f"Google answered {status}"


def _remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink()


def _result(complete: bool, report: str) -> dict:
    return {"erasure": "complete" if complete else "incomplete", "report": report}


def erase(store, *, keep_sign_in: bool, revoke=revoke_token,
          before_delete=None) -> dict:
    """Run one eraser over `store`'s directory; the result Casa reads.

    Holds the collect lock throughout, so no collect pass or startup recovery
    can stage or promote a credential between the revocation and the delete.
    A held lock is an incomplete erasure, never a wait.

    Once Google has answered, it also holds the sent log's lock, from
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
                "Nothing was erased: an email is being sent right now. Run the "
                "erase again in a moment."))
        return _erase(store, data_dir, keep_sign_in, revoke, before_delete)


def _erase(store, data_dir: Path, keep_sign_in: bool, revoke, before_delete) -> dict:
    with collect_lock(data_dir) as held:
        if not held:
            return _result(False, (
                "Nothing was erased: a Gmail sign-in is being finished right "
                "now. Run the erase again in a moment."))
        keep = set(SIGN_IN_FILES) if keep_sign_in else set()
        lines = []
        failed = []
        unreadable = []
        if not keep_sign_in:
            tokens = {}
            for name, token in store.credential_files().items():
                if token is None:
                    # Unreadable or cut short: whatever grant it holds cannot
                    # be revoked from here, so it is neither deleted nor
                    # counted as nothing.
                    keep.add(name)
                    unreadable.append(name)
                else:
                    tokens.setdefault(token, []).append(name)
            for token, names in tokens.items():
                outcome, detail = revoke(token)
                if outcome == "failed":
                    keep.update(names)
                    failed.append(detail)
            if tokens and not failed:
                lines.append("Revoked Gmail's access at Google.")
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
    if failed:
        lines.append(
            "Gmail's access could NOT be confirmed revoked ("
            + "; ".join(failed) + "), so its sign-in is kept to try again. "
            f"You can also remove access yourself at {PERMISSIONS_PAGE}.")
    if unreadable:
        lines.append(
            "Could not read " + ", ".join(sorted(unreadable)) + " as a Gmail "
            "sign-in, so any access it holds cannot be revoked from here; it is "
            f"kept. Remove Gmail's access at {PERMISSIONS_PAGE}, then uninstall "
            "again choosing Keep data.")
    if errors or left:
        lines.append("Could not delete: " + ", ".join(errors or left) + ".")
    lines.append(_HANDOFF_NOTE)
    return _result(not failed and not unreadable and not errors and not left,
                   " ".join(lines))
