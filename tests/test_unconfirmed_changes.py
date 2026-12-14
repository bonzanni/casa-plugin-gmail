"""A change Google may have made, and did not confirm, says so (#39).

Labels, drafts, untrash and filters go to Google's Gmail MCP server. When
Google runs such a change and its answer is then lost (no answer, a
dropped connection, a 5xx) or settles nothing (an internal error, a result
that is no object), the agent used to read that Google refused the change,
or that the answer could not be read and to try again: Google may have
made it. Now the tool fails with a sentence of its own, saying Google did
not confirm the change and where to look before making it again. A
request Google never received, or says it did not run, is reported as it
was, with a sentence that hedges.

Each test calls the served tool over the sign-in library's real client
against a stand-in for Google's server that performs the change, counts it
(`google.performed`), and only then answers as the test says.
"""
import ast
import asyncio
import inspect
import json
from pathlib import Path

import pytest
from pydantic import BaseModel

from mcp.server.mcpserver import MCPServer

import server as gmail_server
from helpers import FakeGoogleMcp, Wire, call, call_error, serve
from signin_config import CONFIG, SENDING_TOOLS

LABEL = 'Google did not confirm whether it created the label; check list_labels before trying again.'
DRAFT = 'Google did not confirm whether it created the draft; check list_drafts before trying again.'
CHANGE = ("Google did not confirm whether it made this change; check the current state "
          "before making it again.")
DRAFT_UPDATE = ("Google did not confirm whether it updated the draft; read it with "
                "get_draft before updating it again.")
LABEL_UPDATE = ("Google did not confirm whether it updated the label; check list_labels "
                "before updating it again.")
FILTER = ("Google did not confirm whether it created the filter; check list_filters "
          "before trying again.")
FILTER_LABEL = ('Google did not confirm whether it created the label "{name}", and the '
                'filter was not attempted; check list_labels before trying again.')
LABEL_MADE = 'The label "{name}" was created. '
NOT_RUN = ("The request was not run, so most likely nothing was sent or changed; check "
           "before trying again.")
UNCONFIRMED = "Google did not confirm whether it did this; check before trying again."

# Each tool, the arguments an agent would give it, and what it says when
# Google did not confirm it.
CHANGES = {
    "create_label": ({"displayName": "Bills"}, LABEL),
    "create_draft": ({"to": ["a@example.com"], "subject": "Hello", "body": "plain"}, DRAFT),
    "update_label": ({"labelId": "Label_1", "displayName": "Renamed"}, LABEL_UPDATE),
    "update_draft": ({"draftId": "r-1", "subject": "Hello again"}, DRAFT_UPDATE),
    "label_message": ({"messageId": "msg-1", "labelIds": ["STARRED"]}, CHANGE),
    "unlabel_message": ({"messageId": "msg-1", "labelIds": ["INBOX"]}, CHANGE),
    "update_message_labels": ({"messageId": "msg-1", "addLabelIds": ["Label_1"]}, CHANGE),
    "label_thread": ({"threadId": "thr-1", "labelIds": ["IMPORTANT"]}, CHANGE),
    "unlabel_thread": ({"threadId": "thr-1", "labelIds": ["UNREAD"]}, CHANGE),
    "untrash_message": ({"messageId": "msg-1"}, CHANGE),
    "untrash_thread": ({"threadId": "thr-1"}, CHANGE),
}
READS = {"search_threads", "get_message", "get_thread", "get_draft", "list_labels",
         "list_drafts"}


class Label(BaseModel):
    labelId: str
    name: str


class Labels(BaseModel):
    labels: list[Label]


class Changed(BaseModel):
    id: str


class Filter(BaseModel):
    id: str


def build_change_server(fake):
    """Google's changing tools: each performs its change, then answers."""
    server = MCPServer("fake-gmail-changes")

    def done(tool, answer):
        fake.performed.append(tool)
        return answer

    @server.tool()
    def create_label(displayName: str) -> Label:
        made = Label(labelId=f"Label_{len(fake.labels) + 1}", name=displayName)
        fake.labels.append(made)
        return done("create_label", made)

    @server.tool()
    def update_label(labelId: str, displayName: str = "") -> Label:
        return done("update_label", Label(labelId=labelId, name=displayName))

    @server.tool()
    def label_message(messageId: str, labelIds: list[str]) -> Changed:
        return done("label_message", Changed(id=messageId))

    @server.tool()
    def unlabel_message(messageId: str, labelIds: list[str]) -> Changed:
        return done("unlabel_message", Changed(id=messageId))

    @server.tool()
    def update_message_labels(messageId: str, addLabelIds: list[str] | None = None,
                              removeLabelIds: list[str] | None = None) -> Changed:
        return done("update_message_labels", Changed(id=messageId))

    @server.tool()
    def label_thread(threadId: str, labelIds: list[str]) -> Changed:
        return done("label_thread", Changed(id=threadId))

    @server.tool()
    def unlabel_thread(threadId: str, labelIds: list[str]) -> Changed:
        return done("unlabel_thread", Changed(id=threadId))

    @server.tool()
    def create_draft(to: list[str] | None = None, subject: str = "",
                     body: str = "") -> Changed:
        return done("create_draft", Changed(id="r-9"))

    @server.tool()
    def update_draft(draftId: str, subject: str = "", body: str = "") -> Changed:
        return done("update_draft", Changed(id=draftId))

    @server.tool()
    def untrash_message(messageId: str) -> Changed:
        return done("untrash_message", Changed(id=messageId))

    @server.tool()
    def untrash_thread(threadId: str) -> Changed:
        return done("untrash_thread", Changed(id=threadId))

    @server.tool()
    def list_labels() -> Labels:
        return Labels(labels=list(fake.labels))

    @server.tool()
    def create_filter(criteria: dict, action: dict) -> Filter:
        made = Filter(id=f"F{len(fake.filters) + 1}")
        fake.filters.append(made)
        return done("create_filter", made)

    return server


@pytest.fixture(scope="module")
def _google_server():
    fake = FakeGoogleMcp()
    app = build_change_server(fake).streamable_http_app(json_response=True,
                                                        stateless_http=True)
    server, thread, url = serve(Wire(app, fake))
    yield fake, url
    server.should_exit = True
    thread.join(5)


@pytest.fixture
def google(_google_server):
    fake, url = _google_server
    fake.reset()
    fake.url = url
    fake.performed = []
    fake.filters = []
    fake.labels = [Label(labelId="STARRED", name="STARRED"), Label(labelId="Label_1", name="News")]
    return fake


@pytest.fixture
def served(google, server_world):
    """The server in service, its Google client on the stand-in, its Gmail
    API client a recorder (create_filter's backfill is not asked for)."""
    server_world.use(google)
    server_world.warm()
    return server_world.server


def _answer(**message):
    return lambda answered: {"jsonrpc": "2.0", "id": answered["id"], **message}


def _reply(**message):
    return lambda request_id: json.dumps(
        {"jsonrpc": "2.0", "id": request_id, **message}).encode()


# What Google answers after it performed the change.
AFTER_THE_CHANGE = {
    "internal-error": dict(kind="rewrite", fn=_answer(
        error={"code": -32603, "message": "Internal error"})),
    "503": dict(kind="then", status=503),
    "connection-dropped": dict(kind="then", close=True),
    "result-not-an-object": dict(kind="rewrite", fn=_answer(result=5)),
}


def _told(tool, said):
    return f"Error executing tool {tool}: {said}"


@pytest.mark.parametrize("shape", sorted(AFTER_THE_CHANGE))
@pytest.mark.parametrize("tool", sorted(CHANGES))
def test_a_change_google_did_not_confirm_says_so(served, google, tool, shape):
    """0.20.0 said "Google refused <tool> (HTTP 200): ..." for an internal
    error or a result that is no object, "unavailable (HTTP 503)" for a
    503, and that Google did not answer for a dropped connection, though
    Google had made the change each time."""
    arguments, said = CHANGES[tool]
    google.fault("tools/call", **AFTER_THE_CHANGE[shape])
    text = call_error(tool, arguments)
    assert text == _told(tool, said)
    assert google.performed == [tool]
    assert "refused" not in text and "Sent" not in text


# ── create_filter: two changes in one call ─────────────────────────────────

CRITERIA = {"criteria": {"from": "billing@example.org"}, "action": {}}


def test_create_filter_says_the_label_step_was_not_confirmed(served, google):
    """0.20.0: "Google refused create_label (HTTP 200): Internal error". The
    label may have been made; the filter was never asked for."""
    google.fault("tools/call", skip=1, **AFTER_THE_CHANGE["internal-error"])
    text = call_error("create_filter", CRITERIA | {"label_name": "Bills"})
    assert text == _told("create_filter", FILTER_LABEL.format(name="Bills"))
    assert google.performed == ["create_label"]
    assert google.calls("create_filter") == []


def test_create_filter_says_the_filter_step_was_not_confirmed(served, google):
    """With a label that exists, only the filter is in question."""
    google.fault("tools/call", skip=1, **AFTER_THE_CHANGE["internal-error"])
    text = call_error("create_filter", CRITERIA | {"label_name": "News"})
    assert text == _told("create_filter", FILTER)
    assert google.performed == ["create_filter"]


def test_create_filter_says_its_label_was_made_when_the_filter_is_not_confirmed(
        served, google):
    """The label step made the label; the filter step then came back
    unconfirmed. 0.20.0 said only that Google refused create_filter."""
    google.fault("tools/call", skip=2, **AFTER_THE_CHANGE["internal-error"])
    text = call_error("create_filter", CRITERIA | {"label_name": "Bills"})
    assert text == _told("create_filter", LABEL_MADE.format(name="Bills") + FILTER)
    assert google.performed == ["create_label", "create_filter"]


def test_create_filter_says_its_label_was_made_when_the_filter_is_refused(served, google):
    """The label step made the label; Google then refused the filter (it
    says it did not run the request). 0.20.0 gave the refusal alone, and
    the agent did not learn that a label now exists."""
    google.fault("tools/call", "status", skip=2, status=200,
                 body=_reply(error={"code": -32602, "message": "Invalid criteria"}))
    text = call_error("create_filter", CRITERIA | {"label_name": "Bills"})
    refused = CONFIG.texts.mcp_tool_refused.format(tool="create_filter", status=200,
                                                   detail="Invalid criteria")
    assert text == _told("create_filter", LABEL_MADE.format(name="Bills")
                         + "Creating the filter failed: " + refused)
    assert google.performed == ["create_label"]


# Google's server answers with a completed result that names nothing: text
# only, as when it accepts a request for processing.
ACCEPTED_ONLY = dict(kind="rewrite", fn=_answer(result={
    "resultType": "complete",
    "content": [{"type": "text", "text": "Request accepted for processing"}]}))


EMPTY_ID = dict(kind="rewrite", fn=_answer(result={
    "resultType": "complete", "content": [{"type": "text", "text": "{}"}],
    "structuredContent": {"id": ""}}))


@pytest.mark.parametrize("answer", [ACCEPTED_ONLY, EMPTY_ID], ids=["text-only", "empty-id"])
def test_create_filter_without_a_filter_id_is_not_reported_created(served, google, answer):
    """0.20.0 answered created: true with an empty filter_id, and ran the
    backfill for a filter nothing showed was there."""
    google.fault("tools/call", **answer)
    text = call_error("create_filter", CRITERIA | {"action": {"addLabelIds": ["STARRED"]},
                                                   "apply_to_existing": True})
    assert text == _told("create_filter", FILTER)
    served._client.apply_to_matching.assert_not_called()


def test_create_filter_without_a_filter_id_after_its_label_says_the_label_was_made(
        served, google):
    google.fault("tools/call", skip=2, **ACCEPTED_ONLY)
    text = call_error("create_filter", CRITERIA | {"label_name": "Bills",
                                                   "apply_to_existing": True})
    assert text == _told("create_filter", LABEL_MADE.format(name="Bills") + FILTER)
    served._client.apply_to_matching.assert_not_called()


def test_create_filter_with_a_label_answer_without_its_id_is_the_label_sentence(
        served, google):
    """0.20.0 failed with the bare error 'labelId' once Google created the
    label and answered without naming it. The filter is not asked for."""
    google.fault("tools/call", skip=1, **ACCEPTED_ONLY)
    text = call_error("create_filter", CRITERIA | {"label_name": "Bills"})
    assert text == _told("create_filter", FILTER_LABEL.format(name="Bills"))
    assert google.performed == ["create_label"]
    assert google.calls("create_filter") == []


# ── Which tools are which ──────────────────────────────────────────────────

def _google_tools_called() -> set[str]:
    """Every Google tool the server's code names when it calls Google."""
    tree = ast.parse(Path(inspect.getsourcefile(gmail_server)).read_text())
    found = set()
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Call) and node.args):
            continue
        name = ast.unparse(node.func)
        if name in ("_google.call", "_passthrough", "_google_send"):
            first = node.args[0]
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                found.add(first.value)
    return found


def test_every_google_tool_is_a_read_or_a_change():
    """0.20.0 told the sign-in library only about the sends, so every other
    change read as a read: an unconfirmed answer became a refusal."""
    called = _google_tools_called()
    changes = CONFIG.mcp.maybe_done_tools
    assert called - READS - changes == set()
    assert changes == SENDING_TOOLS | set(CHANGES) | {"create_filter"}
    assert changes <= called
    assert CONFIG.mcp.unanswered_write_is_unconfirmed is True


def test_the_library_sentences_hedge():
    """The two sentences the library uses for a change: the one appended
    when Google never received the request or says it did not run it, and
    the one for an answer that settles nothing (every call site here
    catches that one and says its own)."""
    assert CONFIG.mcp.check_suffix == NOT_RUN
    assert CONFIG.mcp.unconfirmed_text == UNCONFIRMED


# ── Regression controls: as in 0.20.0 ──────────────────────────────────────

def test_control_a_change_google_did_not_run_is_a_refusal(served, google):
    """Regression control (0.20.0 did the same): Google says it did not run
    the request. The agent reads Google's refusal; nothing was changed."""
    google.fault("tools/call", "status", status=200,
                 body=_reply(error={"code": -32602, "message": "Invalid label id"}))
    text = call_error("label_message", CHANGES["label_message"][0])
    assert text == _told("label_message", CONFIG.texts.mcp_tool_refused.format(
        tool="label_message", status=200, detail="Invalid label id"))
    assert google.performed == []


def test_control_an_unreadable_read_is_as_before(served, google):
    """Regression control (0.20.0 did the same): a read is not a change."""
    google.fault("tools/call", "body", body=b"not json")
    text = call_error("list_labels", {})
    assert text == _told("list_labels", CONFIG.texts.mcp_unreadable)


def test_control_a_confirmed_change_answers_as_before(served, google):
    """Regression control (0.20.0 did the same)."""
    assert call("label_message", CHANGES["label_message"][0]) == {"id": "msg-1"}
    assert google.performed == ["label_message"]
