"""The two erasers Casa runs at uninstall (casa.eraseTool, casa.eraseDataOnlyTool).

"complete" lets Casa remove the plugin, so every test below asserts what is
left on disk and what Google was asked, not only the verdict.
"""
import inspect
import io
import json
import os
import threading
import urllib.error

import pytest

import erasure
import sent_log
from auth_flow import LOCK_NAME, collect_lock
from test_sent_log import _SPAWN, _WAIT, _end, _record_until_stopped, _wait_for
from token_store import Credential, TokenStore


class _Google:
    """The revoke endpoint: records each token, answers per `answers`."""

    def __init__(self, default=("revoked", "")):
        self.asked = []
        self.answers = {}
        self.default = default

    def __call__(self, token):
        self.asked.append(token)
        return self.answers.get(token, self.default)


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


def test_everything_revokes_every_grant_then_leaves_nothing(tmp_path):
    store = _populated(tmp_path, staged=True)
    google = _Google()
    result = erasure.erase(store, keep_sign_in=False, revoke=google)
    assert result["erasure"] == "complete"
    assert sorted(google.asked) == ["rt-active", "rt-staged"]
    assert _names(tmp_path) == _LOCKS
    assert "Revoked" in result["report"]


def test_a_token_google_already_invalidated_counts_as_revoked(tmp_path):
    store = _populated(tmp_path)
    result = erasure.erase(store, keep_sign_in=False,
                           revoke=_Google(("already_invalid", "")))
    assert result["erasure"] == "complete"
    assert _names(tmp_path) == _LOCKS


def test_an_unconfirmed_revocation_keeps_that_token_and_is_incomplete(tmp_path):
    store = _populated(tmp_path, staged=True)
    google = _Google()
    google.answers["rt-active"] = ("failed", "could not reach Google (boom)")
    result = erasure.erase(store, keep_sign_in=False, revoke=google)
    assert result["erasure"] == "incomplete"
    # The unrevoked grant's file stays so a second run can still revoke it;
    # the confirmed one and all the data are gone.
    assert _names(tmp_path) == sorted(_LOCKS + ["oauth_token.json"])
    assert "could not reach Google (boom)" in result["report"]
    assert erasure.PERMISSIONS_PAGE in result["report"]
    # A second run with Google reachable finishes the job.
    again = erasure.erase(store, keep_sign_in=False, revoke=_Google())
    assert again["erasure"] == "complete"
    assert _names(tmp_path) == _LOCKS


@pytest.mark.parametrize("slot", ["oauth_token.json", "oauth_token.staged.json"])
def test_a_token_left_by_an_interrupted_write_is_revoked_first(tmp_path, monkeypatch, slot):
    """A crash between the temp file's fsync and its rename leaves a complete
    token in `.<slot>.tmp`: it must be revoked, and kept when
    the revocation is not confirmed, like any stored token."""
    import token_store
    store = TokenStore(str(tmp_path))

    def crash(src, dst):
        raise OSError("crash before rename")

    monkeypatch.setattr(token_store.os, "replace", crash)
    with pytest.raises(OSError):
        if slot == "oauth_token.json":
            store.write_active(Credential("rt-tmp", "f", 1.0, "user@example.com"))
        else:
            store.stage("rt-tmp", "f", 1.0, ())
    monkeypatch.undo()
    assert _names(tmp_path) == [f".{slot}.tmp"]
    google = _Google(("failed", "Google answered 503"))
    result = erasure.erase(store, keep_sign_in=False, revoke=google)
    assert google.asked == ["rt-tmp"]
    assert result["erasure"] == "incomplete"
    assert _names(tmp_path) == sorted([LOCK_NAME, sent_log.LOCK_NAME, sent_log.SENDS_LOCK_NAME, f".{slot}.tmp"])
    result = erasure.erase(store, keep_sign_in=False, revoke=_Google())
    assert result["erasure"] == "complete"
    assert _names(tmp_path) == _LOCKS


CREDENTIAL_FILES = ["oauth_token.json", "oauth_token.staged.json",
                    ".oauth_token.json.tmp", ".oauth_token.staged.json.tmp"]


@pytest.mark.parametrize("name", CREDENTIAL_FILES)
@pytest.mark.parametrize("content", [
    '{"v": 2, "refresh_token": "rt-whole", "fl',   # whole token, JSON cut short
    '{"v": 2, "refresh_token": "rt-pre',           # token itself cut short
    'not json', '', '{"refresh_token": ""}', '[]',
])
def test_a_credential_file_that_is_not_readable_is_kept_and_incomplete(tmp_path, name, content):
    """A token escaped discovery in three different ways (a write
    temporary, a short write, a cut token prefix / a read error). The rule that
    replaced them: only a credential read whole and revoked with Google's
    confirmation is deleted. Anything else in a credential slot may hold a live
    grant, so it stays and the erasure is incomplete — and Google is never
    asked about a fragment, whose invalid_token would prove nothing."""
    store = _populated(tmp_path)
    (tmp_path / name).write_text(content)
    google = _Google()
    result = erasure.erase(store, keep_sign_in=False, revoke=google)
    assert result["erasure"] == "incomplete"
    assert name in _names(tmp_path)
    assert "rt-pre" not in google.asked and "rt-whole" not in google.asked
    assert erasure.PERMISSIONS_PAGE in result["report"]
    # The data is still erased around it.
    assert not (tmp_path / "saved").exists()
    assert not (tmp_path / "sent_log.json").exists()


def test_a_credential_file_that_cannot_be_read_is_kept_and_incomplete(tmp_path, monkeypatch):
    store = TokenStore(str(tmp_path))
    store.write_active(Credential("rt", "f", 1.0, "user@example.com"))
    real = type(tmp_path).read_bytes

    def eio(path):
        if path.name == "oauth_token.json":
            raise OSError(5, "Input/output error")
        return real(path)

    monkeypatch.setattr(type(tmp_path), "read_bytes", eio)
    google = _Google()
    result = erasure.erase(store, keep_sign_in=False, revoke=google)
    monkeypatch.undo()
    assert result["erasure"] == "incomplete"
    assert google.asked == []
    assert _names(tmp_path) == sorted(_LOCKS + ["oauth_token.json"])


def test_a_short_os_write_still_writes_the_whole_credential(tmp_path, monkeypatch):
    import token_store
    real = token_store.os.write
    monkeypatch.setattr(token_store.os, "write", lambda fd, b: real(fd, bytes(b[:5])))
    store = TokenStore(str(tmp_path))
    store.stage("rt-long-enough-to-need-several-writes", "f", 1.0, ())
    monkeypatch.undo()
    assert store.load_staged().refresh_token == "rt-long-enough-to-need-several-writes"


def test_one_token_in_both_slots_is_revoked_once(tmp_path):
    store = TokenStore(str(tmp_path))
    store.write_active(Credential("rt", "f1", 1.0, "user@example.com"))
    store.stage("rt", "f1", 1.0, ())
    google = _Google()
    assert erasure.erase(store, keep_sign_in=False, revoke=google)["erasure"] == "complete"
    assert google.asked == ["rt"]


def test_data_only_keeps_exactly_the_sign_in_and_asks_google_nothing(tmp_path):
    store = _populated(tmp_path, staged=True)
    google = _Google()
    result = erasure.erase(store, keep_sign_in=True, revoke=google)
    assert result["erasure"] == "complete"
    assert google.asked == []
    assert _names(tmp_path) == sorted([LOCK_NAME, sent_log.LOCK_NAME, sent_log.SENDS_LOCK_NAME,
                                       "oauth_token.json",
                                       "oauth_token.staged.json",
                                       "pending_notices.json"])
    assert store.load_active().refresh_token == "rt-active"


def test_a_file_a_later_version_adds_is_erased_by_default(tmp_path):
    store = _populated(tmp_path)
    (tmp_path / "something_new.db").write_text("personal")
    for keep in (True, False):
        erasure.erase(store, keep_sign_in=keep, revoke=_Google())
        assert not (tmp_path / "something_new.db").exists()


def test_a_symlink_is_removed_not_followed(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("not ours")
    data = tmp_path / "data"
    data.mkdir()
    (data / "saved").symlink_to(outside)
    result = erasure.erase(TokenStore(str(data)), keep_sign_in=True, revoke=_Google())
    assert result["erasure"] == "complete"
    assert (outside / "keep.txt").exists()
    assert not (data / "saved").exists()


def test_a_held_collect_lock_erases_nothing(tmp_path):
    store = _populated(tmp_path)
    google = _Google()
    ran = []
    with collect_lock(tmp_path) as held:
        assert held
        before = _names(tmp_path)
        result = erasure.erase(store, keep_sign_in=False, revoke=google,
                               before_delete=lambda: ran.append(1))
    assert result["erasure"] == "incomplete"
    assert google.asked == [] and ran == []
    assert _names(tmp_path) == sorted(set(before) | {sent_log.SENDS_LOCK_NAME})


def test_a_deletion_that_fails_is_incomplete_and_named(tmp_path, monkeypatch):
    store = _populated(tmp_path)
    real = erasure._remove

    def refuse_saved(path):
        if path.name == "saved":
            raise PermissionError(13, "Permission denied")
        real(path)

    monkeypatch.setattr(erasure, "_remove", refuse_saved)
    result = erasure.erase(store, keep_sign_in=True, revoke=_Google())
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
    result = erasure.erase(store, keep_sign_in=keep_sign_in, revoke=_Google(),
                           before_delete=log.forget)
    assert (tmp_path / sent_log.LOCK_NAME).exists()
    assert not (tmp_path / "sent_log.json").exists()
    assert result["erasure"] == "complete"
    assert "Could not delete" not in result["report"]
    assert sent_log.LOCK_NAME not in result["report"]


@pytest.mark.parametrize("keep_sign_in", [True, False])
def test_a_send_holding_the_sends_lock_stops_the_erase(tmp_path, keep_sign_in):
    """A send in another process holds the sends lock (shared, on a
    descriptor of its own): the erase asks Google nothing, deletes nothing and
    reports incomplete. Once the send is done, the same erase completes."""
    import fcntl
    store = _populated(tmp_path)
    google = _Google()
    send = os.open(tmp_path / sent_log.SENDS_LOCK_NAME, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(send, fcntl.LOCK_SH)
        before = _names(tmp_path)
        result = erasure.erase(store, keep_sign_in=keep_sign_in, revoke=google)
        assert result["erasure"] == "incomplete"
        assert "being sent" in result["report"]
        assert google.asked == [] and _names(tmp_path) == before
    finally:
        os.close(send)
    result = erasure.erase(store, keep_sign_in=keep_sign_in, revoke=google)
    assert result["erasure"] == "complete", result["report"]
    assert not (tmp_path / "sent_log.json").exists()
    assert (tmp_path / sent_log.SENDS_LOCK_NAME).exists()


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
            erased = erasure.erase(store, keep_sign_in=True, revoke=_Google())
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
    result = erasure.erase(store, keep_sign_in=True, revoke=_Google(),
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

    def revoke(token):
        # The last thing an erase does before it takes the log's lock.
        erase_on_its_way.set()
        return "revoked", ""

    def walk(path):
        walking.set()
        real_remove(path)

    monkeypatch.setattr(log, "_load", load_held_open)
    monkeypatch.setattr(erasure, "_remove", walk)
    timer = threading.Thread(target=log.cleanup, daemon=True)
    timer.start()
    assert cleanup_reading.wait(_WAIT)
    result = erasure.erase(store, keep_sign_in=False, revoke=revoke,
                           before_delete=log.forget)
    timer.join(_WAIT)
    assert seen == {"erase arrived": True,
                    "erase walked during the cleanup": False}
    assert not timer.is_alive() and walking.is_set()
    assert result["erasure"] == "complete"


def test_a_missing_data_directory_is_nothing_to_erase(tmp_path):
    result = erasure.erase(TokenStore(str(tmp_path / "never")), keep_sign_in=False,
                           revoke=_Google())
    assert result["erasure"] == "complete"
    assert not (tmp_path / "never").exists()


# ── revoke_token against Google's documented answers ─────────────────────

class _Resp:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _http_error(code, body):
    return urllib.error.HTTPError(erasure.REVOKE_URI, code, "x", {},
                                  io.BytesIO(json.dumps(body).encode()))


@pytest.mark.parametrize("raised, returned, outcome", [
    (None, 200, "revoked"),
    (_http_error(400, {"error": "invalid_token"}), None, "already_invalid"),
    (_http_error(400, {"error": "invalid_request"}), None, "failed"),
    (_http_error(503, {"error": "backend_error"}), None, "failed"),
    (urllib.error.URLError("no route"), None, "failed"),
    (TimeoutError("timed out"), None, "failed"),
])
def test_revoke_token_confirms_only_what_google_confirmed(monkeypatch, raised, returned, outcome):
    seen = {}

    def fake_urlopen(req, timeout):
        seen["req"] = req
        if raised is not None:
            raise raised
        return _Resp(returned)

    monkeypatch.setattr(erasure.urllib.request, "urlopen", fake_urlopen)
    assert erasure.revoke_token("rt-1")[0] == outcome
    req = seen["req"]
    assert req.full_url == "https://oauth2.googleapis.com/revoke"
    assert req.get_method() == "POST"
    assert req.data == b"token=rt-1"


# ── the served tools and the manifest ────────────────────────────────────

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
    # erase() binds its default at definition time; route through the fake.
    real = erasure.erase
    monkeypatch.setattr(erasure, "erase",
                        lambda store, **kw: real(store, revoke=_Google(), **kw))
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
