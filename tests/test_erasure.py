"""The two erasers Casa runs at uninstall (casa.eraseTool, casa.eraseDataOnlyTool),
as far as they are Gmail's.

The erase itself is the shared sign-in library's and is tested there. What
this plugin adds is in its configuration: the two lock files of the sent log
that no erase deletes, the sends lock an erase must find free (a send or an
attachment save is running otherwise), the sent log's own lock held around
the deletions, and a sentence in the report. These tests run the real erase
on a data directory that holds what Gmail keeps there.

"complete" lets Casa remove the plugin, so every test below asserts what is
left on disk, not only the verdict.
"""
import contextlib
import inspect
import json
import os
import threading

import pytest

import sent_log
from casa_google_signin import erasure
from casa_google_signin.locks import LOCK_NAME, collect_lock
from casa_google_signin.records import notice_key
from casa_google_signin.token_store import EPOCH_NAME
from signin_config import CONFIG
from test_sent_log import _SPAWN, _WAIT, _end, _record_until_stopped, _wait_for

T = CONFIG.texts
NOTE = CONFIG.erase.report_note
SENDING = CONFIG.erase.outer_busy_text


@pytest.fixture
def world(make_signin_world):
    """The real sign-in on a temporary data directory, with Gmail's
    configuration."""
    return make_signin_world(CONFIG)


def _populated(world, *, staged=False):
    """A data directory as a used install has it: a sign-in, a notice, the
    sent log, saved and cached attachments. Returns the directory."""
    world.active("rt-active")
    if staged:
        world.stage("rt-staged")
    with collect_lock(world.dir):
        world.store.queue_notice(notice_key("ab" * 32, "no_account"), T.no_account,
                                 world.auth.owner)
    data = world.dir
    (data / "sent_log.json").write_text("{}")
    (data / "saved" / "tax").mkdir(parents=True)
    (data / "saved" / "tax" / "invoice.pdf").write_bytes(b"%PDF")
    (data / "attachments" / "cache").mkdir(parents=True)
    (data / "sent_log.json.corrupt.1").write_text("x")
    return data


# The lock files every erase leaves (it makes the sends lock if missing).
_LOCKS = sorted([LOCK_NAME, sent_log.LOCK_NAME, sent_log.SENDS_LOCK_NAME])


def _names(path):
    return sorted(p.name for p in path.iterdir())


def _incomplete(keep_sign_in, items):
    """The report of an erase that could not delete `items`."""
    text = T.erase_data_incomplete if keep_sign_in else T.erase_incomplete
    return f"{text.format(items=items)} {NOTE}"


def test_data_only_keeps_exactly_the_sign_in(world):
    data = _populated(world, staged=True)
    result = world.erase(keep_sign_in=True)
    assert result == {"erasure": "complete", "report": f"{T.erase_data_done} {NOTE}"}
    assert _names(data) == sorted([LOCK_NAME, sent_log.LOCK_NAME, sent_log.SENDS_LOCK_NAME,
                                   "oauth_token.json",
                                   "oauth_token.staged.json",
                                   "pending_notices.json"])
    assert world.store.load_active().refresh_token == "rt-active"


def test_a_file_a_later_version_adds_is_erased_by_default(world):
    data = _populated(world)
    for keep in (True, False):
        (data / "something_new.db").write_text("personal")
        world.erase(keep_sign_in=keep)
        assert not (data / "something_new.db").exists()


def test_a_symlink_is_removed_not_followed(world, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("not ours")
    data = world.dir
    data.mkdir()
    (data / "saved").symlink_to(outside)
    result = world.erase(keep_sign_in=True)
    assert result["erasure"] == "complete"
    assert (outside / "keep.txt").exists()
    assert not (data / "saved").exists()


def test_a_sign_in_step_that_outlasts_the_erases_wait_erases_nothing(world, monkeypatch):
    """A sign-in step in another session holds the sign-in lock for longer
    than the erase waits for it. Nothing is erased, the sent log in memory
    is not forgotten, and the sends lock the erase took on the way is let
    go: a send can start."""
    data = _populated(world)
    monkeypatch.setattr(erasure, "ERASE_LOCK_WAIT_S", 0.2)
    ran = []
    with collect_lock(data) as held:
        assert held
        before = _names(data)
        result = world.erase(keep_sign_in=False, before_delete=lambda: ran.append(1))
    assert result == {"erasure": "incomplete", "report": T.erase_busy}
    assert ran == []
    assert _names(data) == sorted(set(before) | {sent_log.SENDS_LOCK_NAME})
    assert world.store.epoch() == 0
    with sent_log.no_send_running(str(data / "sent_log.json")) as free:
        assert free


def test_a_deletion_that_fails_is_incomplete_and_named(world, monkeypatch):
    _populated(world)
    real = erasure._remove

    def refuse_saved(path):
        if path.name == "saved":
            raise PermissionError(13, "Permission denied")
        real(path)

    monkeypatch.setattr(erasure, "_remove", refuse_saved)
    result = world.erase(keep_sign_in=True)
    assert result == {"erasure": "incomplete",
                      "report": _incomplete(True, "saved (Permission denied)")}


# ── the sent log's own lock: other server processes, and the cleanup timer ──

def _timerless_log(path):
    log = sent_log.SentLog.__new__(sent_log.SentLog)   # no cleanup timer thread
    log._path, log._data = str(path), {}
    return log


@pytest.mark.parametrize("keep_sign_in", [True, False])
def test_erase_spares_the_sent_log_lock_and_still_reports_complete(world, keep_sign_in):
    data = _populated(world)
    log = _timerless_log(data / "sent_log.json")
    log.record("r1", "m1", "a@example.com", "hello")
    result = world.erase(keep_sign_in=keep_sign_in, before_delete=log.forget)
    assert (data / sent_log.LOCK_NAME).exists()
    assert not (data / "sent_log.json").exists()
    assert result["erasure"] == "complete"
    assert "could not delete" not in result["report"].lower()
    assert sent_log.LOCK_NAME not in result["report"]


@pytest.mark.parametrize("keep_sign_in", [True, False])
def test_a_send_holding_the_sends_lock_stops_the_erase(world, keep_sign_in):
    """A send in another process holds the sends lock (shared, on a
    descriptor of its own): the erase deletes nothing and
    reports incomplete. Once the send is done, the same erase completes."""
    import fcntl
    data = _populated(world)
    send = os.open(data / sent_log.SENDS_LOCK_NAME, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(send, fcntl.LOCK_SH)
        before = _names(data)
        result = world.erase(keep_sign_in=keep_sign_in)
        assert result["erasure"] == "incomplete"
        assert "sending an email or saving an attachment" in result["report"]
        assert result["report"] == T.erase_outer_busy.format(reason=SENDING)
        assert _names(data) == before
        assert world.store.epoch() == 0             # not even the first step was taken
    finally:
        os.close(send)
    result = world.erase(keep_sign_in=keep_sign_in)
    assert result["erasure"] == "complete", result["report"]
    assert not (data / "sent_log.json").exists()
    assert (data / sent_log.SENDS_LOCK_NAME).exists()


def _a_send(path, request_id, during=lambda: None):
    """What a send holds over the log at `path`: the sends lock, then its
    request_id's lock file. `during` runs while it holds both."""
    import anyio

    async def send():
        async with sent_log.sending(path), sent_log.request_lock(path, request_id):
            return during()

    return anyio.run(send)


@pytest.mark.parametrize("keep_sign_in", [True, False])
def test_both_erases_delete_the_request_lock_files(world, keep_sign_in):
    """send-ids/ is not one of the lock files an erase keeps: the erase holds
    the sends lock exclusively, so no send has a file in it open."""
    data = _populated(world)
    _a_send(str(data / "sent_log.json"), "r-1")
    assert len(_names(data / sent_log.SEND_IDS_DIR)) == 1
    result = world.erase(keep_sign_in=keep_sign_in)
    assert result["erasure"] == "complete", result["report"]
    assert not (data / sent_log.SEND_IDS_DIR).exists()
    kept = ["oauth_token.json", "pending_notices.json"] if keep_sign_in else [EPOCH_NAME]
    assert _names(data) == sorted(_LOCKS + kept)
    # A later send makes the folder again.
    _a_send(str(data / "sent_log.json"), "r-1")
    assert len(_names(data / sent_log.SEND_IDS_DIR)) == 1


@pytest.mark.parametrize("keep_sign_in", [True, False])
def test_the_report_of_a_complete_erase_names_no_file(world, keep_sign_in):
    """The report says what was done and what is kept elsewhere. It lists no
    file: not the user's data, and not send-ids/, the plugin's own lock
    folder."""
    data = _populated(world)
    _a_send(str(data / "sent_log.json"), "r-1")
    result = world.erase(keep_sign_in=keep_sign_in)
    done = T.erase_data_done if keep_sign_in else T.erase_done
    assert result == {"erasure": "complete", "report": f"{done} {NOTE}"}
    assert not (data / sent_log.SEND_IDS_DIR).exists()
    for name in (sent_log.SEND_IDS_DIR, "sent_log.json", "saved", "attachments"):
        assert name not in result["report"]


def test_an_erase_that_found_only_the_request_lock_folder_is_complete(world):
    data = world.dir
    data.mkdir()
    _a_send(str(data / "sent_log.json"), "r-1")
    assert _names(data) == sorted([sent_log.SEND_IDS_DIR, sent_log.SENDS_LOCK_NAME])
    result = world.erase(keep_sign_in=True)
    assert result == {"erasure": "complete", "report": f"{T.erase_data_done} {NOTE}"}
    assert not (data / sent_log.SEND_IDS_DIR).exists()
    assert sent_log.SEND_IDS_DIR not in result["report"]


@pytest.mark.parametrize("keep_sign_in", [True, False])
def test_a_request_lock_folder_that_cannot_be_deleted_is_incomplete_and_named(
        world, monkeypatch, keep_sign_in):
    data = _populated(world)
    _a_send(str(data / "sent_log.json"), "r-1")
    real_remove = erasure._remove

    def remove(path):
        if path.name == sent_log.SEND_IDS_DIR:
            raise PermissionError(13, "Permission denied")
        real_remove(path)

    monkeypatch.setattr(erasure, "_remove", remove)
    result = world.erase(keep_sign_in=keep_sign_in)
    assert result == {"erasure": "incomplete", "report": _incomplete(
        keep_sign_in, f"{sent_log.SEND_IDS_DIR} (Permission denied)")}


@pytest.mark.parametrize("keep_sign_in", [True, False])
def test_a_request_lock_folder_still_there_after_the_walk_is_incomplete_and_named(
        world, monkeypatch, keep_sign_in):
    """"complete" means nothing but the kept files remains: the erase looks
    at what is left after its deletions, whatever they reported."""
    data = _populated(world)
    _a_send(str(data / "sent_log.json"), "r-1")
    real_remove = erasure._remove

    def remove(path):
        if path.name != sent_log.SEND_IDS_DIR:        # reports no error, deletes nothing
            real_remove(path)

    monkeypatch.setattr(erasure, "_remove", remove)
    result = world.erase(keep_sign_in=keep_sign_in)
    assert result == {"erasure": "incomplete",
                      "report": _incomplete(keep_sign_in, sent_log.SEND_IDS_DIR)}
    assert (data / sent_log.SEND_IDS_DIR).is_dir()


@pytest.mark.parametrize("keep_sign_in", [True, False])
def test_an_erase_under_a_send_leaves_its_request_lock_file(world, keep_sign_in):
    data = _populated(world)

    def erase():
        before = _names(data / sent_log.SEND_IDS_DIR)
        return before, world.erase(keep_sign_in=keep_sign_in)

    before, result = _a_send(str(data / "sent_log.json"), "r-1", erase)
    assert result["erasure"] == "incomplete"
    assert len(before) == 1 and _names(data / sent_log.SEND_IDS_DIR) == before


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


def test_a_send_recorded_while_an_erase_runs_is_not_torn(world):
    """Another server process keeps recording sends while this one erases,
    again and again. Each erase must leave nothing behind, and the writer must
    never find its own half-written file gone."""
    data = _populated(world)
    recorded, stop = _SPAWN.Event(), _SPAWN.Event()
    result, sender = _SPAWN.Pipe(duplex=False)
    writer = _SPAWN.Process(target=_record_until_stopped,
                            args=(str(data / "sent_log.json"), recorded, stop, sender))
    try:
        writer.start()
        for _ in range(25):
            # Every erase meets a writer that has recorded since the last one.
            recorded.clear()
            _wait_for(recorded, writer)
            (data / "saved").mkdir(exist_ok=True)
            (data / "saved" / "invoice.pdf").write_bytes(b"%PDF")
            erased = world.erase(keep_sign_in=True)
            assert erased["erasure"] == "complete", erased["report"]
        stop.set()
        assert result.poll(_WAIT)
        result.recv()
        writer.join(_WAIT)
        assert writer.exitcode == 0
    finally:
        stop.set()
        _end(writer)
    assert [n for n in _names(data) if ".corrupt." in n] == []
    log_file = data / "sent_log.json"
    if log_file.exists():
        assert isinstance(json.loads(log_file.read_text()), dict)


def test_the_cleanup_timer_waits_for_an_erase_in_its_own_process(make_signin_world,
                                                                 monkeypatch):
    """The daily cleanup runs on a second thread of the erasing process, on the
    very log object the erase forgets. Whichever starts first, the other waits
    for it and both finish."""
    real_remove = erasure._remove
    # How long each side is given to barge in on the other before the test
    # concludes that it is waiting, as it must.
    barge = 0.3

    # The erase first: the cleanup starts while the walk is under way.
    world = make_signin_world(CONFIG)
    data = _populated(world)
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
    result = world.erase(keep_sign_in=True, before_delete=log.forget)
    timer.join(_WAIT)
    assert seen == {"cleanup started": True,
                    "cleanup read the log during the walk": False}
    assert not timer.is_alive() and cleanup_read.is_set()
    assert result["erasure"] == "complete"

    # The cleanup first: the erase arrives while the cleanup holds the log.
    monkeypatch.setattr(erasure, "_remove", real_remove)
    world.erase(keep_sign_in=False)
    data = _populated(world)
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
    def sign_in_lock(data_dir, wait=0.0):
        # Held by the erase from before it takes the log's lock.
        with real_collect_lock(data_dir, wait=wait) as held:
            erase_on_its_way.set()
            yield held

    def walk(path):
        walking.set()
        real_remove(path)

    monkeypatch.setattr(erasure, "collect_lock", sign_in_lock)
    monkeypatch.setattr(log, "_load", load_held_open)
    monkeypatch.setattr(erasure, "_remove", walk)
    timer = threading.Thread(target=log.cleanup, daemon=True)
    timer.start()
    assert cleanup_reading.wait(_WAIT)
    result = world.erase(keep_sign_in=False, before_delete=log.forget)
    timer.join(_WAIT)
    assert seen == {"erase arrived": True,
                    "erase walked during the cleanup": False}
    assert not timer.is_alive() and walking.is_set()
    assert result["erasure"] == "complete"


def test_the_full_erase_leaves_only_the_locks_and_the_epoch(world):
    data = _populated(world, staged=True)
    result = world.erase(keep_sign_in=False)
    assert result == {"erasure": "complete", "report": f"{T.erase_done} {NOTE}"}
    assert _names(data) == sorted(_LOCKS + [EPOCH_NAME])
    assert world.store.epoch() == 1


@pytest.mark.parametrize("keep_sign_in", [True, False])
def test_no_erase_deletes_the_epoch(world, keep_sign_in):
    """Back at 0 it would let every link from before an earlier erase connect."""
    _populated(world)
    world.store.bump_epoch()
    assert world.erase(keep_sign_in=keep_sign_in)["erasure"] == "complete"
    assert world.store.epoch() == (1 if keep_sign_in else 2)


def test_an_erase_that_cannot_raise_the_epoch_deletes_nothing(world, monkeypatch):
    data = _populated(world)
    before = _names(data)

    def broken():
        raise OSError(28, "No space left on device")
    monkeypatch.setattr(world.store, "bump_epoch", broken)
    result = world.erase(keep_sign_in=False)
    assert result == {"erasure": "incomplete", "report": T.erase_epoch_failed}
    assert "no file was deleted" in result["report"]
    assert _names(data) == sorted(set(before) | {sent_log.SENDS_LOCK_NAME})


def test_a_missing_data_directory_is_nothing_to_erase(world):
    result = world.erase(keep_sign_in=False)
    assert result == {"erasure": "complete", "report": f"{T.nothing_held} {NOTE}"}
    assert not world.dir.exists()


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


@pytest.fixture
def served(in_service, monkeypatch):
    """The server in service, with one send in its sent log. Returns
    (server, data directory, log)."""
    import server
    from sent_log import SentLog
    data = in_service.world.dir
    log = SentLog.__new__(SentLog)          # no cleanup timer thread
    log._path, log._data = str(data / "sent_log.json"), {}
    log.record("r1", "m1", "a@example.com", "hello")
    monkeypatch.setattr(server, "_log", log)
    return server, data, log


def test_erasing_everything_signs_the_running_server_out(served, in_service):
    server, data, log = served
    out = json.loads(server.erase_gmail())
    assert out["erasure"] == "complete"
    assert not in_service.auth.in_service and server._client is None
    assert in_service.auth.credentials is None
    assert _names(data) == sorted(_LOCKS + [EPOCH_NAME])
    with pytest.raises(ValueError, match="not authenticated"):
        server.search_emails("x")


def test_erasing_data_forgets_the_sent_log_in_memory_too(served, in_service):
    server, data, log = served
    out = json.loads(server.erase_gmail_data())
    assert out["erasure"] == "complete"
    assert in_service.auth.in_service and server._client is in_service.rest
    # A later send must not write the erased entries back.
    log.record("r2", "m2", "b@example.com", "later")
    assert set(json.loads((data / "sent_log.json").read_text())) == {"r2"}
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
def saving(served, monkeypatch, tmp_path):
    """The server in service on its data folder, with a downloaded
    attachment in Casa's handoff folder (outside the data folder) ready to
    save."""
    import casa_handoff
    server, data, log = served
    handoff = tmp_path / "handoff"
    handoff.mkdir(mode=0o770)
    monkeypatch.setenv(casa_handoff.HANDOFF_ENV, str(handoff))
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
    real_walk = erasure._delete_all_but

    def walk_held_open(*args):
        walking.set()
        go_on.wait(_WAIT)
        result = real_walk(*args)
        # Still under the erase's hold on the sends lock.
        seen["the file was there when the erase reported"] = destination.exists()
        return result

    monkeypatch.setattr(erasure, "_delete_all_but", walk_held_open)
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
