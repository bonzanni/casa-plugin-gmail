"""What this plugin tells the shared sign-in library about itself.

A wrong value here is quiet: a scope left out is a permission the tools then
lack, a tool name that is not the served one sends the agent to a tool that
does not exist, another link kind is a sign-in Casa hands to nobody, and a
lock file an erase does not keep is a lock two sessions no longer share.
"""
import asyncio
import dataclasses
import fcntl
import json
import os
from pathlib import Path

import pytest
from casa_google_signin import Texts

import gmail_client
import sent_log
import server
import signin_config
from signin_config import CHANGING_TOOLS, CONFIG, SCOPES, SENDING_TOOLS, SENT_LOG_NAME

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = json.loads((ROOT / ".claude-plugin" / "plugin.json").read_text())


def test_the_four_scopes_in_the_order_they_are_asked_for():
    assert CONFIG.scopes == SCOPES == (
        "https://www.googleapis.com/auth/gmail.modify",
        "https://www.googleapis.com/auth/gmail.compose",
        "https://www.googleapis.com/auth/gmail.send",
        "https://www.googleapis.com/auth/gmail.settings.basic",
    )


def test_the_sign_in_tools_are_the_ones_the_manifest_names_and_the_server_serves():
    tools, casa = CONFIG.tools, MANIFEST["casa"]
    assert tools.setup == casa["setupTool"] == "setup_gmail"
    assert tools.erase == casa["eraseTool"] == "erase_gmail"
    assert tools.erase_data == casa["eraseDataOnlyTool"] == "erase_gmail_data"
    assert tools.collect == "gmail_auth_collect"
    served = {tool.name for tool in asyncio.run(server.mcp.list_tools())}
    assert set(dataclasses.astuple(tools)) <= served
    assert len(set(dataclasses.astuple(tools))) == 4


def test_googles_gmail_mcp_server_and_the_tools_that_change_something_through_it():
    """The sends, and every other tool that changes the mailbox (until
    0.20.0 the sends only: an unsettled answer to a change read as a
    refusal)."""
    assert CONFIG.mcp.url == "https://gmailmcp.googleapis.com/mcp/v1"
    assert CONFIG.mcp.server_name == "Gmail"
    assert SENDING_TOOLS == frozenset({"send_message", "reply", "forward"})
    assert CONFIG.mcp.maybe_done_tools == SENDING_TOOLS | CHANGING_TOOLS
    assert CHANGING_TOOLS == frozenset({
        "create_label", "update_label", "label_message", "unlabel_message",
        "update_message_labels", "label_thread", "unlabel_thread", "create_draft",
        "update_draft", "untrash_message", "untrash_thread", "create_filter"})
    # Each is a tool this server serves.
    served = {tool.name for tool in asyncio.run(server.mcp.list_tools())}
    assert CONFIG.mcp.maybe_done_tools <= served


def test_the_librarys_two_sentences_for_a_change_hedge():
    """Until 0.20.0 both spoke of a send only, and the first said the answer
    "could not be read" where it was read and settled nothing."""
    assert CONFIG.mcp.check_suffix == (
        "The request was not run, so most likely nothing was sent or changed; "
        "check before trying again.")
    assert CONFIG.mcp.unconfirmed_text == (
        "Google did not confirm whether it did this; check before trying again.")


def test_a_send_google_did_not_answer_is_unconfirmed_and_both_confirm_modes_stay():
    """A send that got no answer after the request may have left, or a 5xx
    that does not say it was not run, is "sent_unconfirmed" (until 0.20.0
    it was "unavailable", with nothing recorded). A send answers Google's
    confirmation once, an allowed read once or always."""
    assert CONFIG.mcp.unanswered_write_is_unconfirmed is True
    assert CONFIG.mcp.confirm_modes == frozenset({"once", "always"})


def test_no_module_of_the_plugin_takes_the_access_token_itself():
    """Every call to Google is the library's client's, or the Gmail API
    client's with the credentials the library hands over: nothing asks the
    sign-in for the token (`SignIn.access_token`), so nothing here has one
    to look after."""
    modules = sorted((ROOT / "server").glob("*.py"))
    assert {"server.py", "signin_config.py", "gmail_client.py", "attachments.py"} <= {
        path.name for path in modules}
    found = [f"{path.name}:{number}: {line.strip()}"
             for path in modules
             for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
             if "access_token" in line or ".reveal(" in line]
    assert found == []


def test_the_link_kind_the_settings_and_the_callback_are_the_plugins_own():
    assert CONFIG.mint_kind == "gmail-oauth"
    assert (CONFIG.client_id_env, CONFIG.client_secret_env, CONFIG.user_email_env) == (
        "GMAIL_CLIENT_ID", "GMAIL_CLIENT_SECRET", "GMAIL_USER_EMAIL")
    # The settings Casa wires into the server are exactly the three it reads.
    wired = json.loads((ROOT / ".mcp.json").read_text())["mcpServers"]["gmail"]["env"]
    assert {name for name in wired if name != "PYTHONPATH"} == {
        CONFIG.client_id_env, CONFIG.client_secret_env, CONFIG.user_email_env}
    assert MANIFEST["casa"]["callbacks"] == [{"name": "oauth"}]


def test_the_account_is_the_one_gmail_names_for_the_sign_in(monkeypatch):
    """No OpenID scope is asked for: the address comes from Gmail's own
    profile call, made with the credentials the library hands over."""
    seen = []

    class Client:
        def __init__(self, credentials):
            seen.append(credentials)

        def get_profile_email(self):
            return "operator@example.com"

    # Replaced after the configuration was built: the class is looked up at
    # each call, as a test or a later import replaces it.
    monkeypatch.setattr(gmail_client, "GmailClient", Client)
    credentials = object()
    assert CONFIG.identity(credentials) == "operator@example.com"
    assert seen == [credentials]
    assert not {"openid", "https://www.googleapis.com/auth/userinfo.email"} & set(CONFIG.scopes)


def test_every_sentence_is_the_librarys_for_this_product():
    assert CONFIG.product == "Gmail"
    assert CONFIG.texts == Texts.defaults("Gmail", CONFIG.tools, "GMAIL", "Gmail")


# ── What an erase is told ──────────────────────────────────────────────────

def test_an_erase_keeps_the_two_lock_files_and_not_the_request_lock_folder():
    assert CONFIG.erase.extra_keep == frozenset({"sent_log.lock", "sends.lock"})
    assert CONFIG.erase.extra_keep == frozenset({sent_log.LOCK_NAME, sent_log.SENDS_LOCK_NAME})
    assert sent_log.SEND_IDS_DIR not in CONFIG.erase.extra_keep
    assert SENT_LOG_NAME not in CONFIG.erase.extra_keep


def _locked(path: Path, mode: int) -> bool:
    """Whether another descriptor can take `path`'s lock in `mode` right now."""
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
    except BlockingIOError:
        return True
    finally:
        os.close(fd)
    return False


def test_an_erase_first_takes_the_sends_lock_exclusively_and_only_tries(tmp_path):
    sends = tmp_path / sent_log.SENDS_LOCK_NAME
    with CONFIG.erase.outer_context(tmp_path) as free:
        assert free is True
        assert _locked(sends, fcntl.LOCK_SH), "a send could start under the erase"
    assert not _locked(sends, fcntl.LOCK_EX)

    # While a send, an attachment save or a hand-over of one holds it, the
    # erase is told at once.
    with sent_log.writing(str(tmp_path / SENT_LOG_NAME)):
        with CONFIG.erase.outer_context(tmp_path) as free:
            assert free is False
    assert CONFIG.erase.outer_busy_text == (
        "Gmail is sending an email, or saving or handing over an attachment, right now")


def test_an_erase_walks_under_the_sent_logs_own_lock(tmp_path):
    lock = tmp_path / sent_log.LOCK_NAME
    with CONFIG.erase.walk_context(tmp_path):
        assert _locked(lock, fcntl.LOCK_SH), "the log could be rewritten under the walk"
    assert not _locked(lock, fcntl.LOCK_EX)


def test_an_erase_report_ends_with_what_the_erase_does_not_reach():
    assert CONFIG.erase.report_note == (
        "Attachments already handed to Casa's handoff folder are Casa's and expire "
        "there within 7 days. Your mail at Google is not touched, and Home "
        "Assistant backups taken earlier still hold this data.")


@pytest.mark.parametrize("hook", ["outer_context", "walk_context"])
def test_the_erase_hooks_find_their_locks_beside_the_sent_log(hook, tmp_path):
    """The locks are found from the log's place in the data directory, so an
    erase that never built a log takes the same files a send does."""
    with getattr(CONFIG.erase, hook)(tmp_path):
        pass
    assert {p.name for p in tmp_path.iterdir()} <= {sent_log.LOCK_NAME, sent_log.SENDS_LOCK_NAME}
    assert signin_config.SENT_LOG_NAME not in {p.name for p in tmp_path.iterdir()}
