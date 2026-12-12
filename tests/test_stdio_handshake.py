"""The real server process, spoken to over stdio the way Casa's Claude CLI does.

Casa's pinned CLI (2.1.293) opens with the handshake-era `initialize` at
protocol `2025-11-25`. Every other test imports the server module and calls
it in-process, so none of them would notice an SDK that stopped answering
that handshake, or that answered with a protocol revision the CLI does not
know. Raw newline-delimited JSON-RPC is written here on purpose: it is what
the CLI sends, and it does not depend on the vendored SDK's own client.

The server started here is a separate process, so the network guard the
tests run under does not cover it. It is given nothing to sign in with
instead: a data directory that starts empty (no stored sign-in, no waiting
one) and settings that name no real OAuth client. A server with no sign-in
has nothing to refresh and nothing to exchange, so no call it serves asks
Google anything; each test ends by checking that the directory still holds
no sign-in.
"""
import json
import os
import queue
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from test_server import _manifest, _qualified

ROOT = Path(__file__).resolve().parent.parent
CLIENT_PROTOCOL = "2025-11-25"
TIMEOUT_S = 30
# What the CLI opens with.
_HELLO = {
    "protocolVersion": CLIENT_PROTOCOL,
    "capabilities": {"roots": {}},
    "clientInfo": {"name": "claude-code", "version": "2.1.293"},
}


def _settings(data_dir) -> dict:
    """The environment Casa starts the server in, with its three settings."""
    return {
        "PATH": os.environ.get("PATH", ""),
        "PYTHONPATH": str(ROOT / "server" / "vendor"),
        "PYTHONDONTWRITEBYTECODE": "1",
        "GMAIL_CLIENT_ID": "dummy-client-id.apps.googleusercontent.com",
        "GMAIL_CLIENT_SECRET": "dummy-secret",
        "GMAIL_USER_EMAIL": "operator@example.com",
        "CLAUDE_PLUGIN_ROOT": str(ROOT),
        "CLAUDE_PLUGIN_DATA": str(data_dir),
    }


class _StdioPeer:
    """One server process and the JSON-RPC lines it writes, read off a thread
    so a silent server fails the test instead of hanging it."""

    def __init__(self, data_dir, launcher=None):
        self.proc = subprocess.Popen(
            [sys.executable, str(ROOT / "server" / "server.py")] if launcher is None
            else [sys.executable, "-c", launcher],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, env=_settings(data_dir), cwd=str(data_dir))
        self._lines = queue.Queue()
        threading.Thread(target=self._pump, daemon=True).start()
        self._next_id = 0

    def _pump(self):
        for line in self.proc.stdout:
            self._lines.put(line)
        self._lines.put(None)

    def send(self, message):
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def request(self, method, params=None):
        self._next_id += 1
        rid = self._next_id
        self.send({"jsonrpc": "2.0", "id": rid, "method": method,
                   **({"params": params} if params is not None else {})})
        while True:
            try:
                line = self._lines.get(timeout=TIMEOUT_S)
            except queue.Empty:
                pytest.fail(f"no answer to {method} within {TIMEOUT_S}s")
            if line is None:
                pytest.fail(f"server exited before answering {method}: "
                            f"{self.proc.stderr.read()}")
            message = json.loads(line)
            if message.get("id") == rid:
                return message

    def close(self):
        self.proc.stdin.close()
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            self.proc.wait()
        self.proc.stdout.close()
        self.proc.stderr.close()


@pytest.fixture
def connect(tmp_path):
    """Starts a server (server.py itself, or `launcher` run with -c) and
    completes the handshake."""
    peers = []
    data = tmp_path / "data"
    data.mkdir()

    def start(launcher=None):
        p = _StdioPeer(data, launcher)
        peers.append(p)
        answer = p.request("initialize", _HELLO)
        assert "error" not in answer, answer
        p.initialized = answer["result"]
        p.send({"jsonrpc": "2.0", "method": "notifications/initialized"})
        return p

    try:
        yield start
    finally:
        for p in peers:
            p.close()
    # Nothing to sign in with, from the first call to the last.
    assert [f.name for f in data.iterdir() if f.name != "collect.lock"] == []


@pytest.fixture
def peer(connect):
    return connect()


def test_server_answers_handshake_era_client(peer):
    # The server agrees to the client's revision rather than counter-offering
    # (mcp 1.3.0 answered 2024-11-05) or answering with a stateless-era one
    # the CLI does not know.
    assert peer.initialized["protocolVersion"] == CLIENT_PROTOCOL
    assert peer.initialized["serverInfo"]["name"] == "gmail"
    assert "tools" in peer.initialized["capabilities"]

    listed = peer.request("tools/list", {})
    assert "error" not in listed, listed
    wire = [t["name"] for t in listed["result"]["tools"]]
    assert len(wire) == len(set(wire))
    qualified = set()
    for name in wire:
        qualified |= _qualified(name)
    assert qualified == set(_manifest()["casa"]["provides_tools"])
    assert len(wire) == 43
    # Results stay the text-only form Casa reads the JSON from: no tool
    # advertises structured output.
    assert not [t["name"] for t in listed["result"]["tools"] if "outputSchema" in t]
    # The Context parameter the wrapper adds is filled by the SDK, never by
    # the caller.
    assert not [t["name"] for t in listed["result"]["tools"]
                if "ctx" in t["inputSchema"].get("properties", {})]


def test_failed_call_keeps_recovery_message(peer):
    """A tool that needs the sign-in says which tool to run, not a generic
    error: the agent's only route back to a working Gmail is that text."""
    answer = peer.request("tools/call", {"name": "list_labels", "arguments": {}})
    assert "error" not in answer, answer
    result = answer["result"]
    assert result["isError"] is True
    text = _text(result)
    assert "setup_gmail" in text, text


def _text(result):
    return " ".join(c["text"] for c in result["content"] if c["type"] == "text")


# The real server, with the Gmail backend failing in a way the plugin did not
# anticipate. mcp 2.x would show the agent only "Error executing tool <name>";
# 1.3.0 passed the exception's text on, and so must this server.
_UNEXPECTED_FAILURE = f"""
import sys
sys.path.insert(0, {str(ROOT / "server")!r})
import server

class _Backend:
    def list_filters(self):
        raise RuntimeError("x-transport-broke")

server._signin.require = lambda: None
server._client = _Backend()
server._startup()
server.mcp.run()
"""


def test_unexpected_failure_keeps_its_text(connect):
    peer = connect(_UNEXPECTED_FAILURE)
    answer = peer.request("tools/call", {"name": "list_filters", "arguments": {}})
    assert "error" not in answer, answer
    assert answer["result"]["isError"] is True
    assert "x-transport-broke" in _text(answer["result"])


def test_a_server_started_without_one_of_its_settings_exits_and_says_which(tmp_path):
    """The server checks its three settings before it serves anything, and a
    missing one ends the process with the setting's name on stderr. Without
    that check at its start it would answer the handshake, list its tools,
    and tell the agent to run a setup that can never work.

    The CLI's opening request is already waiting on the server's input, and
    the input ends after it: a server that served anyway answers it on
    stdout and then ends, instead of holding the test."""
    data = tmp_path / "data"
    data.mkdir()
    env = _settings(data)
    del env["GMAIL_USER_EMAIL"]
    hello = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": _HELLO})
    started = subprocess.run(
        [sys.executable, str(ROOT / "server" / "server.py")],
        input=hello + "\n", capture_output=True, text=True, env=env,
        cwd=str(tmp_path), timeout=TIMEOUT_S)
    assert started.returncode == 1, started.stderr
    assert ("Gmail plugin misconfigured: missing env var(s): GMAIL_USER_EMAIL"
            in started.stderr), started.stderr
    assert started.stdout == ""                    # the handshake was not answered
    assert list(data.iterdir()) == []              # and nothing to sign in with was written
