"""What the shared sign-in library (`casa_google_signin`) is told about this
plugin: its names, the permissions it asks Google for, how it learns whose
sign-in it holds, Google's Gmail MCP server, and what an erase has to respect
because the plugin sends mail and keeps files of its own.

Everything else about the sign-in is the library's: the on-disk format, the
order of a sign-in, the sentences. No field of `PluginConfig.texts` is
replaced here.
"""
from pathlib import Path

import gmail_client
import sent_log
from casa_google_signin import EraseConfig, McpConfig, PluginConfig, ToolNames

# The permissions the sign-in asks for, in the order the consent screen is
# asked for them.
SCOPES = (
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/gmail.compose",
    "https://www.googleapis.com/auth/gmail.send",
    "https://www.googleapis.com/auth/gmail.settings.basic",
)

# Google's tools whose completed call may have sent an email.
SENDING_TOOLS = frozenset({"send_message", "reply", "forward"})

# Google's other tools that change something in the mailbox. An answer that
# does not settle one of them means Google may have made the change; the
# server says so in each tool's own sentence (server.py).
CHANGING_TOOLS = frozenset({
    "create_label", "update_label", "label_message", "unlabel_message",
    "update_message_labels", "label_thread", "unlabel_thread", "create_draft",
    "update_draft", "untrash_message", "untrash_thread", "create_filter",
})

# The sent log, by its name in the data directory. Its locks are found from
# its place there, so an erase needs the path and no log object.
SENT_LOG_NAME = "sent_log.json"


def _account(credentials) -> str:
    """The address Gmail itself names for a sign-in (users.getProfile): the
    Gmail scopes include no OpenID identity. `GmailClient` is looked up when
    this runs, so it is the class as the server process has it then."""
    return gmail_client.GmailClient(credentials).get_profile_email()


def _no_send_running(data_dir: Path):
    """Tried once by every erase, under the sign-in lock and before it
    changes anything: the sends lock, exclusively. Never waited for, and
    never asked for while the erase waits for a sign-in step, so that wait
    holds up no send. A send holds that lock shared from before it waits its
    turn for its request_id until its receipt is written, and a tool holds
    it while it writes a file under the data directory, or fetches an
    attachment and hands it to Casa. So an erase never runs under any of
    them, in any session: it changes nothing and says so.

    Each of them checks the sign-in again once it holds the lock. A full
    erase raises the erase count only after it got this lock, so work that
    took the lock after the erase finds the count raised and is refused:
    nothing is sent, saved or handed over after the erase reported
    complete."""
    return sent_log.no_send_running(str(data_dir / SENT_LOG_NAME))


def _log_lock(data_dir: Path):
    """Held around an erase's deletion walk: the sent log's own lock, so no
    other server process, and no cleanup in this one, is part-way through
    rewriting the log while the walk deletes it."""
    return sent_log.log_lock(str(data_dir / SENT_LOG_NAME))


CONFIG = PluginConfig(
    product="Gmail",
    slug="gmail",                # its links at Casa are of kind "gmail-oauth"
    env_prefix="GMAIL",          # GMAIL_CLIENT_ID, _CLIENT_SECRET, _USER_EMAIL
    scopes=SCOPES,
    identity=_account,
    tools=ToolNames(
        setup="setup_gmail",
        collect="gmail_auth_collect",
        erase="erase_gmail",
        erase_data="erase_gmail_data",
    ),
    mcp=McpConfig(
        url="https://gmailmcp.googleapis.com/mcp/v1",
        server_name="Gmail",
        maybe_done_tools=SENDING_TOOLS | CHANGING_TOOLS,
        # A send or change that got no answer after the request may have
        # left (no status, or a 5xx that does not say it was not run) may
        # have been made: it is unconfirmed, and a send keeps a pending
        # receipt.
        unanswered_write_is_unconfirmed=True,
        # Appended when the request never left, or Google says it did not
        # run it. That judgement can be wrong, so the sentence hedges.
        check_suffix=("The request was not run, so most likely nothing was sent or "
                      "changed; check before trying again."),
        # Only a fallback: every send and change catches the unconfirmed
        # outcome and says its own sentence.
        unconfirmed_text="Google did not confirm whether it did this; check before trying again.",
    ),
    erase=EraseConfig(
        # The two lock files are never deleted: other processes may hold or
        # wait on them, and a new file would be a second, separate lock. The
        # folder of request_id lock files is not kept: the walk deletes it
        # under the sends lock held exclusively, when none of its files is
        # open anywhere.
        extra_keep=frozenset({sent_log.LOCK_NAME, sent_log.SENDS_LOCK_NAME}),
        outer_context=_no_send_running,
        outer_busy_text=("Gmail is sending an email, or saving or handing over an "
                         "attachment, right now"),
        walk_context=_log_lock,
        report_note=(
            "Attachments already handed to Casa's handoff folder are Casa's and expire "
            "there within 7 days. Your mail at Google is not touched, and Home "
            "Assistant backups taken earlier still hold this data."),
    ),
)
