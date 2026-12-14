import fcntl
import hashlib
import json
import os
import threading
import time
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone, timedelta
from pathlib import Path

import anyio

from casa_google_signin.durable import durable_write

RETENTION_DAYS = 90
CLEANUP_INTERVAL_SECONDS = 24 * 3600

LOCK_NAME = "sent_log.lock"


class _Held:
    """One lock file as this process holds it: the thread that has it, how
    many times over, and the single descriptor the file lock is on."""

    def __init__(self):
        self.thread = threading.RLock()
        self.depth = 0
        self.fd = None


_held: dict[str, _Held] = {}
_held_guard = threading.Lock()


def _lock_path(path: str) -> str:
    directory = os.path.realpath(os.path.dirname(os.path.abspath(path)))
    return os.path.join(directory, LOCK_NAME)


# Every send holds this file shared, from before it waits its turn for its
# request_id until its receipt is written, and so does a tool while it takes
# an attachment out some other way (`writing`): into a file under the data
# folder, or to Casa. Each checks the sign-in again once it holds the lock.
# An erase must hold it exclusively, and only tries (see signin_config.py).
# Never deleted: a new file would be a second, separate lock.
SENDS_LOCK_NAME = "sends.lock"


def _sends_lock_fd(path: str) -> int:
    """A descriptor of its own on the sends lock beside the log at `path`: a
    flock belongs to the open file, so each holder needs its own."""
    directory = os.path.dirname(_lock_path(path))
    os.makedirs(directory, exist_ok=True)
    return os.open(os.path.join(directory, SENDS_LOCK_NAME), os.O_CREAT | os.O_RDWR, 0o600)


@asynccontextmanager
async def sending(path: str):
    """Held by a send over the log at `path` while it may still write a
    receipt, in any process. Taken before the send first yields to the event
    loop, so an erase scheduled after it on the same loop cannot overtake it.
    Waits (off the event loop) only while an erase or a sweep of the request
    lock files holds it exclusively, for file operations only: an erase tries
    the sends lock once, under the sign-in lock, and holds it for its file
    walk; it never holds it while it waits for a sign-in step.

    The send passed its sign-in check before it asked for this lock, and an
    erase in another process may have been served the lock first. So the
    send checks the sign-in again as its first step under the lock
    (server._send_once): a full erase raises the erase count only once it
    holds this lock, and that check reads the count at every call."""
    fd = _sends_lock_fd(path)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            await anyio.to_thread.run_sync(fcntl.flock, fd, fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)        # closing the descriptor releases the lock


@contextmanager
def writing(path: str):
    """Held by a tool while it takes an attachment out of Gmail: the sends
    lock beside the log at `path`, shared, as a send holds it. save_attachment
    holds it from before its first look at the destination until the file is
    written under the data folder; download_attachment and
    send_attachment_to_chat from before they ask Gmail for the attachment
    until it is published in Casa's hand-off folder, or handed to Casa. An
    erase in any server process then either ran before the tool had the lock,
    or erases nothing and reports incomplete; it never reports complete with
    the tool in the middle of its work.

    The tool passed its sign-in check before it asked for this lock, so it
    checks the sign-in again as its first step under it. An erase that ran
    before has finished by then. After a full one that check refuses the
    tool: nothing is fetched, written or handed over. A data-only erase
    keeps the sign-in, and the tool goes on; a file it saves is then written
    after the erase's report, into the erased folder.

    Waits, on the calling thread, while an erase or a sweep of the request
    lock files (at a server's start-up, and daily) holds the lock
    exclusively. Both are file operations only: an erase tries the sends
    lock once, under the sign-in lock, and holds it for its file walk; it
    never holds it while it waits for a sign-in step. The tools run on the
    event-loop thread (server._tool), so the loop stands still for that
    wait; an erase in this same process runs on that thread too, and so is
    never what this waits for."""
    fd = _sends_lock_fd(path)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH)
        yield
    finally:
        os.close(fd)        # closing the descriptor releases the lock


@contextmanager
def no_send_running(path: str):
    """Yield True holding the sends lock exclusively, so no send over the log
    at `path` waits its turn, sends or records, and no tool saves an
    attachment or hands one to Casa (`writing`), until this ends; False at
    once if any of them, in any process, holds it.

    Work that asks for the lock meanwhile waits for it, having passed its
    sign-in check already; it checks the sign-in again when it gets the
    lock."""
    fd = _sends_lock_fd(path)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        yield True
    finally:
        os.close(fd)


# One lock file per request_id, in this folder beside the log. A send holds
# its request_id's file exclusively across check -> send -> record, so two
# server processes given one request_id send once. The files are deleted only
# by a holder of the sends lock EXCLUSIVE (an erase's walk, the sweep at a
# server's start-up and in the daily cleanup): every process with one of them
# open holds the sends lock shared from before it opens the file until after
# it closes it, so under the exclusive lock none is open and none can be
# opened, and unlinking one cannot split a lock in two.
SEND_IDS_DIR = "send-ids"
REQUEST_LOCK_RETRY_SECONDS = 0.05


def _send_ids_dir(path: str) -> str:
    return os.path.join(os.path.dirname(_lock_path(path)), SEND_IDS_DIR)


class RequestLockUnavailable(Exception):
    """A request_id's lock file could not be made, opened or locked. Raised
    by `request_lock` before it is held, never from under it."""


@asynccontextmanager
async def request_lock(path: str, request_id: str):
    """Held by a send with `request_id` over the log at `path`, from before
    its duplicate check until its receipt is written: a second send with the
    same request_id, in any server process, waits here and then finds that
    receipt. An empty request_id takes no lock.

    The caller already holds `sending(path)` (see above). The wait is a
    retry every `REQUEST_LOCK_RETRY_SECONDS` on the event loop, never a
    blocked worker thread: a send can stay at Google for a long time, and the
    retries waiting behind it would otherwise use up the thread pool.
    Different request_ids never share a file, so a slow send delays only
    retries of its own. A process that dies while holding the lock frees it.

    Raises `RequestLockUnavailable` when the file cannot be made, opened or
    locked: the caller then cannot tell whether another process is sending
    this request_id, and must not send.
    """
    if not request_id:
        yield
        return
    directory = _send_ids_dir(path)
    name = hashlib.sha256(request_id.encode("utf-8", "surrogatepass")).hexdigest()
    try:
        os.makedirs(directory, mode=0o700, exist_ok=True)
        fd = os.open(os.path.join(directory, name + ".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    except OSError as exc:
        raise RequestLockUnavailable(str(exc)) from exc
    try:
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                await anyio.sleep(REQUEST_LOCK_RETRY_SECONDS)
            except OSError as exc:
                raise RequestLockUnavailable(str(exc)) from exc
        yield
    finally:
        os.close(fd)        # closing the descriptor releases the lock


@contextmanager
def log_lock(path: str):
    """Hold the lock that guards the sent log at `path`, waiting for it.

    Several server processes share one data folder, and each of them reads and
    rewrites the same log; so does the daily cleanup, on a second thread of
    each. The lock is `LOCK_NAME` beside the log, and it is two locks in one,
    always taken in this order: a per-thread one, then the file lock. The
    file lock is held on one descriptor per process, because a second open of
    the same file would wait for the first even inside one process.

    The thread that holds it may take it again (an erase holds it across the
    walk and calls `forget` inside); any other thread, and any other process,
    waits. A process that dies while holding it frees it. It guards file
    operations only: no network call runs under it.

    Whoever also needs the collect lock takes that one first.
    """
    lock_path = _lock_path(path)
    directory = os.path.dirname(lock_path)
    with _held_guard:
        held = _held.setdefault(lock_path, _Held())
    with held.thread:
        if held.depth == 0:
            os.makedirs(directory, exist_ok=True)
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
            except BaseException:
                os.close(fd)
                raise
            held.fd = fd
        held.depth += 1
        try:
            yield
        finally:
            held.depth -= 1
            if held.depth == 0:
                fd, held.fd = held.fd, None
                try:
                    fcntl.flock(fd, fcntl.LOCK_UN)
                finally:
                    os.close(fd)


def _address_set(value) -> list[str]:
    """An address list as a sorted, de-duplicated key: display names dropped,
    domains lower-cased (local parts can be case-sensitive).

    `value` is a list of entries (0.17.0) or one comma-separated string (the
    records of 0.15.0/0.16.0), so both spellings of the same recipients give
    the same key. Never raises: an entry that does not read as addresses (a
    0.16.0 reply record keeps its thread ID in `to`) stands for itself."""
    from gmail_client import _parse_address_list
    entries = [value] if isinstance(value, str) else list(value or [])
    out = set()
    for entry in entries:
        if not isinstance(entry, str) or not entry.strip():
            continue
        try:
            pairs = _parse_address_list("address", entry)
        except ValueError:
            out.add(entry.strip())
            continue
        for _, addr in pairs:
            local, _, domain = addr.rpartition("@")
            out.add(f"{local}@{domain.lower()}")
    return sorted(out)


def _is_reply_record(entry: dict) -> bool:
    """A reply_to_thread record (0.15.0/0.16.0): `to` holds the thread ID,
    a string that is not an address list."""
    from gmail_client import _parse_address_list
    to = entry.get("to")
    if not isinstance(to, str):
        return False
    try:
        _parse_address_list("to", to)
    except ValueError:
        return True
    return False


def _receipts(value) -> list[dict]:
    """The receipts kept under one request_id: its `receipts` (0.17.0), or the
    entry itself, the single record 0.15.0/0.16.x kept there."""
    if not isinstance(value, dict):
        return []
    if isinstance(value.get("receipts"), list):
        return [r for r in value["receipts"] if isinstance(r, dict)]
    return [value]


def _entry(receipts: list[dict]) -> dict:
    """What one request_id holds on disk: every receipt under `receipts`, and
    the latest one's fields at the top, as 0.16.x reads them (`to` one string,
    cc and bcc address lists), so a rollback to 0.16.x reads the log, still
    knows the latest send, and ignores the rest."""
    latest = receipts[-1]
    to = latest.get("to")
    return {"message_id": latest.get("message_id"), "timestamp": latest.get("timestamp"),
            "to": to if isinstance(to, str) else ", ".join(to or []),
            "subject": latest.get("subject"), "cc": latest.get("cc") or [],
            "bcc": latest.get("bcc") or [], "receipts": receipts}


def _same_send(entry: dict, key: tuple, subject: str) -> bool:
    stored = (_address_set(entry.get("to")), _address_set(entry.get("cc")),
              _address_set(entry.get("bcc")))
    return entry.get("subject") == subject and stored == key


class _Pending:
    def __repr__(self):
        return "PENDING"


# What `SentLog.check` returns when a send under the request_id may have
# gone out: Google did not confirm it, so its receipt carries no message id.
PENDING = _Pending()


def _is_pending(entry: dict) -> bool:
    """A receipt of a send Google did not confirm: marked pending, or
    without a message id (0.20.0 kept a send whose answer named no message
    that way)."""
    message_id = entry.get("message_id")
    return bool(entry.get("pending")) or not (isinstance(message_id, str) and message_id)


class SentLog:
    """The record of what was sent, kept in one JSON file.

    Every method that reads or writes the file does so inside `log_lock`, and
    takes no other lock. `_load` and `_save` leave the locking to their caller.
    """

    def __init__(self, path: str):
        self._path = path
        with log_lock(path):
            try:
                self._data = self._load()
            except OSError as exc:
                # Every check and record reads the file again, so this copy
                # only has to exist.
                print(f"WARNING: sent_log.json could not be read ({exc}).", flush=True)
                self._data = {}
        # Once per process as well as daily: a server process rarely lives
        # the day the cleanup timer waits.
        self._remove_request_locks()
        self._schedule_cleanup()

    def _load(self) -> dict:
        """The log as it is on disk; {} when there is none.

        Only a file that does not parse (not JSON, or not an object) is
        corrupt, and is renamed aside. A file that cannot be opened or read
        (no descriptor left, an I/O error, no permission) raises the OSError
        and stays where it is: read as empty, or renamed, it would make every
        send in it look unsent. The file is opened without asking first
        whether it exists, because a stat that fails also reads as "no file".
        """
        try:
            with open(self._path) as f:
                data = json.load(f)
            if not isinstance(data, dict):
                raise ValueError(f"a JSON {type(data).__name__}, not an object")
            return data
        except FileNotFoundError:
            return {}
        except ValueError as exc:       # JSONDecodeError, UnicodeDecodeError, not an object
            corrupt_path = f"{self._path}.corrupt.{int(time.time())}"
            print(f"WARNING: sent_log.json corrupt ({exc}). Renaming to {os.path.basename(corrupt_path)}", flush=True)
            try:
                os.rename(self._path, corrupt_path)
            except OSError:
                pass
            return {}

    def _save(self):
        # Never a write in place: a reader, or a crash, would meet half a file.
        durable_write(Path(self._path), self._data)

    def check(self, request_id: str, to, subject: str, cc=None, bcc=None, *,
              reply: bool = False):
        """Return message_id if this exact (request_id, subject, and to, cc and
        bcc address sets) was already sent; else `PENDING` if a send under
        this request_id may have gone out, whatever its recipients and
        subject; else None. A changed recipient is a new send; an entry from
        before cc/bcc were recorded matches only none. With `reply`, a
        reply_to_thread record (0.15.0/0.16.0, which kept the thread ID in
        `to`) with this request_id counts as sent whatever it says: it cannot
        be compared, and a new reply needs a new request_id.

        One request_id can hold several receipts, one per recipients and
        subject it was sent with; any of them answers. A pending receipt
        stops every send under its request_id: which email went out, if any,
        only Sent can tell.

        Raises OSError when the log cannot be read: the caller then does not
        know whether this was sent, and must not send."""
        key = (_address_set(to), _address_set(cc), _address_set(bcc))
        with log_lock(self._path):
            self._data = self._load()
            receipts = _receipts(self._data.get(request_id))
            for entry in receipts:
                if _is_pending(entry):
                    continue
                if reply and _is_reply_record(entry):
                    return entry["message_id"]
                if _same_send(entry, key, subject):
                    return entry["message_id"]
            if any(_is_pending(entry) for entry in receipts):
                return PENDING
            return None

    @property
    def path(self) -> str:
        return self._path

    def record(self, request_id: str, message_id: str | None, to, subject: str,
               cc=None, bcc=None, *, pending: bool = False):
        """Add this send's receipt under `request_id`, keeping the receipts of
        the other recipients and subjects sent with it: a reused request_id
        must not make an earlier send look unsent. With `pending`, the send
        is one Google did not confirm, and `message_id` is None.

        A pending receipt is never replaced: it is what stops the request_id
        until it expires or the log is erased."""
        to_set, cc_set, bcc_set = _address_set(to), _address_set(cc), _address_set(bcc)
        with log_lock(self._path):
            # The file is the record, not this process's copy: another server
            # process, or an erase, may have changed it since this one read it,
            # and writing a stale copy back would restore what was erased.
            self._data = self._load()
            receipts = [r for r in _receipts(self._data.get(request_id))
                        if _is_pending(r)
                        or not _same_send(r, (to_set, cc_set, bcc_set), subject)]
            if receipts:
                print(f"WARNING: request_id '{request_id}' reused for other recipients "
                      "or subject — recorded as a new send.", flush=True)
            receipt = {
                "message_id": message_id,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "to": to_set,
                "subject": subject,
                "cc": cc_set,
                "bcc": bcc_set,
            }
            if pending:
                receipt["pending"] = True
            receipts.append(receipt)
            self._data[request_id] = _entry(receipts)
            self._save()

    def forget(self):
        """Drop every record, in memory and on disk. Holding the lock keeps a
        concurrent record() or cleanup(), here or in another server process,
        from writing the old entries back. The lock file itself stays."""
        with log_lock(self._path):
            self._data = {}
            try:
                os.unlink(self._path)
            except FileNotFoundError:
                pass

    def cleanup(self):
        """Drop the receipts older than `RETENTION_DAYS`, then the request
        lock files no send is using. A log that cannot be read just now is
        left for the next run."""
        cutoff = datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)
        try:
            with log_lock(self._path):
                self._data = self._load()
                before = sum(len(_receipts(v)) for v in self._data.values())
                kept = {}
                for k, v in self._data.items():
                    fresh = [r for r in _receipts(v)
                             if datetime.fromisoformat(r["timestamp"]) > cutoff]
                    if fresh:
                        kept[k] = _entry(fresh) if "receipts" in v else v
                if sum(len(_receipts(v)) for v in kept.values()) < before:
                    self._data = kept
                    self._save()
        except OSError as exc:
            print(f"WARNING: sent_log.json was not cleaned up ({exc}).", flush=True)
        self._remove_request_locks()

    def _remove_request_locks(self):
        """Delete every request lock file, if nothing holds the sends lock
        (no send, and no save or hand-over of an attachment, is running) in
        any server process; otherwise none, until the next run. Only the
        holder of the sends lock exclusive may delete them (see
        `SEND_IDS_DIR`), and the lock is only tried, never waited for; the
        folder stays. Run as each server process builds its log, and by the
        daily cleanup: what is left is one empty file per request_id sent
        since the last of those runs, in any process, that found nothing
        running."""
        directory = _send_ids_dir(self._path)
        if not os.path.isdir(directory):
            return          # nothing to delete: do not make the sends lock for it
        try:
            with no_send_running(self._path) as free:
                if not free:
                    return
                for name in os.listdir(directory):
                    try:
                        os.unlink(os.path.join(directory, name))
                    except OSError:
                        pass
        except OSError:
            pass

    def _cleanup_loop(self):
        self.cleanup()
        t = threading.Timer(CLEANUP_INTERVAL_SECONDS, self._cleanup_loop)
        t.daemon = True
        t.start()

    def _schedule_cleanup(self):
        t = threading.Timer(CLEANUP_INTERVAL_SECONDS, self._cleanup_loop)
        t.daemon = True
        t.start()
