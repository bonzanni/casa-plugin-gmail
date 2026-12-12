"""The two erasers Casa runs at uninstall (casa.eraseTool, casa.eraseDataOnlyTool).

"complete" lets Casa remove the plugin, so every test below asserts what is
left on disk, not only the verdict.
"""
import contextlib
import inspect
import json
import os
import threading

import pytest

import erasure
import sent_log
from auth_flow import LOCK_NAME, collect_lock
from test_sent_log import _SPAWN, _WAIT, _end, _record_until_stopped, _wait_for
from token_store import EPOCH_NAME, Credential, TokenStore


def _populated(tmp_path, *, staged=False):
    store = TokenStore(str(tmp_path))
    store.write_active(Credential("rt-active", "f1", 1.0, "user@example.com"))
    if staged:
        store.stage("rt-staged", "f2", 2.0, ())
    store.queue_notice("k", "a notice")
    (tmp_path / "sent_log.json").write_text("{}")
    (tmp_path / "saved" / "tax").mkdir(parents=True)
    (tmp_path / "saved" / "tax" / "invoice.pdf").write_bytes(b"%PDF")
    (tmp_path / "attachments" / "cache").mkdir(parents=True)
    (tmp_path / "sent_log.json.corrupt.1").write_text("x")
    return store


# The lock files every erase leaves (it makes the sends lock if missing).
_LOCKS = sorted([LOCK_NAME, sent_log.LOCK_NAME, sent_log.SENDS_LOCK_NAME])


def _names(path):
    return sorted(p.name for p in path.iterdir())


def test_a_short_os_write_still_writes_the_whole_credential(tmp_path, monkeypatch):
    import token_store
    real = token_store.os.write
    monkeypatch.setattr(token_store.os, "write", lambda fd, b: real(fd, bytes(b[:5])))
    store = TokenStore(str(tmp_path))
    store.stage("rt-long-enough-to-need-several-writes", "f", 1.0, ())
    monkeypatch.undo()
    assert store.load_staged().refresh_token == "rt-long-enough-to-need-several-writes"


def test_data_only_keeps_exactly_the_sign_in(tmp_path):
    store = _populated(tmp_path, staged=True)
    result = erasure.erase(store, keep_sign_in=True)
    assert result["erasure"] == "complete"
    assert _names(tmp_path) == sorted([LOCK_NAME, sent_log.LOCK_NAME, sent_log.SENDS_LOCK_NAME,
                                       "oauth_token.json",
                                       "oauth_token.staged.json",
                                       "pending_notices.json"])
    assert store.load_active().refresh_token == "rt-active"


def test_a_file_a_later_version_adds_is_erased_by_default(tmp_path):
    store = _populated(tmp_path)
    (tmp_path / "something_new.db").write_text("personal")
    for keep in (True, False):
        erasure.erase(store, keep_sign_in=keep)
        assert not (tmp_path / "something_new.db").exists()


def test_a_symlink_is_removed_not_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("not ours")
    data = tmp_path / "data"
    data.mkdir()
    (data / "saved").symlink_to(outside)
    result = erasure.erase(TokenStore(str(data)), keep_sign_in=True)
    assert result["erasure"] == "complete"
    assert (outside / "keep.txt").exists()
    assert not (data / "saved").exists()


def test_a_held_collect_lock_erases_nothing(tmp_path):
    store = _populated(tmp_path)
    ran = []
    with collect_lock(tmp_path) as held:
        assert held
        before = _names(tmp_path)
        result = erasure.erase(store, keep_sign_in=False,
                               before_delete=lambda: ran.append(1))
    assert result["erasure"] == "incomplete"
    assert ran == []
    assert _names(tmp_path) == sorted(set(before) | {sent_log.SENDS_LOCK_NAME})


def test_a_deletion_that_fails_is_incomplete_and_named(tmp_path, monkeypatch):
    store = _populated(tmp_path)
    real = erasure._remove

    def refuse_saved(path):
        if path.name == "saved":
            raise PermissionError(13, "Permission denied")
        real(path)

    monkeypatch.setattr(erasure, "_remove", refuse_saved)
    result = erasure.erase(store, keep_sign_in=True)
    assert result["erasure"] == "incomplete"
    assert "saved (Permission denied)" in result["report"]


# ── the sent log's own lock: other server processes, and the cleanup timer ──

def _timerless_log(path):
    log = sent_log.SentLog.__new__(sent_log.SentLog)   # no cleanup timer thread
    log._path, log._data = str(path), {}
    return log


@pytest.mark.parametrize("keep_sign_in", [True, False])
def test_erase_spares_the_sent_log_lock_and_still_reports_complete(tmp_path, keep_sign_in):
    store = _populated(tmp_path)
    log = _timerless_log(tmp_path / "sent_log.json")
    log.record("r1", "m1", "a@example.com", "hello")
    result = erasure.erase(store, keep_sign_in=keep_sign_in,
                           before_delete=log.forget)
    assert (tmp_path / sent_log.LOCK_NAME).exists()
    assert not (tmp_path / "sent_log.json").exists()
    assert result["erasure"] == "complete"
    assert "Could not delete" not in result["report"]
    assert sent_log.LOCK_NAME not in result["report"]


@pytest.mark.parametrize("keep_sign_in", [True, False])
def test_a_send_holding_the_sends_lock_stops_the_erase(tmp_path, keep_sign_in):
    """A send in another process holds the sends lock (shared, on a
    descriptor of its own): the erase deletes nothing and
    reports incomplete. Once the send is done, the same erase completes."""
    import fcntl
    store = _populated(tmp_path)
    send = os.open(tmp_path / sent_log.SENDS_LOCK_NAME, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(send, fcntl.LOCK_SH)
        before = _names(tmp_path)
        result = erasure.erase(store, keep_sign_in=keep_sign_in)
        assert result["erasure"] == "incomplete"
        assert "sending an email or saving an attachment" in result["report"]
        assert _names(tmp_path) == before
    finally:
        os.close(send)
    result = erasure.erase(store, keep_sign_in=keep_sign_in)
    assert result["erasure"] == "complete", result["report"]
    assert not (tmp_path / "sent_log.json").exists()
    assert (tmp_path / sent_log.SENDS_LOCK_NAME).exists()


def _a_send(path, request_id, during=lambda: None):
    """What a send holds over the log at `path`: the sends lock, then its
    request_id's lock file. `during` runs while it holds both."""
    import anyio

    async def send():
        async with sent_log.sending(path), sent_log.request_lock(path, request_id):
            return during()

    return anyio.run(send)


@pytest.mark.parametrize("keep_sign_in", [True, False])
def test_both_erases_delete_the_request_lock_files(tmp_path, keep_sign_in):
    """send-ids/ is not one of the lock files an erase keeps: the erase holds
    the sends lock exclusively, so no send has a file in it open."""
    store = _populated(tmp_path)
    _a_send(str(tmp_path / "sent_log.json"), "r-1")
    assert len(_names(tmp_path / sent_log.SEND_IDS_DIR)) == 1
    result = erasure.erase(store, keep_sign_in=keep_sign_in)
    assert result["erasure"] == "complete", result["report"]
    assert not (tmp_path / sent_log.SEND_IDS_DIR).exists()
    kept = ["oauth_token.json", "pending_notices.json"] if keep_sign_in else [EPOCH_NAME]
    assert _names(tmp_path) == sorted(_LOCKS + kept)
    # A later send makes the folder again.
    _a_send(str(tmp_path / "sent_log.json"), "r-1")
    assert len(_names(tmp_path / sent_log.SEND_IDS_DIR)) == 1


@pytest.mark.parametrize("keep_sign_in", [True, False])
def test_the_report_names_the_data_deleted_and_not_the_request_lock_folder(tmp_path,
                                                                           keep_sign_in):
    """send-ids/ is the plugin's own lock folder, not something the user
    stored: the report's list is of their data."""
    store = _populated(tmp_path)
    _a_send(str(tmp_path / "sent_log.json"), "r-1")
    result = erasure.erase(store, keep_sign_in=keep_sign_in)
    assert result["erasure"] == "complete", result["report"]
    assert not (tmp_path / sent_log.SEND_IDS_DIR).exists()
    assert sent_log.SEND_IDS_DIR not in result["report"]
    assert "Deleted attachments, " in result["report"] and "sent_log.json" in result["report"]


def test_an_erase_that_deleted_only_the_request_lock_folder_says_there_was_no_data(tmp_path):
    store = TokenStore(str(tmp_path))
    _a_send(str(tmp_path / "sent_log.json"), "r-1")
    assert _names(tmp_path) == sorted([sent_log.SEND_IDS_DIR, sent_log.SENDS_LOCK_NAME])
    result = erasure.erase(store, keep_sign_in=True)
    assert result["erasure"] == "complete", result["report"]
    assert not (tmp_path / sent_log.SEND_IDS_DIR).exists()
    assert "There was no stored Gmail data to delete." in result["report"]
    assert "Deleted" not in result["report"] and sent_log.SEND_IDS_DIR not in result["report"]


@pytest.mark.parametrize("keep_sign_in", [True, False])
def test_a_request_lock_folder_that_cannot_be_deleted_is_incomplete_and_named(
        tmp_path, monkeypatch, keep_sign_in):
    store = _populated(tmp_path)
    _a_send(str(tmp_path / "sent_log.json"), "r-1")
    real_remove = erasure._remove

    def remove(path):
        if path.name == sent_log.SEND_IDS_DIR:
            raise PermissionError(13, "Permission denied")
        real_remove(path)

    monkeypatch.setattr(erasure, "_remove", remove)
    result = erasure.erase(store, keep_sign_in=keep_sign_in)
    assert result["erasure"] == "incomplete"
    assert f"Could not delete: {sent_log.SEND_IDS_DIR} (Permission denied)." in result["report"]


@pytest.mark.parametrize("keep_sign_in", [True, False])
def test_a_request_lock_folder_still_there_after_the_walk_is_incomplete_and_named(
        tmp_path, monkeypatch, keep_sign_in):
    """Left out of the "Deleted" list, never out of the final look at what
    is left: "complete" still means nothing but the kept files remains."""
    store = _populated(tmp_path)
    _a_send(str(tmp_path / "sent_log.json"), "r-1")
    real_remove = erasure._remove

    def remove(path):
        if path.name != sent_log.SEND_IDS_DIR:        # reports no error, deletes nothing
            real_remove(path)

    monkeypatch.setattr(erasure, "_remove", remove)
    result = erasure.erase(store, keep_sign_in=keep_sign_in)
    assert result["erasure"] == "incomplete"
    assert f"Could not delete: {sent_log.SEND_IDS_DIR}." in result["report"]
    assert (tmp_path / sent_log.SEND_IDS_DIR).is_dir()


@pytest.mark.parametrize("keep_sign_in", [True, False])
def test_an_erase_under_a_send_leaves_its_request_lock_file(tmp_path, keep_sign_in):
    store = _populated(tmp_path)

    def erase():
        before = _names(tmp_path / sent_log.SEND_IDS_DIR)
        return before, erasure.erase(store, keep_sign_in=keep_sign_in)

    before, result = _a_send(str(tmp_path / "sent_log.json"), "r-1", erase)
    assert result["erasure"] == "incomplete"
    assert len(before) == 1 and _names(tmp_path / sent_log.SEND_IDS_DIR) == before


def test_a_send_waits_while_an_erase_holds_the_sends_lock(tmp_path):
    """The other way round: a send that starts during an erase waits for it,
    then goes ahead on the same lock file."""
    import anyio
    path = str(tmp_path / "sent_log.json")
    sent = threading.Event()

    async def send():
        async with sent_log.sending(path):
            sent.set()

    with sent_log.no_send_running(path) as free:
        assert free
        sender = threading.Thread(target=anyio.run, args=(send,), daemon=True)
        sender.start()
        assert not sent.wait(0.3)
    assert sent.wait(_WAIT)
    sender.join(_WAIT)


def test_a_send_recorded_while_an_erase_runs_is_not_torn(tmp_path):
    """Another server process keeps recording sends while this one erases,
    again and again. Each erase must leave nothing behind, and the writer must
    never find its own half-written file gone."""
    store = _populated(tmp_path)
    recorded, stop = _SPAWN.Event(), _SPAWN.Event()
    result, sender = _SPAWN.Pipe(duplex=False)
    writer = _SPAWN.Process(target=_record_until_stopped,
                            args=(str(tmp_path / "sent_log.json"), recorded, stop, sender))
    try:
        writer.start()
        for _ in range(25):
            # Every erase meets a writer that has recorded since the last one.
            recorded.clear()
            _wait_for(recorded, writer)
            (tmp_path / "saved").mkdir(exist_ok=True)
            (tmp_path / "saved" / "invoice.pdf").write_bytes(b"%PDF")
            erased = erasure.erase(store, keep_sign_in=True)
            assert erased["erasure"] == "complete", erased["report"]
        stop.set()
        assert result.poll(_WAIT)
        result.recv()
        writer.join(_WAIT)
        assert writer.exitcode == 0
    finally:
        stop.set()
        _end(writer)
    assert [n for n in _names(tmp_path) if ".corrupt." in n] == []
    log_file = tmp_path / "sent_log.json"
    if log_file.exists():
        assert isinstance(json.loads(log_file.read_text()), dict)


def test_the_cleanup_timer_waits_for_an_erase_in_its_own_process(tmp_path, monkeypatch):
    """The daily cleanup runs on a second thread of the erasing process, on the
    very log object the erase forgets. Whichever starts first, the other waits
    for it and both finish."""
    real_remove = erasure._remove
    # How long each side is given to barge in on the other before the test
    # concludes that it is waiting, as it must.
    barge = 0.3

    # The erase first: the cleanup starts while the walk is under way.
    data = tmp_path / "erase-first"
    data.mkdir()
    store = _populated(data)
    log = _timerless_log(data / "sent_log.json")
    log.record("r1", "m1", "a@example.com", "hello")
    cleanup_started, cleanup_read = threading.Event(), threading.Event()
    real_load = log._load

    def load():
        cleanup_read.set()
        return real_load()

    def cleanup():
        cleanup_started.set()
        log.cleanup()

    monkeypatch.setattr(log, "_load", load)
    timer = threading.Thread(target=cleanup, daemon=True)
    seen = {}

    def walk_held_open(path):
        if not seen:
            timer.start()
            seen["cleanup started"] = cleanup_started.wait(_WAIT)
            seen["cleanup read the log during the walk"] = cleanup_read.wait(barge)
        real_remove(path)

    monkeypatch.setattr(erasure, "_remove", walk_held_open)
    result = erasure.erase(store, keep_sign_in=True,
                           before_delete=log.forget)
    timer.join(_WAIT)
    assert seen == {"cleanup started": True,
                    "cleanup read the log during the walk": False}
    assert not timer.is_alive() and cleanup_read.is_set()
    assert result["erasure"] == "complete"

    # The cleanup first: the erase arrives while the cleanup holds the log.
    data = tmp_path / "cleanup-first"
    data.mkdir()
    store = _populated(data)
    log = _timerless_log(data / "sent_log.json")
    log.record("r1", "m1", "a@example.com", "hello")
    cleanup_reading, erase_on_its_way, walking = (
        threading.Event(), threading.Event(), threading.Event())
    real_load = log._load
    seen = {}

    def load_held_open():
        cleanup_reading.set()
        seen["erase arrived"] = erase_on_its_way.wait(_WAIT)
        seen["erase walked during the cleanup"] = walking.wait(barge)
        return real_load()

    real_collect_lock = erasure.collect_lock

    @contextlib.contextmanager
    def collect_lock(data_dir):
        # Held by the erase from before it takes the log's lock.
        with real_collect_lock(data_dir) as held:
            erase_on_its_way.set()
            yield held

    def walk(path):
        walking.set()
        real_remove(path)

    monkeypatch.setattr(erasure, "collect_lock", collect_lock)
    monkeypatch.setattr(log, "_load", load_held_open)
    monkeypatch.setattr(erasure, "_remove", walk)
    timer = threading.Thread(target=log.cleanup, daemon=True)
    timer.start()
    assert cleanup_reading.wait(_WAIT)
    result = erasure.erase(store, keep_sign_in=False, before_delete=log.forget)
    timer.join(_WAIT)
    assert seen == {"erase arrived": True,
                    "erase walked during the cleanup": False}
    assert not timer.is_alive() and walking.is_set()
    assert result["erasure"] == "complete"


def test_the_full_erase_leaves_only_the_locks_and_the_epoch(tmp_path):
    store = _populated(tmp_path, staged=True)
    result = erasure.erase(store, keep_sign_in=False)
    assert result["erasure"] == "complete", result["report"]
    assert _names(tmp_path) == sorted(_LOCKS + [EPOCH_NAME])
    assert store.epoch() == 1


@pytest.mark.parametrize("keep_sign_in", [True, False])
def test_no_erase_deletes_the_epoch(tmp_path, keep_sign_in):
    """Back at 0 it would let every link from before an earlier erase connect."""
    store = _populated(tmp_path)
    store.bump_epoch()
    assert erasure.erase(store, keep_sign_in=keep_sign_in)["erasure"] == "complete"
    assert store.epoch() == (1 if keep_sign_in else 2)


def test_an_erase_that_cannot_raise_the_epoch_deletes_nothing(tmp_path, monkeypatch):
    store = _populated(tmp_path)
    before = _names(tmp_path)

    def broken():
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(store, "bump_epoch", broken)
    result = erasure.erase(store, keep_sign_in=False)
    assert result["erasure"] == "incomplete"
    assert "Nothing was deleted" in result["report"]
    assert _names(tmp_path) == sorted(set(before) | {LOCK_NAME, sent_log.SENDS_LOCK_NAME})


def test_a_missing_data_directory_is_nothing_to_erase(tmp_path):
    result = erasure.erase(TokenStore(str(tmp_path / "never")), keep_sign_in=False)
    assert result["erasure"] == "complete"
    assert not (tmp_path / "never").exists()


def _manifest():
    from pathlib import Path
    return json.loads((Path(__file__).parent.parent / ".claude-plugin"
                       / "plugin.json").read_text())


def test_the_manifest_declares_both_erasers_safe_and_protected():
    casa = _manifest()["casa"]
    assert casa["eraseTool"] == "erase_gmail"
    assert casa["eraseDataOnlyTool"] == "erase_gmail_data"
    for name in ("erase_gmail", "erase_gmail_data"):
        assert casa["resultContract"]["tools"][name] == {"result": "safe"}
        assert name in [t["name"] for t in casa["protectedTools"]]


def test_the_erasers_are_argument_free():
    import server
    assert inspect.signature(server.erase_gmail).parameters == {}
    assert inspect.signature(server.erase_gmail_data).parameters == {}


def _server_on(monkeypatch, tmp_path):
    import server
    from auth import GmailAuth
    from sent_log import SentLog
    # A tool call on a signed-out server runs credential recovery, which reads
    # the settings start-up already checked.
    for key, val in {"GMAIL_CLIENT_ID": "client-id",
                     "GMAIL_CLIENT_SECRET": "client-secret",
                     "GMAIL_USER_EMAIL": "user@example.com"}.items():
        monkeypatch.setenv(key, val)
    auth = GmailAuth(str(tmp_path))
    auth._credentials = object()
    monkeypatch.setattr(server, "_auth", auth)
    monkeypatch.setattr(server, "_client", object())
    monkeypatch.setattr(server, "_authenticated", True)
    log = SentLog.__new__(SentLog)          # no cleanup timer thread
    log._path, log._data = str(tmp_path / "sent_log.json"), {}
    log.record("r1", "m1", "a@example.com", "hello")
    monkeypatch.setattr(server, "_log", log)
    return server, auth, log


def test_erasing_everything_signs_the_running_server_out(monkeypatch, tmp_path):
    server, auth, log = _server_on(monkeypatch, tmp_path)
    auth.store.write_active(Credential("rt", "f", 1.0, "user@example.com"))
    out = json.loads(server.erase_gmail())
    assert out["erasure"] == "complete"
    assert server._authenticated is False and server._client is None
    assert auth.credentials is None
    with pytest.raises(ValueError, match="not authenticated"):
        server.search_emails("x")


def test_erasing_data_forgets_the_sent_log_in_memory_too(monkeypatch, tmp_path):
    server, auth, log = _server_on(monkeypatch, tmp_path)
    auth.store.write_active(Credential("rt", "f", 1.0, "user@example.com"))
    out = json.loads(server.erase_gmail_data())
    assert out["erasure"] == "complete"
    assert server._authenticated is True
    # A later send must not write the erased entries back.
    log.record("r2", "m2", "b@example.com", "later")
    assert set(json.loads((tmp_path / "sent_log.json").read_text())) == {"r2"}
    assert log.check("r1", "a@example.com", "hello") is None


def test_a_second_server_process_cannot_write_erased_history_back(tmp_path):
    """A send in flight in another server process recorded
    its whole stale in-memory log after the erase. The file is now the record:
    that process adds its own entry and nothing it remembered."""
    from sent_log import SentLog
    path = str(tmp_path / "sent_log.json")

    def process():
        log = SentLog.__new__(SentLog)          # no cleanup timer thread
        log._path = path
        log._data = log._load()
        return log

    a, b = process(), process()
    a.record("r1", "m1", "a@example.com", "erased subject")
    b.check("r1", "a@example.com", "erased subject")   # b now remembers r1
    a.forget()
    b.record("r2", "m2", "b@example.com", "after")
    assert set(json.loads((tmp_path / "sent_log.json").read_text())) == {"r2"}


# ── an attachment save and an erase (#31) ──────────────────────────────────
#
# save_attachment writes under the data folder, so it holds the sends lock
# (shared) from before it looks at its destination until the file is
# written. An erase meanwhile, in any server process, erases nothing and
# reports incomplete; a save that starts during an erase waits for it.

@pytest.fixture
def saving(monkeypatch, tmp_path):
    """The server in service on tmp_path/data, with a downloaded attachment
    in Casa's handoff folder (outside the data folder) ready to save."""
    import casa_handoff
    from attachments import AttachmentManager
    data, handoff = tmp_path / "data", tmp_path / "handoff"
    data.mkdir()
    handoff.mkdir(mode=0o770)
    monkeypatch.setenv(casa_handoff.HANDOFF_ENV, str(handoff))
    server, auth, log = _server_on(monkeypatch, data)
    monkeypatch.setattr(server, "_require_auth", lambda: None)   # in service
    monkeypatch.setattr(server, "_att", AttachmentManager(str(data)))
    source = casa_handoff.publish("gmail", "invoice.pdf", data=b"%PDF")["path"]
    return server, data, source


@pytest.mark.parametrize("eraser", ["erase_gmail_data", "erase_gmail"])
def test_an_erase_during_an_attachment_save_is_incomplete(saving, monkeypatch, eraser):
    """An erase used to run between a save's checks and its write, as one in
    another session could: it deleted saved/, reported complete, and the
    save then wrote its file back."""
    server, data, source = saving
    erased = []
    validate = server._att.validate_save_destination

    def validate_then_erase(destination):
        resolved = validate(destination)
        erased.append(json.loads(getattr(server, eraser)()))
        return resolved

    with monkeypatch.context() as patched:
        patched.setattr(server._att, "validate_save_destination", validate_then_erase)
        out = json.loads(server.save_attachment(source, "tax/invoice.pdf"))
    assert [e["erasure"] for e in erased] == ["incomplete"]
    assert "sending an email or saving an attachment" in erased[0]["report"]
    assert out == {"path": str(data / "saved" / "tax" / "invoice.pdf")}
    assert (data / "saved" / "tax" / "invoice.pdf").read_bytes() == b"%PDF"
    # Run again once the save is done, the same erase completes.
    again = json.loads(getattr(server, eraser)())
    assert again["erasure"] == "complete", again["report"]
    assert not (data / "saved").exists()


def test_an_erase_just_before_a_save_writes_its_file_is_incomplete(saving, monkeypatch):
    """The save's hold on the sends lock lasts until the file is written,
    not only while it checks the destination: an erase that arrives as the
    save is about to make the destination's folder, or to open the file,
    erases nothing."""
    import attachments
    server, data, source = saving
    destination = data / "saved" / "tax" / "invoice.pdf"
    erased = []
    real_makedirs = os.makedirs

    def erase(at):
        erased.append((at, json.loads(server.erase_gmail_data())["erasure"]))

    def makedirs_after_an_erase(name, *args, **kwargs):
        if str(name) == str(destination.parent):
            erase("before the folder is made")
        return real_makedirs(name, *args, **kwargs)

    def open_after_an_erase(file, mode="r", *args, **kwargs):
        if str(file) == str(destination) and "w" in mode:
            erase("before the file is opened")
        return open(file, mode, *args, **kwargs)

    with monkeypatch.context() as patched:
        patched.setattr(os, "makedirs", makedirs_after_an_erase)
        patched.setattr(attachments, "open", open_after_an_erase, raising=False)
        try:
            server.save_attachment(source, "tax/invoice.pdf")
        finally:
            assert erased == [("before the folder is made", "incomplete"),
                              ("before the file is opened", "incomplete")][:len(erased)]
    assert len(erased) == 2
    assert destination.read_bytes() == b"%PDF"


def test_an_attachment_save_holds_the_sends_lock_shared(saving, monkeypatch):
    """Shared, as a send holds it, never exclusive: a send in this process
    that is waiting for Google holds the lock shared and needs the event
    loop to finish, and the save runs on that loop. A save that asked for
    the lock exclusively would wait for that send for ever."""
    import fcntl
    server, data, source = saving
    seen = {}
    validate = server._att.validate_save_destination

    def probe(name, operation):
        fd = os.open(data / sent_log.SENDS_LOCK_NAME, os.O_RDWR)
        try:
            fcntl.flock(fd, operation | fcntl.LOCK_NB)
            seen[name] = "granted"
        except BlockingIOError:
            seen[name] = "refused"
        finally:
            os.close(fd)

    def validate_while_others_ask(destination):
        probe("an erase (exclusive)", fcntl.LOCK_EX)
        probe("a send (shared)", fcntl.LOCK_SH)
        return validate(destination)

    monkeypatch.setattr(server._att, "validate_save_destination", validate_while_others_ask)
    server.save_attachment(source, "tax/invoice.pdf")
    assert seen == {"an erase (exclusive)": "refused", "a send (shared)": "granted"}


@pytest.mark.parametrize("refused", ["a destination outside saved/",
                                     "a destination that exists",
                                     "a source that is not a download"])
def test_a_save_that_is_refused_lets_go_of_the_sends_lock(saving, refused):
    """The server lives on after a save it refused. Still holding the sends
    lock, it would stop every erase from then on."""
    server, data, source = saving
    if refused == "a destination outside saved/":
        arguments, error = (source, "../../elsewhere.pdf"), ValueError
    elif refused == "a destination that exists":
        server.save_attachment(source, "tax/invoice.pdf")
        arguments, error = (source, "tax/invoice.pdf"), FileExistsError
    else:
        arguments, error = (str(data / "sent_log.json"), "tax/invoice.pdf"), ValueError
    with pytest.raises(error):
        server.save_attachment(*arguments)
    with sent_log.no_send_running(str(data / "sent_log.json")) as free:
        assert free
    erased = json.loads(server.erase_gmail_data())
    assert erased["erasure"] == "complete", erased["report"]


def test_an_attachment_save_waits_for_an_erase_and_writes_after_its_report(saving,
                                                                           monkeypatch):
    """The other way round: a save that starts while an erase walks the
    folder waits for it. The erase's report was true when it was given, and
    the file is written afterwards, into the erased folder."""
    server, data, source = saving
    destination = data / "saved" / "tax" / "invoice.pdf"
    walking, go_on = threading.Event(), threading.Event()
    seen, erased, saved = {}, {}, {}
    real_erase = erasure._erase

    def walk_held_open(*args):
        walking.set()
        go_on.wait(_WAIT)
        result = real_erase(*args)
        # Still under the erase's hold on the sends lock.
        seen["the file was there when the erase reported"] = destination.exists()
        return result

    monkeypatch.setattr(erasure, "_erase", walk_held_open)
    eraser = threading.Thread(
        target=lambda: erased.update(json.loads(server.erase_gmail_data())), daemon=True)
    saver = threading.Thread(
        target=lambda: saved.update(json.loads(
            server.save_attachment(source, "tax/invoice.pdf"))), daemon=True)
    try:
        eraser.start()
        assert walking.wait(_WAIT)
        saver.start()
        saver.join(0.3)
        assert saver.is_alive() and not destination.exists(), "the save did not wait"
    finally:
        go_on.set()
        eraser.join(_WAIT)
        saver.join(_WAIT)
    assert not eraser.is_alive() and not saver.is_alive()
    assert erased["erasure"] == "complete", erased["report"]
    assert seen == {"the file was there when the erase reported": False}
    assert saved == {"path": str(destination)}
    assert destination.read_bytes() == b"%PDF"
