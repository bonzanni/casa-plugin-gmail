"""Labels, drafts and untrash through Google's Gmail MCP server; trash and spam
through the Gmail REST API.

Google asks the user before every trash/spam/unspam call (measured live), so
those stay on REST, where the plugin acts on its own as manage_email did.
Untrash, label and draft calls complete without a prompt and are passed to
Google as Google defines them. None of these calls answers a Google
confirmation: if one ever comes, nothing is done and the agent is told so.

Fixtures are synthetic.
"""
import asyncio
import json
from typing import Any
from unittest.mock import MagicMock

import pytest

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import InputRequiredResult

from google_mcp import ConfirmationRequired, GoogleMcp
from test_google_mcp import (FakeGoogle, TokenEndpoint, Wire, _answers, _auth,
                             _choice, _env, _full, _prompt, _serve)


class RecordingGoogle:
    """Stands in for GoogleMcp: records each call, answers with `answer`."""

    def __init__(self):
        self.calls = []
        self.raises = None

    async def call(self, tool, arguments, **kwargs):
        self.calls.append((tool, arguments, kwargs))
        if self.raises is not None:
            raise self.raises
        return {"answered": tool}


@pytest.fixture
def google(monkeypatch):
    import server
    recorder = RecordingGoogle()
    monkeypatch.setattr(server, "_google", recorder)
    monkeypatch.setattr(server, "_client", MagicMock())
    monkeypatch.setattr(server, "_authenticated", True)
    monkeypatch.setattr(server, "_require_auth", lambda: None)
    return recorder


def call(name, arguments):
    import server
    result = asyncio.run(server.mcp.call_tool(name, arguments))
    assert not result.is_error, result
    return json.loads(result.content[0].text)


def call_error(name, arguments):
    import server
    with pytest.raises(ToolError) as info:
        asyncio.run(server.mcp.call_tool(name, arguments))
    return str(info.value)


def _tools():
    import server
    return {t.name: t for t in asyncio.run(server.mcp.list_tools())}


# Every Google-backed tool with every argument Google's schema has (bar the
# deprecated `color`), as an agent would pass them.
_ATTACHMENT = {"filename": "note.txt", "content": "aGVsbG8=", "mimeType": "text/plain"}
GOOGLE_CALLS = [
    ("list_labels", {}),
    ("create_label", {"displayName": "Projects/Alpha", "autoCreateParentLabels": False,
                      "colorPreset": "LABEL_COLOR_PRESET_RED",
                      "labelListVisibility": "LABEL_SHOW_IF_UNREAD",
                      "messageListVisibility": "HIDE"}),
    ("update_label", {"labelId": "Label_1", "displayName": "Renamed",
                      "colorPreset": "LABEL_COLOR_PRESET_BLUE",
                      "labelListVisibility": "LABEL_HIDE",
                      "messageListVisibility": "SHOW"}),
    ("label_message", {"messageId": "msg-1", "labelIds": ["Label_1", "STARRED"]}),
    ("unlabel_message", {"messageId": "msg-1", "labelIds": ["INBOX"]}),
    ("update_message_labels", {"messageId": "msg-1", "addLabelIds": ["Label_2"],
                               "removeLabelIds": ["Label_1"]}),
    ("label_thread", {"threadId": "thr-1", "labelIds": ["IMPORTANT"]}),
    ("unlabel_thread", {"threadId": "thr-1", "labelIds": ["UNREAD"]}),
    ("create_draft", {"to": ["a@example.org"], "cc": ["b@example.org"],
                      "bcc": ["c@example.org"], "subject": "Hello",
                      "body": "plain", "htmlBody": "<p>html</p>",
                      "replyToMessageId": "msg-1", "includeSignature": True,
                      "attachments": [_ATTACHMENT]}),
    ("update_draft", {"draftId": "r-1", "to": ["a@example.org"], "cc": [], "bcc": [],
                      "subject": "Hello again", "body": "plain", "htmlBody": "<p>x</p>",
                      "attachments": [_ATTACHMENT]}),
    ("list_drafts", {"query": "to:a@example.org", "pageSize": 5, "pageToken": "p2",
                     "view": "DRAFT_VIEW_FULL"}),
    ("untrash_message", {"messageId": "msg-1"}),
    ("untrash_thread", {"threadId": "thr-1"}),
]
GOOGLE_TOOLS = [name for name, _ in GOOGLE_CALLS]

# Google's argument names; the required ones as Google marks them.
GOOGLE_SCHEMAS = {
    "list_labels": (set(), set()),
    "create_label": ({"displayName", "autoCreateParentLabels", "colorPreset",
                      "labelListVisibility", "messageListVisibility"}, {"displayName"}),
    "update_label": ({"labelId", "displayName", "colorPreset", "labelListVisibility",
                      "messageListVisibility"}, {"labelId"}),
    "label_message": ({"messageId", "labelIds"}, {"messageId", "labelIds"}),
    "unlabel_message": ({"messageId", "labelIds"}, {"messageId", "labelIds"}),
    "update_message_labels": ({"messageId", "addLabelIds", "removeLabelIds"}, {"messageId"}),
    "label_thread": ({"threadId", "labelIds"}, {"threadId", "labelIds"}),
    "unlabel_thread": ({"threadId", "labelIds"}, {"threadId", "labelIds"}),
    "create_draft": ({"to", "cc", "bcc", "subject", "body", "htmlBody", "replyToMessageId",
                      "includeSignature", "attachments"}, set()),
    "update_draft": ({"draftId", "to", "cc", "bcc", "subject", "body", "htmlBody",
                      "attachments"}, {"draftId"}),
    "list_drafts": ({"query", "pageSize", "pageToken", "view"}, set()),
    "untrash_message": ({"messageId"}, {"messageId"}),
    "untrash_thread": ({"threadId"}, {"threadId"}),
    "trash_message": ({"messageId"}, {"messageId"}),
    "trash_thread": ({"threadId"}, {"threadId"}),
    "mark_message_spam": ({"messageId"}, {"messageId"}),
    "mark_thread_spam": ({"threadId"}, {"threadId"}),
    "unmark_message_spam": ({"messageId"}, {"messageId"}),
    "unmark_thread_spam": ({"threadId"}, {"threadId"}),
}


@pytest.mark.parametrize("tool,arguments", GOOGLE_CALLS, ids=GOOGLE_TOOLS)
def test_passthrough_forwards_arguments_verbatim(google, tool, arguments):
    result = call(tool, arguments)
    assert google.calls == [(tool, arguments, {"confirm": "none"})]
    assert result == {"answered": tool}


@pytest.mark.parametrize("tool,arguments", [
    ("create_draft", {}),
    ("list_drafts", {}),
    ("update_message_labels", {"messageId": "msg-1", "addLabelIds": ["STARRED"]}),
    ("update_label", {"labelId": "Label_1", "displayName": "Renamed"}),
])
def test_unset_optional_arguments_are_left_to_google(google, tool, arguments):
    call(tool, arguments)
    assert google.calls == [(tool, arguments, {"confirm": "none"})]


@pytest.mark.parametrize("tool", sorted(GOOGLE_SCHEMAS))
def test_arguments_are_googles(tool):
    schema = _tools()[tool].input_schema
    names, required = GOOGLE_SCHEMAS[tool]
    assert set(schema.get("properties", {})) == names
    assert set(schema.get("required", [])) == required


def test_enums_are_googles():
    schema = _tools()["list_drafts"].input_schema["properties"]["view"]
    assert "DRAFT_VIEW_FULL" in json.dumps(schema)
    preset = json.dumps(_tools()["create_label"].input_schema["properties"]["colorPreset"])
    assert "LABEL_COLOR_PRESET_BROWN" in preset


# What manage_email did, now Google's label tools: archive and mark_read take a
# system label off, mark_unread puts one on; system labels go through (the
# plugin's system-label refusal is dropped, spec §6.1); doing it twice is fine.
@pytest.mark.parametrize("action,tool,label", [
    ("archive", "unlabel_message", "INBOX"),
    ("mark_read", "unlabel_message", "UNREAD"),
    ("mark_unread", "label_message", "UNREAD"),
    ("add_label", "label_message", "STARRED"),
    ("add_label", "label_message", "CATEGORY_PROMOTIONS"),
])
def test_manage_email_actions_are_label_calls(google, action, tool, label):
    for _ in range(2):
        call(tool, {"messageId": "msg-1", "labelIds": [label]})
    assert [c[1]["labelIds"] for c in google.calls] == [[label], [label]]


def test_label_tools_need_their_labels(google):
    # was: manage_email "label is required for action 'add_label'"
    text = call_error("label_message", {"messageId": "msg-1"})
    assert "labelIds" in text
    assert google.calls == []


LABEL_ID_TOOLS = ["label_message", "unlabel_message", "update_message_labels",
                  "label_thread", "unlabel_thread", "update_label"]


@pytest.mark.parametrize("tool", LABEL_ID_TOOLS)
def test_label_tools_mention_list_labels(tool):
    assert "list_labels" in _tools()[tool].description
    assert "label ID" in _tools()[tool].description


def test_descriptions_are_googles():
    tools = _tools()
    assert tools["untrash_thread"].description.startswith(
        "Removes an entire thread from the Trash in the authenticated user's Gmail account.")
    assert "Attachments are NOT merged" in tools["update_draft"].description
    assert tools["trash_message"].description.startswith(
        "Moves a specific message to the Trash (soft delete)")
    assert "\n" not in "".join(tools[t].description for t in GOOGLE_SCHEMAS)


# ── Trash and spam: REST, never Google ─────────────────────────────────────

REST_CALLS = [
    ("trash_message", {"messageId": "msg-1"}, "trash", ("message", "msg-1")),
    ("trash_thread", {"threadId": "thr-1"}, "trash", ("thread", "thr-1")),
    ("mark_message_spam", {"messageId": "msg-1"}, "set_spam", ("message", "msg-1", True)),
    ("mark_thread_spam", {"threadId": "thr-1"}, "set_spam", ("thread", "thr-1", True)),
    ("unmark_message_spam", {"messageId": "msg-1"}, "set_spam", ("message", "msg-1", False)),
    ("unmark_thread_spam", {"threadId": "thr-1"}, "set_spam", ("thread", "thr-1", False)),
]


@pytest.mark.parametrize("tool,arguments,method,expected", REST_CALLS,
                         ids=[c[0] for c in REST_CALLS])
def test_rest_trash_family_never_calls_google(google, tool, arguments, method, expected):
    import server
    getattr(server._client, method).return_value = {"success": True}
    result = call(tool, arguments)
    assert result == {"success": True}
    assert getattr(server._client, method).call_args_list == [((*expected,), {})]
    assert google.calls == []


def test_rest_trash_failure_keeps_its_text(google):
    import server
    server._client.trash.side_effect = ValueError("Message msg-9 not found or no longer accessible.")
    assert "msg-9 not found" in call_error("trash_message", {"messageId": "msg-9"})


def test_manage_email_is_gone():
    assert "manage_email" not in _tools()


# ── A confirmation from Google is never answered ───────────────────────────

@pytest.mark.parametrize("tool,arguments", GOOGLE_CALLS, ids=GOOGLE_TOOLS)
def test_every_passthrough_reports_a_prompt(google, tool, arguments):
    google.raises = ConfirmationRequired(tool, arguments, ["ALLOW_ONCE", "DENY_ONCE"])
    text = call_error(tool, arguments)
    assert "does not relay" in text
    assert [c[2] for c in google.calls] == [{"confirm": "none"}]


def build_prompting_server(fake):
    """Google, if it ever asked before untrash or a label change."""
    server = MCPServer("fake-gmail-prompting")

    def gate(tool, ctx):
        choice = _choice(ctx)
        if choice is None:
            return _prompt(f"Confirm {tool}?", ["ALLOW_ONCE", "DENY_ONCE"])
        fake.done.append((tool, choice))
        return None

    @server.tool()
    def untrash_message(messageId: str, ctx: Context) -> dict[str, Any] | InputRequiredResult:
        return gate("untrash_message", ctx) or {}

    @server.tool()
    def label_thread(threadId: str, labelIds: list[str],
                     ctx: Context) -> dict[str, Any] | InputRequiredResult:
        return gate("label_thread", ctx) or {}

    return server


@pytest.fixture(scope="module")
def _prompting_server():
    fake = FakeGoogle()
    app = build_prompting_server(fake).streamable_http_app(
        json_response=True, stateless_http=True)
    server, thread, url = _serve(Wire(app, fake))
    yield fake, url
    server.should_exit = True
    thread.join(5)


@pytest.mark.parametrize("tool,arguments", [
    ("untrash_message", {"messageId": "msg-1"}),
    ("label_thread", {"threadId": "thr-1", "labelIds": ["STARRED"]}),
])
def test_unexpected_prompt_reported_not_answered(_prompting_server, monkeypatch, tmp_path,
                                                 tool, arguments):
    import server
    fake, url = _prompting_server
    fake.reset()
    fake.done = []
    endpoint = TokenEndpoint(fake)
    monkeypatch.setattr("auth.AuthRequest", lambda: endpoint)
    _env(monkeypatch)
    auth = _auth(tmp_path, _full())
    monkeypatch.setattr(server, "_auth", auth)
    monkeypatch.setattr(server, "_authenticated", True)
    monkeypatch.setattr(server, "_google", GoogleMcp(auth.google_grant, url=url, timeout=5.0))

    text = call_error(tool, arguments)

    assert "Google asked for a confirmation this plugin does not relay" in text
    assert "nothing was done" in text.lower() or "did nothing" in text.lower()
    calls = fake.calls(tool)
    assert len(calls) == 1 and _answers(calls[0]) == {}
    assert calls[0]["payload"]["params"]["arguments"] == arguments
    assert fake.done == []


def test_json_shaped_text_arrives_as_sent(google):
    """The SDK JSON-decodes a string sent for a parameter not annotated plain
    str; a draft whose subject is "null" must not lose it."""
    arguments = {"subject": "null", "body": "true", "htmlBody": "[1]",
                 "replyToMessageId": "1234567890"}
    call("create_draft", arguments)
    call("list_drafts", {"query": "null", "pageToken": "{}"})
    assert [c[1] for c in google.calls] == [arguments, {"query": "null", "pageToken": "{}"}]
