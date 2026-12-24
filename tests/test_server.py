"""The server's Gmail tools and its manifest.

Every test here runs with the server in service on a stored sign-in (the
`server_world` fixture of conftest.py, warmed for each test), so a tool's
gate passes as it does in a running session. The sign-in itself, the four
sign-in tools and the gate are in test_server_signin.py.
"""
import inspect
import os
import json
import re
import time
import typing
from pathlib import Path

import pytest
from unittest.mock import MagicMock, patch

from helpers import send_as

# A reference of the shape Casa's broker answers a deposit with.
_REF_RE = re.compile(r"^casa-cap-[0-9a-f]{32}$")


@pytest.fixture(autouse=True)
def served(in_service):
    """The server in service. A test that puts its own client, log or
    attachment store in place does so on top of this."""
    return in_service


def _send_mocks(monkeypatch, tmp_path):
    """REST client and sent log as mocks; Google records what it is asked."""
    import server
    mock_client = MagicMock()
    mock_client.list_send_as.return_value = send_as("alias@workspace.example.com", "alias@b.com")
    mock_client.send_email.return_value = {"id": "sent-cc"}
    mock_client.reply_to_message.return_value = {"id": "reply-cc"}
    mock_log = MagicMock()
    mock_log.check.return_value = None
    # A real place for the sends lock beside the mocked log.
    mock_log.path = str(tmp_path / "sent_log.json")
    google = MagicMock()

    async def google_call(tool, arguments, **kwargs):
        google(tool, arguments, **kwargs)
        return {"id": f"google-{tool}", "threadId": "thr-1"}

    monkeypatch.setattr(server, "_client", mock_client)
    monkeypatch.setattr(server, "_log", mock_log)
    monkeypatch.setattr(server, "_google", MagicMock(call=google_call))
    return mock_client, mock_log, google


def _run(coro):
    import asyncio
    return json.loads(asyncio.run(coro))


def test_send_message_passes_from_address_to_client(monkeypatch, tmp_path):
    import server
    mock_client, _, google = _send_mocks(monkeypatch, tmp_path)
    _run(server.send_message(to=["to@b.com"], subject="Hi", body="body",
                             from_address="alias@workspace.example.com"))
    mock_client.send_email.assert_called_once_with(
        ["to@b.com"], "Hi", "body", [], from_address="alias@workspace.example.com", cc=[], bcc=[]
    )
    google.assert_not_called()


def test_send_message_without_from_address_goes_to_google(monkeypatch, tmp_path):
    import server
    mock_client, _, google = _send_mocks(monkeypatch, tmp_path)
    out = _run(server.send_message(to=["to@b.com"], subject="Hi", body="body"))
    assert out == {"message_id": "google-send_message", "already_sent": False}
    google.assert_called_once_with(
        "send_message", {"to": ["to@b.com"], "subject": "Hi", "body": "body"}, confirm="once")
    mock_client.send_email.assert_not_called()


def test_reply_passes_from_address_to_client(monkeypatch, tmp_path):
    import server
    mock_client, _, google = _send_mocks(monkeypatch, tmp_path)
    _run(server.reply(messageId="msg1", to=["a@b.com"], body="body",
                      from_address="alias@workspace.example.com"))
    mock_client.reply_to_message.assert_called_once_with(
        "msg1", ["a@b.com"], "body", [], from_address="alias@workspace.example.com", cc=[], bcc=[]
    )
    google.assert_not_called()


def test_reply_without_from_address_goes_to_google(monkeypatch, tmp_path):
    import server
    mock_client, _, google = _send_mocks(monkeypatch, tmp_path)
    _run(server.reply(messageId="msg1", to=["a@b.com"], body="body"))
    google.assert_called_once_with(
        "reply", {"messageId": "msg1", "to": ["a@b.com"], "body": "body"}, confirm="once")
    mock_client.reply_to_message.assert_not_called()


def test_send_message_passes_cc_bcc_to_client(monkeypatch, tmp_path):
    import server
    mock_client, mock_log, _ = _send_mocks(monkeypatch, tmp_path)
    _run(server.send_message(to=["to@b.com"], subject="Invoice 7", body="body", request_id="rid-1",
                             cc=["acct@b.com", "boss@b.com"], bcc=["archive@b.com"],
                             from_address="alias@b.com"))
    mock_client.send_email.assert_called_once_with(
        ["to@b.com"], "Invoice 7", "body", [], from_address="alias@b.com",
        cc=["acct@b.com", "boss@b.com"], bcc=["archive@b.com"],
    )
    # A changed cc or bcc is a new send, so both are part of the dedupe key.
    mock_log.check.assert_called_once_with("rid-1", ["to@b.com"], "Invoice 7",
                                           cc=["acct@b.com", "boss@b.com"], bcc=["archive@b.com"],
                                           reply=False)
    mock_log.record.assert_called_once_with("rid-1", "sent-cc", ["to@b.com"], "Invoice 7",
                                            cc=["acct@b.com", "boss@b.com"], bcc=["archive@b.com"])


def test_reply_passes_cc_bcc_to_client(monkeypatch, tmp_path):
    import server
    mock_client, mock_log, _ = _send_mocks(monkeypatch, tmp_path)
    _run(server.reply(messageId="msg1", to=["a@b.com"], body="body", request_id="rid-2",
                      cc=["acct@b.com"], bcc=["archive@b.com"], from_address="alias@b.com"))
    mock_client.reply_to_message.assert_called_once_with(
        "msg1", ["a@b.com"], "body", [], from_address="alias@b.com", cc=["acct@b.com"],
        bcc=["archive@b.com"],
    )
    mock_log.check.assert_called_once_with("rid-2", ["a@b.com"], "reply to msg1",
                                           cc=["acct@b.com"], bcc=["archive@b.com"], reply=True)
    mock_log.record.assert_called_once_with("rid-2", "reply-cc", ["a@b.com"], "reply to msg1",
                                            cc=["acct@b.com"], bcc=["archive@b.com"])


def _manifest():
    return json.loads(
        (Path(__file__).parent.parent / ".claude-plugin" / "plugin.json").read_text())


def test_manifest_declares_the_callback_and_no_stale_protected_tool():
    manifest = _manifest()
    assert manifest["casa"]["callbacks"] == [{"name": "oauth"}]
    names = [t["name"] for t in manifest["casa"]["protectedTools"]]
    assert "gmail_auth_complete" not in names
    assert "gmail_auth_collect" not in names        # must stay unprotected
    assert manifest["version"] == "0.21.3"


# ── v0.7.0: casa.resultContract — Casa >= 0.290.0 refuses undeclared tools ──

def _registered_tool_names():
    import asyncio
    import server
    return {t.name for t in asyncio.run(server.mcp.list_tools())}


def test_manifest_result_contract_has_exactly_version_and_tools():
    """Casa's validator (plugin_store.manifest_result_contract) refuses any
    member other than version/tools, and a refused declaration blocks
    install/update outright — worse than declaring nothing."""
    contract = _manifest()["casa"]["resultContract"]
    assert set(contract) == {"version", "tools"}
    assert contract["version"] == 1


def test_manifest_result_contract_covers_exactly_the_non_setup_tools():
    """`tools` is exhaustive: a served tool absent from it is refused before
    it runs, silently from the plugin's point of view. The setup tool is
    exempt and is deliberately not listed."""
    manifest = _manifest()
    declared = set(manifest["casa"]["resultContract"]["tools"])
    served = _registered_tool_names()
    assert manifest["casa"]["setupTool"] in served
    # Casa >= 0.318.0 admits the setup tool in the declaration as a capability
    # that delivers every slot it provides; every other tool must be there too.
    assert declared == served


# ── v0.11.0: casa.profiles — Casa >= 0.338.0 ──
# A profile is a named subset of the tools, written as bare names; Casa
# refuses a profiles declaration unless casa.provides_tools lists every
# fully qualified tool. A tool left out of provides_tools also drops out of
# the deny list Casa builds from (provides_tools - profile), so it lists all.

_READ_TOOLS = ["search_threads", "search_emails", "get_message", "get_thread",
               "get_draft", "allow_reading", "allow_reading_always", "list_attachments",
               "download_attachment", "send_attachment_to_chat", "list_send_as",
               "list_labels", "list_drafts", "list_filters"]


def _qualified(tool):
    servers = json.loads(
        (Path(__file__).parent.parent / ".mcp.json").read_text())["mcpServers"]
    return {"mcp__plugin_%s_%s__%s" % (_manifest()["name"], s, tool)
            for s in servers}


def test_manifest_provides_every_served_tool_fully_qualified():
    declared = _manifest()["casa"]["provides_tools"]
    assert len(declared) == len(set(declared))
    expected = set()
    for tool in _registered_tool_names():
        expected |= _qualified(tool)
    assert set(declared) == expected
    assert len(declared) == 43


def test_manifest_read_profile_is_exactly_the_tools_that_only_read():
    profiles = _manifest()["casa"]["profiles"]
    assert profiles == {"read": _READ_TOOLS}
    served = _registered_tool_names()
    assert set(_READ_TOOLS) <= served
    # Everything else sends, changes, saves or erases mail, or signs in.
    assert served - set(_READ_TOOLS) == {
        "send_message", "reply", "forward", "save_attachment",
        "erase_gmail", "erase_gmail_data", "setup_gmail", "gmail_auth_collect",
        "create_label", "update_label", "delete_label", "bulk_manage", "create_filter",
        "delete_filter", "label_message", "unlabel_message", "update_message_labels",
        "label_thread", "unlabel_thread", "create_draft", "update_draft",
        "untrash_message", "untrash_thread", "trash_message", "trash_thread",
        "mark_message_spam", "mark_thread_spam", "unmark_message_spam",
        "unmark_thread_spam"}


def test_manifest_profiles_pass_casas_shape_rules():
    # plugin_store.manifest_profiles and plugin_registry.PROFILE_NAME_RE,
    # Casa 0.338.0: names are not "full", tools are bare and unique, and each
    # expansion is declared in provides_tools.
    import re
    casa = _manifest()["casa"]
    for name, tools in casa["profiles"].items():
        assert name != "full"
        assert re.fullmatch(r"[a-z][a-z0-9_-]{0,23}", name)
        assert tools and len(tools) == len(set(tools))
        for t in tools:
            assert re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", t)
            assert "__" not in t and not t.startswith("mcp__")
            assert _qualified(t) <= set(casa["provides_tools"])


def test_manifest_result_contract_entries_are_safe_except_the_two_casa_delivers():
    """Every entry but setup_gmail's and send_attachment_to_chat's (pinned
    with its tests) is exactly {"result": "safe"}. setup_gmail
    is the one tool that makes a link, and Casa delivers it:
    a capability providing exactly `auth_url`, delivered as an operator link,
    consuming nothing -- the only capability shape Casa accepts on a setup tool."""
    tools = _manifest()["casa"]["resultContract"]["tools"]
    assert tools["setup_gmail"] == {
        "result": "capability", "provides": ["auth_url"],
        "delivers": {"auth_url": "operator_link"}}
    from casa_google_signin.testing import AUTH_SLOT
    assert AUTH_SLOT == "auth_url"
    assert all(entry == {"result": "safe"} for name, entry in tools.items()
               if name not in ("setup_gmail", "send_attachment_to_chat"))


def test_every_protected_tool_is_a_served_tool():
    names = [t["name"] for t in _manifest()["casa"]["protectedTools"]]
    assert set(names) <= _registered_tool_names()


# ── v0.5.1: casa.setupTool — the hand-back the consent gate was missing ────

# Casa's own grammar, copied from plugin_store.py:925 (`_SETUP_TOOL_RE`). A
# manifest that fails it raises StoreError(reason_code="setup_tool_invalid")
# from manifest_setup_tool(), which blocks install/update outright.
_CASA_SETUP_TOOL_RE = re.compile(r"^setup_[a-z0-9_]{1,64}$")


def test_manifest_declares_the_setup_tool_casa_auto_runs():
    """v0.5.0 shipped casa.callbacks but no casa.setupTool, so casa opened a
    setup episode, found nothing to dispatch ("No setup tool shipped — nothing
    to hand back") and the operator had to ask for authorization by hand."""
    manifest = _manifest()
    name = manifest["casa"]["setupTool"]
    # Grammar FIRST: a name that fails it is a hard StoreError blocking
    # install/update, which is worse than merely naming the wrong tool.
    assert _CASA_SETUP_TOOL_RE.fullmatch(name), (
        f"{name!r} fails casa's ^setup_[a-z0-9_]{{1,64}}$ — install would be "
        "rejected with setup_tool_invalid")
    assert name == "setup_gmail"


def test_the_setup_tool_is_not_protected():
    """Casa dispatches it unprompted, so a tap-approval prompt would deadlock
    the episode — the same reason gmail_auth_collect stays unprotected. The two
    sending tools must be untouched; the erasers are protected so only the
    operator's Erase tap at uninstall can run them (Casa >= 0.329.0)."""
    names = [t["name"] for t in _manifest()["casa"]["protectedTools"]]
    assert "setup_gmail" not in names
    assert names == ["send_message", "reply", "forward", "erase_gmail", "erase_gmail_data",
                     "create_filter", "delete_filter", "delete_label", "allow_reading",
                     "allow_reading_always"]


def test_the_setup_tool_exists_and_is_argument_free():
    """Casa's composed instruction says "Call it with no arguments"
    (plugin_setup_episodes._compose), so a required parameter would strand it."""
    import server
    assert inspect.signature(server.setup_gmail).parameters == {}


# --- Downloads go to Casa's handoff folder; attachments are read once ---

@pytest.fixture
def handoff(tmp_path, monkeypatch):
    import casa_handoff
    root = tmp_path / "handoff"
    root.mkdir(mode=0o770)
    monkeypatch.setenv(casa_handoff.HANDOFF_ENV, str(root))
    return str(root)


def _att_client(monkeypatch, tmp_path, *, size, data):
    import server
    from attachments import AttachmentManager
    mock_client = MagicMock()
    mock_client.find_attachment.return_value = {
        "attachment_id": "a1", "filename": "invoice Q3.pdf",
        "mime_type": "application/pdf", "size_bytes": size,
        "gmail_attachment_id": "g1"}
    mock_client.get_attachment_data.return_value = data
    monkeypatch.setattr(server, "_client", mock_client)
    monkeypatch.setattr(server, "_att", AttachmentManager(str(tmp_path / "data")))
    return mock_client


def test_download_publishes_to_the_handoff_folder_only(monkeypatch, tmp_path, handoff):
    import casa_handoff
    import server
    _att_client(monkeypatch, tmp_path, size=3, data=b"PDF")
    out = json.loads(server.download_attachment("m1", "a1"))
    assert out["path"].startswith(handoff + "/gmail/")
    assert casa_handoff.capture(out["path"]) == ("invoice Q3.pdf", b"PDF")
    assert os.listdir(server._att._cache_dir) == []


def test_download_takes_the_id_list_attachments_returned(monkeypatch, tmp_path, handoff):
    # #6: Gmail hands out a new attachmentId on each messages.get; the id
    # list_attachments returned must still download the file.
    import casa_handoff
    import server
    from attachments import AttachmentManager
    from test_gmail_client import _rotating_attachment_service, make_client
    client = make_client()
    fetches = _rotating_attachment_service(client)
    atts = client._service.users.return_value.messages.return_value.attachments.return_value
    atts.get.return_value.execute.return_value = {"data": "UERG", "size": 3}
    monkeypatch.setattr(server, "_client", client)
    monkeypatch.setattr(server, "_att", AttachmentManager(str(tmp_path / "data")))

    [invoice, _logo] = json.loads(server.list_attachments("msg1"))
    out = json.loads(server.download_attachment("msg1", invoice["attachment_id"]))
    assert casa_handoff.capture(out["path"]) == ("invoice.pdf", b"PDF")
    assert len(fetches) == 2
    atts.get.assert_called_once_with(userId="me", messageId="msg1", id="ANGjdJ-fetch1-inv")


def test_download_refuses_over_25_mb_even_with_the_limit_disabled(monkeypatch, tmp_path, handoff):
    import casa_handoff
    import server
    mc = _att_client(monkeypatch, tmp_path, size=casa_handoff.MAX_FILE_BYTES + 1, data=b"x")
    with pytest.raises(ValueError, match="handoff limit"):
        server.download_attachment("m1", "a1", max_bytes=0)
    mc.get_attachment_data.assert_not_called()


# #7: an attachment whose content Gmail sent inline (body.data, no
# attachmentId) is decoded from the message, with no further call to Google.

def _inline_client(monkeypatch, tmp_path, payload):
    import server
    from attachments import AttachmentManager
    from test_gmail_client import _message_service, make_client
    client = make_client()
    fetches = _message_service(client, payload)
    monkeypatch.setattr(server, "_client", client)
    monkeypatch.setattr(server, "_att", AttachmentManager(str(tmp_path / "data")))
    atts = client._service.users.return_value.messages.return_value.attachments.return_value
    return fetches, atts


@pytest.mark.parametrize("which", ["related", "root"])
def test_download_decodes_an_inline_attachment(monkeypatch, tmp_path, handoff, which):
    import casa_handoff
    import server
    from test_gmail_client import RECEIPT, SCAN, _related_payload, _root_inline_payload
    payload, data, name = {"related": (_related_payload, RECEIPT, "receipt.pdf"),
                           "root": (_root_inline_payload, SCAN, "scan.pdf")}[which]
    fetches, atts = _inline_client(monkeypatch, tmp_path, lambda n: payload())
    [att] = json.loads(server.list_attachments("msg1"))
    out = json.loads(server.download_attachment("msg1", att["attachment_id"]))
    assert casa_handoff.capture(out["path"]) == (name, data)
    assert out["size_bytes"] == len(data)
    assert len(fetches) == 2                 # the listing, and the download's own fetch
    atts.get.assert_not_called()


def test_download_of_inline_and_fetched_attachments_from_one_message(
        monkeypatch, tmp_path, handoff):
    import casa_handoff
    import server
    from test_gmail_client import RECEIPT, _mixed_payload
    fetches, atts = _inline_client(monkeypatch, tmp_path, _mixed_payload)
    invoice, receipt = json.loads(server.list_attachments("msg1"))
    out = json.loads(server.download_attachment("msg1", receipt["attachment_id"]))
    assert casa_handoff.capture(out["path"]) == ("receipt.pdf", RECEIPT)
    atts.get.assert_not_called()
    out = json.loads(server.download_attachment("msg1", invoice["attachment_id"]))
    assert casa_handoff.capture(out["path"]) == ("invoice.pdf", b"PDF")
    atts.get.assert_called_once_with(userId="me", messageId="msg1", id="ANGjdJ-fetch2-inv")


def _decode_spy(monkeypatch):
    import base64
    calls = []
    real = base64.urlsafe_b64decode

    def spy(data):
        calls.append(data)
        return real(data)

    monkeypatch.setattr(base64, "urlsafe_b64decode", spy)
    return calls


@pytest.mark.parametrize("max_bytes, match", [(5, "exceeds size limit"), (0, "handoff limit")])
def test_download_refuses_an_inline_attachment_over_the_limit_before_decoding(
        monkeypatch, tmp_path, handoff, max_bytes, match):
    import casa_handoff
    import server
    from test_gmail_client import _root_inline_payload
    _inline_client(monkeypatch, tmp_path,
                   lambda n: _root_inline_payload(size=casa_handoff.MAX_FILE_BYTES + 1))
    decoded = _decode_spy(monkeypatch)
    with pytest.raises(ValueError, match=match):
        server.download_attachment("msg1", "root", max_bytes=max_bytes)
    assert decoded == []


def _inline_part(data: bytes | str | None, size: int) -> dict:
    """A root part sent inline, its content `data` (None: no data at all; a
    str: the encoded text as it is), with the size Gmail declares for it."""
    from test_gmail_client import _b64_bytes
    encoded = data if isinstance(data, str) else _b64_bytes(data) if data is not None else None
    body = {"size": size} if encoded is None else {"data": encoded, "size": size}
    return {"partId": "", "mimeType": "application/pdf", "filename": "scan.pdf",
            "headers": [], "body": body}


def test_download_checks_an_inline_attachment_by_its_content_before_decoding(
        monkeypatch, tmp_path, handoff):
    """The size Gmail declares (1 byte) is below the limit, the content it
    sent (4 bytes) is not: refused before anything is decoded, as for a
    declared size over the limit. Until now the content was published."""
    import server
    _inline_client(monkeypatch, tmp_path, lambda n: _inline_part(b"%PDF", 1))
    decoded = _decode_spy(monkeypatch)
    with pytest.raises(ValueError, match="exceeds size limit of 3 bytes"):
        server.download_attachment("msg1", "root", max_bytes=3)
    assert decoded == []


def test_the_chat_checks_an_inline_attachment_by_its_content_before_decoding(
        monkeypatch, tmp_path, outbox, file_broker):
    import server
    _inline_client(monkeypatch, tmp_path, lambda n: _inline_part(b"%PDF", 1))
    monkeypatch.setattr(server, "CHAT_MAX_BYTES", 3)
    decoded = _decode_spy(monkeypatch)
    with pytest.raises(ValueError, match="20 MB"):
        server.send_attachment_to_chat("msg1", "root")
    assert decoded == []
    assert file_broker.deposits == [] and os.listdir(outbox) == []


@pytest.mark.parametrize("data", [None, b""], ids=["no-data", "empty-data"])
def test_an_inline_attachment_declared_with_bytes_but_sent_without_is_refused(
        monkeypatch, tmp_path, handoff, outbox, file_broker, data):
    """Until now it was published as an empty file."""
    import casa_handoff
    import server
    _inline_client(monkeypatch, tmp_path, lambda n: _inline_part(data, 3))
    with pytest.raises(ValueError, match="sent no content for it"):
        server.download_attachment("msg1", "root")
    with pytest.raises(ValueError, match="sent no content for it"):
        server.send_attachment_to_chat("msg1", "root")
    assert file_broker.deposits == []


UNREADABLE = {
    "padding-only": ("====", 3),
    "not-base64url": ("JV*E", 3),
    "one-character": ("J", 3),
    "padding-a-whole-quartet-does-not-need": ("YWJj=", 3),
    "padding-in-the-middle": ("YW=j", 3),
    "too-much-padding": ("YQ===", 1),
    "a-stray-character-declared-empty": ("YWJj!", 0),
    "standard-base64-declared-empty": ("YW+j", 0),
}


@pytest.mark.parametrize("case", sorted(UNREADABLE))
def test_inline_content_that_is_not_base64url_is_refused_before_the_size_checks(
        monkeypatch, tmp_path, handoff, outbox, file_broker, case):
    """Gmail sends inline content as base64url: its url-safe alphabet, and
    padding only at the end and only as much as the length needs. Anything
    else is refused as content that cannot be read, whatever size Gmail
    declares, before anything is decoded. Until now "YWJj=" was handed over
    as "abc", and "YWJj!" declared at 0 bytes passed every size check at 0
    and was then decoded leniently."""
    import server
    encoded, size = UNREADABLE[case]
    _inline_client(monkeypatch, tmp_path, lambda n: _inline_part(encoded, size))
    decoded = _decode_spy(monkeypatch)
    with pytest.raises(ValueError, match="in a form that cannot be read"):
        server.download_attachment("msg1", "root", max_bytes=1)
    with pytest.raises(ValueError, match="in a form that cannot be read"):
        server.send_attachment_to_chat("msg1", "root")
    assert decoded == [] and file_broker.deposits == []


@pytest.mark.parametrize("encoded, data", [("YWJj", b"abc"), ("YWI=", b"ab"), ("YWI", b"ab")],
                         ids=["whole-quartet", "padded", "unpadded"])
def test_readable_inline_content_is_downloaded(monkeypatch, tmp_path, handoff, encoded, data):
    """Regression control: base64url as Gmail sends it, padded or not."""
    import casa_handoff
    import server
    _inline_client(monkeypatch, tmp_path, lambda n: _inline_part(encoded, len(data)))
    out = json.loads(server.download_attachment("msg1", "root"))
    assert casa_handoff.capture(out["path"]) == ("scan.pdf", data)


def test_a_zero_byte_inline_attachment_is_downloaded(monkeypatch, tmp_path, handoff):
    """Regression control (as in #7's first version): a part that is empty
    and says so is a file of no bytes."""
    import casa_handoff
    import server
    _inline_client(monkeypatch, tmp_path, lambda n: _inline_part(b"", 0))
    out = json.loads(server.download_attachment("msg1", "root"))
    assert casa_handoff.capture(out["path"]) == ("scan.pdf", b"")
    assert out["size_bytes"] == 0


def test_send_message_attaches_handoff_bytes_and_refuses_the_token_store(monkeypatch, tmp_path, handoff):
    import asyncio
    import casa_handoff
    import server
    mc = _att_client(monkeypatch, tmp_path, size=0, data=b"")
    mc.send_email.return_value = {"id": "sent"}
    mc.list_send_as.return_value = send_as("me@b.cc")
    monkeypatch.setattr(server, "_log", MagicMock(check=MagicMock(return_value=None),
                                                  path=str(tmp_path / "sent_log.json")))
    google = MagicMock()
    monkeypatch.setattr(server, "_google", google)
    zip_path = casa_handoff.publish("accounting", "q3.zip", data=b"PK")["path"]
    asyncio.run(server.send_message(to=["a@b.cc"], subject="s", body="b",
                                    attachment_paths=[zip_path], from_address="me@b.cc"))
    assert mc.send_email.call_args.args[3] == [("q3.zip", b"PK")]

    token = tmp_path / "data" / "gmail_token.json"
    token.write_bytes(b"secret")
    mc.send_email.reset_mock()
    for from_address in ("me@b.cc", ""):       # neither backend sends
        with pytest.raises(ValueError):
            asyncio.run(server.send_message(to=["a@b.cc"], subject="s", body="b",
                                            attachment_paths=[zip_path, str(token)],
                                            from_address=from_address))
    mc.send_email.assert_not_called()
    google.call.assert_not_called()


# ── String arguments reach the tools verbatim through the SDK (#9) ─────────

# Strings that are valid JSON but not JSON strings. mcp 1.3.0's pre-parse
# json.loads()-ed every string argument, turning "1" into the int 1 (rejected
# by the str field) and '"1"' into... the raw value with its quotes. mcp 2.x
# still pre-parses, but skips parameters annotated str.
_JSON_SHAPED = ["1", "2", "1.2", "1e5", "1234567890", "true", "false", "null",
                "[]", "{}", '["a"]', '{"a": 1}', '"1"']


def _call(name, arguments):
    import asyncio
    import server
    return asyncio.run(server.mcp.call_tool(name, arguments))


@pytest.mark.parametrize("attachment_id", _JSON_SHAPED + ["root", "0.1.2"])
def test_download_attachment_receives_list_attachments_ids_verbatim(
        monkeypatch, attachment_id):
    """The part id list_attachments returns goes through the SDK's argument
    handling and reaches gmail_client unchanged — "1" stays the str "1"."""
    import server
    seen = []

    class _Stop(Exception):
        pass

    client = MagicMock()

    def find_attachment(message_id, att_id):
        seen.append((message_id, att_id))
        raise _Stop()

    client.find_attachment.side_effect = find_attachment
    monkeypatch.setattr(server, "_client", client)
    with pytest.raises(Exception):
        _call("download_attachment", {"message_id": "1234567890", "attachment_id": attachment_id})
    assert seen == [("1234567890", attachment_id)]
    assert type(seen[0][1]) is str


def test_every_str_parameter_of_every_tool_keeps_json_shaped_values():
    """No str parameter on this server is JSON-decoded before validation.
    validate_arguments is what the SDK runs on a call's arguments before the
    tool sees them."""
    import server
    checked = 0
    for tool in server.mcp._tool_manager.list_tools():
        meta = tool.fn_metadata
        for field, info in meta.arg_model.model_fields.items():
            if info.annotation is not str:
                continue
            for value in _JSON_SHAPED:
                kwargs = meta.validate_arguments({field: value} | {
                    f: {} if isinstance(i.annotation, type) and issubclass(i.annotation, dict)
                    else [] if typing.get_origin(i.annotation) is list else "x"
                    for f, i in meta.arg_model.model_fields.items()
                    if f != field and i.is_required()})
                assert kwargs[field] == value, (tool.name, field, value)
                checked += 1
    assert checked >= 15 * len(_JSON_SHAPED)


# ── One tool call at a time, on the event-loop thread ──────────────────────
# The shared Gmail service (httplib2, one connection) and the sent log's
# check → send → record assume no other call runs alongside. An overlapping
# read once produced a duplicate POST /messages/send.

def test_sync_tools_do_not_overlap(monkeypatch):
    import asyncio
    import threading
    import server
    calls = []

    def backend(name):
        def run(*args, **kwargs):
            entered = time.monotonic()
            time.sleep(0.2)
            calls.append((name, threading.get_ident(), entered, time.monotonic()))
            return []
        return run

    client = MagicMock()
    client.list_send_as.side_effect = backend("list_send_as")
    client.list_filters.side_effect = backend("list_filters")
    monkeypatch.setattr(server, "_client", client)

    async def both():
        await asyncio.gather(server.mcp.call_tool("list_send_as", {}),
                             server.mcp.call_tool("list_filters", {}))
        return threading.get_ident()

    loop_thread = asyncio.run(both())
    assert sorted(c[0] for c in calls) == ["list_filters", "list_send_as"]
    assert {c[1] for c in calls} == {loop_thread}
    first, second = sorted(calls, key=lambda c: c[2])
    assert first[3] <= second[2], (first, second)


# ── v0.13.0: protected summaries may only name required arguments ──────────
# Casa renders the summary only when every placeholder is present in the call's
# arguments (authz_grants._interpolate_summary); an optional one left out sends
# the operator the raw-arguments card instead.

def test_protected_summaries_use_only_required_args():
    import server
    for entry in _manifest()["casa"]["protectedTools"]:
        summary = entry.get("summary", "")
        params = inspect.signature(getattr(server, entry["name"])).parameters
        for name in re.findall(r"\{(\w+)\}", summary):
            assert name in params, (entry["name"], name)
            assert params[name].default is inspect.Parameter.empty, (entry["name"], name)
        assert len(summary) <= 200


def test_new_protected_summaries_are_the_designed_sentences():
    summaries = {e["name"]: e.get("summary") for e in _manifest()["casa"]["protectedTools"]}
    assert summaries["create_filter"] == "Create a Gmail filter (see the criteria)"
    assert summaries["delete_filter"] == "Delete the Gmail filter: {description}"
    assert summaries["delete_label"] == ('Delete the Gmail label "{name}" (mail stays, '
                                         'the label comes off every message)')
    assert summaries["allow_reading"] == (
        "Let the assistant read an email from an outside sender ({tool})")
    assert summaries["allow_reading_always"] == (
        "Let the assistant read mail from outside senders with {tool} for about 90 "
        "days (Google keeps this permission; it is not shown in Casa)")
    assert summaries["send_message"] == "Send an email: {subject}"
    assert summaries["reply"] == "Reply to an email"
    assert summaries["forward"] == "Forward an email"


# ── cc and bcc on send_message, reply and forward ─────────────────────────
# cc and bcc are optional, so they cannot be summary placeholders (see above:
# an absent one sends the operator the raw-arguments card for every plain
# send), and since 0.17.0 the recipients are lists, which Casa does not
# interpolate. The summaries name only scalars; Casa's approval card lists
# every argument the call carries, every recipient and a bcc included.

def test_send_reply_and_forward_take_optional_cc_and_bcc():
    import server
    for name in ("send_message", "reply", "forward"):
        params = inspect.signature(getattr(server, name)).parameters
        for field in ("cc", "bcc"):
            assert params[field].default is None, (name, field)
        assert params["to"].default is inspect.Parameter.empty, name



# --- post-cap fix: a changed cc or bcc is a new send, not a duplicate ---
# Real SentLog on disk, real GmailClient (the from_address path, which sends
# by REST) with only its socket replaced by the stand-in of helpers.py: the
# send POSTs Google received and the MIME they carried are the evidence. The
# same rules over Google's server are in test_server_google_send.py.

ALIAS = "alias@b.com"


class _Sends:
    """The send POSTs the stand-in received, counted and read as the MIME
    message each carried."""

    def __init__(self, rest):
        self._rest = rest

    @property
    def call_count(self) -> int:
        return len(self._rest.sends())

    def last_body(self) -> dict:
        return json.loads(self._rest.sends()[-1][3])


def _real_send_stack(monkeypatch, tmp_path):
    import server
    from gmail_client import GmailClient
    from helpers import RestGoogle, rest_credentials
    from sent_log import SentLog
    rest = RestGoogle()
    rest.install(monkeypatch)
    rest.GET_ANSWER = {"id": "x", "threadId": "thr1", "payload": {"headers": [
        {"name": "Subject", "value": "Hello"}, {"name": "From", "value": "alice@example.org"},
        {"name": "Message-ID", "value": "<orig@mail>"}]}}
    rest.SEND_AS = [{"sendAsEmail": ALIAS, "isPrimary": True, "isDefault": True}]
    log_path = tmp_path / "sent_log.json"
    monkeypatch.setattr(server, "_client", GmailClient(rest_credentials()))
    monkeypatch.setattr(server, "_log", SentLog(str(log_path)))
    monkeypatch.setattr(server, "_google", MagicMock())   # never reached by from_address
    return server, _Sends(rest), log_path


def _send(server, **kwargs):
    import asyncio
    return json.loads(asyncio.run(server.send_message(
        **{"to": ["to@b.com"], "subject": "S", "body": "b", "from_address": ALIAS} | kwargs)))


def _reply(server, **kwargs):
    import asyncio
    return json.loads(asyncio.run(server.reply(
        **{"messageId": "x", "to": ["alice@example.org"], "body": "b", "from_address": ALIAS}
        | kwargs)))


def _cc_of_last_send(send):
    import base64
    from email import message_from_bytes, policy
    raw = send.last_body()["raw"]
    msg = message_from_bytes(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)), policy=policy.default)
    return sorted(a.addr_spec for a in msg["Cc"].addresses) if msg["Cc"] else []


def test_same_request_id_and_same_recipients_is_already_sent(monkeypatch, tmp_path):
    server, send, _ = _real_send_stack(monkeypatch, tmp_path)
    first = _send(server, request_id="r1", cc=["a@x.com", "Bob <b@x.com>"], bcc=["h@x.com"])
    assert first["already_sent"] is False and send.call_count == 1
    # same address set: other order, other display name, domain case
    again = _send(server, request_id="r1", cc=["b@X.COM", "a@x.com"], bcc=["Hidden <h@x.com>"])
    assert again == {"message_id": first["message_id"], "already_sent": True}
    assert send.call_count == 1


@pytest.mark.parametrize("field,value", [("cc", ["a@x.com", "new@x.com"]), ("bcc", ["new@x.com"]),
                                         ("cc", ["A@x.com"])])
def test_same_request_id_with_a_changed_cc_or_bcc_sends_and_records_it(monkeypatch, tmp_path, field, value):
    server, send, _ = _real_send_stack(monkeypatch, tmp_path)
    _send(server, request_id="r1", cc=["a@x.com"])
    assert send.call_count == 1
    args = {"cc": ["a@x.com"], "bcc": []} | {field: value}
    out = _send(server, request_id="r1", **args)
    assert out["already_sent"] is False and send.call_count == 2
    if field == "cc":
        assert _cc_of_last_send(send) == sorted(value)
    # the new set is now the recorded one
    out = _send(server, request_id="r1", **args)
    assert out["already_sent"] is True and send.call_count == 2


def test_reply_with_the_same_request_id_and_an_added_cc_sends(monkeypatch, tmp_path):
    server, send, _ = _real_send_stack(monkeypatch, tmp_path)
    _reply(server, request_id="r2")
    out = _reply(server, request_id="r2")
    assert out["already_sent"] is True and send.call_count == 1
    out = _reply(server, request_id="r2", cc=["acct@b.com"])
    assert out["already_sent"] is False and send.call_count == 2
    assert _cc_of_last_send(send) == ["acct@b.com"]


def _legacy_entry(log_path, to="to@b.com", subject="S"):
    log_path.write_text(json.dumps({"r1": {"message_id": "old", "timestamp": "2026-11-15T10:00:00+00:00",
                                           "to": to, "subject": subject}}))


def test_a_legacy_entry_matches_a_call_with_no_cc_or_bcc(monkeypatch, tmp_path):
    server, send, log_path = _real_send_stack(monkeypatch, tmp_path)
    _legacy_entry(log_path)
    out = _send(server, request_id="r1")
    assert out == {"message_id": "old", "already_sent": True}
    assert send.call_count == 0


@pytest.mark.parametrize("field", ["cc", "bcc"])
def test_a_legacy_entry_does_not_match_a_call_with_cc_or_bcc(monkeypatch, tmp_path, field):
    server, send, log_path = _real_send_stack(monkeypatch, tmp_path)
    _legacy_entry(log_path)
    out = _send(server, request_id="r1", **{field: ["acct@b.com"]})
    assert out["already_sent"] is False and send.call_count == 1
    legacy, new = json.loads(log_path.read_text())["r1"]["receipts"]  # the legacy one is kept
    assert legacy["message_id"] == "old" and new[field] == ["acct@b.com"]


# ── v0.15.0: an attachment into the user's chat, delivered by Casa ─────────
# Casa's send_media takes only files in its plugin outbox, never a handoff
# path, so a downloaded attachment could not reach the chat. This tool stages
# the file in the outbox and deposits it as an `operator_file`; Casa posts it.

class _FileBroker:
    def __init__(self):
        self.deposits = []
        self.refuse = None

    def __call__(self, slot, path, *, kind, caption, filename):
        from casa_google_signin import casa_broker
        if self.refuse is not None:
            raise casa_broker.DepositFailed(self.refuse)
        self.deposits.append({"slot": slot, "path": path, "kind": kind,
                              "caption": caption, "filename": filename,
                              "bytes": Path(path).read_bytes()})
        return "casa-cap-%032x" % len(self.deposits)


@pytest.fixture
def outbox(tmp_path, monkeypatch):
    import server
    root = tmp_path / "outbox"
    root.mkdir()
    monkeypatch.setenv(server.OUTBOX_ENV, str(root))
    return root


@pytest.fixture
def file_broker(monkeypatch):
    import server
    b = _FileBroker()
    monkeypatch.setattr(server, "_deposit_file", b)
    return b


def _chat_att(monkeypatch, tmp_path, name, data, size=None):
    mc = _att_client(monkeypatch, tmp_path, size=len(data) if size is None else size,
                     data=data)
    mc.find_attachment.return_value["filename"] = name
    return mc


def test_a_pdf_attachment_is_staged_in_the_outbox_and_deposited_as_a_document(
        monkeypatch, tmp_path, outbox, file_broker):
    import server
    pdf = b"%PDF-1.7 body"
    mc = _chat_att(monkeypatch, tmp_path, "PEP-verklaring.pdf", pdf)
    out = json.loads(server.send_attachment_to_chat("m1", "a1", caption="From Jolanda"))
    mc.get_attachment_data.assert_called_once_with("m1", "g1")
    [d] = file_broker.deposits
    assert (d["slot"], d["kind"], d["filename"], d["caption"], d["bytes"]) == (
        "file", "document", "PEP-verklaring.pdf", "From Jolanda", pdf)
    # Casa claims a file only when it lies directly in the outbox, and checks
    # the staged name's extension against the kind as well as the sent name's.
    assert os.path.dirname(d["path"]) == str(outbox)
    assert d["path"].endswith(".pdf")
    assert os.listdir(outbox) == [os.path.basename(d["path"])]
    assert _REF_RE.fullmatch(out["file"])
    assert out["sent_as"] == "PEP-verklaring.pdf"


@pytest.mark.parametrize("name, data, kind", [
    ("scan.JPG", b"\xff\xd8\xff\xe0jpeg", "photo"),
    ("shot.png", b"\x89PNG\r\n\x1a\nrest", "photo"),
    ("export.csv", "a;b\nc;dé\n".encode(), "text"),
    ("bundle.zip", b"PK\x03\x04" + b"\0" * 26, "zip"),
], ids=["jpg", "png", "csv", "zip"])
def test_kinds_casa_sends_as_they_are(monkeypatch, tmp_path, outbox, file_broker,
                                      name, data, kind):
    import server
    _chat_att(monkeypatch, tmp_path, name, data)
    server.send_attachment_to_chat("m1", "a1")
    [d] = file_broker.deposits
    assert (d["kind"], d["filename"], d["bytes"], d["caption"]) == (kind, name, data, "")
    assert d["path"].endswith(os.path.splitext(name)[1].lower())


@pytest.mark.parametrize("name, data", [
    ("offerte.docx", b"PK\x03\x04" + b"word" * 10),      # zip bytes, no Office package
    ("broken.pdf", b"<html>not a pdf</html>"),            # the name lies about the bytes
    ("latin1.txt", b"caf\xe9"),                           # not UTF-8
    ("no extension", b"data"),
    ("huge.png", b"\x89PNG\r\n\x1a\n" + b"\0" * (10 * 1024 * 1024)),   # over photo's cap
], ids=["docx", "not-a-pdf", "not-utf8", "no-extension", "photo-over-cap"])
def test_anything_else_arrives_zipped_under_its_own_name(
        monkeypatch, tmp_path, outbox, file_broker, name, data):
    import io
    import zipfile
    import server
    _chat_att(monkeypatch, tmp_path, name, data)
    out = json.loads(server.send_attachment_to_chat("m1", "a1"))
    [d] = file_broker.deposits
    assert (d["kind"], d["filename"]) == ("zip", name + ".zip")
    assert d["path"].endswith(".zip")
    with zipfile.ZipFile(io.BytesIO(d["bytes"])) as z:
        assert z.namelist() == [name]
        assert z.read(name) == data
    assert out["sent_as"] == name + ".zip"


def _office_file(name, extra=b"", size=None):
    """A minimal Office Open XML package: a zip whose items include
    [Content_Types].xml, as Word, Excel and PowerPoint write it. With `size`,
    a stored padding item makes the package exactly that many bytes."""
    import io
    import zipfile

    def build(pad):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("[Content_Types].xml", '<?xml version="1.0"?><Types/>')
            z.writestr("word/document.xml" if name.endswith(".docx") else "doc.xml",
                       "<doc/>")
            if pad:
                z.writestr("media/blob.bin", pad, compress_type=zipfile.ZIP_STORED)
        return buf.getvalue()

    if size is None:
        return build(extra)
    overhead = len(build(b"\0")) - 1
    data = build(b"\0" * (size - overhead))
    assert len(data) == size
    return data


def _plain_zip():
    import io
    import zipfile
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("notes.txt", "hello")
    return buf.getvalue()


_MP3_ID3 = b"ID3\x04\x00\x00\x00\x00\x00\x00" + b"\0" * 16
_MP3_FRAME = b"\xff\xfb\x90\x64" + b"\0" * 16
_OGG_OPUS = b"OggS" + b"\0" * 24 + b"OpusHead" + b"\0" * 16


def _goes_as_is(name, data, kind):
    import server
    assert server._chat_form(name, data) == (kind, name, data)


def _goes_zipped(name, data):
    import io
    import zipfile
    import server
    kind, sent_as, payload = server._chat_form(name, data)
    assert (kind, sent_as) == ("zip", name + ".zip")
    with zipfile.ZipFile(io.BytesIO(payload)) as z:
        assert z.namelist() == [name] and z.read(name) == data


@pytest.mark.parametrize("name", ["offerte.docx", "Budget 2026.XLSX", "slides.pptx"])
def test_word_excel_and_powerpoint_files_arrive_as_they_are(
        monkeypatch, tmp_path, outbox, file_broker, name):
    import server
    data = _office_file(name)
    _chat_att(monkeypatch, tmp_path, name, data)
    out = json.loads(server.send_attachment_to_chat("m1", "a1"))
    [d] = file_broker.deposits
    assert (d["kind"], d["filename"], d["bytes"]) == ("office", name, data)
    assert d["path"].endswith(os.path.splitext(name)[1].lower())
    assert (out["kind"], out["sent_as"]) == ("office", name)


def test_an_office_package_is_office_as_docx_and_zip_as_zip():
    data = _office_file("x.docx")
    _goes_as_is("x.docx", data, "office")
    _goes_as_is("x.zip", data, "zip")


# Each case: the control goes as `office`; the same bytes under the other
# suffix, or other bytes under the same suffix, go zipped.
@pytest.mark.parametrize("control, fallback", [
    (("a.docx", _office_file("a.docx")), ("a.docx", _plain_zip())),
    (("a.docx", _office_file("a.docx")),
     ("a.docx", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 64)),   # password: not a zip
    (("a.xlsx", _office_file("a.xlsx")), ("a.xlsx", b"PK\x03\x04[Content_Types].xml")),
    (("a.pptx", _office_file("a.pptx")),
     ("a.pptx", b"MZ" + b"\0" * 40 + b"[Content_Types].xml")),          # the name, not a zip
    (("a.docx", _office_file("a.docx")), ("a.doc", _office_file("a.docx"))),
    (("a.docx", _office_file("a.docx")), ("a.docm", _office_file("a.docx"))),
], ids=["plain-zip", "password-protected", "under-30-bytes", "not-a-zip", "doc", "docm"])
def test_only_office_packages_with_office_suffixes_go_as_office(control, fallback):
    _goes_as_is(*control, "office")
    _goes_zipped(*fallback)


def test_an_office_file_at_the_20_mb_limit_is_sent_and_one_byte_over_is_refused(
        monkeypatch, tmp_path, outbox, file_broker):
    """Gmail's reported size decides first: one byte over 20 MB is refused
    before the download; exactly 20 MB is sent as it is."""
    import server
    limit = 20 * 1024 * 1024
    data = _office_file("big.docx", size=limit)
    _chat_att(monkeypatch, tmp_path, "big.docx", data)
    out = json.loads(server.send_attachment_to_chat("m1", "a1"))
    [d] = file_broker.deposits
    assert (out["kind"], d["filename"], d["bytes"]) == ("office", "big.docx", data)
    file_broker.deposits.clear()
    for f in os.listdir(outbox):
        os.unlink(outbox / f)
    mc = _chat_att(monkeypatch, tmp_path, "big.docx", data, size=limit + 1)
    with pytest.raises(ValueError, match="20 MB"):
        server.send_attachment_to_chat("m1", "a1")
    mc.get_attachment_data.assert_not_called()
    assert file_broker.deposits == [] and os.listdir(outbox) == []


def test_office_bytes_at_the_cap_go_as_office_and_one_byte_over_go_zipped():
    """When Gmail's size says 20 MB or less but the bytes are more, the file
    fits no kind and is wrapped, as an over-cap photo is."""
    limit = 20 * 1024 * 1024
    _goes_as_is("big.docx", _office_file("big.docx", size=limit), "office")
    _goes_zipped("big.docx", _office_file("big.docx", size=limit + 1))


def test_mt940_text_at_the_5_mb_cap_goes_as_text_and_one_byte_over_goes_zipped():
    limit = 5 * 1024 * 1024
    line = b":61:2612111211D12,00NTRF\r\n"
    body = (line * (limit // len(line) + 1))[:limit]
    _goes_as_is("statement.sta", body, "text")
    _goes_zipped("statement.sta", body + b"x")


@pytest.mark.parametrize("control, fallback", [
    (("statement.sta", b":20:STARTUMSE\r\n:25:12345678/0001\r\n"),
     ("statement.sta", b"\x00\x01binary")),
    (("statement.940", b":20:940S\n:61:2612111211D12,00NTRF\n"),
     ("statement.940", b"\x00\x01binary")),
], ids=["sta", "940"])
def test_mt940_statements_go_as_text_unless_the_bytes_are_not_text(control, fallback):
    _goes_as_is(*control, "text")
    _goes_zipped(*fallback)


# Each case: a valid MP3 goes as `audio`; the same name with bytes that fail
# Casa's check, or the same valid bytes under an Ogg suffix, go zipped.
@pytest.mark.parametrize("control, fallback", [
    (("song.mp3", _MP3_ID3), ("song.mp3", b"ID" + b"\0" * 16)),
    (("raw.MP3", _MP3_FRAME), ("raw.MP3", b"\xff\xf1\x50\x80" + b"\0" * 16)),   # ADTS AAC
    (("raw.mp3", _MP3_FRAME), ("raw.mp3", b"\xff\xfb\x90")),                    # too short
    (("raw.mp3", _MP3_FRAME), ("raw.mp3", b"\xff\xfb\x00\x64" + b"\0" * 16)),   # free bitrate
    (("raw.mp3", _MP3_FRAME), ("raw.mp3", b"\xff\xfb\x9c\x64" + b"\0" * 16)),   # reserved rate
    (("raw.mp3", _MP3_FRAME), ("raw.mp3", b"\xff\xeb\x90\x64" + b"\0" * 16)),   # reserved version
    (("raw.mp3", _MP3_FRAME), ("raw.mp3", b"\xff\x1b\x90\x64" + b"\0" * 16)),   # no frame sync
    (("raw.mp3", _MP3_FRAME), ("raw.mp3", b"\xfe\xfb\x90\x64" + b"\0" * 16)),   # no 0xFF
    (("song.mp3", _MP3_ID3), ("song.ogg", _MP3_ID3)),
    (("song.mp3", _MP3_ID3), ("song.oga", _MP3_ID3)),
    (("song.mp3", _MP3_ID3), ("memo.ogg", _OGG_OPUS)),     # Casa's voice kind: stays a file
], ids=["id3", "aac-as-mp3", "short-mp3", "free-bitrate", "reserved-sample-rate",
        "reserved-version", "no-sync", "no-ff", "ogg-suffix", "oga-suffix", "ogg-opus"])
def test_only_valid_mp3s_go_as_audio(control, fallback):
    _goes_as_is(*control, "audio")
    _goes_zipped(*fallback)


def test_chat_kinds_match_casas_table():
    """Extensions and caps as Casa's media_policies.py has them (Casa 0.395.0);
    a change on either side shows up here. `voice` is left out on purpose."""
    import server
    mb = 1024 * 1024
    assert {k: (set(e), c) for k, (e, c) in server.CHAT_KINDS.items()} == {
        "document": ({".pdf"}, 20 * mb),
        "photo": ({".jpg", ".jpeg", ".png"}, 10 * mb),
        "audio": ({".mp3"}, 20 * mb),
        "zip": ({".zip"}, 20 * mb),
        "text": ({".txt", ".md", ".csv", ".log", ".json", ".yaml", ".yml",
                  ".sta", ".940"}, 5 * mb),
        "office": ({".docx", ".xlsx", ".pptx"}, 20 * mb),
    }


def test_over_20_mb_is_refused_before_it_is_downloaded(
        monkeypatch, tmp_path, outbox, file_broker):
    import server
    mc = _chat_att(monkeypatch, tmp_path, "big.pdf", b"%PDF-", size=20 * 1024 * 1024 + 1)
    with pytest.raises(ValueError, match="20 MB"):
        server.send_attachment_to_chat("m1", "a1")
    mc.get_attachment_data.assert_not_called()
    assert file_broker.deposits == [] and os.listdir(outbox) == []


def test_a_file_casa_refuses_leaves_nothing_staged(
        monkeypatch, tmp_path, outbox, file_broker):
    import server
    _chat_att(monkeypatch, tmp_path, "a.pdf", b"%PDF-1")
    file_broker.refuse = "bad_caption"
    with pytest.raises(ValueError, match="bad_caption") as caught:
        server.send_attachment_to_chat("m1", "a1", caption="x\ny")
    assert "nothing was sent" in str(caught.value)
    assert os.listdir(outbox) == []


def test_no_outbox_is_said_plainly(monkeypatch, tmp_path, file_broker):
    import server
    monkeypatch.setenv(server.OUTBOX_ENV, str(tmp_path / "absent"))
    _chat_att(monkeypatch, tmp_path, "a.pdf", b"%PDF-1")
    with pytest.raises(ValueError, match="outbox"):
        server.send_attachment_to_chat("m1", "a1")
    assert file_broker.deposits == []


def test_the_kind_rules_are_casas(monkeypatch):
    """Extensions, caps and content checks are copied from Casa's
    media_policies.py; where the checkout is present, compare them."""
    import importlib.util
    import server
    src = Path.home() / "Projects/ha-casa-app/casa/rootfs/opt/casa/media_policies.py"
    if not src.exists():
        pytest.skip("no Casa checkout")
    spec = importlib.util.spec_from_file_location("casa_media_policies", src)
    casa = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(casa)
    for kind, (exts, cap) in server.CHAT_KINDS.items():
        policy = casa.MEDIA_POLICIES[kind]
        assert set(exts) <= policy.extensions and cap == policy.size_cap
    samples = [b"", b"%PDF-1", b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"PK\x03\x04",
               b"PK\x03\x04" + b"\0" * 26, b"PK\x05\x06" + b"\0" * 18, b"plain\n",
               b"caf\xe9", b"esc\x1b[0m", b"\xef\xbb\xbfbom",
               b"PK\x03\x04" + b"\0" * 26 + b"[Content_Types].xml",
               b"PK\x03\x04[Content_Types].xml", b"ID3\x04", b"\xff\xfb\x90\x64",
               b"\xff\xf1\x50\x80", b"\xff\xfb", b"\xff\xfb\x00\x64"]
    for kind in server.CHAT_KINDS:
        for s in samples:
            assert server._fits_kind(kind, s) == casa.MEDIA_POLICIES[kind].accepts(s), (kind, s)


def test_manifest_declares_the_chat_file_as_a_delivered_operator_file():
    import server
    entry = _manifest()["casa"]["resultContract"]["tools"]["send_attachment_to_chat"]
    assert entry == {"result": "capability", "provides": ["file"],
                     "delivers": {"file": "operator_file"}, "filename": True}
    assert server.FILE_SLOT == "file"


# #7: an attachment Gmail sent inline reaches the chat too.

def test_an_inline_attachment_is_sent_to_the_chat(monkeypatch, tmp_path, outbox, file_broker):
    import server
    from test_gmail_client import RECEIPT, _related_payload
    _, atts = _inline_client(monkeypatch, tmp_path, lambda n: _related_payload())
    out = json.loads(server.send_attachment_to_chat("msg1", "0.1"))
    [d] = file_broker.deposits
    assert (d["kind"], d["filename"], d["bytes"]) == ("document", "receipt.pdf", RECEIPT)
    assert out["sent_as"] == "receipt.pdf"
    atts.get.assert_not_called()


def test_an_inline_attachment_over_20_mb_is_refused_before_decoding(
        monkeypatch, tmp_path, outbox, file_broker):
    import server
    from test_gmail_client import _root_inline_payload
    _inline_client(monkeypatch, tmp_path,
                   lambda n: _root_inline_payload(size=server.CHAT_MAX_BYTES + 1))
    decoded = _decode_spy(monkeypatch)
    with pytest.raises(ValueError, match="20 MB"):
        server.send_attachment_to_chat("msg1", "root")
    assert decoded == []
    assert file_broker.deposits == [] and os.listdir(outbox) == []
