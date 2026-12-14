"""An erase in another session that meets work already under way (#35, #34).

Six tools take mail content out of Gmail: send_message, reply and forward
send it, save_attachment writes it under the data folder,
download_attachment publishes it in Casa's hand-off folder and
send_attachment_to_chat hands it to Casa for the chat. Each checks the
sign-in when it is called, and does its work a moment later. Another
session's erase can complete in that moment: the work may be waiting for
the sends lock (a sweep of the request lock files holds it exclusively for
an instant), and an erase that asks then is served first.

So each of the six holds the sends lock, shared, while it works, and checks
the sign-in a second time once it has the lock. An erase tries that lock
once, and raises the erase count only when it got it. Either the tool has
the lock when the erase asks, and nothing is erased; or the erase finished
before the tool got the lock, and the second check refuses the tool:
nothing is sent, saved or handed over after "erase everything" answered
complete. A data-only erase keeps the sign-in, so work that follows it is
allowed and goes on.

Two sessions share one data folder here: the server's, and another one
that erases. The erase is always run to its end at a stated place: right
after the tool's first sign-in check returned, while the tool is held at a
step of its work, or while it waits for the sends lock. Google's Gmail MCP
server is a stand-in on this machine, the Gmail API a recorder, Casa's two
folders are temporary ones.
"""
import asyncio
import fcntl
import json
import os
import threading
import time
from contextlib import ExitStack

import anyio
import pytest
from pydantic import BaseModel

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import InputRequiredResult

import attachments
import casa_handoff
import sent_log
import server
from casa_google_signin.testing import EPOCH_NAME, LOCK_NAME, SIGN_IN_FILES
from helpers import OP, FakeGoogleMcp, Wire, choice, prompt, serve
from signin_config import CONFIG

T = CONFIG.texts
WAIT = 30.0
JO = "jo@example.org"
PDF = b"%PDF-1.7 an invoice"
# What an erase answers when the sends lock is held: this sentence, not the
# one for a sign-in step in another session.
BUSY = {"erasure": "incomplete",
        "report": T.erase_outer_busy.format(reason=CONFIG.erase.outer_busy_text)}

# Each call under test, by the tool it calls. The alias send goes out by the
# Gmail API, every other send by Google's Gmail MCP server.
CASES = {
    "send_message": "send_message",
    "send_message from an alias": "send_message",
    "reply": "reply",
    "forward": "forward",
    "save_attachment": "save_attachment",
    "download_attachment": "download_attachment",
    "send_attachment_to_chat": "send_attachment_to_chat",
}
SENDS = [case for case, tool in CASES.items() if tool in ("send_message", "reply", "forward")]

# Nothing went out by any of the ways a tool has (see `_Gmail.went_out`).
NOTHING = {
    "sent by Google": [],
    "calls of Google's server": 0,
    "sent by the Gmail API": 0,
    "fetched from Gmail": 0,
    "saved": [],
    "published for Casa": [],
    "in Casa's outbox": 0,
    "handed to Casa": [],
    "receipts": [],
}
NO_LOCK = {"the sends lock": False, "request lock files": [],
           "this process's request locks": []}


def _done(case: str) -> dict:
    """What `went_out` shows once the call of `case` has done its work,
    once."""
    tool = CASES[case]
    if case == "send_message from an alias":
        return NOTHING | {"sent by the Gmail API": 1, "receipts": ["r-1"]}
    if case in SENDS:
        # Two calls: Google asks before it sends, and is answered.
        return NOTHING | {"sent by Google": [tool], "calls of Google's server": 2,
                          "receipts": ["r-1"]}
    if tool == "save_attachment":
        return NOTHING | {"saved": ["tax/invoice.pdf"]}
    if tool == "download_attachment":
        return NOTHING | {"fetched from Gmail": 1, "published for Casa": ["invoice.pdf"]}
    return NOTHING | {"fetched from Gmail": 1, "in Casa's outbox": 1,
                      "handed to Casa": ["invoice.pdf"]}


# ── Google's Gmail MCP server, for the three tools that send ────────────────

class _Sent(BaseModel):
    id: str
    threadId: str


def _google_that_sends(fake) -> MCPServer:
    """Each tool asks before it sends, as Google does; a send it was allowed
    is listed in `fake.sent`. `fake.at_the_send`, when set, runs just before
    that, so a test can hold a send at Google."""
    google = MCPServer("gmail-stand-in")

    def deliver(tool, ctx):
        answer = choice(ctx)
        if answer is None:
            return prompt("Send this email?", ["ALLOW_ONCE", "DENY_ONCE"])
        if answer != "ALLOW_ONCE":
            raise ToolError("Action canceled")
        if fake.at_the_send is not None:
            fake.at_the_send()
        fake.sent.append(tool)
        return _Sent(id=f"sent-{len(fake.sent)}", threadId="thr-1")

    @google.tool()
    def send_message(ctx: Context, to: list[str] | None = None, subject: str = "",
                     body: str = "") -> _Sent | InputRequiredResult:
        return deliver("send_message", ctx)

    @google.tool()
    def reply(messageId: str, ctx: Context, to: list[str] | None = None,
              body: str = "") -> _Sent | InputRequiredResult:
        return deliver("reply", ctx)

    @google.tool()
    def forward(messageId: str, ctx: Context, to: list[str] | None = None,
                forwardText: str = "",
                attachments: list[dict] | None = None) -> _Sent | InputRequiredResult:
        return deliver("forward", ctx)

    return google


@pytest.fixture(scope="module")
def _google_server():
    fake = FakeGoogleMcp()
    app = _google_that_sends(fake).streamable_http_app(json_response=True,
                                                       stateless_http=True)
    running, thread, url = serve(Wire(app, fake))
    yield fake, url
    running.should_exit = True
    thread.join(5)


@pytest.fixture
def google(_google_server):
    fake, url = _google_server
    fake.reset()
    fake.url = url
    fake.at_the_send = None
    return fake


# ── The server's session, the session that erases, and every way out ────────

def _files_under(folder) -> list:
    return sorted(p for p in folder.rglob("*") if p.is_file()) if folder.is_dir() else []


def _refusal(tool: str, error: ToolError) -> str:
    """The sentence a refused call of `tool` ends with, after the words the
    SDK puts in front of every tool error."""
    front = f"Error executing tool {tool}: "
    assert str(error).startswith(front), error
    return str(error)[len(front):]


def _outcome(tool: str, arguments: dict) -> tuple:
    """One call of a served tool, as Casa makes it: ("served", its result)
    or ("refused", the sentence the agent reads)."""
    try:
        result = asyncio.run(server.mcp.call_tool(tool, arguments))
    except ToolError as exc:
        return "refused", _refusal(tool, exc)
    assert not result.is_error, result
    return "served", json.loads(result.content[0].text)


class _Held:
    """One step of a tool, held open: `reached` is set when the tool gets
    there, and the step runs once `go_on` is set."""

    def __init__(self):
        self.reached, self.go_on = threading.Event(), threading.Event()

    def before(self, step):
        def held(*args, **kwargs):
            self.reached.set()
            assert self.go_on.wait(WAIT)
            return step(*args, **kwargs)
        return held


class _Gmail:
    """The server as one session on the data folder, with a stored sign-in,
    and every place a tool can take mail content to: Google's Gmail MCP
    server and the Gmail API (the sends), `saved/` in the data folder,
    Casa's hand-off folder, and Casa's outbox with the broker that is handed
    a file for the chat. One attachment is on a message at Gmail, and one
    file from another plugin lies in the hand-off folder, to attach or to
    save."""

    def __init__(self, server_world, google, monkeypatch, tmp_path):
        self.server_world, self.world, self.google = server_world, server_world.world, google
        self.data = self.world.dir
        self.log_path = str(self.data / "sent_log.json")
        self.rest = server_world.rest
        self._monkeypatch = monkeypatch
        server_world.use(google)
        self.world.active("rt-1")
        self.eraser = None

        self.handoff = tmp_path / "handoff"
        self.handoff.mkdir(mode=0o770)
        monkeypatch.setenv(casa_handoff.HANDOFF_ENV, str(self.handoff))
        self.source = casa_handoff.publish("scanner", "scan.pdf", data=PDF)["path"]
        self.outbox = tmp_path / "outbox"
        self.outbox.mkdir()
        monkeypatch.setenv(server.OUTBOX_ENV, str(self.outbox))
        self.deposits = []
        monkeypatch.setattr(server, "_deposit_file", self._deposit)

        self.rest.find_attachment.return_value = {
            "attachment_id": "0", "filename": "invoice.pdf", "mime_type": "application/pdf",
            "size_bytes": len(PDF), "gmail_attachment_id": "g-1"}
        self.rest.get_attachment_data.return_value = PDF
        self.rest.send_email.return_value = {"id": "rest-1"}

    def _deposit(self, slot, path, *, kind, caption, filename):
        self.deposits.append(filename)
        return "casa-cap-%032x" % len(self.deposits)

    def in_service(self) -> "_Gmail":
        """The server's session comes into service, as after a first call,
        and a second session starts on the same data folder: the one that
        erases."""
        server._signin.require()
        assert self.server_world.auth.in_service
        self.eraser = self.server_world.other_process()
        return self

    # ── The calls ────────────────────────────────────────────────────────────

    def arguments(self, case: str) -> dict:
        return {
            "send_message": {"to": [JO], "subject": "Hello", "body": "plain",
                             "request_id": "r-1"},
            "send_message from an alias": {"to": [JO], "subject": "Hello", "body": "plain",
                                           "request_id": "r-1", "from_address": OP},
            "reply": {"messageId": "msg-1", "to": [JO], "body": "plain", "request_id": "r-1"},
            # With a file from the hand-off folder attached: that folder is
            # Casa's, so the file is still there after any erase.
            "forward": {"messageId": "msg-1", "to": [JO], "forwardText": "fyi",
                        "attachment_paths": [self.source], "request_id": "r-1"},
            "save_attachment": {"cached_path": self.source, "destination": "tax/invoice.pdf"},
            "download_attachment": {"message_id": "msg-1", "attachment_id": "0"},
            "send_attachment_to_chat": {"message_id": "msg-1", "attachment_id": "0"},
        }[case]

    def outcome(self, case: str) -> tuple:
        return _outcome(CASES[case], self.arguments(case))

    def erase(self, keep_sign_in: bool = False) -> dict:
        """One of the two erases, run to its end by the other session."""
        return self.world.erase(keep_sign_in=keep_sign_in, auth=self.eraser)

    def after_the_first_check(self, step) -> list:
        """From now on, `step` runs once: when a tool's first sign-in check
        has returned, before the tool does anything else. Returns the list
        that holds what `step` returned, once it ran."""
        real, ran = server._signin.require, []

        def require():
            real()
            if not ran:
                ran.append(None)
                ran[0] = step()
        self._monkeypatch.setattr(server._signin, "require", require)
        return ran

    def sign_in_again(self, token: str = "rt-2") -> None:
        """A new sign-in by the server's session, as the user makes one
        after an erase: setup hands over a link, the user follows it, and
        collect finishes."""
        server.setup_gmail()
        self.world.user_signs_in(token)
        assert json.loads(server.gmail_auth_collect())["promoted"]

    def hold(self, at: str) -> _Held:
        """The next call is held at one step of its work until `go_on`."""
        held, patch = _Held(), self._monkeypatch.setattr
        if at == "Google's send":
            patch(self.google, "at_the_send", held.before(lambda: None))
        elif at == "the Gmail API's send":
            self.rest.send_email.side_effect = held.before(lambda *a, **k: {"id": "rest-1"})
        elif at == "the write of its file":
            def open_held(file, mode="r", *args, **kwargs):
                opened = held.before(open) if "w" in mode else open
                return opened(file, mode, *args, **kwargs)
            patch(attachments, "open", open_held, raising=False)
        elif at == "the fetch from Gmail":
            self.rest.get_attachment_data.side_effect = held.before(lambda *a, **k: PDF)
        elif at == "the publication":
            patch(casa_handoff, "publish", held.before(casa_handoff.publish))
        elif at == "the hand-over to Casa":
            patch(server, "_deposit_file", held.before(self._deposit))
        else:
            raise ValueError(at)
        return held

    # ── What is where ────────────────────────────────────────────────────────

    def went_out(self) -> dict:
        """Where mail content went, by every way out a tool has."""
        log = self.data / "sent_log.json"
        saved = self.data / "saved"
        return {
            "sent by Google": list(self.google.sent),
            "calls of Google's server": len(self.google.calls()),
            "sent by the Gmail API": (self.rest.send_email.call_count
                                      + self.rest.reply_to_message.call_count),
            "fetched from Gmail": self.rest.get_attachment_data.call_count,
            "saved": [p.relative_to(saved).as_posix() for p in _files_under(saved)],
            "published for Casa": [p.name for p in _files_under(self.handoff / "gmail")],
            "in Casa's outbox": len(os.listdir(self.outbox)),
            "handed to Casa": list(self.deposits),
            "receipts": sorted(json.loads(log.read_text())) if log.exists() else [],
        }

    def on_disk(self) -> dict:
        """Everything in the data folder, folders included (None) and files
        with their bytes, besides the three lock files and the erase
        count, which no erase deletes."""
        kept = {LOCK_NAME, sent_log.LOCK_NAME, sent_log.SENDS_LOCK_NAME, EPOCH_NAME}
        return {p.relative_to(self.data).as_posix(): p.read_bytes() if p.is_file() else None
                for p in sorted(self.data.rglob("*")) if p.name not in kept}

    def locks_held(self) -> dict:
        """Which of the locks a tool takes are held right now, by anyone."""
        with sent_log.no_send_running(self.log_path) as free:
            sends = not free
        held = []
        folder = self.data / sent_log.SEND_IDS_DIR
        for path in sorted(folder.iterdir()) if folder.is_dir() else []:
            fd = os.open(path, os.O_RDWR)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                held.append(path.name)
            finally:
                os.close(fd)
        return {"the sends lock": sends, "request lock files": held,
                "this process's request locks": sorted(server._send_locks)}


@pytest.fixture
def new_process(server_world, google, monkeypatch, tmp_path):
    """The server just started, on a data folder with a stored sign-in:
    nothing is in service yet."""
    return _Gmail(server_world, google, monkeypatch, tmp_path)


@pytest.fixture
def gmail(new_process):
    """The server in service, and a second session on its data folder."""
    return new_process.in_service()


def _complete(erased: dict) -> bool:
    assert erased["erasure"] == "complete", erased["report"]
    return True


# ── An erase between the sign-in check and the work ─────────────────────────

@pytest.mark.parametrize("case", CASES)
def test_a_full_erase_after_the_sign_in_check_refuses_the_work(gmail, case):
    """The tool passed its sign-in check; then another session erased
    everything, and reported it complete. The tool is refused as not
    connected. Nothing is sent, fetched, saved, published or handed to Casa,
    no receipt is written, and the data folder stays as the erase left it:
    the refused tool makes nothing in it, not even the folder of request
    lock files."""
    erased = gmail.after_the_first_check(gmail.erase)

    outcome = gmail.outcome(case)

    assert erased and _complete(erased[0])
    assert outcome == ("refused", T.require_not_connected)
    assert gmail.went_out() == NOTHING
    assert not (gmail.data / sent_log.SEND_IDS_DIR).exists(), (
        "the refused tool made the folder of request lock files again")
    assert gmail.on_disk() == {}
    assert not gmail.server_world.auth.in_service


@pytest.mark.parametrize("case", CASES)
def test_a_data_only_erase_after_the_sign_in_check_lets_the_work_go_on(gmail, case):
    """A data-only erase keeps the sign-in, so work that follows it is
    allowed: the tool does its work, and a send's receipt is the only one
    in the new sent log."""
    server._log.record("r-0", "m-0", [JO], "Earlier")
    assert gmail.went_out()["receipts"] == ["r-0"]
    erased = gmail.after_the_first_check(lambda: gmail.erase(keep_sign_in=True))

    outcome = gmail.outcome(case)

    assert erased and _complete(erased[0])
    assert outcome[0] == "served", outcome
    assert gmail.went_out() == _done(case)
    assert gmail.server_world.auth.in_service
    assert gmail.locks_held() == NO_LOCK


@pytest.mark.parametrize("case", CASES)
def test_each_tool_checks_the_sign_in_before_the_sends_lock_and_again_under_it(
        gmail, monkeypatch, case):
    """Twice in every call. The first check holds nothing, so a sign-in
    that has to be brought into service first is, as before. The second runs
    under the sends lock and before the request locks: a send that is
    refused there has opened no request lock file."""
    seen = []
    real = server._signin.require

    def require():
        seen.append(gmail.locks_held() | {
            "the folder of request lock files":
                (gmail.data / sent_log.SEND_IDS_DIR).exists()})
        real()
    monkeypatch.setattr(server._signin, "require", require)

    assert gmail.outcome(case)[0] == "served"

    nothing = NO_LOCK | {"the folder of request lock files": False}
    assert seen == [nothing, nothing | {"the sends lock": True}]


@pytest.mark.parametrize("case", CASES)
def test_the_first_call_of_a_new_process_is_served(new_process, case):
    """The first check brings the stored sign-in into service, holding
    nothing; the second, under the sends lock, finds it there."""
    assert not new_process.server_world.auth.in_service

    outcome = new_process.outcome(case)

    assert outcome[0] == "served", outcome
    assert new_process.went_out() == _done(case)
    assert new_process.locks_held() == NO_LOCK


# ── An erase while the work holds the sends lock ────────────────────────────

HELD_AT = [
    ("send_message", "Google's send"),
    ("send_message from an alias", "the Gmail API's send"),
    ("reply", "Google's send"),
    ("forward", "Google's send"),
    ("save_attachment", "the write of its file"),
    ("download_attachment", "the fetch from Gmail"),
    ("download_attachment", "the publication"),
    ("send_attachment_to_chat", "the fetch from Gmail"),
    ("send_attachment_to_chat", "the hand-over to Casa"),
]


@pytest.mark.parametrize("case, at", HELD_AT, ids=[f"{case} at {at}" for case, at in HELD_AT])
def test_work_under_way_holds_off_both_erases(gmail, case, at):
    """The tool is at a step of its work. Both erases, asked by the other
    session, answer that nothing was erased because Gmail is busy with that
    work: the erase count and every file are as they were. The tool then
    finishes, and the erases, asked again, complete."""
    held = gmail.hold(at)
    outcome, answers = [], []
    worker = threading.Thread(target=lambda: outcome.append(gmail.outcome(case)), daemon=True)
    worker.start()
    try:
        assert held.reached.wait(WAIT), f"the tool never reached {at}"
        before = gmail.on_disk(), gmail.world.store.epoch()
        answers.append(gmail.erase(keep_sign_in=True))
        answers.append(gmail.erase())
        after = gmail.on_disk(), gmail.world.store.epoch()
    finally:
        held.go_on.set()
        worker.join(WAIT)
    assert not worker.is_alive()

    assert answers == [BUSY, BUSY]
    assert after == before
    assert outcome[0][0] == "served", outcome
    assert gmail.went_out() == _done(case)
    assert _complete(gmail.erase(keep_sign_in=True))
    assert set(gmail.on_disk()) <= SIGN_IN_FILES
    assert _complete(gmail.erase())
    assert gmail.on_disk() == {}


# ── An erase that is served before work waiting for the sends lock ──────────

class _Queue:
    """`fcntl` as the sent log's locks see it, with the wait for the sends
    lock held open: `waiting` is set when a tool starts to wait for the lock
    (a send, after its first try was refused), and it asks the kernel only
    once `go_on` is set. A test can so let another session take the lock
    first, as the kernel may."""

    def __init__(self):
        self.waiting, self.go_on = threading.Event(), threading.Event()

    def __getattr__(self, name):
        return getattr(fcntl, name)

    def flock(self, fd, operation):
        if operation == fcntl.LOCK_SH:          # waited for; a try carries LOCK_NB
            self.waiting.set()
            assert self.go_on.wait(WAIT)
        return fcntl.flock(fd, operation)


@pytest.fixture
def queue(monkeypatch):
    held = _Queue()
    monkeypatch.setattr(sent_log, "fcntl", held)
    yield held
    held.go_on.set()


@pytest.mark.parametrize("case", CASES)
def test_work_waiting_for_the_sends_lock_is_refused_once_a_full_erase_was_served_first(
        gmail, queue, case):
    """The sends lock is held exclusively, as a sweep of the request lock
    files holds it. The tool passes its sign-in check and waits for the
    lock. The lock is let go, and the other session's full erase gets it
    before the tool does: it completes. The tool, served next, is refused:
    nothing goes out."""
    outcome = []
    worker = threading.Thread(target=lambda: outcome.append(gmail.outcome(case)), daemon=True)
    erased = None
    try:
        with sent_log.no_send_running(gmail.log_path) as free:
            assert free
            worker.start()
            deadline = time.monotonic() + WAIT
            while (not queue.waiting.wait(0.01) and worker.is_alive()
                   and time.monotonic() < deadline):
                pass
            waited = queue.waiting.is_set()
            assert gmail.went_out() == NOTHING, (
                "the tool worked while the sends lock was held exclusively")
        if waited:
            erased = gmail.erase()
    finally:
        queue.go_on.set()
        worker.join(WAIT)
    assert not worker.is_alive()

    assert waited, f"the tool did not wait for the sends lock: {outcome}"
    assert _complete(erased)
    assert outcome == [("refused", T.require_not_connected)]
    assert gmail.went_out() == NOTHING
    assert gmail.on_disk() == {}
    assert gmail.locks_held() == NO_LOCK


# ── A refusal under the sends lock ──────────────────────────────────────────

@pytest.mark.parametrize("case", CASES)
def test_refused_work_holds_no_lock_and_is_served_after_a_new_sign_in(gmail, case):
    """The second check's refusal lets go of the sends lock and leaves no
    request lock behind, so the next erase is not held off and the next send
    with the same request_id does not wait. After a new sign-in the same
    call is served, and sends once."""
    gmail.after_the_first_check(gmail.erase)
    assert gmail.outcome(case) == ("refused", T.require_not_connected)

    assert gmail.locks_held() == NO_LOCK
    assert _complete(gmail.erase())

    gmail.sign_in_again()
    outcome = gmail.outcome(case)
    assert outcome[0] == "served", outcome
    assert gmail.went_out() == _done(case)
    assert gmail.locks_held() == NO_LOCK
    if case in SENDS:
        assert gmail.outcome(case)[1]["already_sent"] is True
        assert gmail.went_out() == _done(case)


def _another_accounts_sign_in(gmail, opened) -> str:
    """Another session, configured for another address, stores its
    sign-in."""
    gmail.server_world.other_process(address=JO)
    gmail.world.active("rt-jo")
    return T.other_session_address.format(address=JO, configured=OP)


def _an_unreadable_erase_count(gmail, opened) -> str:
    """The erase count cannot be read, for as long as `opened` is open."""
    opened.enter_context(gmail.world.unreadable("epoch"))
    return T.read_fault


@pytest.mark.parametrize("meets", [_another_accounts_sign_in, _an_unreadable_erase_count],
                         ids=["another account's sign-in", "an unreadable erase count"])
@pytest.mark.parametrize("case", SENDS)
def test_a_refusal_under_the_sends_lock_reaches_the_caller_as_it_is(gmail, case, meets):
    """A send's second check runs where a cancellation cannot interrupt the
    send. Whatever it raises there ends the call with that sentence: it is
    neither swallowed nor turned into an answer about a send. Nothing is
    sent, and no lock stays held."""
    with ExitStack() as opened:
        said = gmail.after_the_first_check(lambda: meets(gmail, opened))
        outcome = gmail.outcome(case)

    assert said and outcome == ("refused", said[0])
    assert gmail.went_out() == NOTHING
    assert gmail.locks_held() == NO_LOCK


@pytest.mark.parametrize("case", SENDS)
def test_a_cancelled_send_that_a_full_erase_overtook_sends_nothing(gmail, queue, case):
    """Casa cancels a call while its send waits for the sends lock. The
    wait is not interrupted (a send, once begun, records what Google did),
    so the send is still there when the lock comes free. A full erase got
    the lock first: the send is refused like any other, and the call ends
    with that refusal, cancelled or not."""
    tool, arguments = CASES[case], gmail.arguments(case)
    ended, erased = [], []

    async def scenario():
        scope = anyio.CancelScope()

        async def call():
            with scope:
                try:
                    await server.mcp.call_tool(tool, arguments)
                    ended.append("served")
                except ToolError as exc:
                    ended.append(_refusal(tool, exc))

        async with anyio.create_task_group() as calls:
            with sent_log.no_send_running(gmail.log_path) as free:
                assert free
                calls.start_soon(call)
                deadline = time.monotonic() + WAIT
                while not queue.waiting.is_set() and not ended:
                    assert time.monotonic() < deadline, "the send never asked for the lock"
                    await anyio.sleep(0.01)
            if not ended:
                scope.cancel()
                await anyio.sleep(0.1)          # the call was told; its send still waits
                erased.append(gmail.erase())
            queue.go_on.set()

    anyio.run(scenario)

    assert queue.waiting.is_set(), f"the send did not wait for the sends lock: {ended}"
    assert erased and _complete(erased[0])
    assert ended == [T.require_not_connected]
    assert gmail.went_out() == NOTHING
    assert gmail.on_disk() == {}
    assert gmail.locks_held() == NO_LOCK


# ── What the erase says ─────────────────────────────────────────────────────

def test_the_erase_names_every_kind_of_work_that_holds_it_off():
    assert CONFIG.erase.outer_busy_text == (
        "Gmail is sending an email, or saving or handing over an attachment, right now")
    assert BUSY["report"].startswith(
        "Nothing was erased: Gmail is sending an email, or saving or handing over an "
        "attachment, right now; run the erase again in a moment.")
