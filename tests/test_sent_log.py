import fcntl
import hashlib
import json
import multiprocessing
import os
import signal
import stat
import threading
import time
import pytest


def make_log(tmp_path):
    from sent_log import SentLog
    return SentLog(str(tmp_path / "sent_log.json"))


def test_empty_log_returns_none(tmp_path):
    log = make_log(tmp_path)
    assert log.check("req-1", "a@b.com", "Hello") is None


def test_record_and_retrieve(tmp_path):
    log = make_log(tmp_path)
    log.record("req-1", "msg-abc", "a@b.com", "Hello")
    assert log.check("req-1", "a@b.com", "Hello") == "msg-abc"


def test_same_request_id_different_recipient_returns_none(tmp_path):
    log = make_log(tmp_path)
    log.record("req-1", "msg-abc", "a@b.com", "Hello")
    # hash collision: same request_id, different to → not a duplicate
    assert log.check("req-1", "other@b.com", "Hello") is None


def test_same_request_id_different_subject_returns_none(tmp_path):
    log = make_log(tmp_path)
    log.record("req-1", "msg-abc", "a@b.com", "Hello")
    assert log.check("req-1", "a@b.com", "Different subject") is None


def test_corrupt_json_creates_fresh_log(tmp_path):
    log_path = tmp_path / "sent_log.json"
    log_path.write_text("{ invalid json ")
    from sent_log import SentLog
    log = SentLog(str(log_path))
    # Corrupt file renamed, fresh log created
    corrupt_files = [f for f in os.listdir(tmp_path) if "corrupt" in f]
    assert len(corrupt_files) == 1
    assert log.check("req-1", "a@b.com", "Hello") is None


def test_cleanup_removes_old_entries(tmp_path):
    log = make_log(tmp_path)
    from datetime import datetime, timezone, timedelta
    old_time = (datetime.now(timezone.utc) - timedelta(days=91)).isoformat()
    log_path = tmp_path / "sent_log.json"
    log_path.write_text(json.dumps({
        "req-old": {"message_id": "old-id", "timestamp": old_time, "to": "a@b.com", "subject": "Old"},
        "req-new": {"message_id": "new-id", "timestamp": datetime.now(timezone.utc).isoformat(), "to": "b@b.com", "subject": "New"},
    }))
    from sent_log import SentLog
    log = SentLog(str(log_path))
    log.cleanup()
    assert log.check("req-old", "a@b.com", "Old") is None
    assert log.check("req-new", "b@b.com", "New") == "new-id"


def test_persistence_across_instances(tmp_path):
    log1 = make_log(tmp_path)
    log1.record("req-1", "msg-abc", "a@b.com", "Hello")
    from sent_log import SentLog
    log2 = SentLog(str(tmp_path / "sent_log.json"))
    assert log2.check("req-1", "a@b.com", "Hello") == "msg-abc"



# --- final review A1: one request_id, a receipt per recipients and subject ---

def test_a_reused_request_id_keeps_the_earlier_receipt(tmp_path):
    """Send to A, then to B with the same request_id: a retry to A is still
    answered already sent."""
    log = make_log(tmp_path)
    log.record("r", "msg-a", ["a@x.com"], "S")
    assert log.check("r", ["b@x.com"], "S") is None
    log.record("r", "msg-b", ["b@x.com"], "S")
    assert log.check("r", ["a@x.com"], "S") == "msg-a"
    assert log.check("r", ["b@x.com"], "S") == "msg-b"
    log.record("r", "msg-a2", ["a@x.com"], "S")          # the same send again
    receipts = json.loads((tmp_path / "sent_log.json").read_text())["r"]["receipts"]
    assert [r["message_id"] for r in receipts] == ["msg-b", "msg-a2"]


def test_a_legacy_record_survives_a_reused_request_id(tmp_path):
    (tmp_path / "sent_log.json").write_text(json.dumps({"r": {
        "message_id": "old", "timestamp": "2026-11-15T10:00:00+00:00",
        "to": "a@b.com", "subject": "S"}}))
    log = make_log(tmp_path)
    log.record("r", "new", ["c@b.com"], "S")
    assert log.check("r", ["a@b.com"], "S") == "old"
    assert log.check("r", ["c@b.com"], "S") == "new"


def test_cleanup_drops_old_receipts_one_by_one(tmp_path):
    from datetime import datetime, timezone, timedelta
    old = (datetime.now(timezone.utc) - timedelta(days=91)).isoformat()
    now = datetime.now(timezone.utc).isoformat()
    (tmp_path / "sent_log.json").write_text(json.dumps({
        "mixed": {"receipts": [
            {"message_id": "m-old", "timestamp": old, "to": ["a@b.com"], "subject": "S"},
            {"message_id": "m-new", "timestamp": now, "to": ["b@b.com"], "subject": "S"}]},
        "gone": {"receipts": [{"message_id": "g", "timestamp": old, "to": ["a@b.com"],
                               "subject": "S"}]},
        "legacy": {"message_id": "l", "timestamp": old, "to": "a@b.com", "subject": "S"},
    }))
    log = make_log(tmp_path)
    log.cleanup()
    on_disk = json.loads((tmp_path / "sent_log.json").read_text())
    assert set(on_disk) == {"mixed"}
    assert [r["message_id"] for r in on_disk["mixed"]["receipts"]] == ["m-new"]
    # The top-level fields follow the latest receipt that is left.
    assert on_disk["mixed"]["message_id"] == "m-new" and on_disk["mixed"]["to"] == "b@b.com"
    assert log.check("mixed", ["b@b.com"], "S") == "m-new"
    assert log.check("mixed", ["a@b.com"], "S") is None


# --- a rollback to 0.16.x still reads a 0.17.0 log ---

_OLD = "sent_log_0_16_1.py"
_HEADER_LINES = 4


def _sent_log_0_16_1(monkeypatch):
    """The released file, loaded as it is. It imports its durable write from
    a module of its own release that is no longer here; the write itself is
    the one the sent log uses today, so that is what it is given."""
    import importlib.util
    import sys
    import types
    from pathlib import Path
    from casa_google_signin.durable import durable_write
    its_store = types.ModuleType("token_store")
    its_store._durable_write = durable_write
    monkeypatch.setitem(sys.modules, "token_store", its_store)
    spec = importlib.util.spec_from_file_location("sent_log_0_16_1",
                                                  Path(__file__).parent / _OLD)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_0_16_1_copy_is_the_released_file():
    import subprocess
    from pathlib import Path
    shown = subprocess.run(["git", "show", "df4e9ec:server/sent_log.py"],
                           cwd=Path(__file__).parent, capture_output=True, text=True)
    if shown.returncode != 0:
        pytest.skip("this checkout has no 0.16.1 history (CI checks out one commit)")
    copy = (Path(__file__).parent / _OLD).read_text().split("\n", _HEADER_LINES)[_HEADER_LINES]
    assert copy == shown.stdout


def test_a_0_17_0_log_is_read_by_0_16_x(tmp_path, monkeypatch):
    """Two receipts under one request_id, written by 0.17.0: 0.16.x loads,
    checks, records and cleans the log without an exception, and still knows
    the latest send of each request_id. 0.17.0 then still has every receipt."""
    log = make_log(tmp_path)
    log.record("r", "msg-a", ["a@x.com"], "S")
    log.record("r", "msg-b", ["Bee <b@x.com>"], "S", cc=["c@X.com"])
    log.record("r2", "msg-2", ["d@x.com", "e@x.com"], "T")

    old = _sent_log_0_16_1(monkeypatch).SentLog(str(tmp_path / "sent_log.json"))
    assert old.check("r", "b@x.com", "S", cc="c@x.com") == "msg-b"
    assert old.check("r2", "d@x.com, e@x.com", "T") == "msg-2"
    assert old.check("r", "a@x.com", "S") is None       # 0.16.x knows the latest only
    old.cleanup()
    old.record("r3", "msg-3", "f@x.com", "U")
    assert old.check("r", "b@x.com", "S", cc="c@x.com") == "msg-b"

    assert log.check("r", ["a@x.com"], "S") == "msg-a"
    assert log.check("r", ["b@x.com"], "S", cc=["c@x.com"]) == "msg-b"
    assert log.check("r3", ["f@x.com"], "U") == "msg-3"
    # 0.16.x overwrote a request_id: 0.17.0 reads its record as a legacy one.
    old.record("r", "msg-c", "g@x.com", "S")
    assert log.check("r", ["g@x.com"], "S") == "msg-c"


# --- cc and bcc are part of the key (post-cap fix) ---

def test_cc_and_bcc_are_compared_as_address_sets(tmp_path):
    log = make_log(tmp_path)
    log.record("r", "m", "a@b.com", "S", cc="Bob <b@x.com>, c@Y.org", bcc="h@x.com")
    assert log.check("r", "a@b.com", "S", cc="c@y.org, b@x.com", bcc="H <h@X.com>") == "m"
    assert log.check("r", "a@b.com", "S", cc="b@x.com", bcc="h@x.com") is None
    assert log.check("r", "a@b.com", "S", cc="b@x.com, c@y.org") is None
    assert log.check("r", "a@b.com", "S", cc="B@x.com, c@y.org", bcc="h@x.com") is None  # local part keeps case


def test_record_stores_the_address_sets(tmp_path):
    log = make_log(tmp_path)
    log.record("r", "m", "a@b.com", "S", cc="Z <z@X.com>, a@x.com")
    [entry] = json.loads((tmp_path / "sent_log.json").read_text())["r"]["receipts"]
    assert entry["cc"] == ["a@x.com", "z@x.com"] and entry["bcc"] == []


def test_a_legacy_entry_matches_only_empty_cc_and_bcc(tmp_path):
    (tmp_path / "sent_log.json").write_text(json.dumps({"r": {
        "message_id": "m", "timestamp": "2026-11-15T10:00:00+00:00", "to": "a@b.com", "subject": "S"}}))
    log = make_log(tmp_path)
    assert log.check("r", "a@b.com", "S") == "m"
    assert log.check("r", "a@b.com", "S", cc="c@x.com") is None
    assert log.check("r", "a@b.com", "S", bcc="c@x.com") is None


# --- 0.17.0: recipient lists; records from 0.15.0/0.16.0 still count ---

def test_lists_and_comma_strings_compare_as_address_sets(tmp_path):
    log = make_log(tmp_path)
    log.record("r", "m", ["Bob <b@x.com>", "a@B.com"], "S", cc=["c@x.com"], bcc=[])
    assert log.check("r", "a@b.com, b@x.com", "S", cc="C <c@X.com>") == "m"
    assert log.check("r", ["b@x.com", "a@b.com"], "S", cc=["c@x.com"], bcc=None) == "m"
    assert log.check("r", ["a@b.com"], "S", cc=["c@x.com"]) is None
    [entry] = json.loads((tmp_path / "sent_log.json").read_text())["r"]["receipts"]
    assert entry["to"] == ["a@b.com", "b@x.com"] and entry["cc"] == ["c@x.com"]


@pytest.mark.parametrize("stored", ["a@b.com", "Alice <a@b.com>", "a@B.COM"])
def test_a_legacy_comma_string_matches_a_new_list(tmp_path, stored):
    (tmp_path / "sent_log.json").write_text(json.dumps({"r": {
        "message_id": "m", "timestamp": "2026-11-15T10:00:00+00:00", "to": stored,
        "subject": "S", "cc": [], "bcc": []}}))
    log = make_log(tmp_path)
    assert log.check("r", ["a@b.com"], "S", cc=[], bcc=[]) == "m"
    assert log.check("r", ["other@b.com"], "S") is None


_THREAD_RECORD = {"message_id": "old-reply", "timestamp": "2026-11-15T10:00:00+00:00",
                  "to": "18c2f3a4b5c6d7e8", "subject": "Re: Hello"}


def test_a_legacy_reply_record_never_raises_and_counts_only_for_reply(tmp_path):
    (tmp_path / "sent_log.json").write_text(json.dumps({"r": _THREAD_RECORD}))
    log = make_log(tmp_path)
    assert log.check("r", ["a@b.com"], "Re: Hello") is None
    assert log.check("r", ["a@b.com"], "reply to msg-1", cc=["c@x.com"], reply=True) == "old-reply"
    assert log.check("other", ["a@b.com"], "reply to msg-1", reply=True) is None
    # Recording over it (a send that reused the id) does not raise either.
    log.record("r", "new", ["a@b.com"], "S")
    assert log.check("r", ["a@b.com"], "S") == "new"


def test_a_reply_check_compares_a_new_record_as_usual(tmp_path):
    log = make_log(tmp_path)
    log.record("r", "m", ["a@b.com"], "reply to msg-1")
    assert log.check("r", ["a@b.com"], "reply to msg-1", reply=True) == "m"
    assert log.check("r", ["a@b.com"], "reply to msg-2", reply=True) is None
    assert log.check("r", ["x@b.com"], "reply to msg-1", reply=True) is None


@pytest.mark.parametrize("value", [["not an address"], "a@x.com; b@x.com", [""], ["a@x.com,"]])
def test_a_value_that_is_not_an_address_list_never_raises(tmp_path, value):
    log = make_log(tmp_path)
    assert log.check("r", value, "S", cc=value, bcc=value) is None
    log.record("r", "m", value, "S", cc=value)
    assert log.check("r", value, "S", cc=value) == "m"


# --- several server processes share one log ---
# Real child processes (started fresh, sharing nothing but the data folder):
# a file lock is per open file, and the defects are between processes.

_SPAWN = multiprocessing.get_context("spawn")
# The upper bound on any wait below; a healthy run uses a fraction of it.
_WAIT = 30.0


def _record_many(path, prefix, count, ready, go):
    from sent_log import SentLog
    log = SentLog(path)
    ready.set()
    if not go.wait(_WAIT):
        raise SystemExit(2)
    for i in range(count):
        log.record(f"{prefix}-{i}", f"msg-{prefix}-{i}", "a@b.com", "Hello")


def _record_until_stopped(path, recorded, stop, result):
    """Record w-0, w-1, ... until `stop` is set, setting `recorded` after each
    one, then send how many were recorded. An exception ends the process with
    its traceback and a non-zero exit code instead."""
    from sent_log import SentLog
    log = SentLog(path)
    count = 0
    deadline = time.monotonic() + 2 * _WAIT
    while not stop.is_set() and time.monotonic() < deadline:
        log.record(f"w-{count}", f"msg-{count}", "a@b.com", "Hello")
        count += 1
        recorded.set()
    result.send(count)


def _hold_the_lock(path, held, release):
    from sent_log import log_lock
    with log_lock(path):
        held.set()
        release.wait(2 * _WAIT)


def _take_the_lock(path, about_to, taken):
    from sent_log import log_lock
    about_to.set()
    with log_lock(path):
        taken.set()


def _wait_for(event, child):
    """Wait until the child sets `event`; fail at once if it died instead."""
    deadline = time.monotonic() + _WAIT
    while not event.wait(0.05):
        assert child.is_alive(), f"the child exited with {child.exitcode}"
        assert time.monotonic() < deadline, "the child never got there"


def _finishes_within(seconds, call):
    """Whether `call` returns in time, run aside so that a call stuck on a
    lock fails its test rather than hanging the run."""
    done = threading.Event()

    def run():
        call()
        done.set()

    threading.Thread(target=run, daemon=True).start()
    return done.wait(seconds)


def _end(*children):
    """No child outlives its test, whichever way the test ends."""
    for child in children:
        if child.pid is None:       # never started
            continue
        if child.is_alive():
            child.kill()
        child.join(_WAIT)


def test_two_processes_recording_at_once_both_keep_their_entry(tmp_path):
    from sent_log import SentLog
    path = str(tmp_path / "sent_log.json")
    go = _SPAWN.Event()
    ready = {name: _SPAWN.Event() for name in ("a", "b")}
    children = [_SPAWN.Process(target=_record_many, args=(path, name, 50, ready[name], go))
                for name in ready]
    try:
        for child in children:
            child.start()
        for child, event in zip(children, ready.values()):
            _wait_for(event, child)
        go.set()
        for child in children:
            child.join(_WAIT)
            assert child.exitcode == 0
    finally:
        _end(*children)
    log = SentLog(path)
    missing = [f"{name}-{i}" for name in ready for i in range(50)
               if log.check(f"{name}-{i}", "a@b.com", "Hello") != f"msg-{name}-{i}"]
    assert missing == []


def test_a_reader_never_sees_half_a_file(tmp_path):
    log = make_log(tmp_path)
    recorded, stop = _SPAWN.Event(), _SPAWN.Event()
    result, sender = _SPAWN.Pipe(duplex=False)
    writer = _SPAWN.Process(target=_record_until_stopped,
                            args=(str(tmp_path / "sent_log.json"), recorded, stop, sender))
    try:
        writer.start()
        _wait_for(recorded, writer)
        for _ in range(500):
            log.check("w-0", "a@b.com", "Hello")
        stop.set()
        assert result.poll(_WAIT)
        count = result.recv()
        writer.join(_WAIT)
        assert writer.exitcode == 0
    finally:
        stop.set()
        _end(writer)
    assert [f for f in os.listdir(tmp_path) if ".corrupt." in f] == []
    on_disk = json.loads((tmp_path / "sent_log.json").read_text())
    assert set(on_disk) == {f"w-{i}" for i in range(count)}


def test_a_lock_held_by_a_dead_process_is_free(tmp_path):
    import sent_log
    log = make_log(tmp_path)
    held, release = _SPAWN.Event(), _SPAWN.Event()
    holder = _SPAWN.Process(target=_hold_the_lock,
                            args=(str(tmp_path / "sent_log.json"), held, release))
    try:
        holder.start()
        _wait_for(held, holder)
        # The child really holds it: another open of the lock file is refused.
        fd = os.open(tmp_path / sent_log.LOCK_NAME, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        os.kill(holder.pid, signal.SIGKILL)
        holder.join(_WAIT)
        assert holder.exitcode == -signal.SIGKILL
    finally:
        _end(holder)
    assert _finishes_within(1.0, lambda: log.record("req-1", "msg-abc", "a@b.com", "Hello"))
    assert log.check("req-1", "a@b.com", "Hello") == "msg-abc"


def test_a_write_that_raises_leaves_the_lock_free(tmp_path, monkeypatch):
    """A write that fails must not leave this process, which lives on, holding
    the lock: every other server process would wait on it for good."""
    import sent_log
    log = make_log(tmp_path)
    path = str(tmp_path / "sent_log.json")

    def disk_full(*_):
        raise OSError("the disk is full")

    monkeypatch.setattr(sent_log, "durable_write", disk_full)
    with pytest.raises(OSError, match="the disk is full"):
        log.record("req-1", "msg-abc", "a@b.com", "Hello")

    # Another process takes the lock as soon as it asks for it.
    about_to, taken = _SPAWN.Event(), _SPAWN.Event()
    other = _SPAWN.Process(target=_take_the_lock, args=(path, about_to, taken))
    try:
        other.start()
        _wait_for(about_to, other)
        assert taken.wait(5.0)
        other.join(_WAIT)
        assert other.exitcode == 0
    finally:
        _end(other)

    # And so does another thread of this one.
    def take():
        with sent_log.log_lock(path):
            pass

    assert _finishes_within(1.0, take)


def test_a_write_replaces_the_file_and_never_rewrites_it_in_place(tmp_path):
    log = make_log(tmp_path)
    log.record("req-1", "msg-1", "a@b.com", "Hello")
    with open(tmp_path / "sent_log.json") as opened_before_the_write:
        log.record("req-2", "msg-2", "a@b.com", "Hello")
        # Whoever had the file open still reads the whole earlier log.
        assert set(json.load(opened_before_the_write)) == {"req-1"}
    assert set(json.loads((tmp_path / "sent_log.json").read_text())) == {"req-1", "req-2"}
    assert sorted(os.listdir(tmp_path)) == ["sent_log.json", "sent_log.lock"]


def test_one_folder_spelled_two_ways_is_one_lock(tmp_path):
    """The lock is the folder's, however the path to it is written, a link to
    the folder included: a thread that holds it under one spelling takes it
    again under another."""
    from sent_log import log_lock
    data = tmp_path / "data"
    (data / "saved").mkdir(parents=True)
    link = tmp_path / "link"
    link.symlink_to(data, target_is_directory=True)

    def nested():
        with log_lock(str(data / "sent_log.json")):
            with log_lock(f"{data}//saved/../sent_log.json"):
                with log_lock(str(link / "sent_log.json")):
                    pass

    assert _finishes_within(1.0, nested)


# --- one lock file per request_id, for every server process (#29) ---

def _hold_a_request_lock(path, request_id, held, release):
    import anyio
    from sent_log import request_lock

    async def hold():
        async with request_lock(path, request_id):
            held.set()
            while not release.is_set():
                await anyio.sleep(0.01)

    anyio.run(hold)


def test_a_request_lock_is_a_private_file_named_by_the_hash_of_its_request_id(tmp_path):
    import anyio
    import sent_log
    directory = tmp_path / sent_log.SEND_IDS_DIR

    async def take():
        async with sent_log.request_lock(str(tmp_path / "sent_log.json"), "r-1"):
            return os.listdir(directory)

    name = hashlib.sha256(b"r-1").hexdigest() + ".lock"
    assert anyio.run(take) == [name]
    assert stat.S_IMODE(os.stat(directory).st_mode) == 0o700
    assert stat.S_IMODE(os.stat(directory / name).st_mode) == 0o600


def test_a_send_without_a_request_id_takes_no_request_lock(tmp_path):
    import anyio
    import sent_log

    async def take():
        async with sent_log.request_lock(str(tmp_path / "sent_log.json"), ""):
            return os.listdir(tmp_path)

    assert anyio.run(take) == []


def test_a_request_lock_is_waited_for_on_the_event_loop(tmp_path, monkeypatch):
    """The second taker of one request_id waits for the first; meanwhile the
    loop runs on, and another request_id is locked at once. The wait uses no
    worker thread: a send can stay at Google for long, and the retries
    waiting behind it would use up the pool every other call needs."""
    import anyio
    import anyio.to_thread
    import sent_log
    path = str(tmp_path / "sent_log.json")
    order = []

    async def no_thread(*args, **kwargs):
        order.append("a worker thread")
        raise AssertionError("a request lock is not waited for on a worker thread")

    monkeypatch.setattr(anyio.to_thread, "run_sync", no_thread)

    async def until(step):
        with anyio.fail_after(_WAIT):
            while step not in order:
                await anyio.sleep(0.01)

    async def scenario():
        release = anyio.Event()

        async def first():
            async with sent_log.request_lock(path, "r-1"):
                order.append("first in")
                await release.wait()
                order.append("first out")

        async def take(name, request_id):
            async with sent_log.request_lock(path, request_id):
                order.append(name)

        async with anyio.create_task_group() as group:
            group.start_soon(first)
            await until("first in")
            group.start_soon(take, "second", "r-1")
            await anyio.sleep(0.3)          # several tries of the lock
            assert order == ["first in"]
            group.start_soon(take, "other", "r-2")
            await until("other")
            release.set()

    # Run aside: a wait that held the loop would never end.
    assert _finishes_within(_WAIT, lambda: anyio.run(scenario)), order
    assert order == ["first in", "other", "first out", "second"]


def test_a_request_lock_held_by_a_dead_process_is_free(tmp_path):
    import anyio
    import sent_log
    path = str(tmp_path / "sent_log.json")
    held, release = _SPAWN.Event(), _SPAWN.Event()
    holder = _SPAWN.Process(target=_hold_a_request_lock, args=(path, "r-1", held, release))
    try:
        holder.start()
        _wait_for(held, holder)
        # The child really holds it: another open of the lock file is refused.
        name = hashlib.sha256(b"r-1").hexdigest() + ".lock"
        fd = os.open(tmp_path / sent_log.SEND_IDS_DIR / name, os.O_RDWR)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(fd)
        os.kill(holder.pid, signal.SIGKILL)
        holder.join(_WAIT)
        assert holder.exitcode == -signal.SIGKILL
    finally:
        _end(holder)

    async def take():
        with anyio.fail_after(1.0):
            async with sent_log.request_lock(path, "r-1"):
                return True

    assert anyio.run(take)


# --- the daily cleanup removes the request lock files, never under a send ---

def _request_lock_files(tmp_path):
    import sent_log
    return sorted(os.listdir(tmp_path / sent_log.SEND_IDS_DIR))


def test_cleanup_removes_the_request_lock_files_when_no_send_runs(tmp_path):
    import anyio
    import sent_log
    log = make_log(tmp_path)

    async def two_sends():
        for request_id in ("r-1", "r-2"):
            async with sent_log.sending(log.path), sent_log.request_lock(log.path, request_id):
                pass

    anyio.run(two_sends)
    assert len(_request_lock_files(tmp_path)) == 2
    log.cleanup()
    assert _request_lock_files(tmp_path) == []        # the folder itself stays


def test_cleanup_leaves_the_request_lock_files_while_a_send_runs(tmp_path):
    """A send, in this or any other server process, holds the sends lock
    shared for as long as it has a request lock file open. Deleting that
    file under it would let the next send with the same request_id lock a
    new file, and send too. So the cleanup deletes nothing, and the file
    is still the one the send holds."""
    import anyio
    import sent_log
    log = make_log(tmp_path)

    async def a_send_meets_the_cleanup():
        async with sent_log.sending(log.path), sent_log.request_lock(log.path, "r-1"):
            before = _request_lock_files(tmp_path)
            log.cleanup()
            after = _request_lock_files(tmp_path)
            fd = os.open(tmp_path / sent_log.SEND_IDS_DIR / after[0], os.O_RDWR)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)
            return before, after

    before, after = anyio.run(a_send_meets_the_cleanup)
    assert len(before) == 1 and after == before
    log.cleanup()                                    # the next day, no send running
    assert _request_lock_files(tmp_path) == []


def test_the_sweep_still_holds_the_sends_lock_at_each_delete(tmp_path, monkeypatch):
    """Finding the sends lock free is not enough: a send that starts after
    that look and before a delete would have its lock file deleted under it.
    So the exclusive lock is still held at every unlink: a send asking for
    the sends lock just then, as here on a descriptor of its own, is refused."""
    import anyio
    import sent_log
    log = make_log(tmp_path)

    async def two_sends():
        for request_id in ("r-1", "r-2"):
            async with sent_log.sending(log.path), sent_log.request_lock(log.path, request_id):
                pass

    anyio.run(two_sends)
    a_send_was_refused = []
    real_unlink = os.unlink

    def unlink(path, *args, **kwargs):
        if os.path.dirname(str(path)) == str(tmp_path / sent_log.SEND_IDS_DIR):
            fd = os.open(tmp_path / sent_log.SENDS_LOCK_NAME, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
                a_send_was_refused.append(False)
            except BlockingIOError:
                a_send_was_refused.append(True)
            finally:
                os.close(fd)
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(os, "unlink", unlink)
    log.cleanup()
    assert a_send_was_refused == [True, True]
    assert _request_lock_files(tmp_path) == []


def test_start_up_removes_the_request_lock_files_when_no_send_runs(tmp_path):
    """A server process rarely lives the day the cleanup timer waits, so each
    one also sweeps once as it builds its log."""
    import anyio
    import sent_log
    path = str(tmp_path / "sent_log.json")

    async def two_sends():
        for request_id in ("r-1", "r-2"):
            async with sent_log.sending(path), sent_log.request_lock(path, request_id):
                pass

    anyio.run(two_sends)
    assert len(_request_lock_files(tmp_path)) == 2
    sent_log.SentLog(path)
    assert _request_lock_files(tmp_path) == []        # the folder itself stays


def test_start_up_leaves_the_request_lock_files_while_a_send_runs(tmp_path):
    """Another server process starts while this one sends: it deletes
    nothing, and the lock file is still the one the send holds."""
    import anyio
    import sent_log
    path = str(tmp_path / "sent_log.json")

    async def a_send_meets_a_start_up():
        async with sent_log.sending(path), sent_log.request_lock(path, "r-1"):
            before = _request_lock_files(tmp_path)
            sent_log.SentLog(path)
            after = _request_lock_files(tmp_path)
            fd = os.open(tmp_path / sent_log.SEND_IDS_DIR / after[0], os.O_RDWR)
            try:
                with pytest.raises(BlockingIOError):
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            finally:
                os.close(fd)
            return before, after

    before, after = anyio.run(a_send_meets_a_start_up)
    assert len(before) == 1 and after == before


def test_start_up_with_no_request_lock_files_makes_no_sends_lock(tmp_path):
    """Nothing to sweep, nothing to lock: a log built in a folder no send has
    used leaves only its own lock there."""
    make_log(tmp_path)
    assert sorted(os.listdir(tmp_path)) == ["sent_log.lock"]


# --- only a log that does not parse is corrupt; one that cannot be read is
# --- left alone, and nothing is sent on the strength of it

def _receipt_on_disk(tmp_path):
    log = make_log(tmp_path)
    log.record("req-1", "msg-abc", "a@example.org", "Hello")
    return log, (tmp_path / "sent_log.json").read_bytes()


def _refuse_to_open(monkeypatch, path, error):
    """Opening the log at `path` fails with `error`, as it does when the
    process is out of descriptors or the disk answers an I/O error."""
    import sent_log

    def refuse(file, *args, **kwargs):
        if str(file) == str(path):
            raise error
        return open(file, *args, **kwargs)

    monkeypatch.setattr(sent_log, "open", refuse, raising=False)


def _corrupt_files(tmp_path):
    return [name for name in os.listdir(tmp_path) if ".corrupt." in name]


_READ_ERRORS = [OSError(5, "Input/output error"), OSError(24, "Too many open files"),
                PermissionError(13, "Permission denied")]


@pytest.mark.parametrize("error", _READ_ERRORS, ids=["EIO", "EMFILE", "EACCES"])
def test_a_log_that_cannot_be_read_is_not_corrupt(tmp_path, monkeypatch, error):
    """It used to be renamed to .corrupt, and the check then answered
    "never sent": every retry sent again."""
    log, on_disk = _receipt_on_disk(tmp_path)
    with monkeypatch.context() as patched:
        _refuse_to_open(patched, tmp_path / "sent_log.json", error)
        with pytest.raises(OSError) as raised:
            log.check("req-1", "a@example.org", "Hello")
        assert raised.value.errno == error.errno
    assert _corrupt_files(tmp_path) == []
    assert (tmp_path / "sent_log.json").read_bytes() == on_disk
    assert log.check("req-1", "a@example.org", "Hello") == "msg-abc"


def test_a_log_whose_stat_fails_is_not_an_empty_log(tmp_path, monkeypatch):
    """`os.path.exists` answers False when the stat fails for any reason, and
    the log was then read as empty. It is opened without asking first."""
    log, _ = _receipt_on_disk(tmp_path)
    exists = os.path.exists
    monkeypatch.setattr(os.path, "exists",
                        lambda path: str(path) != log.path and exists(path))
    assert log.check("req-1", "a@example.org", "Hello") == "msg-abc"


def test_a_log_that_is_not_there_is_an_empty_log(tmp_path):
    log = make_log(tmp_path)
    assert log.check("req-1", "a@example.org", "Hello") is None
    assert _corrupt_files(tmp_path) == []


@pytest.mark.parametrize("content", [b'{"req-1": {"message_id": "msg-a', b"[]", b'"text"',
                                     b"null", b"\xff\xfe\x00"],
                         ids=["truncated", "list", "string", "null", "not-utf-8"])
def test_a_log_that_does_not_parse_is_set_aside(tmp_path, content):
    (tmp_path / "sent_log.json").write_bytes(content)
    log = make_log(tmp_path)
    assert log.check("req-1", "a@example.org", "Hello") is None
    [corrupt] = _corrupt_files(tmp_path)
    assert (tmp_path / corrupt).read_bytes() == content
    log.record("req-1", "msg-abc", "a@example.org", "Hello")
    assert log.check("req-1", "a@example.org", "Hello") == "msg-abc"


def test_record_does_not_replace_a_log_it_cannot_read(tmp_path, monkeypatch):
    """The receipts already there are worth more than the new one: the
    caller reports that the log was not written."""
    log, on_disk = _receipt_on_disk(tmp_path)
    _refuse_to_open(monkeypatch, tmp_path / "sent_log.json", OSError(5, "Input/output error"))
    with pytest.raises(OSError):
        log.record("req-2", "msg-def", "a@example.org", "Later")
    assert _corrupt_files(tmp_path) == []
    assert (tmp_path / "sent_log.json").read_bytes() == on_disk


def test_a_log_that_cannot_be_read_at_start_up_is_left_alone(tmp_path, monkeypatch):
    from sent_log import SentLog
    _, on_disk = _receipt_on_disk(tmp_path)
    with monkeypatch.context() as patched:
        _refuse_to_open(patched, tmp_path / "sent_log.json", OSError(24, "Too many open files"))
        log = SentLog(str(tmp_path / "sent_log.json"))
    assert _corrupt_files(tmp_path) == []
    assert (tmp_path / "sent_log.json").read_bytes() == on_disk
    assert log.check("req-1", "a@example.org", "Hello") == "msg-abc"


def test_cleanup_skips_a_log_it_cannot_read(tmp_path, monkeypatch):
    """The cleanup runs on a timer thread that reschedules itself after each
    run: an error out of it would end the cleanups for good."""
    from datetime import datetime, timezone, timedelta
    log = make_log(tmp_path)
    old = (datetime.now(timezone.utc) - timedelta(days=91)).isoformat()
    (tmp_path / "sent_log.json").write_text(json.dumps({
        "req-old": {"message_id": "old-id", "timestamp": old, "to": "a@example.org",
                    "subject": "Old"}}))
    on_disk = (tmp_path / "sent_log.json").read_bytes()
    with monkeypatch.context() as patched:
        _refuse_to_open(patched, tmp_path / "sent_log.json", OSError(5, "Input/output error"))
        log.cleanup()
    assert _corrupt_files(tmp_path) == []
    assert (tmp_path / "sent_log.json").read_bytes() == on_disk
    log.cleanup()
    assert json.loads((tmp_path / "sent_log.json").read_text()) == {}
