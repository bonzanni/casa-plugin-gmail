import inspect
import os
import json
import re
import time
import tempfile
import typing
from pathlib import Path

import pytest
from unittest.mock import MagicMock, patch

GOOGLE_URL = "https://accounts.google.com/o?state=s"
_REF_RE = re.compile(r"^casa-cap-[0-9a-f]{32}$")
# Every permission the plugin asks for, as a credential granted since Task 2
# records them. A credential without it is a pre-migration (legacy) grant.
FULL_GRANT = (
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.settings.basic",
)


class _Broker:
    """Casa's deposit route as `server._deposit_link` reaches it: records
    every deposit, answers with a reference of Casa's shape, or refuses with
    `refuse`'s code exactly as `casa_broker.deposit_link` raises it."""

    def __init__(self):
        self.deposits = []
        self.refuse = None

    def __call__(self, slot, url, *, label, caption):
        import casa_broker
        if self.refuse is not None:
            raise casa_broker.DepositFailed(self.refuse)
        self.deposits.append((slot, url, label, caption))
        return "casa-cap-%032x" % len(self.deposits)


@pytest.fixture(autouse=True)
def no_credential_recovery(monkeypatch):
    """These tests drive the tools and setup_gmail's decisions with the
    process state each one sets up; credential recovery itself, which runs
    first when the process is not in service, and the staged-slot check that
    holds minting back are exercised against a real store and a real second
    process in test_busy_startup.py."""
    import server
    monkeypatch.setattr(server, "_flow_recover", lambda auth, cb, wait=0.0: "none")
    monkeypatch.setattr(server, "_sign_in_waiting", lambda: False)


@pytest.fixture(autouse=True)
def broker(monkeypatch):
    import server
    b = _Broker()
    monkeypatch.setattr(server, "_deposit_link", b)
    return b


def _assert_handed_over(result):
    """The link went to Casa intact; the result carries Casa's reference in
    `auth_url` and not one byte of the URL."""
    import server
    broker = server._deposit_link
    assert broker.deposits and broker.deposits[-1][:2] == ("auth_url", GOOGLE_URL)
    assert _REF_RE.fullmatch(result["auth_url"])
    assert "accounts.google.com" not in json.dumps(result)


def _setup_authenticated(monkeypatch):
    import server
    monkeypatch.setattr(server, "_authenticated", True)


def _send_mocks(monkeypatch, tmp_path):
    """REST client and sent log as mocks; Google records what it is asked."""
    import server
    mock_client = MagicMock()
    mock_client.send_email.return_value = "sent-cc"
    mock_client.reply_to_message.return_value = "reply-cc"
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
    _setup_authenticated(monkeypatch)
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


def test_unauthenticated_tools_raise(monkeypatch):
    import server
    monkeypatch.setattr(server, "_authenticated", False)

    with pytest.raises(ValueError, match="not authenticated"):
        server.search_emails("from:me")


def test_gmail_auth_start_is_gone_and_setup_gmail_is_the_only_minter():
    """0.7.0: under casa's result contract a non-setup tool has no way to
    hand an authorization link to the operator, so the direct-request
    minter was removed and connect/reconnect goes through setup_gmail."""
    import server
    assert not hasattr(server, "gmail_auth_start")
    with pytest.raises(ValueError, match="Call setup_gmail"):
        server._require_auth()


def test_gmail_auth_collect_reports_and_rebuilds_clients(monkeypatch):
    """The rebuild is wired to activate(), so it must have happened by the time
    the tool returns — and it must be driven by the activation, not bolted on
    afterwards (which would rebuild twice, starting a second cleanup thread)."""
    import server
    from token_store import Credential

    monkeypatch.setattr(server, "GmailClient", MagicMock())
    monkeypatch.setattr(server, "AttachmentManager", MagicMock())
    monkeypatch.setattr(server, "SentLog", MagicMock())
    monkeypatch.setattr(server, "_client", None)
    monkeypatch.setattr(server, "_att", None)
    monkeypatch.setattr(server, "_log", None)
    monkeypatch.setattr(server, "_authenticated", False)

    def fake_collect(auth, cb):
        # What a real promotion does, and the only thing that does it.
        auth.activate(Credential(refresh_token="rt", flow="a" * 64,
                                 generation=1.0, account="a@b.c"))
        return {"status": "ok", "promoted": True,
                "messages": ["Gmail connected as a@b.c."]}
    monkeypatch.setattr(server, "_flow_collect", fake_collect)

    result = json.loads(server.gmail_auth_collect())

    assert result["status"] == "ok"
    assert result["messages"] == ["Gmail connected as a@b.c."]
    assert server._authenticated is True
    assert server._client is not None and server._att is not None
    assert server.GmailClient.call_count == 1        # rebuilt exactly once
    assert server.AttachmentManager.call_count == 1


def test_recover_double_activation_builds_attachment_manager_once(monkeypatch, tmp_path):
    """One recover call can activate() twice: load_active() activates
    an on-disk active credential, then reconcile_stage()'s promote() activates
    a pending stage in the same pass. AttachmentManager/SentLog are
    credential-independent and must be built exactly once; GmailClient is
    credential-derived and must be rebuilt on every activation.

    Driven through a REAL double activation — a real GmailAuth, a real
    TokenStore on disk, and the real auth_flow.recover — not a mocked
    activate() call. Only the two network-touching methods (_refresh,
    refresh_and_verify) are stubbed, since they'd otherwise hit Google.
    """
    import server
    from auth import SCOPES, GmailAuth
    from auth_flow import recover
    from token_store import Credential

    monkeypatch.setattr(server, "_client", None)
    monkeypatch.setattr(server, "_att", None)
    monkeypatch.setattr(server, "_log", None)
    monkeypatch.setattr(server, "_authenticated", False)

    mock_client_cls = MagicMock()
    mock_att_cls = MagicMock()
    mock_log_cls = MagicMock()
    monkeypatch.setattr(server, "GmailClient", mock_client_cls)
    monkeypatch.setattr(server, "AttachmentManager", mock_att_cls)
    monkeypatch.setattr(server, "SentLog", mock_log_cls)

    monkeypatch.setenv("GMAIL_CLIENT_ID", "client-id")
    monkeypatch.setenv("GMAIL_CLIENT_SECRET", "client-secret")
    monkeypatch.setenv("GMAIL_USER_EMAIL", "user@example.com")

    auth = GmailAuth(str(tmp_path))
    auth.on_activate = server._rebuild_runtime          # the real wiring

    active_flow = "a" * 64
    staged_flow = "b" * 64
    auth.store.write_active(Credential(
        refresh_token="rt-active", flow=active_flow, generation=1.0,
        account="user@example.com"))
    auth.store.stage("rt-staged", staged_flow, time.time(), tuple(SCOPES))

    monkeypatch.setattr(auth, "_refresh", lambda rt, scopes: MagicMock())
    monkeypatch.setattr(auth, "refresh_and_verify", lambda rt: "user@example.com")

    outcome = recover(auth, MagicMock())

    assert outcome == "promoted"                        # both activations ran
    assert mock_client_cls.call_count == 2               # rebuilt every time
    assert mock_att_cls.call_count == 1                  # built exactly once
    assert mock_log_cls.call_count == 1                  # built exactly once
    assert server._att is not None and server._log is not None
    assert server._authenticated is True


def test_recovery_logs_its_outcome(monkeypatch, capsys):
    """Silent recovery is how the lost-outcome bug went unnoticed."""
    import server
    monkeypatch.setattr(server, "_authenticated", False)
    monkeypatch.setattr(server, "_flow_recover", lambda auth, cb, wait=0.0: "settled")

    assert server._recover() == "settled"

    assert "settled" in capsys.readouterr().err


def test_a_recovery_that_raises_is_logged_and_reported_as_an_error(monkeypatch, capsys):
    import server
    monkeypatch.setattr(server, "_authenticated", False)

    def broken(auth, cb, wait=0.0):
        raise OSError("read-only file system")
    monkeypatch.setattr(server, "_flow_recover", broken)

    assert server._recover() == "error"
    assert "read-only file system" in capsys.readouterr().err


def test_the_runtime_rebuild_is_wired_to_activation(monkeypatch):
    """auth.py must not learn what a GmailClient is; server.py must not rebuild
    after the fact. The hook is the seam."""
    import server
    assert server._auth.on_activate is server._rebuild_runtime


def test_gmail_auth_complete_is_gone():
    import server
    assert not hasattr(server, "gmail_auth_complete")


def _manifest():
    return json.loads(
        (Path(__file__).parent.parent / ".claude-plugin" / "plugin.json").read_text())


def test_manifest_declares_the_callback_and_no_stale_protected_tool():
    manifest = _manifest()
    assert manifest["casa"]["callbacks"] == [{"name": "oauth"}]
    names = [t["name"] for t in manifest["casa"]["protectedTools"]]
    assert "gmail_auth_complete" not in names
    assert "gmail_auth_collect" not in names        # must stay unprotected
    assert manifest["version"] == "0.18.1"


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
    import server
    assert server.AUTH_SLOT == "auth_url"
    assert all(entry == {"result": "safe"} for name, entry in tools.items()
               if name not in ("setup_gmail", "send_attachment_to_chat"))


# Casa's acceptance rules for a delivered link's label and caption
# (result_broker `_text_ok`, `_caption_ok`, `_label_ok`, Casa 0.318.0).
def _casa_accepts(value, limit, *, label):
    ok = (isinstance(value, str) and 0 < len(value) <= limit and value.isprintable()
          and "://" not in value.lower() and "www." not in value.lower())
    return ok and not (label and re.search(r"\.[A-Za-z]", value))


def test_the_link_label_and_caption_are_the_designed_ones_and_casa_accepts_them():
    import server
    assert server.LINK_LABEL == "Sign in with Google"
    assert server.LINK_CAPTION == (
        "Open in a real browser, not the chat app's \u2014 Google refuses "
        "sign-in there. Casa is told when you finish.")
    assert _casa_accepts(server.LINK_LABEL, 40, label=True)
    assert _casa_accepts(server.LINK_CAPTION, 200, label=False)
    # Controls: the predicate refuses what Casa refuses.
    assert not _casa_accepts("Sign in at google.com", 40, label=True)
    assert not _casa_accepts("x" * 201, 200, label=False)
    assert not _casa_accepts("see www.x", 200, label=False)


def test_a_minted_link_is_deposited_with_the_label_and_caption(monkeypatch, broker):
    import server
    monkeypatch.setattr(server, "_authenticated", False)
    _spool(monkeypatch)
    monkeypatch.setattr(server, "_flow_start", _minting_start([]))
    result = json.loads(server.setup_gmail())
    assert broker.deposits == [("auth_url", GOOGLE_URL, server.LINK_LABEL,
                                server.LINK_CAPTION)]
    _assert_handed_over(result)
    assert sorted(result) == ["auth_url", "instructions", "redirect_uri"]


def test_a_refused_deposit_is_a_no_link_result_that_says_so(monkeypatch, broker):
    """No reference, so `auth_url` is null (Casa >= 0.319.0 passes that on);
    the state stays outstanding in Casa's spool, and the instructions say the
    link never left rather than pointing at an earlier message."""
    import server
    monkeypatch.setattr(server, "_authenticated", False)
    _spool(monkeypatch)
    monkeypatch.setattr(server, "_flow_start", _minting_start([]))
    broker.refuse = "bad_link"
    result = json.loads(server.setup_gmail())
    assert result["auth_url"] is None
    assert result["status"] == "link_not_handed_over"
    assert "bad_link" in result["instructions"]
    assert "put no link in front of the user" in result["instructions"]
    assert result["redirect_uri"].endswith("/callback/plg-gmail--oauth")
    assert "accounts.google.com" not in json.dumps(result)


def test_a_refused_deposit_on_a_revoked_connection_still_says_it_needs_authorizing(
        monkeypatch, broker):
    import server
    from auth import RefreshTerminal
    _connected_auth(monkeypatch, RefreshTerminal("invalid_grant: revoked"))
    _spool(monkeypatch)
    monkeypatch.setattr(server, "_flow_start", _minting_start([]))
    broker.refuse = "no_identity"
    result = json.loads(server.setup_gmail())
    assert result["auth_url"] is None
    assert result["status"] == "link_not_handed_over"
    assert "invalid_grant" in result["instructions"]
    assert "no_identity" in result["instructions"]


@pytest.mark.parametrize("scenario", ["mint", "reauthorize", "already_pending"])
def test_the_link_text_never_claims_the_link_arrived(monkeypatch, scenario):
    """Casa's receipt (`casa_delivery`) is the only claim that a link reached
    the user; setup_gmail cannot know, so its words claim nothing."""
    import server
    from auth import RefreshTerminal
    if scenario == "reauthorize":
        _connected_auth(monkeypatch, RefreshTerminal("invalid_grant: revoked"))
    else:
        monkeypatch.setattr(server, "_authenticated", False)
    if scenario == "already_pending":
        _spool(monkeypatch, pending=[time.time() - 30])
    else:
        _spool(monkeypatch)
        monkeypatch.setattr(server, "_flow_start", lambda auth, cb: {
            "auth_url": GOOGLE_URL,
            "redirect_uri": "https://casa.example.com/callback/plg-gmail--oauth",
            "instructions": _REAL_START_INSTRUCTIONS()})
    text = json.loads(server.setup_gmail())["instructions"].lower()
    # A pending link may never have reached Casa (the hand-off can fail after
    # minting), so only a link handed over in this call says so.
    assert ("handed to casa" in text) == (scenario != "already_pending"), scenario
    for claim in ("was sent", "been sent", "sent to", "was delivered",
                  "been delivered", "in your chat", "posted", "below",
                  "earlier message", "here is"):
        assert claim not in text, (scenario, claim)


def _REAL_START_INSTRUCTIONS():
    """The instructions `auth_flow.start` really produces."""
    import auth_flow
    cb = MagicMock()
    cb.resolve.return_value = MagicMock(redirect_uri="https://casa.example.com/cb")
    auth = MagicMock()
    auth.build_auth_url.return_value = GOOGLE_URL
    return auth_flow.start(auth, cb)["instructions"]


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


REDIRECT_URI = "https://casa.example.com/callback/plg-gmail--oauth"


def _spool(monkeypatch, *attempts, pending=()):
    """Install a stub casa spool exposing `attempts` and `pending_mint_times`.

    setup_gmail reads the spool before minting (it has to: casa's spool is the
    only record of an outstanding link), so every setup_gmail test needs one —
    the real `_cb` points at /data/callbacks and would raise CallbackUnavailable.

    Both directories are stubbed because casa fills them at different times:
    `mint()` publishes only `pending/<hash>.json`, and the matching record in
    `attempts/` appears at the next reconciliation pass, up to five minutes
    later. `pending` here is that directory's mint clocks (mtimes).
    """
    import server
    cb = MagicMock()
    cb.attempts.return_value = list(attempts)
    cb.pending_mint_times.return_value = list(pending)
    cb.resolve.return_value = MagicMock(redirect_uri=REDIRECT_URI)
    monkeypatch.setattr(server, "_cb", cb)
    return cb


def _awaiting(minted_ts, state_hash="b" * 64):
    """An `awaiting_redirect` attempt record, shaped as casa's
    callback_attempts.new_attempt builds one."""
    return {"v": 1, "state_hash": state_hash, "minted_ts": minted_ts,
            "status": "awaiting_redirect", "outcome": None, "claimed": False,
            "meta": {"kind": "gmail-oauth", "v": 1}}


def _minting_start(calls):
    def fake_start(auth, cb):
        calls.append((auth, cb))
        return {"auth_url": GOOGLE_URL,
                "redirect_uri": "https://casa.example.com/callback/plg-gmail--oauth",
                "instructions": "open it"}
    return fake_start


def test_setup_gmail_mints_a_flow_when_not_connected(monkeypatch):
    import server
    monkeypatch.setattr(server, "_authenticated", False)
    _spool(monkeypatch)
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    result = json.loads(server.setup_gmail())

    assert len(calls) == 1                      # the flow really was minted
    _assert_handed_over(result)
    assert result["redirect_uri"].endswith("/callback/plg-gmail--oauth")


# ── Fix 2: a re-dispatch must not mint a second concurrent authorization ───

def test_setup_gmail_does_not_mint_twice_while_disconnected(monkeypatch):
    """Casa's dispatch is at-least-once. The already-connected branch does not
    cover this: while the FIRST link is outstanding `_authenticated` is still
    false, so the old code minted a second independent state and a second live
    link — both usable, and both completable by the operator.

    The double models what casa's `mint()` ACTUALLY leaves behind: a file in
    `pending/` and NOTHING in `attempts/`. The attempt record is materialized
    by casa's `callback_spool_recovery` job, which runs every five minutes
    (casa_core.py) — measured at about 3 minutes on a real install. An earlier
    version of this test fabricated the attempt record at mint time, which is
    why a check that read only `attempts/` looked like it worked.
    """
    import server
    monkeypatch.setattr(server, "_authenticated", False)
    cb = _spool(monkeypatch)
    calls = []
    started = _minting_start(calls)

    def start_and_publish(auth, cb_arg):
        out = started(auth, cb_arg)
        cb.pending_mint_times.return_value = [time.time()]
        return out
    monkeypatch.setattr(server, "_flow_start", start_and_publish)

    first = json.loads(server.setup_gmail())
    second = json.loads(server.setup_gmail())          # casa re-dispatches

    assert cb.attempts.return_value == [], "the double invented an attempt record"
    assert len(calls) == 1, "a re-dispatch minted a second authorization"
    _assert_handed_over(first)
    assert second["status"] == "already_pending"
    assert second["auth_url"] is None, "a second link was handed out"
    assert len(server._deposit_link.deposits) == 1


def test_setup_gmail_defers_to_a_pending_state_with_no_attempt_record_yet(monkeypatch):
    """The blind window itself, stated directly: casa's `mint()` publishes only
    `pending/<hash>.json`, so a freshly minted flow is invisible in `attempts/`
    for up to a reconciliation interval. It is still a live link."""
    import server
    monkeypatch.setattr(server, "_authenticated", False)
    _spool(monkeypatch, pending=[time.time() - 30])   # no attempt record at all

    def must_not_mint(auth, cb):
        raise AssertionError("minted a second flow while a pending state was live")
    monkeypatch.setattr(server, "_flow_start", must_not_mint)

    result = json.loads(server.setup_gmail())
    assert result["status"] == "already_pending"


def test_already_pending_still_names_the_redirect_uri(monkeypatch):
    """The dispatched run reports in one short line and may leave the URI out,
    so asking again is how the reader gets it for Step 3.5."""
    import server
    monkeypatch.setattr(server, "_authenticated", False)
    _spool(monkeypatch, pending=[time.time() - 30])
    result = json.loads(server.setup_gmail())
    assert result["status"] == "already_pending"
    assert result["auth_url"] is None
    assert result["redirect_uri"] == REDIRECT_URI


def test_setup_gmail_mints_when_the_pending_state_is_past_casas_ttl(monkeypatch):
    """A pending file older than `PENDING_TTL_S` is a link casa's claim gate
    would refuse (`now - st.st_mtime > PENDING_TTL_S`), and casa's sweep only
    removes it every ten minutes. Never point the operator at a dead link."""
    import server
    monkeypatch.setattr(server, "_authenticated", False)
    _spool(monkeypatch, pending=[time.time() - 1801])
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    result = json.loads(server.setup_gmail())

    assert len(calls) == 1, "deferred to a pending state casa would refuse to claim"
    _assert_handed_over(result)


def test_setup_gmail_mints_when_a_pending_mint_clock_is_beyond_casas_skew(monkeypatch):
    """Casa fails closed on a materially future mtime (`st.st_mtime > now +
    SKEW_S`), so such an entry is not a link anyone can use."""
    import server
    monkeypatch.setattr(server, "_authenticated", False)
    _spool(monkeypatch, pending=[time.time() + 301])
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    json.loads(server.setup_gmail())
    assert len(calls) == 1


def test_setup_gmail_reports_an_outstanding_attempt_instead_of_minting(monkeypatch):
    """The plugin cannot reconstruct the earlier auth_url — casa's spool stores
    only the state hash — so the honest answer is that one is already out."""
    import server
    monkeypatch.setattr(server, "_authenticated", False)
    _spool(monkeypatch, _awaiting(time.time() - 60))

    def must_not_mint(auth, cb):
        raise AssertionError("minted a second flow while one was outstanding")
    monkeypatch.setattr(server, "_flow_start", must_not_mint)

    result = json.loads(server.setup_gmail())

    assert result["status"] == "already_pending"
    assert result["auth_url"] is None
    assert "still outstanding" in result["instructions"]
    assert "sent" not in result["instructions"]


def test_setup_gmail_mints_when_the_outstanding_attempt_is_past_casas_ttl(monkeypatch):
    """casa's PENDING_TTL_S is 1800s and its claim gate refuses an older state
    outright, but the sweep that retires it runs only every 10 minutes — so a
    DEAD flow still reads `awaiting_redirect` for up to ~40 minutes. Trusting
    the status alone would send the operator to a link that cannot work."""
    import server
    monkeypatch.setattr(server, "_authenticated", False)
    _spool(monkeypatch, _awaiting(time.time() - 1801))
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    result = json.loads(server.setup_gmail())

    assert len(calls) == 1, "deferred to an attempt casa would refuse to claim"
    _assert_handed_over(result)


def test_setup_gmail_mints_when_the_outstanding_attempt_has_no_mint_clock(monkeypatch):
    """`minted_ts` is legitimately None on a legacy or consumer-held record.
    Liveness cannot be established, so it must not read as pending."""
    import server
    monkeypatch.setattr(server, "_authenticated", False)
    _spool(monkeypatch, _awaiting(None))
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    json.loads(server.setup_gmail())
    assert len(calls) == 1


def test_setup_gmail_mints_when_the_only_attempt_already_has_its_result(monkeypatch):
    """`result_ready` is waiting on gmail_auth_collect, not on the browser —
    it is not an outstanding link, so it must not suppress a mint."""
    import server
    monkeypatch.setattr(server, "_authenticated", False)
    ready = _awaiting(time.time() - 60)
    ready["status"] = "result_ready"
    _spool(monkeypatch, ready)
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    json.loads(server.setup_gmail())
    assert len(calls) == 1


def test_a_boolean_mint_clock_is_never_live(monkeypatch):
    """`True` is an `int` in Python, so without the bool guard it would read as
    the clock `1` — and at these coordinates that is a LIVE mint, as the first
    assertion shows. The guard, not the arithmetic, is what rejects it."""
    import server
    assert server._mint_is_live(1.0, 100.0) is True        # same clock, as a float
    assert server._mint_is_live(True, 100.0) is False      # a bool is not a clock


def test_setup_gmail_is_idempotent_when_already_connected(monkeypatch):
    """Casa's authoring doctrine requires idempotence and casa may re-dispatch.
    A second run must not mint a second flow or re-authorize."""
    import server
    from token_store import Credential

    mock_auth = MagicMock()
    mock_auth.store.dir = _MOCK_STORE_DIR       # setup takes the collect lock there
    mock_auth.subject_email = "user@example.com"
    mock_auth.active_generation = 1.0       # the credential below is the one in service
    mock_auth.active_refresh_token = "rt"
    mock_auth.store.load_active.return_value = Credential(
        refresh_token="rt", flow="a" * 64, generation=1.0,
        account="user@example.com", scopes=FULL_GRANT)
    monkeypatch.setattr(server, "_auth", mock_auth)
    monkeypatch.setattr(server, "_authenticated", True)
    _spool(monkeypatch)

    def must_not_mint(auth, cb):
        raise AssertionError("setup_gmail minted a flow while already connected")
    monkeypatch.setattr(server, "_flow_start", must_not_mint)

    result = json.loads(server.setup_gmail())

    assert result["status"] == "already_connected"
    assert result["auth_url"] is None           # no link: Casa passes it unchanged
    assert result["account"] == "user@example.com"
    # The claim is checked, not assumed: a live connection is one that refreshes.
    mock_auth.probe_refresh.assert_called_once_with("rt", FULL_GRANT)
    # A runtime already in service is left alone. Re-activating would swap the
    # live GmailClient for one that has to fetch an access token again, and
    # would run the on_activate hook a second time, for nothing.
    mock_auth.activate.assert_not_called()


# ── Fix 3: "already connected" must mean the credential still works ────────

# A real directory for the collect lock of a mocked GmailAuth's store; removed
# when the test run ends.
_MOCK_STORE_TMP = tempfile.TemporaryDirectory(prefix="gmail-mock-store-")
_MOCK_STORE_DIR = Path(_MOCK_STORE_TMP.name)


def _connected_auth(monkeypatch, probe_error=None):
    import server
    from token_store import Credential
    mock_auth = MagicMock()
    mock_auth.store.dir = _MOCK_STORE_DIR       # setup takes the collect lock there
    mock_auth.subject_email = "user@example.com"
    mock_auth.active_generation = 1.0       # the credential below is the one in service
    mock_auth.active_refresh_token = "rt"
    mock_auth.store.load_active.return_value = Credential(
        refresh_token="rt", flow="a" * 64, generation=1.0,
        account="user@example.com", scopes=FULL_GRANT)
    if probe_error is not None:
        mock_auth.probe_refresh.side_effect = probe_error
    monkeypatch.setattr(server, "_auth", mock_auth)
    monkeypatch.setattr(server, "_authenticated", True)
    return mock_auth


def test_setup_gmail_mints_a_recovery_link_when_the_stored_token_is_revoked(monkeypatch):
    """`_authenticated` is set once at activation and never cleared, and the
    on-disk account still matches after a revocation — so the old code reported
    `already_connected` and minted nothing at the exact moment Gmail was
    failing and the operator (who did not ask for this call) needed a link."""
    import server
    from auth import RefreshTerminal

    mock_auth = _connected_auth(
        monkeypatch, RefreshTerminal("invalid_grant: Token has been expired or revoked."))
    _spool(monkeypatch)
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    result = json.loads(server.setup_gmail())

    assert result.get("status") != "already_connected"
    assert len(calls) == 1, "a revoked credential produced no recovery link"
    _assert_handed_over(result)
    assert result["status"] == "reauthorization_needed"
    assert "invalid_grant" in result["instructions"]
    # Never destroy a credential here — reaping is load_active's job.
    mock_auth.store.remove_active.assert_not_called()


# ── Re-consent: a grant from before gmail.compose was requested ──────────

def test_setup_with_live_legacy_grant_issues_link(monkeypatch):
    """A credential stored before the plugin asked for gmail.compose records no
    scopes. It still refreshes, so the REST tools keep working on it, but the
    new permission has to be granted once: setup_gmail hands over a re-consent
    link and leaves the working credential exactly where it is."""
    import server
    from token_store import Credential

    legacy = Credential(refresh_token="rt", flow="a" * 64, generation=1.0,
                        account="user@example.com")
    mock_auth = MagicMock()
    mock_auth.store.dir = _MOCK_STORE_DIR       # setup takes the collect lock there
    mock_auth.subject_email = "user@example.com"
    mock_auth.active_generation = 1.0       # the credential below is the one in service
    mock_auth.active_refresh_token = "rt"
    mock_auth.store.load_active.return_value = legacy
    monkeypatch.setattr(server, "_auth", mock_auth)
    monkeypatch.setattr(server, "_authenticated", True)
    _spool(monkeypatch)
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    result = json.loads(server.setup_gmail())

    assert result["status"] == "permissions_update_needed"
    assert len(calls) == 1, "a legacy grant produced no re-consent link"
    _assert_handed_over(result)
    assert result["redirect_uri"].endswith("/callback/plg-gmail--oauth")
    assert result["missing_permissions"] == [
        "gmail.modify", "gmail.compose", "gmail.send", "gmail.settings.basic"]
    assert mock_auth.probe_refresh.call_count == 1
    # The working credential is untouched: not removed, not replaced, and the
    # runtime already in service is left alone.
    mock_auth.store.remove_active.assert_not_called()
    mock_auth.store.write_active.assert_not_called()
    mock_auth.activate.assert_not_called()


def test_setup_with_live_partial_grant_names_only_what_is_missing(monkeypatch):
    import server
    from token_store import Credential

    partial = tuple(s for s in FULL_GRANT if not s.endswith("gmail.compose"))
    mock_auth = MagicMock()
    mock_auth.store.dir = _MOCK_STORE_DIR       # setup takes the collect lock there
    mock_auth.subject_email = "user@example.com"
    mock_auth.active_generation = 1.0       # the credential below is the one in service
    mock_auth.active_refresh_token = "rt"
    mock_auth.store.load_active.return_value = Credential(
        refresh_token="rt", flow="a" * 64, generation=1.0,
        account="user@example.com", scopes=partial)
    monkeypatch.setattr(server, "_auth", mock_auth)
    monkeypatch.setattr(server, "_authenticated", True)
    _spool(monkeypatch)
    monkeypatch.setattr(server, "_flow_start", _minting_start([]))

    result = json.loads(server.setup_gmail())

    assert result["status"] == "permissions_update_needed"
    assert result["missing_permissions"] == ["gmail.compose"]
    assert "gmail.compose" in result["instructions"]


def test_setup_with_full_grant_is_already_connected(monkeypatch):
    import server

    _connected_auth(monkeypatch)                    # FULL_GRANT, probe live
    _spool(monkeypatch)

    def must_not_mint(auth, cb):
        raise AssertionError("a full grant minted a re-consent link")
    monkeypatch.setattr(server, "_flow_start", must_not_mint)

    result = json.loads(server.setup_gmail())

    assert result["status"] == "already_connected"
    assert result["auth_url"] is None
    assert "missing_permissions" not in result


def test_setup_with_legacy_grant_does_not_mint_twice(monkeypatch):
    """The re-consent link is issued once: while it is outstanding a
    re-dispatch reports it instead of minting a second live sign-in."""
    import server
    from token_store import Credential

    mock_auth = MagicMock()
    mock_auth.store.dir = _MOCK_STORE_DIR       # setup takes the collect lock there
    mock_auth.subject_email = "user@example.com"
    mock_auth.active_generation = 1.0       # the credential below is the one in service
    mock_auth.active_refresh_token = "rt"
    mock_auth.store.load_active.return_value = Credential(
        refresh_token="rt", flow="a" * 64, generation=1.0,
        account="user@example.com")
    monkeypatch.setattr(server, "_auth", mock_auth)
    monkeypatch.setattr(server, "_authenticated", True)
    _spool(monkeypatch, pending=[time.time() - 60])

    def must_not_mint(auth, cb):
        raise AssertionError("minted a second re-consent link")
    monkeypatch.setattr(server, "_flow_start", must_not_mint)

    result = json.loads(server.setup_gmail())

    assert result["status"] == "already_pending"
    assert result["auth_url"] is None


def test_refresh_invalid_scope_issues_link(monkeypatch):
    """`invalid_scope` at refresh is a grant short of a permission, not a
    rejected client: a re-consent fixes it, so a link is issued — unlike
    `configuration_error`, which must not mint."""
    import server
    from auth import RefreshScopeError

    mock_auth = _connected_auth(
        monkeypatch, RefreshScopeError("invalid_scope: Bad Request"))
    _spool(monkeypatch)
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    result = json.loads(server.setup_gmail())

    assert result["status"] == "permissions_update_needed"
    assert len(calls) == 1
    _assert_handed_over(result)
    assert "redirect_uri" in result
    mock_auth.store.remove_active.assert_not_called()
    # The refresh failed: nothing says Gmail works, and the refusal is named.
    assert "keeps working" not in result["instructions"]
    assert "Google refused the refresh" in result["instructions"]
    assert "re-consent is needed to renew access" in result["instructions"]
    assert "cannot be used" not in result["instructions"]   # a warm session still reads
    # The grant records every scope, and Google did not say which it
    # refused: nothing is named as missing.
    assert result["missing_permissions"] == []
    assert "()" not in result["instructions"]


def test_refused_scope_link_not_handed_over_does_not_say_gmail_works(monkeypatch, broker):
    import server
    from auth import RefreshScopeError
    _connected_auth(monkeypatch, RefreshScopeError("invalid_scope: Bad Request"))
    _spool(monkeypatch)
    monkeypatch.setattr(server, "_flow_start", _minting_start([]))
    broker.refuse = "deposit_refused"

    result = json.loads(server.setup_gmail())

    assert result["status"] == "link_not_handed_over"
    assert "still works" not in result["instructions"]
    assert "Google refused the refresh" in result["instructions"]
    assert "re-consent is needed to renew access" in result["instructions"]
    assert "cannot be used" not in result["instructions"]
    assert "gmail.compose" not in result["instructions"]       # not known to be missing


def test_permissions_update_link_refused_by_casa_says_so(monkeypatch, broker):
    import server
    from token_store import Credential

    mock_auth = MagicMock()
    mock_auth.store.dir = _MOCK_STORE_DIR       # setup takes the collect lock there
    mock_auth.subject_email = "user@example.com"
    mock_auth.active_generation = 1.0       # the credential below is the one in service
    mock_auth.active_refresh_token = "rt"
    mock_auth.store.load_active.return_value = Credential(
        refresh_token="rt", flow="a" * 64, generation=1.0,
        account="user@example.com")
    monkeypatch.setattr(server, "_auth", mock_auth)
    monkeypatch.setattr(server, "_authenticated", True)
    _spool(monkeypatch)
    monkeypatch.setattr(server, "_flow_start", _minting_start([]))
    broker.refuse = "deposit_refused"

    result = json.loads(server.setup_gmail())

    assert result["status"] == "link_not_handed_over"
    assert result["auth_url"] is None
    assert "gmail.compose" in result["instructions"]
    assert "still works" in result["instructions"]      # the probe succeeded


def test_rest_tools_work_on_old_grant(monkeypatch, tmp_path):
    """A v2 credential file, as every install before this release has it, on
    the real store, the real GmailAuth and real google-auth Credentials. Only
    the wire is replaced: the token endpoint and Gmail's REST endpoint.

    The refresh must carry no `scope` parameter (asking for the new scope on
    an old grant fails `invalid_scope`), and list_send_as must reach Gmail's
    REST API with the access token that refresh returned."""
    import server
    import auth_flow
    import httplib2
    from auth import GmailAuth
    from google.auth.transport import requests as ga_requests

    for key, val in {"GMAIL_CLIENT_ID": "client-id",
                     "GMAIL_CLIENT_SECRET": "client-secret",
                     "GMAIL_USER_EMAIL": "user@example.com"}.items():
        monkeypatch.setenv(key, val)
    (tmp_path / "oauth_token.json").write_text(json.dumps({
        "v": 2, "refresh_token": "rt-v2", "flow": "a" * 64,
        "generation": 5.0, "account": "user@example.com",
        "committed_ts": 1.0}))

    auth = GmailAuth(str(tmp_path))
    auth.read_env()
    auth.on_activate = server._rebuild_runtime
    monkeypatch.setattr(server, "_auth", auth)
    monkeypatch.setattr(server, "PLUGIN_DATA", str(tmp_path))
    monkeypatch.setattr(server, "_authenticated", False)
    monkeypatch.setattr(server, "_client", None)
    monkeypatch.setattr(server, "_att", None)
    monkeypatch.setattr(server, "_log", None)
    monkeypatch.setattr(server, "AttachmentManager", MagicMock())
    monkeypatch.setattr(server, "SentLog", MagicMock())
    monkeypatch.setattr(server, "_flow_recover", auth_flow.recover)
    monkeypatch.setattr(server, "_cb", MagicMock())

    token_requests = []

    class _TokenResponse:
        status = 200
        headers = {"content-type": "application/json"}
        data = json.dumps({"access_token": "at-legacy", "expires_in": 3600,
                           "token_type": "Bearer"}).encode()

    def token_endpoint(self, url, method="GET", body=None, headers=None, **kw):
        token_requests.append(body if isinstance(body, str) else body.decode())
        return _TokenResponse()
    monkeypatch.setattr(ga_requests.Request, "__call__", token_endpoint)

    rest_requests = []

    def gmail_rest(self, uri, method="GET", body=None, headers=None, **kw):
        rest_requests.append((uri, dict(headers or {})))
        payload = {"sendAs": [{"sendAsEmail": "user@example.com",
                               "isPrimary": True,
                               "verificationStatus": "accepted"}]}
        return (httplib2.Response({"status": "200",
                                   "content-type": "application/json"}),
                json.dumps(payload).encode())
    monkeypatch.setattr(httplib2.Http, "request", gmail_rest)

    aliases = json.loads(server.list_send_as())

    assert token_requests, "the stored credential was never refreshed"
    assert all("scope" not in body for body in token_requests), \
        "an old grant was refreshed asking for scopes it does not carry"
    assert len(rest_requests) == 1
    uri, headers = rest_requests[0]
    assert "/gmail/v1/users/me/settings/sendAs" in uri
    assert headers.get("authorization") == "Bearer at-legacy"
    assert aliases and aliases[0]["send_as_email"] == "user@example.com"
    assert auth.active_scopes == ()


def test_setup_gmail_does_not_mint_on_a_transient_refresh_failure(monkeypatch):
    """The RefreshTerminal/RefreshRetryable split is exactly this distinction: a
    Google 5xx or a network blip must not trigger a re-authorization."""
    import server
    from auth import RefreshRetryable

    mock_auth = _connected_auth(
        monkeypatch, RefreshRetryable("temporarily_unavailable"))
    _spool(monkeypatch)

    def must_not_mint(auth, cb):
        raise AssertionError("a transient refresh failure minted a new flow")
    monkeypatch.setattr(server, "_flow_start", must_not_mint)

    result = json.loads(server.setup_gmail())

    assert result["status"] == "retry_later"
    assert result["auth_url"] is None
    assert result["account"] == "user@example.com"
    assert "temporarily_unavailable" in result["instructions"]
    mock_auth.store.remove_active.assert_not_called()


def test_setup_gmail_reports_a_rejected_client_as_configuration_not_revocation(
        monkeypatch):
    """Rotate the OAuth client secret and Google answers `invalid_client`. The
    refresh token is fine — and a fresh flow could not complete either, because
    its code exchange uses the same rejected secret. So: no revocation claim,
    and no link."""
    import server
    from auth import RefreshConfigError

    mock_auth = _connected_auth(
        monkeypatch, RefreshConfigError("invalid_client: Unauthorized"))
    _spool(monkeypatch)

    def must_not_mint(auth, cb):
        raise AssertionError("a configuration error minted an unusable flow")
    monkeypatch.setattr(server, "_flow_start", must_not_mint)

    result = json.loads(server.setup_gmail())

    assert result["status"] == "configuration_error"
    assert result["auth_url"] is None
    assert result["status"] != "reauthorization_needed"
    assert "invalid_client" in result["instructions"]
    assert "GMAIL_CLIENT_SECRET" in result["instructions"]
    mock_auth.store.remove_active.assert_not_called()


def test_the_configuration_error_instructions_require_a_new_session(monkeypatch):
    """SKILL.md has the agent relay these `instructions` VERBATIM, so this
    string is not a diagnostic — it IS what the operator hears, and it is the
    only recovery advice they get.

    `read_env()` copied GMAIL_CLIENT_ID / GMAIL_CLIENT_SECRET into process
    memory once at startup and nothing re-reads them, so "correct them and run
    setup_gmail again" is an instruction to loop forever: every later probe
    uses the cached secret. The README was corrected to say so; this string,
    which the README's own skill mandates relaying word for word, still carried
    the promise the README had just dropped. Pinned on the emitted payload
    rather than the source text, because the payload is what ships."""
    import server
    from auth import RefreshConfigError

    _connected_auth(monkeypatch, RefreshConfigError("invalid_client: Unauthorized"))
    _spool(monkeypatch)

    def must_not_mint(auth, cb):
        raise AssertionError("a configuration error minted an unusable flow")
    monkeypatch.setattr(server, "_flow_start", must_not_mint)

    instructions = json.loads(server.setup_gmail())["instructions"]

    assert "new session" in instructions, \
        "the operator is never told what actually picks up the corrected values"
    assert "restart" in instructions
    # ...and it must not stop at "fix it and run me again", which is precisely
    # the advice that cannot work.
    assert "run setup_gmail again" not in instructions


def test_setup_gmail_treats_an_unclassified_probe_failure_as_transient(monkeypatch):
    """Ambiguity must never mint or destroy — the same policy load_active
    applies to an error it cannot classify."""
    import server

    mock_auth = _connected_auth(monkeypatch, ValueError("something odd"))
    _spool(monkeypatch)

    def must_not_mint(auth, cb):
        raise AssertionError("an unclassified failure minted a new flow")
    monkeypatch.setattr(server, "_flow_start", must_not_mint)

    result = json.loads(server.setup_gmail())

    assert result["status"] == "retry_later"
    mock_auth.store.remove_active.assert_not_called()


def test_setup_gmail_mints_when_the_active_credential_is_another_account(monkeypatch):
    """"Already connected" is an account match, not merely a live credential:
    a credential for the wrong inbox is exactly the case needing re-auth."""
    import server
    from token_store import Credential

    mock_auth = MagicMock()
    mock_auth.store.dir = _MOCK_STORE_DIR       # setup takes the collect lock there
    mock_auth.subject_email = "user@example.com"
    mock_auth.active_generation = 1.0       # the credential below is the one in service
    mock_auth.active_refresh_token = "rt"
    mock_auth.store.load_active.return_value = Credential(
        refresh_token="rt", flow="a" * 64, generation=1.0,
        account="someone.else@example.com")
    monkeypatch.setattr(server, "_auth", mock_auth)
    monkeypatch.setattr(server, "_authenticated", True)
    _spool(monkeypatch)
    monkeypatch.setattr(server, "_flow_start", lambda auth, cb: {
        "auth_url": "https://accounts.google.com/o?state=s",
        "redirect_uri": "https://casa.example.com/callback/plg-gmail--oauth",
        "instructions": "open it"})

    result = json.loads(server.setup_gmail())
    _assert_handed_over(result)
    assert "status" not in result


# ── Fix 4: decide from the DURABLE store, not from runtime activation ──────
#
# Every one of the three fixes above was the same defect wearing a new hat: a
# guard that covered one path and missed its sibling, because setup_gmail
# decided from `_authenticated` — a fact about whether THIS PROCESS's startup
# happened to succeed — instead of from what is on disk. The classification
# above sat behind `_connected_credential`, which returned None whenever
# `_authenticated` was false, so on the restart path every check was skipped
# and setup_gmail minted a link that could not complete.
#
# `load_active` reaches that state on purpose: a rejected client, a transient
# refresh failure, an unconfirmable account and a failed runtime rebuild all
# RETAIN the credential and return False (auth.py). The tests below are that
# state — credential on disk, runtime inactive — one per probe verdict.

def _restart_auth(monkeypatch, tmp_path, probe_error=None, activate_error=None):
    """A retained credential, an INACTIVE runtime.

    Nothing here is exotic — it is exactly what a restart leaves behind after
    `load_active` retains the token and returns False.
    """
    import server
    from token_store import Credential

    cred = Credential(refresh_token="rt", flow="a" * 64, generation=1.0,
                      account="user@example.com", scopes=FULL_GRANT)
    mock_auth = MagicMock()
    mock_auth.store.dir = _MOCK_STORE_DIR       # setup takes the collect lock there
    mock_auth.subject_email = "user@example.com"
    mock_auth.active_generation = 1.0       # the credential below is the one in service
    mock_auth.active_refresh_token = "rt"
    mock_auth.store.load_active.return_value = cred
    mock_auth.store.dir = tmp_path          # setup activates under the collect lock there
    if probe_error is not None:
        mock_auth.probe_refresh.side_effect = probe_error
    if activate_error is not None:
        mock_auth.activate.side_effect = activate_error
    monkeypatch.setattr(server, "_auth", mock_auth)
    monkeypatch.setattr(server, "_authenticated", False)   # post-restart
    return mock_auth, cred


def test_setup_gmail_reports_configuration_error_after_a_restart(monkeypatch, tmp_path):
    """THE reproduction. A rotated `GMAIL_CLIENT_SECRET` makes `load_active`
    raise RefreshConfigError, retain the token and return False — so on the next
    restart `_authenticated` is false. The classification was gated on it, so
    setup_gmail skipped the probe entirely and minted: one mint, zero probes,
    and a link whose code exchange uses the same rejected secret."""
    import server
    from auth import RefreshConfigError

    mock_auth, _ = _restart_auth(
        monkeypatch, tmp_path, probe_error=RefreshConfigError("invalid_client: Unauthorized"))
    _spool(monkeypatch)
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    result = json.loads(server.setup_gmail())

    assert result["status"] == "configuration_error"
    # Counts, not just the status: the bug WAS mint=1/probe=0 while the status
    # string read plausibly ("authorization_needed" from a real mint).
    assert len(calls) == 0, "minted a link its own client credentials would reject"
    assert mock_auth.probe_refresh.call_count == 1, "never probed the stored token"
    assert "invalid_client" in result["instructions"]
    assert "GMAIL_CLIENT_SECRET" in result["instructions"]
    assert result["auth_url"] is None
    mock_auth.store.remove_active.assert_not_called()


def test_setup_gmail_mints_a_recovery_link_after_a_restart_when_revoked(monkeypatch, tmp_path):
    """The same on-disk state with the opposite verdict: deciding from the store
    must still mint when the grant really is dead. `load_active` removes such a
    token, but not if the revocation happened after it ran."""
    import server
    from auth import RefreshTerminal

    mock_auth, _ = _restart_auth(
        monkeypatch, tmp_path,
        probe_error=RefreshTerminal("invalid_grant: Token has been expired or revoked."))
    _spool(monkeypatch)
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    result = json.loads(server.setup_gmail())

    assert result["status"] == "reauthorization_needed"
    assert len(calls) == 1, "a revoked credential produced no recovery link"
    assert mock_auth.probe_refresh.call_count == 1
    _assert_handed_over(result)
    assert "invalid_grant" in result["instructions"]
    mock_auth.store.remove_active.assert_not_called()


def test_setup_gmail_does_not_mint_after_a_restart_on_a_transient_failure(monkeypatch, tmp_path):
    """A Google 5xx during startup leaves exactly this state too. Ambiguity must
    not mint: the credential is presumed good and is untouched."""
    import server
    from auth import RefreshRetryable

    mock_auth, _ = _restart_auth(
        monkeypatch, tmp_path, probe_error=RefreshRetryable("temporarily_unavailable"))
    _spool(monkeypatch)
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    result = json.loads(server.setup_gmail())

    assert result["status"] == "retry_later"
    assert len(calls) == 0, "a transient failure minted a re-authorization"
    assert mock_auth.probe_refresh.call_count == 1
    assert result["account"] == "user@example.com"
    assert "temporarily_unavailable" in result["instructions"]
    mock_auth.store.remove_active.assert_not_called()


def test_setup_gmail_puts_a_live_credential_back_into_service_after_a_restart(
        monkeypatch, tmp_path):
    """The design question, answered: REPAIR, then report.

    The credential probes live and matches — the operator has fixed the
    configuration and restarted, or the outage that blocked startup has passed.
    Reporting "already connected" and stopping would be true of the store and
    false of every Gmail tool, which keeps raising "Gmail is not authenticated"
    until someone restarts the process. `activate()` is what ends that, and its
    `on_activate` hook rebuilds the runtime; both are idempotent."""
    import server

    mock_auth, cred = _restart_auth(monkeypatch, tmp_path)          # probe succeeds
    _spool(monkeypatch)
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    result = json.loads(server.setup_gmail())

    assert result["status"] == "already_connected"
    assert result["account"] == "user@example.com"
    assert len(calls) == 0, "minted a link for a credential that still works"
    assert mock_auth.probe_refresh.call_count == 1
    # Repaired, not merely reported: without this the status is a claim the
    # Gmail tools cannot honour.
    mock_auth.activate.assert_called_once_with(cred)


def test_setup_gmail_does_not_claim_connected_when_activation_fails(monkeypatch, tmp_path):
    """`activate()` runs the runtime rebuild and is allowed to raise. Then the
    honest answer is not "connected" — and not `retry_later` either, since
    nothing about Google is at fault. It is the same shape as a closed callback
    route: automatic setup did not complete, nothing was authorized, retry when
    the local cause is fixed."""
    import server

    mock_auth, _ = _restart_auth(monkeypatch, tmp_path,
                                 activate_error=OSError("no space left on device"))
    _spool(monkeypatch)
    calls = []
    monkeypatch.setattr(server, "_flow_start", _minting_start(calls))

    result = json.loads(server.setup_gmail())

    assert result["status"] == "unavailable"
    assert result["status"] != "already_connected"
    assert len(calls) == 0, "a failed runtime rebuild minted a needless link"
    assert mock_auth.probe_refresh.call_count == 1
    assert "no space left on device" in result["instructions"]
    assert result["auth_url"] is None
    mock_auth.store.remove_active.assert_not_called()


def test_setup_gmail_surfaces_callback_unavailable_instead_of_raising(monkeypatch):
    """Casa dispatched this unprompted, so a raise reaches the operator as a
    bare tool error explaining nothing, and since 0.7.0 it is the only tool
    that mints a link — so this returns the reason as its result."""
    import server
    from casa_callback import CallbackUnavailable

    monkeypatch.setattr(server, "_authenticated", False)
    _spool(monkeypatch)          # route open enough to read: the mint is what fails

    def boom(auth, cb):
        raise CallbackUnavailable("route not open: callback_no_target ...")
    monkeypatch.setattr(server, "_flow_start", boom)

    result = json.loads(server.setup_gmail())          # must not raise
    assert result["auth_url"] is None
    assert result["status"] == "unavailable"
    assert "callback_no_target" in result["instructions"]


def test_already_connected_says_an_update_does_not_change_the_authorization(monkeypatch):
    """The one copy of the invariant a caller is guaranteed to see.

    SKILL.md's body is loaded only when its description matches the turn, and
    it has been seen absent even on turns that called this tool —
    but a tool RESULT is always in context. So the statement that an update
    left the authorization alone has to travel in `instructions`, not only in
    the skill: this is what answers a hand-back claiming the integration is
    dead after an update.

    Asserted on the tool's output rather than on the source text, because what
    the operator hears is the only thing that matters."""
    import server
    from token_store import Credential

    mock_auth = MagicMock()
    mock_auth.store.dir = _MOCK_STORE_DIR       # setup takes the collect lock there
    mock_auth.subject_email = "user@example.com"
    mock_auth.active_generation = 1.0       # the credential below is the one in service
    mock_auth.active_refresh_token = "rt"
    mock_auth.store.load_active.return_value = Credential(
        refresh_token="rt", flow="a" * 64, generation=1.0,
        account="user@example.com", scopes=FULL_GRANT)
    monkeypatch.setattr(server, "_auth", mock_auth)
    monkeypatch.setattr(server, "_authenticated", True)
    _spool(monkeypatch)

    result = json.loads(server.setup_gmail())

    assert result["status"] == "already_connected"
    instructions = result["instructions"].lower()
    assert "update" in instructions, \
        "the operator is not told an update left this authorization alone"
    for event in ("reload", "restart"):
        assert event in instructions, f"{event} is not covered"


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
    _setup_authenticated(monkeypatch)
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
    _setup_authenticated(monkeypatch)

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


def test_send_message_attaches_handoff_bytes_and_refuses_the_token_store(monkeypatch, tmp_path, handoff):
    import asyncio
    import casa_handoff
    import server
    mc = _att_client(monkeypatch, tmp_path, size=0, data=b"")
    mc.send_email.return_value = "sent"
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
    _setup_authenticated(monkeypatch)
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
    _setup_authenticated(monkeypatch)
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
# Real SentLog on disk, real GmailClient over a stub Gmail service (the
# from_address path, which sends by REST): the Gmail send call count and the
# captured MIME are the evidence. The same rules over Google are in
# test_server_google_send.py.

ALIAS = "alias@b.com"


def _real_send_stack(monkeypatch, tmp_path):
    import server
    from gmail_client import GmailClient
    from sent_log import SentLog
    with patch("gmail_client.build") as mock_build:
        client = GmailClient(MagicMock())
    service = mock_build.return_value
    client._service = service
    send = service.users.return_value.messages.return_value.send
    send.return_value.execute.side_effect = lambda: {"id": f"m{send.call_count}"}
    service.users.return_value.messages.return_value.get.return_value.execute.return_value = {
        "id": "x", "threadId": "thr1", "payload": {"headers": [
            {"name": "Subject", "value": "Hello"}, {"name": "From", "value": "alice@example.org"},
            {"name": "Message-ID", "value": "<orig@mail>"}]}}
    log_path = tmp_path / "sent_log.json"
    monkeypatch.setattr(server, "_client", client)
    monkeypatch.setattr(server, "_log", SentLog(str(log_path)))
    monkeypatch.setattr(server, "_google", MagicMock())   # never reached by from_address
    _setup_authenticated(monkeypatch)
    return server, send, log_path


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
    raw = send.call_args.kwargs["body"]["raw"]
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
        import casa_broker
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
