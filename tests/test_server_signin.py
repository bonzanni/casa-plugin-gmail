"""The server's side of the sign-in: its four sign-in tools, the gate in
front of every Gmail tool, and the runtime it builds when a sign-in comes
into service and drops when it leaves.

The sign-in itself (the store, the order of a sign-in, the setup tool's
decision, the erase) is the shared library's and is tested there, in
`tests/signin/`. These tests run the real library under the server's own
wrappers and hooks (the `server_world` fixture), and check what the server
adds: nothing to a result, the gate on every tool, and the two hooks.
"""
import asyncio
import inspect
import json
import os
import re
import subprocess
import sys

import anyio
import pytest
from mcp import Client

import sent_log
import server
from casa_google_signin import GoogleMcp, NotConnected, SignIn, casa_broker
from casa_google_signin.records import Owner
from casa_google_signin.testing.fake_casa import state_hash
from helpers import OP, call, call_error
from signin_config import CONFIG, SENT_LOG_NAME

T = CONFIG.texts
JO = "jo@example.org"

# Each Gmail tool, with arguments the SDK and the tool's own checks let
# through, so the call reaches the gate.
GMAIL_CALLS = {
    "search_threads": {},
    "search_emails": {"query": "from:jo@example.org"},
    "get_message": {"messageId": "msg-1"},
    "get_thread": {"threadId": "thr-1"},
    "get_draft": {"draftId": "r-1"},
    "allow_reading": {"tool": "get_message", "arguments": {"messageId": "msg-1"}},
    "allow_reading_always": {"tool": "get_message", "arguments": {"messageId": "msg-1"}},
    "bulk_manage": {"query": "in:inbox", "action": "archive"},
    "list_labels": {},
    "create_label": {"displayName": "Receipts"},
    "update_label": {"labelId": "Label_1", "displayName": "Bills"},
    "label_message": {"messageId": "msg-1", "labelIds": ["STARRED"]},
    "unlabel_message": {"messageId": "msg-1", "labelIds": ["STARRED"]},
    "update_message_labels": {"messageId": "msg-1", "addLabelIds": ["STARRED"]},
    "label_thread": {"threadId": "thr-1", "labelIds": ["STARRED"]},
    "unlabel_thread": {"threadId": "thr-1", "labelIds": ["STARRED"]},
    "create_draft": {"to": [JO], "subject": "Hello", "body": "plain"},
    "update_draft": {"draftId": "r-1", "subject": "Hello"},
    "list_drafts": {},
    "untrash_message": {"messageId": "msg-1"},
    "untrash_thread": {"threadId": "thr-1"},
    "trash_message": {"messageId": "msg-1"},
    "trash_thread": {"threadId": "thr-1"},
    "mark_message_spam": {"messageId": "msg-1"},
    "mark_thread_spam": {"threadId": "thr-1"},
    "unmark_message_spam": {"messageId": "msg-1"},
    "unmark_thread_spam": {"threadId": "thr-1"},
    "delete_label": {"name": "Receipts"},
    "list_filters": {},
    "create_filter": {"criteria": {"from": JO}, "action": {"addLabelIds": ["STARRED"]}},
    "delete_filter": {"filter_id": "f-1", "description": "from jo@example.org: star"},
    "list_attachments": {"message_id": "msg-1"},
    "download_attachment": {"message_id": "msg-1", "attachment_id": "0"},
    "save_attachment": {"cached_path": "/nowhere/invoice.pdf", "destination": "tax/invoice.pdf"},
    "send_attachment_to_chat": {"message_id": "msg-1", "attachment_id": "0"},
    "list_send_as": {},
    "send_message": {"to": [JO], "subject": "Hello", "body": "plain", "request_id": "r-1"},
    "reply": {"messageId": "msg-1", "to": [JO], "body": "plain", "request_id": "r-2"},
    "forward": {"messageId": "msg-1", "to": [JO], "forwardText": "fyi", "request_id": "r-3"},
}
SIGN_IN_TOOLS = {"setup_gmail", "gmail_auth_collect", "erase_gmail", "erase_gmail_data"}


def _served() -> set[str]:
    return {tool.name for tool in asyncio.run(server.mcp.list_tools())}


class _NeverAsked:
    """In place of the server's Google client: records what it is asked, and
    answers nothing, since no test here lets a call get that far."""

    def __init__(self):
        self.calls = []

    async def call(self, tool, arguments, **kwargs):
        self.calls.append(tool)
        raise AssertionError(f"Google was asked for {tool}")


@pytest.fixture
def google(server_world, monkeypatch):
    """The server's Google client, once built, is a recorder that fails the
    test if it is asked anything."""
    recorder = _NeverAsked()
    monkeypatch.setattr(server._signin, "google_mcp", lambda **kwargs: recorder)
    return recorder


def _nothing_was_asked(server_world, google) -> bool:
    """Neither Google's Gmail MCP server nor the Gmail API was called."""
    return google.calls == [] and server_world.rest.method_calls == []


def _the_user_signs_in(world, token: str) -> None:
    """The user opens the newest link handed to Casa and grants access:
    Google gives Casa's callback a code for `token`."""
    state, _meta = world.casa.mints[-1]
    world.google.code(f"code-{token}", token, OP, CONFIG.scopes)
    world.casa.redirect(state_hash(state), [["code", f"code-{token}"]])


# ── One SignIn, built from the plugin's configuration ────────────────────────

def test_the_server_holds_one_sign_in_wired_to_its_two_hooks():
    signin = server._signin                     # the module's own: no test world replaces it here
    assert isinstance(signin, SignIn) and signin.config is CONFIG
    assert signin.auth.on_activate is server._rebuild_runtime
    assert signin.service.on_leave is server._drop_runtime
    assert str(signin.store.dir) == server.PLUGIN_DATA


# The server module, imported by a new process, says where its own sign-in
# found Casa's callback route.
_ROUTE_FOUND = """
import sys
sys.path.insert(0, sys.argv[1])
import server
print(server._signin.cb.resolve().redirect_uri)
"""


def test_the_servers_sign_in_finds_the_callback_route_casa_opened_for_the_plugins_directory(
        make_signin_world, tmp_path):
    """Casa opens the callback route under the directory the plugin is
    installed in, which it names in CLAUDE_PLUGIN_ROOT. A sign-in built on
    any other directory finds no route: every setup would answer that the
    route is not open, and no sign-in could ever be collected.

    The module builds its sign-in when it is imported, from the settings of
    that moment, so the question is put to a new process started the way
    Casa starts the server. That process has an empty data directory and no
    OAuth client: it holds no sign-in and asks Google nothing.
    """
    casa = make_signin_world(CONFIG).casa          # Casa, with the route open for casa.plugin_root
    data = tmp_path / "data"
    server_dir = os.path.dirname(os.path.abspath(server.__file__))
    asked = subprocess.run(
        [sys.executable, "-c", _ROUTE_FOUND, server_dir],
        env={"PATH": os.environ.get("PATH", ""),
             "PYTHONPATH": os.path.join(server_dir, "vendor"),
             "PYTHONDONTWRITEBYTECODE": "1",
             "CLAUDE_PLUGIN_ROOT": str(casa.plugin_root),
             "CLAUDE_PLUGIN_DATA": str(data),
             "CASA_CALLBACK_SPOOL_ROOT": str(casa.spool_root)},
        cwd=str(tmp_path), capture_output=True, text=True, timeout=60)
    assert asked.returncode == 0, asked.stderr
    assert asked.stdout.strip() == casa.redirect_uri
    assert not data.exists()                       # importing the server writes nothing


def test_every_served_tool_is_a_sign_in_tool_or_a_gated_gmail_tool():
    """A tool added without an entry here has no test that it is gated."""
    assert _served() == SIGN_IN_TOOLS | set(GMAIL_CALLS)


def test_setup_is_the_only_tool_that_makes_a_link_and_takes_no_arguments():
    """Casa runs the setup tool itself, with no arguments; under its result
    contract no other tool can hand a link to the user."""
    assert inspect.signature(server.setup_gmail).parameters == {}
    assert inspect.signature(server.gmail_auth_collect).parameters == {}
    assert not hasattr(server, "gmail_auth_start")
    assert not hasattr(server, "gmail_auth_complete")


# ── The four sign-in tools add nothing to the library's answer ───────────────

def test_each_sign_in_tool_and_the_gate_pass_the_librarys_answer_through_unchanged(
        server_world, google, monkeypatch):
    """What the library answers is what the agent reads: a wrapper that
    reworded, dropped or added a key would be a second wording of the
    sign-in, and Casa reads `auth_url` and `erasure` from these results."""
    signin = server._signin
    answers = {"setup": {"auth_url": None, "status": "retry_later", "account": OP,
                         "instructions": "x — y"},
               "collect": {"status": "ok", "messages": ["one", "two"], "promoted": True},
               "erase": {"erasure": "incomplete", "report": "left: oauth_token.json"}}
    erases = []
    monkeypatch.setattr(signin, "setup", lambda: answers["setup"])
    monkeypatch.setattr(signin, "collect", lambda: answers["collect"])
    monkeypatch.setattr(signin, "erase", lambda **kwargs: erases.append(kwargs) or answers["erase"])

    assert json.loads(server.setup_gmail()) == answers["setup"]
    assert json.loads(server.gmail_auth_collect()) == answers["collect"]
    assert json.loads(server.erase_gmail()) == answers["erase"]
    assert json.loads(server.erase_gmail_data()) == answers["erase"]
    # Which erase each tool is. No sent log was built yet, so there is
    # nothing in memory to forget.
    assert erases == [{"keep_sign_in": False, "before_delete": None},
                      {"keep_sign_in": True, "before_delete": None}]
    # The same through the SDK, as the agent gets it.
    assert call("setup_gmail", {}) == answers["setup"]
    assert call("gmail_auth_collect", {}) == answers["collect"]
    assert call("erase_gmail", {}) == answers["erase"]
    assert call("erase_gmail_data", {}) == answers["erase"]

    # The gate: the library's sentence is the tool's error, word for word,
    # also as the SDK hands it to the agent.
    def refuse():
        raise NotConnected("the library's own sentence")
    monkeypatch.setattr(signin, "require", refuse)
    with pytest.raises(NotConnected) as refused:
        server.list_send_as()
    assert str(refused.value) == "the library's own sentence"
    assert call_error("list_send_as", {}) == (
        "Error executing tool list_send_as: the library's own sentence")
    assert _nothing_was_asked(server_world, google)


def test_an_erase_is_told_to_forget_the_sent_log_the_server_holds(in_service, monkeypatch):
    """The sent log lives in memory too. An erase that did not forget it
    there would have the next send write the erased entries back."""
    erases = []
    monkeypatch.setattr(server._signin, "erase",
                        lambda **kwargs: erases.append(kwargs) or {"erasure": "complete", "report": "r"})
    server.erase_gmail()
    server.erase_gmail_data()
    assert [e["keep_sign_in"] for e in erases] == [False, True]
    assert all(e["before_delete"] == server._log.forget for e in erases)


@pytest.mark.parametrize("differs", ["address", "client"])
def test_another_sessions_sign_in_is_named_in_the_librarys_words_by_the_gate_and_by_setup(
        server_world, google, differs):
    world = server_world.world
    theirs = {"address": Owner("b@example.com", world.client),
              "client": Owner(OP, "client-other")}[differs]
    said = {"address": T.other_session_address.format(address="b@example.com", configured=OP),
            "client": T.other_session_client}[differs]
    world.active("rt-theirs", owner=theirs)

    with pytest.raises(NotConnected) as refused:
        server.list_send_as()
    assert str(refused.value) == said
    result = json.loads(server.setup_gmail())
    assert result["status"] == "reauthorization_needed"
    assert result["instructions"] == f"{said} {T.link_instructions}"
    assert world.google.refreshes == []                     # never asked about: it is not this session's
    assert world.raw("active")["refresh_token"] == "rt-theirs"
    assert _nothing_was_asked(server_world, google)


# ── The served call's id reaches the library ─────────────────────────────────

def test_the_link_is_handed_to_casa_under_the_id_of_the_setup_call_being_served(server_world,
                                                                                monkeypatch):
    """Casa puts the link under the tool call that asked for it. The library
    names that call in what it hands to Casa (`casa_broker.call_id()`), and
    it knows the call only while the tool runs inside the library's
    `casa_broker.serving`. So the setup tool is called here as Claude Code
    calls it, through the server and with the call's id in the request, and
    the id is read at the moment the link is handed over."""
    seen = []
    hand_over = casa_broker.deposit_link           # the world's stand-in for Casa's broker

    def deposit(*args, **kwargs):
        seen.append(casa_broker.call_id())
        return hand_over(*args, **kwargs)

    monkeypatch.setattr(casa_broker, "deposit_link", deposit)

    async def served_call():
        async with Client(server.mcp, mode="legacy") as client:
            return await client.call_tool("setup_gmail", {},
                                          meta={"claudecode/toolUseId": "toolu_test"})

    result = anyio.run(served_call)
    assert not result.is_error, result.content
    [content] = result.content
    assert json.loads(content.text)["auth_url"] == "casa-cap-%032x" % 1
    assert seen == ["toolu_test"]
    assert casa_broker.call_id() is None           # and no call is being served once it has returned


# ── The gate in front of every Gmail tool ────────────────────────────────────

@pytest.mark.parametrize("tool", list(GMAIL_CALLS))
def test_every_gmail_tool_asks_the_gate_before_it_asks_google(server_world, google, tool,
                                                              monkeypatch):
    """The gate is what stops a call on a sign-in that was erased or
    replaced. A tool that skipped it would go on serving the grant it has in
    memory."""
    server_world.warm()

    def stop():
        raise NotConnected("stop")
    monkeypatch.setattr(server._signin, "require", stop)
    assert call_error(tool, GMAIL_CALLS[tool]) == f"Error executing tool {tool}: stop"
    assert _nothing_was_asked(server_world, google)


@pytest.mark.parametrize("tool", list(GMAIL_CALLS))
def test_with_no_sign_in_every_gmail_tool_points_at_the_setup_tool(server_world, google, tool):
    text = call_error(tool, GMAIL_CALLS[tool])
    assert text == f"Error executing tool {tool}: {T.require_not_connected}"
    assert "Gmail is not authenticated" in text and "setup_gmail" in text
    assert _nothing_was_asked(server_world, google) and server._client is None


@pytest.mark.parametrize("tool", list(GMAIL_CALLS))
def test_no_gmail_tool_serves_a_sign_in_erased_in_another_process(server_world, google, tool):
    """The server is in service with its grant in memory; the user erases
    everything from another Casa session. The next call of any tool is
    refused, and neither Google nor Gmail is asked."""
    server_world.warm()
    world = server_world.world
    assert world.erase(auth=server_world.other_process())["erasure"] == "complete"

    text = call_error(tool, GMAIL_CALLS[tool])
    assert text == f"Error executing tool {tool}: {T.require_not_connected}"
    assert _nothing_was_asked(server_world, google)
    assert not server_world.auth.in_service and server._client is None


# ── The runtime: built when a sign-in comes into service, dropped when it leaves ──

def test_start_up_and_an_import_build_nothing(server_world):
    assert (server._client, server._att, server._log, server._google) == (None,) * 4
    server._startup()
    assert (server._client, server._att, server._log, server._google) == (None,) * 4
    assert server_world.world.files() == {}


def test_the_sent_log_is_the_file_an_erase_takes_its_locks_beside(in_service):
    """The erase finds the sent log's two lock files by the log's name in
    the data directory. A server that kept its log under another name would
    send while an erase runs."""
    world = in_service.world
    assert server._log.path == str(world.dir / SENT_LOG_NAME)
    with CONFIG.erase.outer_context(world.dir) as free:
        assert free
        with sent_log.no_send_running(server._log.path) as also_free:
            assert not also_free                    # the same lock: held by the erase's context


def test_the_runtime_is_built_when_the_sign_in_comes_into_service(server_world):
    world = server_world.world
    world.active("rt-1")
    server_world.rest.list_send_as.return_value = []
    server.list_send_as()
    server.list_send_as()

    assert server._client is server_world.rest and len(server_world.rest_builds) == 1
    assert server_world.rest_builds[0] is server_world.auth.credentials
    assert isinstance(server._google, GoogleMcp) and server_world.mcp_builds == 1
    # The attachment store and the sent log are on the data directory.
    assert server._log.path == str(world.dir / SENT_LOG_NAME)
    assert server._att._saved_dir == str(world.dir.resolve() / "saved")
    assert [refreshed for refreshed, _client in world.google.refreshes] == ["rt-1"]


def test_two_activations_in_one_call_build_the_attachment_store_and_the_log_once(
        server_world, monkeypatch):
    """One call can bring two sign-ins into service: the stored one, then a
    newer one that was waiting to be confirmed. The Gmail API client is
    built from the grant, so it is built for each; the attachment store
    starts a cleanup timer thread, so it must be built once."""
    world = server_world.world
    stores, logs = [], []
    real_store, real_log = server.AttachmentManager, server.SentLog
    monkeypatch.setattr(server, "AttachmentManager",
                        lambda path: stores.append(path) or real_store(path))
    monkeypatch.setattr(server, "SentLog", lambda path: logs.append(path) or real_log(path))
    world.active("rt-stored")
    world.stage("rt-waiting")
    server_world.rest.list_send_as.return_value = []

    server.list_send_as()

    assert server_world.auth.active_refresh_token == "rt-waiting"
    assert len(server_world.rest_builds) == 2
    assert len(stores) == 1 and len(logs) == 1 and server_world.mcp_builds == 1


def test_leaving_service_drops_the_gmail_api_client_and_keeps_what_holds_no_grant(
        server_world):
    """The Gmail API client carries the grant it was built from. A server
    that kept it would answer the next call with an erased sign-in's grant.
    The attachment store, the sent log and the Google client hold none."""
    server_world.warm()
    kept = (server._att, server._log, server._google)
    world = server_world.world
    assert world.erase(auth=server_world.other_process())["erasure"] == "complete"

    with pytest.raises(NotConnected):
        server.list_send_as()
    assert server_world.left == 1 and server._client is None
    assert (server._att, server._log, server._google) == kept
    assert server_world.rest.method_calls == []


def test_after_an_erase_and_a_new_sign_in_the_gmail_api_client_is_built_from_the_new_grant(
        server_world):
    server_world.warm()
    first = server_world.rest_builds[0]
    world = server_world.world
    assert world.erase(auth=server_world.other_process())["erasure"] == "complete"
    with pytest.raises(NotConnected):
        server.list_send_as()
    world.active("rt-2")

    server_world.rest.list_send_as.return_value = []
    assert json.loads(server.list_send_as()) == []
    assert server_world.auth.active_refresh_token == "rt-2"
    assert len(server_world.rest_builds) == 2
    assert server_world.rest_builds[1] is server_world.auth.credentials is not first
    assert server_world.mcp_builds == 1                 # the Google client was kept


def test_a_sign_in_whose_runtime_cannot_be_built_is_not_in_service(server_world, monkeypatch):
    """The activation hook runs inside the activation: a runtime that could
    not be built is a sign-in that is not connected, said so, and tried
    again at the next call."""
    world = server_world.world
    world.active("rt-1")

    def broken(path):
        raise OSError(28, "No space left on device")
    real = server.AttachmentManager
    monkeypatch.setattr(server, "AttachmentManager", broken)

    with pytest.raises(NotConnected) as refused:
        server.list_send_as()
    assert str(refused.value) == T.require_kept.format(account=OP)
    assert not server_world.auth.in_service and server_world.auth.credentials is None
    assert world.raw("active")["refresh_token"] == "rt-1"       # the sign-in itself is kept

    monkeypatch.setattr(server, "AttachmentManager", real)
    server_world.rest.list_send_as.return_value = []
    assert json.loads(server.list_send_as()) == []
    assert server_world.auth.in_service


# ── A sign-in from the first setup to the erase, through the tools ───────────

def test_a_sign_in_from_setup_to_erase(server_world):
    world = server_world.world

    link = json.loads(server.setup_gmail())
    (slot, url, label, caption), = world.casa.broker.deposits
    assert (slot, label, caption) == ("auth_url", T.link_label, T.link_caption)
    assert url.startswith("https://accounts.google.com/")
    assert "accounts.google.com" not in json.dumps(link)
    assert link == {"auth_url": "casa-cap-%032x" % 1, "redirect_uri": world.casa.redirect_uri,
                    "instructions": T.link_instructions}
    (_state, meta), = world.casa.mints
    assert meta["kind"] == "gmail-oauth"

    _the_user_signs_in(world, "rt-new")
    collected = json.loads(server.gmail_auth_collect())
    assert collected == {"status": "ok", "messages": [T.connected.format(account=OP)],
                         "promoted": True}
    assert T.connected.format(account=OP) == "Gmail connected as operator@example.com."
    assert server._client is server_world.rest and len(server_world.rest_builds) == 1

    server_world.rest.list_send_as.return_value = [{"send_as_email": OP}]
    assert json.loads(server.list_send_as()) == [{"send_as_email": OP}]
    again = json.loads(server.setup_gmail())
    assert again == {"auth_url": None, "status": "already_connected", "account": OP,
                     "instructions": T.setup_already_connected.format(account=OP)}
    assert len(world.casa.mints) == 1

    kept = json.loads(server.erase_gmail_data())
    assert kept == {"erasure": "complete",
                    "report": f"{T.erase_data_done} {CONFIG.erase.report_note}"}
    assert world.raw("active")["refresh_token"] == "rt-new"
    assert json.loads(server.list_send_as()) == [{"send_as_email": OP}]     # still in service

    erased = json.loads(server.erase_gmail())
    assert erased == {"erasure": "complete",
                      "report": f"{T.erase_done} {CONFIG.erase.report_note}"}
    assert "rt-new" not in world.held() and world.google.works("rt-new")    # deleted here, not revoked
    assert server._client is None
    with pytest.raises(NotConnected):
        server.list_send_as()


# ── The link Casa posts ──────────────────────────────────────────────────────

# Casa's acceptance rules for a delivered link's label and caption.
def _casa_accepts(value, limit, *, label):
    ok = (isinstance(value, str) and 0 < len(value) <= limit and value.isprintable()
          and "://" not in value.lower() and "www." not in value.lower())
    return ok and not (label and re.search(r"\.[A-Za-z]", value))


def test_the_link_label_and_caption_are_ones_casa_accepts():
    assert T.link_label == "Sign in with Google"
    assert T.link_caption == (
        "Open in a real browser, not the chat app's — Google refuses "
        "sign-in there. Casa is told when you finish.")
    assert _casa_accepts(T.link_label, 40, label=True)
    assert _casa_accepts(T.link_caption, 200, label=False)
    # Controls: the predicate refuses what Casa refuses.
    assert not _casa_accepts("Sign in at google.com", 40, label=True)
    assert not _casa_accepts("x" * 201, 200, label=False)
    assert not _casa_accepts("see www.x", 200, label=False)


def test_a_link_casa_refuses_is_a_no_link_result_that_says_so(server_world):
    """No reference, so `auth_url` is null, and the instructions say the
    link never reached the user rather than pointing at a message."""
    world = server_world.world
    world.casa.broker.refuse = "bad_link"
    result = json.loads(server.setup_gmail())
    assert result == {"auth_url": None, "status": "link_not_handed_over",
                      "redirect_uri": world.casa.redirect_uri,
                      "instructions": T.setup_link_not_handed_over.format(code="bad_link")}
    assert "bad_link" in result["instructions"] and "no link reached the user" in result["instructions"]
    assert result["redirect_uri"].endswith("/callback/plg-gmail--oauth")
    assert "accounts.google.com" not in json.dumps(result)


def test_a_refused_link_for_a_sign_in_google_ended_still_says_it_needs_authorizing(
        server_world):
    world = server_world.world
    server_world.warm()
    world.google.kill("rt-1")
    world.casa.broker.refuse = "no_identity"
    result = json.loads(server.setup_gmail())
    assert result["auth_url"] is None and result["status"] == "link_not_handed_over"
    assert "invalid_grant" in result["instructions"]
    assert "no_identity" in result["instructions"]


@pytest.mark.parametrize("scenario", ["first sign-in", "sign-in ended at Google"])
def test_the_link_text_never_claims_the_link_arrived(server_world, scenario):
    """Casa's receipt (`casa_delivery`) is the only claim that a link reached
    the user; setup_gmail cannot know, so its words claim nothing."""
    if scenario == "sign-in ended at Google":
        server_world.warm()
        server_world.world.google.kill("rt-1")
    result = json.loads(server.setup_gmail())
    assert result["auth_url"] == "casa-cap-%032x" % 1
    text = result["instructions"].lower()
    assert "handed to casa" in text
    for claim in ("was sent", "been sent", "sent to", "was delivered",
                  "been delivered", "in your chat", "posted", "below",
                  "earlier message", "here is"):
        assert claim not in text, (scenario, claim)
