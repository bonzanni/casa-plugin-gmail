"""An erase that meets a sign-in step in another session, while a send or an
attachment save starts in a third.

An erase must find two locks free: the sends lock (no send or save is
running) and the sign-in lock (no session is in the middle of a sign-in
step). It waits a few seconds for the second. While it waits it must hold
nothing a send needs: a send that passed the sign-in check before the erase
changed anything would otherwise queue behind the erase, and go out after
the erase reported complete, on the erased sign-in, writing its record into
the erased folder.

"complete" lets Casa remove the plugin, so every test asserts what is on
disk when the erase reports, not only the verdict.
"""
import asyncio
import json
import threading

import pytest

import casa_handoff
import sent_log
import server
from casa_google_signin import erasure
from casa_google_signin import locks
from casa_google_signin.testing import EPOCH_NAME, LOCK_NAME, collect_lock
from helpers import OP
from signin_config import CONFIG

T = CONFIG.texts
WAIT = 30.0
JO = "jo@example.org"
BUSY = {"erasure": "incomplete",
        "report": T.erase_outer_busy.format(reason=CONFIG.erase.outer_busy_text)}
SEND = {"to": [JO], "subject": "Hello", "body": "plain", "request_id": "r-1",
        "from_address": OP}


def _call(tool: str, arguments: dict) -> dict:
    """One call of a served tool, as Casa makes it."""
    result = asyncio.run(server.mcp.call_tool(tool, arguments))
    assert not result.is_error, result
    return json.loads(result.content[0].text)


def _files(data) -> list[str]:
    """What the data folder holds besides its lock files and the erase
    count."""
    kept = {LOCK_NAME, sent_log.LOCK_NAME, sent_log.SENDS_LOCK_NAME, EPOCH_NAME}
    return sorted(p.relative_to(data).as_posix() for p in data.rglob("*")
                  if p.is_file() and p.name not in kept
                  and sent_log.SEND_IDS_DIR not in p.relative_to(data).parts)


class _Work:
    """The send or the attachment save of the server's session, held open at
    the moment it is about to act (Gmail's send call, the save's look at its
    destination) until `go_on` is set."""

    def __init__(self, server_world, monkeypatch, tmp_path, tool):
        self.tool = tool
        self.acting, self.go_on = threading.Event(), threading.Event()
        self.on_disk_when_acting = None
        self.data = server_world.world.dir
        self._world, self._monkeypatch = server_world, monkeypatch
        if tool == "send_message":
            self.arguments = SEND
            server_world.rest.send_email.side_effect = self._act({"id": "m-1"})
        else:
            handoff = tmp_path / "handoff"
            handoff.mkdir(mode=0o770)
            monkeypatch.setenv(casa_handoff.HANDOFF_ENV, str(handoff))
            source = casa_handoff.publish("gmail", "invoice.pdf", data=b"%PDF")["path"]
            self.arguments = {"cached_path": source, "destination": "tax/invoice.pdf"}
            self._hooked = False

    def _act(self, answer):
        def act(*args, **kwargs):
            self.acting.set()
            assert self.go_on.wait(WAIT)
            return answer
        return act

    def hook_the_save(self):
        """Once the server is in service (its attachment store is built
        then): the save stops at its look at the destination."""
        if self.tool == "send_message" or self._hooked:
            return
        validate = server._att.validate_save_destination

        def validate_held(destination):
            self.acting.set()
            assert self.go_on.wait(WAIT)
            return validate(destination)
        self._monkeypatch.setattr(server._att, "validate_save_destination", validate_held)
        self._hooked = True

    def run(self) -> dict:
        return _call(self.tool, self.arguments)

    def left_behind(self) -> list[str]:
        return ["sent_log.json"] if self.tool == "send_message" else ["saved/tax/invoice.pdf"]


@pytest.fixture
def asked_for_the_lock(monkeypatch):
    """Set when an erase asks for the sign-in lock."""
    asked = threading.Event()
    real = erasure.collect_lock

    def asking(*args, **kwargs):
        asked.set()
        return real(*args, **kwargs)
    monkeypatch.setattr(erasure, "collect_lock", asking)
    return asked


@pytest.mark.parametrize("keep_sign_in", [False, True], ids=["everything", "data only"])
@pytest.mark.parametrize("tool", ["send_message", "save_attachment"])
def test_an_erase_waiting_for_a_sign_in_step_does_not_hold_up_a_send_or_a_save(
        server_world, monkeypatch, tmp_path, asked_for_the_lock, tool, keep_sign_in):
    """Three sessions. One is in the middle of a sign-in step. A second runs
    an erase, which waits for that step. The third, in service, starts a
    send (or an attachment save) meanwhile. The send goes ahead; the erase,
    once the step has ended, finds the send running, erases nothing and says
    so. Run again afterwards, it completes."""
    world = server_world.world
    server_world.warm()
    work = _Work(server_world, monkeypatch, tmp_path, tool)
    work.hook_the_save()
    eraser_session = server_world.other_process()
    erased, done = {}, {}
    eraser = threading.Thread(
        target=lambda: erased.update(world.erase(keep_sign_in=keep_sign_in,
                                                 auth=eraser_session)), daemon=True)
    worker = threading.Thread(target=lambda: done.update(work.run()), daemon=True)
    try:
        with collect_lock(world.dir) as held:          # the sign-in step, somewhere
            assert held
            eraser.start()
            assert asked_for_the_lock.wait(WAIT)
            worker.start()
            reached = work.acting.wait(1.0)
        eraser.join(WAIT)
        on_disk_at_the_report = _files(world.dir)
    finally:
        work.go_on.set()
        eraser.join(WAIT)
        worker.join(WAIT)
    assert not eraser.is_alive() and not worker.is_alive()
    assert reached, "the send or save waited behind an erase that had erased nothing yet"
    assert erased == BUSY
    assert done
    assert set(work.left_behind()) <= set(_files(world.dir))
    assert on_disk_at_the_report        # nothing was erased: the sign-in is still there
    again = world.erase(keep_sign_in=keep_sign_in, auth=eraser_session)
    assert again["erasure"] == "complete", again["report"]
    assert _files(world.dir) == (["oauth_token.json"] if keep_sign_in else [])


@pytest.mark.parametrize("keep_sign_in", [False, True], ids=["everything", "data only"])
@pytest.mark.parametrize("tool", ["send_message", "save_attachment"])
def test_an_erase_that_waited_for_the_senders_own_sign_in_step_does_not_complete_before_its_send(
        server_world, monkeypatch, tmp_path, asked_for_the_lock, tool, keep_sign_in):
    """Two sessions. The first call of one is a send (or an attachment
    save): it brings its stored sign-in into service, holding the sign-in
    lock while Google answers. Another session's erase starts in that
    moment and waits for the lock. The send passed the sign-in check before
    the erase changed anything, so it goes ahead, and the erase reports
    incomplete: never complete first and the send after it."""
    world = server_world.world
    world.active("rt-1")
    # The erase looks at the sign-in lock again only after the sender has
    # long reached its own lock.
    monkeypatch.setattr(locks, "_POLL_S", 0.3)
    work = _Work(server_world, monkeypatch, tmp_path, tool)
    eraser_session = server_world.other_process()
    erased, done, seen = {}, {}, {}

    def erase():
        erased.update(world.erase(keep_sign_in=keep_sign_in, auth=eraser_session))
        seen["on disk at the erase's report"] = _files(world.dir)
        seen["the send or save had acted by then"] = work.acting.is_set()
    eraser = threading.Thread(target=erase, daemon=True)

    def the_erase_starts():
        eraser.start()
        assert asked_for_the_lock.wait(WAIT)

    def run():
        with world.interleave("refresh", the_erase_starts):
            # In service from here on (the block is left only once the call
            # returns, so the save is hooked from the activation itself).
            done.update(work.run())

    if tool == "save_attachment":
        rebuild = server._rebuild_runtime

        def rebuild_then_hook():
            rebuild()
            work.hook_the_save()
        monkeypatch.setattr(server_world.auth, "on_activate", rebuild_then_hook, raising=False)
    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    try:
        work.acting.wait(WAIT)
        eraser.join(WAIT)
    finally:
        work.go_on.set()
        eraser.join(WAIT)
        worker.join(WAIT)
    assert not eraser.is_alive() and not worker.is_alive()
    assert done
    # Never "complete" with a send still to come.
    assert not (erased["erasure"] == "complete" and set(work.left_behind()) & set(_files(world.dir))), (
        f"the erase reported complete, then the {tool} wrote {work.left_behind()}")
    assert erased == BUSY
    assert seen["the send or save had acted by then"]
