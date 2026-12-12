"""Four defects of the plugin's own sign-in code, each shown at the tools.
All four were present through 0.18.2; 0.19.0 ends them by moving the sign-in
to the shared library (casa-google-signin).

1. A session still running on a replaced OAuth client deleted the sign-in
   the new client had made.
2. A full erase that could not delete a sign-in file left a sign-in the next
   session used again.
3. A completed sign-in that Google could not verify stayed waiting for ever,
   and setup made no new link while it did.
4. When Google asked for a confirmation the call could not give, the error
   did not say that nothing had been done.

Every test goes through what both the old and the new sign-in code have: the
plugin's settings in the environment, its data directory, a `server` module
imported afresh for each session, and the served tools. Each sign-in is made
by the tools themselves (setup_gmail, the user's visit to Google, Casa's
redirect, gmail_auth_collect), so the code under test writes and reads its own
files. Nothing here reads a sign-in file except to see which token it holds.

What stands in for the outside:
- Google's account side (token endpoint, code exchange) and Casa's callback
  spool: the stand-ins of the shared sign-in library's test support.
- The Gmail REST client: `_Mailbox`, in place of `gmail_client.GmailClient`.
  It answers whose grant it was built with, as Google's getProfile does.
- Casa's deposit route: `_Broker`, on a Unix socket, as Casa serves it.
- Google's Gmail MCP server: `_GoogleAsksFirst`, which answers every tool
  call with a confirmation prompt, at the HTTP client the plugin opens.
"""
import asyncio
import errno
import http.server
import importlib
import json
import socketserver
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx2
import pytest
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ElicitRequest, ElicitRequestFormParams, InputRequiredResult

import gmail_client
from casa_google_signin.testing.fake_casa import FakeCasa, state_hash
from casa_google_signin.testing.fake_google_accounts import FakeGoogleAccounts

OPERATOR = "operator@example.com"
SCOPES = (
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.settings.basic",
)
SIGN_IN_FILE = "oauth_token.json"
STAGE_FILE = "oauth_token.staged.json"
BROKER_CLIENT = "0f" * 16


# ── Casa's deposit route ──────────────────────────────────────────────────

class _UnixServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True
    block_on_close = False


class _Broker:
    """Casa's deposit route on a Unix socket: takes every link handed over
    and answers with a reference of Casa's shape."""

    def __init__(self, path: str):
        self.links = []              # the URL of every link handed to Casa
        broker = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def address_string(self):          # a Unix peer has no host
                return "unix"

            def do_POST(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length).decode("utf-8"))
                broker.links.append(body["value"])
                answer = json.dumps(
                    {"reference": "casa-cap-%032x" % len(broker.links)}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(answer)))
                self.end_headers()
                self.wfile.write(answer)

        self._server = _UnixServer(path, Handler)
        threading.Thread(target=self._server.serve_forever,
                         kwargs={"poll_interval": 0.02}, daemon=True).start()

    def close(self):
        self._server.shutdown()
        self._server.server_close()


# ── Google's Gmail MCP server, asking first ───────────────────────────────

class _GoogleAsksFirst:
    """Google's Gmail MCP server when it wants a confirmation: every tool
    call is answered with a prompt that offers `choices`, and nothing is done.

    It answers inside the HTTP client the plugin opens for a call, so the
    plugin's own client code runs unchanged: the request it sends, the prompt
    it reads, and its decision whether this call may answer.
    """

    def __init__(self, monkeypatch, choices):
        self.calls = []             # the params of every tools/call received
        prompt = InputRequiredResult(
            input_requests={"approval_choice": ElicitRequest(params=ElicitRequestFormParams(
                message="Allow this?",
                requested_schema={
                    "type": "object",
                    "properties": {"approval_choice": {
                        "type": "string", "title": "Choice",
                        "enum": list(choices), "enumNames": list(choices)}},
                    "required": ["approval_choice"]}))},
            request_state="state-1").model_dump(by_alias=True, mode="json", exclude_none=True)

        async def answer(request):
            asked = json.loads(request.content)
            self.calls.append(asked.get("params") or {})
            return httpx2.Response(200, json={"jsonrpc": "2.0", "id": asked.get("id"),
                                              "result": prompt})

        class Client(httpx2.AsyncClient):
            def __init__(client, *args, **kwargs):
                super().__init__(*args, transport=httpx2.MockTransport(answer), **kwargs)

        monkeypatch.setattr(httpx2, "AsyncClient", Client)

    @property
    def answered(self) -> list:
        """Every call that came with an answer to the prompt."""
        return [call for call in self.calls if call.get("inputResponses")]


# ── The plugin's sessions ─────────────────────────────────────────────────

class _Session:
    """One server process of the plugin: a `server` module imported afresh
    under its own settings and started the way `__main__` starts it.

    Each process has its own environment, so the settings are put back
    before every call into this one.
    """

    def __init__(self, world, client: str, address: str):
        self._world = world
        self._settings = {"GMAIL_CLIENT_ID": client, "GMAIL_CLIENT_SECRET": "client-secret",
                          "GMAIL_USER_EMAIL": address}
        self.address = address
        self._use_settings()
        sys.modules.pop("server", None)
        self.server = importlib.import_module("server")
        self.server._startup()

    def _use_settings(self) -> None:
        for name, value in self._settings.items():
            self._world.monkeypatch.setenv(name, value)

    def call(self, tool: str, arguments: dict | None = None):
        """The served tool's result. A tool that fails raises ToolError with
        the text the agent would read."""
        self._use_settings()
        result = asyncio.run(self.server.mcp.call_tool(tool, arguments or {}))
        return json.loads(result.content[0].text)

    def refused(self, tool: str, arguments: dict | None = None) -> str:
        """The text of the error `tool` answers with; fails if it was served."""
        try:
            answer = self.call(tool, arguments)
        except ToolError as exc:
            return str(exc)
        pytest.fail(f"{tool} was served: {answer}")

    def sign_in(self, token: str, account: str | None = None) -> dict:
        """A whole sign-in: setup_gmail makes the link, the user grants
        access as `account`, Casa gets the redirect, gmail_auth_collect
        finishes. Returns the collect tool's answer."""
        self._world.setup_made_a_link(self.call("setup_gmail"))
        self._world.use_newest_link(token, account or self.address)
        return self.call("gmail_auth_collect")


class _World:
    """One data directory, the sessions on it, Google and Casa."""

    def __init__(self, root: Path, monkeypatch, socket_dir: str):
        self.monkeypatch = monkeypatch
        self.data = root / "data"
        self.google = FakeGoogleAccounts().install(monkeypatch)
        self.casa = FakeCasa(root, monkeypatch, product="Gmail", plugin="gmail")
        self.broker = _Broker(str(Path(socket_dir) / "broker.sock"))
        self.served = []            # the refresh token behind every Gmail REST call served
        world = self

        class _Mailbox:
            """The Gmail REST client for one grant."""

            def __init__(self, credentials):
                self._credentials = credentials

            def get_profile_email(self) -> str:
                return world.google.identity(self._credentials)

            def list_send_as(self) -> list:
                token = self._credentials.refresh_token
                world.served.append(token)
                return [{"email": world.google.grants[token].account, "is_default": True,
                         "verification_status": "accepted"}]

        monkeypatch.setattr(gmail_client, "GmailClient", _Mailbox)
        monkeypatch.setenv("CLAUDE_PLUGIN_DATA", str(self.data))
        monkeypatch.setenv("CLAUDE_PLUGIN_ROOT", str(self.casa.plugin_root))
        monkeypatch.setenv("CASA_CALLBACK_SPOOL_ROOT", str(self.casa.spool_root))
        monkeypatch.setenv("CASA_BROKER_SOCKET", str(Path(socket_dir) / "broker.sock"))
        monkeypatch.setenv("CASA_BROKER_CLIENT", BROKER_CLIENT)

    def start(self, client: str = "client-new", address: str = OPERATOR) -> _Session:
        """A new server process on the data directory, with these settings."""
        return _Session(self, client, address)

    def setup_made_a_link(self, answer: dict) -> None:
        """Fails unless this setup_gmail answer is a link handed to Casa:
        Casa's reference in `auth_url`, and the link itself at Casa."""
        assert (answer.get("auth_url") or "").startswith("casa-cap-"), answer
        assert self.broker.links and self.casa.mints, answer
        state = self.casa.mints[-1][0]
        assert f"state={state}" in self.broker.links[-1], answer

    def use_newest_link(self, token: str, account: str) -> None:
        """The user opens the newest link and grants access as `account`:
        Google issues `token` for the code, and Casa holds the redirect."""
        flow = state_hash(self.casa.mints[-1][0])
        code = f"code-{flow[:12]}"
        self.google.code(code, token, account, SCOPES)
        self.casa.redirect(flow, [["code", code]])

    def stored(self, name: str = SIGN_IN_FILE) -> str | None:
        """The refresh token a sign-in file holds; None when it is not there."""
        try:
            return json.loads((self.data / name).read_text())["refresh_token"]
        except FileNotFoundError:
            return None

    def cannot_be_deleted(self, name: str) -> None:
        """From now on, deleting that file of the data directory fails."""
        real = Path.unlink

        def unlink(path, *args, **kwargs):
            if path.name == name:
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            return real(path, *args, **kwargs)
        self.monkeypatch.setattr(Path, "unlink", unlink)

    def later(self, seconds: float) -> None:
        """The clock, moved on."""
        now = time.time
        self.monkeypatch.setattr(time, "time", lambda: now() + seconds)


@pytest.fixture
def world(tmp_path, monkeypatch):
    before = sys.modules.get("server")
    with tempfile.TemporaryDirectory() as socket_dir:       # a short path for the socket
        made = _World(tmp_path, monkeypatch, socket_dir)
        yield made
        made.broker.close()
    # The sessions' modules are not what the other test files import.
    sys.modules.pop("server", None)
    if before is not None:
        sys.modules["server"] = before


# ── 1. A session on a replaced OAuth client ───────────────────────────────

def test_a_session_on_an_old_client_never_deletes_the_new_clients_sign_in(world):
    """GMAIL_CLIENT_ID was changed and a new session signed in. A session
    started before the change still runs with the old client. Google refuses
    a token to any client but the one it was issued to, exactly as it refuses
    a dead token, so that refusal says nothing about the sign-in."""
    assert world.start(client="client-new").sign_in("rt-new")["promoted"] is True
    assert world.stored() == "rt-new"

    world.start(client="client-old").refused("list_send_as")

    assert world.stored() == "rt-new", "the old client's session deleted the stored sign-in"
    assert [asked for asked in world.google.refreshes if asked[1] == "client-old"] == [], (
        "the old client's session asked Google about a sign-in that is not its own")
    assert world.start(client="client-new").call("list_send_as")[0]["email"] == OPERATOR
    assert world.served == ["rt-new"]


# ── 2. An erase that could not delete the sign-in ─────────────────────────

@pytest.mark.parametrize("left", ["active", "stage"])
def test_an_erase_that_could_not_delete_the_sign_in_still_ends_it(world, left):
    """A full erase ends the sign-in also when its file stays behind: no
    later session uses it, and none asks Google about it. `stage` is a
    completed sign-in that was still waiting to be verified when the erase
    ran."""
    session = world.start()
    if left == "active":
        assert session.sign_in("rt-erased")["promoted"] is True
        name = SIGN_IN_FILE
    else:
        world.setup_made_a_link(session.call("setup_gmail"))
        world.use_newest_link("rt-erased", OPERATOR)
        world.google.identity_down = True               # getProfile fails: it stays waiting
        assert session.call("gmail_auth_collect")["promoted"] is False
        world.google.identity_down = False              # Google answers again
        name = STAGE_FILE
    assert world.stored(name) == "rt-erased"
    world.cannot_be_deleted(name)

    erased = session.call("erase_gmail")

    assert erased["erasure"] == "incomplete", erased
    assert world.stored(name) == "rt-erased"            # the file is still there
    asked_before = len(world.google.refreshes)
    refusal = world.start().refused("list_send_as")
    assert "Gmail is not authenticated" in refusal and "setup_gmail" in refusal
    assert [asked for asked in world.google.refreshes[asked_before:]
            if asked[0] == "rt-erased"] == [], "the erased sign-in was sent to Google again"


# ── 3. A sign-in Google cannot verify ─────────────────────────────────────

def test_a_sign_in_google_cannot_verify_does_not_block_setup_for_good(world):
    """A completed sign-in whose account Google does not confirm is given up:
    after five minutes when Google gives no answer, at once when Google
    answers without an address. Setup then makes a new link."""
    session = world.start()
    world.setup_made_a_link(session.call("setup_gmail"))
    world.use_newest_link("rt-unverified", OPERATOR)
    world.google.identity_down = True                   # getProfile fails every time
    first = session.call("gmail_auth_collect")
    assert first["promoted"] is False and world.stored(STAGE_FILE) == "rt-unverified"

    world.later(600)
    collected = session.call("gmail_auth_collect")
    setup = session.call("setup_gmail")

    world.setup_made_a_link(setup)
    assert len(world.broker.links) == 2, setup
    assert "it was dropped" in " ".join(collected["messages"]), collected
    assert world.stored(STAGE_FILE) is None

    # The user opens the new link; this time Google names no account for it.
    world.google.identity_down = False
    world.google.withholds_account = True
    world.use_newest_link("rt-nameless", OPERATOR)
    collected = session.call("gmail_auth_collect")
    setup = session.call("setup_gmail")

    world.setup_made_a_link(setup)
    assert len(world.broker.links) == 3, setup
    assert "it was not connected" in " ".join(collected["messages"]), collected
    assert world.stored(STAGE_FILE) is None and world.stored() is None


# ── 4. A confirmation the call may not give ───────────────────────────────

@pytest.mark.parametrize("tool, arguments", [
    ("create_filter", {"criteria": {"from": "jo@example.org"},
                       "action": {"addLabelIds": ["STARRED"]}}),
    ("allow_reading", {"tool": "get_message", "arguments": {"messageId": "m1"}}),
], ids=["create_filter", "allow_reading_once"])
def test_a_confirmation_google_asks_for_says_nothing_was_done(world, tool, arguments):
    """Both tools may answer Google's prompt for this one call. Here Google
    offers only a lasting permission, which they may not give, so the call
    stops unanswered and the agent is told that nothing happened."""
    session = world.start()
    assert session.sign_in("rt-1")["promoted"] is True
    google = _GoogleAsksFirst(world.monkeypatch, ["ALLOW_TOOL_ALWAYS", "DENY_ONCE"])

    refusal = session.refused(tool, arguments)

    assert len(google.calls) == 1 and google.answered == []
    assert "nothing was done" in refusal, refusal
