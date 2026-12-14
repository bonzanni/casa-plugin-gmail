"""One send per request_id across server processes (#29).

Casa runs one Gmail server per session, all on one data folder and one
sign-in. Each test below starts real server processes (started fresh, sharing
nothing but the data folder) and calls the served `send_message` in each.
Google is stubbed inside each process: a send is one call of the Google
client, counted in a file both processes append to, and its answer can be
held, so two sends overlap for real.

These processes are outside the network guard the tests run under, so they
are given nothing to sign in with: the data folder holds no sign-in, the
gate before the tool is replaced, and the Google client is the stub. Each
test's folder is checked for that when its processes have ended.
"""
import json
import os
import time

import pytest

from casa_google_signin.testing import EPOCH_NAME, SIGN_IN_FILES
from test_sent_log import _SPAWN, _WAIT, _end, _wait_for

SEND = {"to": ["a@example.org"], "subject": "Invoice 7", "body": "hello"}


@pytest.fixture(autouse=True)
def no_sign_in_in_the_folder(tmp_path):
    """When a test's processes have ended, its data folder holds no sign-in
    file: no process here had one to read, and none made one."""
    yield
    data = tmp_path / "data"
    names = set(os.listdir(data)) if data.exists() else set()
    assert names & (SIGN_IN_FILES | {EPOCH_NAME}) == set()


def _server_process(data_dir, posts, name, arguments, hold, start, at_google, waiting,
                    release, result, confirmed=True):
    """One Gmail server process: in service on `data_dir`, it calls the served
    send_message with `arguments` once `start` is set, and sends the tool's
    result, or `{"error": <the text the agent reads>}`. An exception ends the
    process with its traceback and a non-zero exit code instead.

    `at_google` is set when its send reaches Google, whose answer is held
    until `release` when `hold`. Unless `confirmed`, Google's answer then
    does not confirm the send. `waiting` is set when the process is refused
    a lock file in send-ids/, which is how it waits for a request_id's lock.
    """
    os.environ["CLAUDE_PLUGIN_DATA"] = data_dir
    import asyncio
    import fcntl

    import anyio

    from mcp.server.mcpserver.exceptions import ToolError

    import sent_log
    import server
    from casa_google_signin import GoogleWriteUnconfirmed

    class Google:
        async def call(self, tool, arguments, confirm=None):
            fd = os.open(posts, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, f"{name} {tool}\n".encode())
            finally:
                os.close(fd)
            at_google.set()
            while hold and not release.is_set():
                await anyio.sleep(0.01)
            if not confirmed:
                raise GoogleWriteUnconfirmed("Google's answer did not say")
            return {"id": f"sent-by-{name}"}

    def a_request_lock(fd) -> bool:
        directory = os.path.join(data_dir, "send-ids")
        try:
            names = os.listdir(directory)
        except FileNotFoundError:
            return False
        held = os.fstat(fd)
        return any(os.path.samestat(held, os.stat(os.path.join(directory, n)))
                   for n in names)

    class Fcntl:
        """The fcntl module, reporting a refused try for a request_id's lock."""

        def __getattr__(self, attribute):
            return getattr(fcntl, attribute)

        def flock(self, fd, operation):
            try:
                return fcntl.flock(fd, operation)
            except BlockingIOError:
                if a_request_lock(fd):
                    waiting.set()
                raise

    sent_log.fcntl = Fcntl()
    server._signin.require = lambda: None      # in service; the sign-in is not the subject
    server._log = sent_log.SentLog(os.path.join(data_dir, "sent_log.json"))
    server._google = Google()
    if not start.wait(_WAIT):
        raise SystemExit(2)
    try:
        out = asyncio.run(server.mcp.call_tool("send_message", arguments))
    except ToolError as exc:
        result.send({"error": str(exc)})
    else:
        result.send(json.loads(out.content[0].text))


class _Server:
    """A server process, the events it reports through, and its result."""

    def __init__(self, tmp_path, name, arguments, release, hold=True, confirmed=True):
        self.start, self.at_google, self.waiting = (_SPAWN.Event() for _ in range(3))
        self._result, sender = _SPAWN.Pipe(duplex=False)
        self.child = _SPAWN.Process(target=_server_process, args=(
            str(tmp_path / "data"), str(tmp_path / "posts"), name, arguments, hold,
            self.start, self.at_google, self.waiting, release, sender, confirmed))

    def answered(self) -> bool:
        return self._result.poll(0)

    def answer(self) -> dict:
        deadline = time.monotonic() + _WAIT
        while not self._result.poll(0.05):
            assert self.child.is_alive() or self._result.poll(0), (
                f"the server process exited with {self.child.exitcode}")
            assert time.monotonic() < deadline, "the send never returned"
        return self._result.recv()


def _posts(tmp_path) -> list[str]:
    """Every send that reached Google, as `<process> <tool>`, in order."""
    try:
        return (tmp_path / "posts").read_text().splitlines()
    except FileNotFoundError:
        return []


def _one_request_id_from_two_processes(tmp_path, arguments, confirmed=True):
    """Two processes send `arguments` (one request_id). The first one's
    answer from Google is held until the second is seen waiting for the
    request_id's lock, or, were there no such lock, until the second has sent
    too; unless `confirmed`, that answer does not confirm the send. Returns
    both results and whether the second was seen waiting."""
    release = _SPAWN.Event()
    first = _Server(tmp_path, "first", arguments, release, confirmed=confirmed)
    second = _Server(tmp_path, "second", arguments, release)
    try:
        first.child.start()
        second.child.start()
        first.start.set()
        _wait_for(first.at_google, first.child)
        second.start.set()
        deadline = time.monotonic() + _WAIT
        while not (second.waiting.is_set() or second.at_google.is_set()):
            assert second.child.is_alive(), (
                f"the second process exited with {second.child.exitcode}")
            assert time.monotonic() < deadline, "the second send got nowhere"
            time.sleep(0.01)
        assert not first.answered(), "the first send was not held at Google"
        release.set()
        outs = [first.answer(), second.answer()]
        for server in (first, second):
            server.child.join(_WAIT)
            assert server.child.exitcode == 0
    finally:
        release.set()
        _end(first.child, second.child)
    return outs, second.waiting.is_set()


def test_two_processes_send_one_request_id_once(tmp_path):
    """#29: both processes used to pass the duplicate check before either
    wrote its receipt, and both sent. The second now waits for the first on
    the request_id's lock file, then finds the first one's receipt."""
    outs, waited = _one_request_id_from_two_processes(tmp_path, SEND | {"request_id": "r-1"})
    assert _posts(tmp_path) == ["first send_message"]
    assert outs == [{"message_id": "sent-by-first", "already_sent": False},
                    {"message_id": "sent-by-first", "already_sent": True}]
    assert waited


def test_two_processes_one_request_id_the_first_unconfirmed(tmp_path):
    """#40: the first send comes back unconfirmed while the second waits for
    the request_id's lock. 0.20.0 recorded nothing for it, so the second
    process sent the email again. Now it finds the pending receipt and is
    refused."""
    outs, waited = _one_request_id_from_two_processes(
        tmp_path, SEND | {"request_id": "r-1"}, confirmed=False)
    assert _posts(tmp_path) == ["first send_message"]
    assert outs[0]["status"] == "sent_unconfirmed"
    assert outs[1] == {"error": "Error executing tool send_message: " + ("Not sent: an earlier send with this request_id may have gone "
                       "out, or may still arrive; check Sent again after a few "
                       "minutes, and send what is still missing with a new "
                       "request_id.")}
    assert waited
    import sent_log
    log = json.loads((tmp_path / "data" / "sent_log.json").read_text())
    assert [r.get("pending") for r in sent_log._receipts(log["r-1"])] == [True]


def test_two_processes_with_different_request_ids_do_not_wait(tmp_path):
    """A request_id's lock is its own file: a send held at Google delays
    retries of its own request_id and no other send."""
    release = _SPAWN.Event()
    first = _Server(tmp_path, "first", SEND | {"request_id": "r-1"}, release)
    second = _Server(tmp_path, "second", SEND | {"request_id": "r-2"}, release, hold=False)
    try:
        first.child.start()
        second.child.start()
        first.start.set()
        _wait_for(first.at_google, first.child)
        second.start.set()
        deadline = time.monotonic() + _WAIT
        while not second.answered():
            assert not second.waiting.is_set(), "r-2 waited for r-1's lock"
            assert second.child.is_alive() or second.answered(), (
                f"the second process exited with {second.child.exitcode}")
            assert time.monotonic() < deadline, "the second send never returned"
            time.sleep(0.01)
        assert not first.answered(), "the first send was not held at Google"
        release.set()
        outs = [first.answer(), second.answer()]
        for server in (first, second):
            server.child.join(_WAIT)
            assert server.child.exitcode == 0
    finally:
        release.set()
        _end(first.child, second.child)
    assert _posts(tmp_path) == ["first send_message", "second send_message"]
    assert outs == [{"message_id": "sent-by-first", "already_sent": False},
                    {"message_id": "sent-by-second", "already_sent": False}]


def test_a_request_lock_deleted_by_the_cleanup_is_made_again_and_still_holds(tmp_path):
    """The daily cleanup deletes the lock file an earlier send left. The
    next two sends with that request_id make it again and meet on it."""
    import anyio
    import sent_log
    path = str(tmp_path / "data" / "sent_log.json")
    lock_files = tmp_path / "data" / sent_log.SEND_IDS_DIR

    async def an_earlier_send():
        async with sent_log.sending(path), sent_log.request_lock(path, "r-1"):
            pass

    anyio.run(an_earlier_send)
    [name] = os.listdir(lock_files)
    log = sent_log.SentLog.__new__(sent_log.SentLog)       # no cleanup timer thread
    log._path, log._data = path, {}
    log.cleanup()
    assert os.listdir(lock_files) == []
    outs, waited = _one_request_id_from_two_processes(tmp_path, SEND | {"request_id": "r-1"})
    assert os.listdir(lock_files) == [name]
    assert _posts(tmp_path) == ["first send_message"]
    assert outs == [{"message_id": "sent-by-first", "already_sent": False},
                    {"message_id": "sent-by-first", "already_sent": True}]
    assert waited
