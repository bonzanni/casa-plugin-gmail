"""The configuration each plugin builds once and hands to the library.

Everything product-specific arrives here: names, scopes, how the plugin
learns whose grant it holds, Google's MCP server, what the plugin adds to an
erase, and the sentences the agent and the user read. The library imports
nothing from a plugin.

Derived from it, never given: the kind of the links it mints at Casa
(`<slug>-oauth`), the three environment variables it reads
(`<ENV_PREFIX>_CLIENT_ID`, `_CLIENT_SECRET`, `_USER_EMAIL`) and the prefix of
its log lines (`<product> plugin`).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import TYPE_CHECKING, Callable, ContextManager

from . import records
from .token_store import ACTIVE_NAME, NOTICE_NAME, STAGED_NAME

if TYPE_CHECKING:
    from google.oauth2.credentials import Credentials

_ENV_PREFIX = re.compile(r"[A-Z][A-Z0-9_]*")
_SLUG = re.compile(r"[a-z0-9-]+")

# Where Google lists the apps with access to an account. No erase withdraws
# the access at Google; its report points here.
PERMISSIONS_PAGE = "https://myaccount.google.com/permissions"


# The confirm modes a call to Google's MCP server may ask for beside "none".
CONFIRM_MODES = frozenset({"once", "always"})


def _text(owner: str, name: str, value) -> None:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{owner}.{name} must be a non-empty string, not {value!r}")


def _escape(value: str) -> str:
    # For a text filled twice: names here, details (Google's error, an HTTP
    # status) when it is used. A brace in a name must survive the second
    # filling; a text given as it stands gets the name unescaped.
    return value.replace("{", "{{").replace("}", "}}")


@dataclass(frozen=True)
class ToolNames:
    """The plugin's four sign-in tools, as the agent sees them."""
    setup: str
    collect: str
    erase: str
    erase_data: str

    def __post_init__(self):
        for f in fields(self):
            _text("ToolNames", f.name, getattr(self, f.name))


@dataclass(frozen=True)
class McpConfig:
    """Google's hosted MCP server for the product, and what the plugin's
    texts say about a change that may have been made."""
    url: str
    # Google's name for its server, as in "Google's {server_name} server".
    server_name: str
    # Tools whose completed call may have changed something at Google: an
    # answer that cannot be read is then "may have been done", never
    # "nothing happened".
    maybe_done_tools: frozenset[str]
    # One sentence saying what to look at before trying such a tool again;
    # appended, after a space, when Google did not answer one.
    check_suffix: str
    # The whole sentence for a call of such a tool that Google may have run:
    # its last answer was a 2xx that neither is a result nor says the
    # request was not run.
    unconfirmed_text: str
    # A call of such a tool that got no answer (no status at all, or a 5xx)
    # is reported with `unconfirmed_text` too, instead of as unavailable
    # with `check_suffix`. Not when the request never left: a connection
    # to Google that could not be made, directly or through a proxy, stays
    # unavailable. Nor a 5xx whose body says the request was not run.
    unanswered_write_is_unconfirmed: bool = False
    # The confirm modes `GoogleMcp.call` accepts beside "none", which is
    # always allowed: any of "once" and "always", or neither. A call with a
    # mode left out here is refused before the grant is asked for a token.
    confirm_modes: frozenset[str] = CONFIRM_MODES

    def __post_init__(self):
        for name in ("url", "server_name", "check_suffix", "unconfirmed_text"):
            _text("McpConfig", name, getattr(self, name))
        if not isinstance(self.maybe_done_tools, frozenset):
            raise TypeError("McpConfig.maybe_done_tools must be a frozenset")
        for tool in self.maybe_done_tools:
            _text("McpConfig", "maybe_done_tools", tool)
        if not isinstance(self.unanswered_write_is_unconfirmed, bool):
            raise TypeError("McpConfig.unanswered_write_is_unconfirmed must be True or False")
        if not isinstance(self.confirm_modes, frozenset):
            raise TypeError("McpConfig.confirm_modes must be a frozenset")
        if not self.confirm_modes <= CONFIRM_MODES:
            raise ValueError('McpConfig.confirm_modes may hold "once" and "always" only, not '
                             f"{sorted(self.confirm_modes - CONFIRM_MODES, key=repr)!r}")


@dataclass(frozen=True)
class EraseConfig:
    """What a plugin adds to the erase of its data directory. Every field is
    optional: a plugin that stores nothing but the sign-in passes none.

    An erase takes the sign-in lock first, waited for with nothing else
    held; under it `outer_context`, tried once; then, after the epoch,
    `walk_context`. Each is let go inside the one taken before it. The two
    contexts keep to the rules below so that no wait of an erase and no wait
    of the plugin's can ever be for each other: the plugin's work may then
    hold its own lock while it calls the sign-in.

    One more rule goes with them, for what the library runs for the plugin
    under these locks: `on_activate` and `on_leave` (under the sign-in lock;
    `on_leave` in an erase inside `outer_context` too), an erase's
    `before_delete` (inside all three) and `PluginConfig.identity` (under
    the sign-in lock). None of them waits for anything that another
    process, or another call in this one, has to do first: a lock (one
    attempt, and on without it if it is not free), a process ending, a
    reply from one; and none calls the sign-in. `identity` asking Google is
    no such wait: Google's answer waits for nothing of the plugin's. A lock
    the plugin's work takes only after its call to the sign-in returned is
    no exception: its holder may be waiting for the lock `outer_context`
    tries, which the erase that runs the hook holds. The one thing they may
    wait for is an innermost lock, as `walk_context`'s is."""
    # Names in the data directory that no erase deletes, beside the sign-in
    # lock and the epoch: the plugin's own lock files. Never a sign-in file.
    extra_keep: frozenset[str] = frozenset()
    # Entered under the sign-in lock, once the erase has waited for that
    # with nothing of the plugin's held, and tried once: yields False when
    # work that must not be interrupted is running, and the erase then
    # changes nothing, lets the sign-in lock go and answers with
    # `outer_busy_text`. Yielding True, it keeps that work from starting
    # until it is left.
    #
    # It must answer at once: one attempt at the plugin's own lock, never a
    # wait, and no call to the sign-in (`require`, `setup`, `collect`,
    # `erase`). The erase holds the sign-in lock while it asks, and whoever
    # holds the plugin's lock may be waiting for the sign-in lock.
    outer_context: Callable[[Path], ContextManager[bool]] | None = None
    # What is running, as it fits after "Nothing was erased: ".
    outer_busy_text: str = ""
    # Held around the deletion walk, inside the sign-in lock and
    # `outer_context`. It may wait for its lock, which must be an innermost
    # one: whoever holds it, in any process, waits for nothing while holding
    # it, no other lock and no call to the sign-in. The erase holds the
    # sign-in lock and `outer_context` while it waits here.
    walk_context: Callable[[Path], ContextManager] | None = None
    # A sentence added to the report of an erase.
    report_note: str = ""

    def __post_init__(self):
        if not isinstance(self.extra_keep, frozenset):
            raise TypeError("EraseConfig.extra_keep must be a frozenset")
        for name in self.extra_keep:
            _text("EraseConfig", "extra_keep", name)
            if Path(name).name != name or name in (".", ".."):
                raise ValueError(f"EraseConfig.extra_keep names files of the data directory, "
                                 f"not paths: {name!r}")
            if name in (ACTIVE_NAME, STAGED_NAME, NOTICE_NAME):
                raise ValueError(f"EraseConfig.extra_keep must not keep the sign-in file {name!r}")
        for name in ("outer_context", "walk_context"):
            hook = getattr(self, name)
            if hook is not None and not callable(hook):
                raise TypeError(f"EraseConfig.{name} must be callable or None")
        for name in ("outer_busy_text", "report_note"):
            if not isinstance(getattr(self, name), str):
                raise TypeError(f"EraseConfig.{name} must be a string")
        if self.outer_context is not None:
            _text("EraseConfig", "outer_busy_text", self.outer_busy_text)


@dataclass(frozen=True)
class Texts:
    """Every sentence the library gives the agent or the user. One wording
    for every plugin, built by `defaults`; a plugin may replace a field with
    `dataclasses.replace`. A `{name}` left in a field is filled when the text
    is used (Google's error detail, an HTTP status, a tool name)."""

    # Google's MCP server
    confirmation: str
    mcp_permissions: str
    mcp_refused: str
    mcp_dead: str             # {detail}
    mcp_client: str           # {detail}
    mcp_refresh_later: str    # {detail}
    mcp_quota: str
    mcp_tool_error: str
    mcp_no_answer: str        # {detail}
    mcp_unavailable: str      # {status}
    mcp_unreadable: str
    mcp_tool_refused: str     # {tool} {status} {detail}

    # A sign-in file that is there and could not be read
    read_fault: str

    # The sign-in link handed to Casa
    link_label: str
    link_caption: str
    link_instructions: str

    # A record that belongs to a session configured differently
    other_session_address: str    # {address} {configured}
    other_session_client: str

    # What became of a completed sign-in. The six that reject one attempt
    # (and result_lost, exchange_terminal below) end by pointing at the setup
    # tool: an earlier sign-in may still be working.
    stage_retry: str
    dropped: str
    missing_scopes_drop: str      # {names}
    terminal_drop: str            # {detail}
    wrong_account: str            # {account} {configured}
    no_account: str
    no_mint_time: str
    stage_changed: str            # {detail}
    activation_failed: str        # {detail}
    connected: str                # {account}

    # The collect tool's answers
    old_sign_in: str
    superseded: str
    done_expired: str
    done_expired_unread: str
    done_publish_failed: str
    done_evicted: str
    done_collected: str
    done_other: str
    collect_already_connected: str
    result_lost: str
    callback_unusable: str        # {detail}
    not_granted: str              # {error}
    exchange_terminal: str        # {detail}
    exchange_config: str          # {detail}
    exchange_retry: str           # {detail}
    empty_pass: str

    # The gate before every product tool
    require_busy: str
    require_error: str
    require_waiting: str
    require_kept: str             # {account}
    require_not_connected: str

    # The setup tool's answers. A "_no_link" text is the same finding for an
    # answer whose link was made and not handed over.
    setup_check_busy: str
    setup_check_error: str
    setup_waiting: str
    busy: str
    changed: str
    setup_already_connected: str  # {account}
    setup_not_in_service: str     # {account} {detail}
    setup_retryable: str          # {account} {detail}
    setup_configuration: str      # {account} {detail}
    setup_callback_closed: str    # {detail}
    setup_dead: str               # {detail}
    setup_dead_no_link: str       # {detail}
    setup_permissions: str        # {names}
    setup_permissions_no_link: str    # {names}
    # {named} is " (name, name)" for the permissions the grant lacks, or ""
    # when it records every one: Google does not say which it refused.
    setup_scope_refused: str      # {detail} {named}
    setup_scope_refused_no_link: str  # {detail} {named}
    setup_link_not_handed_over: str   # {code}

    # The erase tools' reports
    nothing_held: str
    erase_uninspectable: str      # {detail}
    erase_outer_busy: str         # {reason}: the plugin's EraseConfig.outer_busy_text
    erase_busy: str
    erase_epoch_failed: str
    erase_done: str
    erase_data_done: str
    erase_incomplete: str         # {items}
    erase_data_incomplete: str    # {items}

    def __post_init__(self):
        for f in fields(self):
            _text("Texts", f.name, getattr(self, f.name))

    @classmethod
    def defaults(cls, product: str, tools: ToolNames, env_prefix: str,
                 server_name: str) -> "Texts":
        server, setup, env = server_name, tools.setup, env_prefix
        collect, erase = tools.collect, tools.erase
        # Only the texts with a {placeholder} are formatted again when used:
        # they get the names escaped, every other text gets them as written.
        product_, server_, setup_ = _escape(product), _escape(server), _escape(setup)
        env_ = _escape(env)
        # How every sentence that rejects one sign-in attempt ends.
        check = f"Run {setup} to check the connection: it says whether another sign-in is needed."
        check_ = _escape(check)
        apps = f"Google lists the apps with access to the account at {PERMISSIONS_PAGE}."
        shared = "this signs out every Casa plugin that shares its Google Cloud project"
        busy_now = f"another {product} process is finishing a sign-in or an erase right now"
        waiting = (f"a completed {product} authorization is waiting to be confirmed, "
                   "and Google could not confirm it just now")
        return cls(
            confirmation=(
                "Google asked for a confirmation I cannot give here; nothing was done. "
                f"This is yours to do in {product}."),
            mcp_permissions=(
                f"{product} needs a permission this sign-in does not include yet. "
                f"Run {setup} and follow what it says."),
            mcp_refused=(
                f"Google's {server} service refused the sign-in, even with a fresh token. "
                f"Run {setup}, which checks the stored sign-in. If it says "
                f"{product} is connected, the OAuth client may lack the AI-agent setting, "
                f"or the {server} MCP API may be disabled in its Google Cloud project."),
            mcp_dead=(
                f"The {product_} sign-in is no longer valid ({{detail}}). "
                f"Run {setup_} to sign in again."),
            mcp_client=(
                "Google refused the plugin's OAuth client ({detail}). Check "
                f"{env_}_CLIENT_ID and {env_}_CLIENT_SECRET; the stored sign-in is kept."),
            mcp_refresh_later=(
                f"Could not refresh the {product_} sign-in right now ({{detail}}). "
                "Try again shortly."),
            mcp_quota=f"Google's request limit for {product} was reached. Try again later.",
            mcp_tool_error=f"Google's {server} server reported an error.",
            mcp_no_answer=f"Google's {server_} server did not answer ({{detail}}).",
            mcp_unavailable=f"Google's {server_} server is unavailable (HTTP {{status}}).",
            mcp_unreadable="Google's answer could not be read. Try again.",
            mcp_tool_refused="Google refused {tool} (HTTP {status}): {detail}",

            read_fault=(
                f"A {product} sign-in file could not be read just now, so this step stopped. "
                f"Try again in a moment; if it stays that way, run {erase}."),

            link_label="Sign in with Google",
            link_caption=(
                "Open in a real browser, not the chat app's — Google refuses "
                "sign-in there. Casa is told when you finish."),
            link_instructions=(
                "An authorization link for the user was handed to Casa, which "
                "reports whether it reached their chat. It must be opened in a "
                "real browser — not Telegram's or another chat app's built-in "
                "browser, which Google refuses to run OAuth sign-in in; "
                "long-press the link and choose 'Open in Chrome'/'Open in "
                "Safari', or copy it across. Then grant access. When the browser "
                "shows 'Response received', the user is done — I'll be notified "
                "automatically and will finish the setup. If Google reports "
                "redirect_uri_mismatch, register the redirect_uri above with the "
                "OAuth client."),

            other_session_address=(
                f"A {product_} sign-in for {{address}} was left as it is: it belongs to a "
                "session configured for that address, and this one is configured for "
                f"{{configured}}. If {env_}_USER_EMAIL changed after this session started, "
                "start a new session; otherwise sign in again to replace it."),
            other_session_client=(
                f"A {product} sign-in was left as it is: it was made with a different "
                f"{env}_CLIENT_ID than this session's. If {env}_CLIENT_ID changed after this "
                "session started, start a new session; otherwise sign in again to replace it."),

            stage_retry="Google could not verify that sign-in yet. Try again in a few minutes.",
            dropped=(
                "Google could not verify an earlier sign-in within five minutes, so it was "
                f"dropped. {check}"),
            missing_scopes_drop=(
                f"That authorization did not grant every {product_} permission this plugin "
                f"needs (missing: {{names}}). Nothing was changed. {check_}"),
            terminal_drop=(
                f"The pending {product_} authorization is no longer valid ({{detail}}). {check_}"),
            wrong_account=(
                "That sign-in was made by {account}, but this plugin was configured for "
                f"{{configured}} when it was checked, so it was not connected. {check_}"),
            no_account=(
                f"Google did not say which account signed in, so it was not connected. {check}"),
            no_mint_time=(
                f"That {product} sign-in could not be completed: Casa did not record when "
                f"its link was made. {check}"),
            stage_changed="Pending authorization changed under us ({detail}).",
            activation_failed=(
                f"{product_} is authorized but I could not finish setting up ({{detail}}); "
                "I'll retry."),
            connected=f"{product_} connected as {{account}}.",

            old_sign_in=(
                f"A sign-in result that may date from before {product} was erased was "
                f"discarded. Run {setup} to see whether anything is needed."),
            superseded="Discarded a superseded authorization link.",
            done_expired=(
                "Nothing to collect — that authorization link expired before it was used."),
            done_expired_unread=(
                "Nothing to collect — that authorization completed but expired before I "
                "collected it."),
            done_publish_failed=(
                "Nothing to collect — casa could not record that authorization result."),
            done_evicted="Nothing to collect — that authorization was discarded by casa.",
            done_collected="Nothing to collect — that authorization was already handled.",
            done_other="Nothing to collect — that authorization ended.",
            collect_already_connected=f"{product} is already connected.",
            result_lost=f"An authorization result was lost before I could read it. {check}",
            callback_unusable="Unusable authorization response ({detail}).",
            not_granted="Authorization was not granted ({error}). Nothing has changed.",
            exchange_terminal=f"That authorization could not be completed ({{detail}}). {check_}",
            exchange_config=(
                "That authorization could not be completed: Google refused "
                "the token exchange in a way that points at this plugin's "
                "OAuth client configuration rather than at the authorization "
                "itself ({detail}). This authorization result has been kept, so "
                "do NOT start another one — it would be "
                "exchanged against the same rejected client and fail at "
                f"exactly this point. Check that {env_}_CLIENT_ID and "
                f"{env_}_CLIENT_SECRET in casa's plugin environment still match "
                "the Google OAuth client. Correcting them is not enough on its "
                "own: I read them once when this session started, so a new "
                "session (or a plugin restart) has to pick up the corrected "
                "values before this authorization can be completed."),
            exchange_retry="Temporary problem completing authorization ({detail}); I'll retry.",
            empty_pass=(
                "No authorization result was waiting — nothing was collected. This "
                f"does NOT confirm that {product} authorization succeeded. Run "
                f"{setup} to check whether {product} is connected "
                "and what to do next."),

            require_busy=f"{product} is still starting up: {busy_now}. Try again in a moment.",
            require_error=(
                f"{product} could not check its stored sign-in just now (see the plugin log). "
                "Try again in a moment."),
            require_waiting=(
                f"{product} is not connected yet: {waiting}. Try again in a moment; "
                f"{collect} finishes it."),
            require_kept=(
                f"{product_}'s stored sign-in for {{account}} is kept, but Google did not "
                f"confirm it just now. Try again in a moment; if it persists, run {setup_}, "
                "which says why."),
            require_not_connected=(
                f"{product} is not authenticated. Run {setup}: it hands over a sign-in "
                "link, or says what is in the way. After access is granted I'll be notified "
                f"and will finish with {collect}."),

            setup_check_busy=(
                f"No authorization link was created: {busy_now}. "
                f"Run {setup} again in a moment."),
            setup_check_error=(
                f"No authorization link was created: I could not check the stored {product} "
                f"authorization just now (see the plugin log). Run {setup} again in a moment."),
            setup_waiting=(
                f"No authorization link was created: {waiting}. Run {setup} again in a "
                f"moment; {collect} finishes the waiting authorization."),
            busy=(
                "No authorization link was created: sign-in work is in progress in another "
                f"{product} session right now. Nothing new is needed. Run {setup} again "
                "shortly."),
            changed=(
                f"The stored {product} sign-in kept changing while I was checking it (it was "
                "erased or replaced in another session), so nothing was brought into service "
                f"and no authorization link has been created. Run {setup} again: it checks "
                "the sign-in that is there now."),
            setup_already_connected=(
                f"{product_} is already connected as {{account}} — "
                "nothing to do. This is not a new authorization; do not "
                "report it as one. An update, reload or restart does not "
                "change this authorization: the credential is kept in the "
                "plugin's data directory, not in the plugin artifact. If "
                "something reported that the integration would not be "
                "live until setup ran, this result is the answer to it."),
            setup_not_in_service=(
                f"{product_}'s stored authorization for {{account}} is "
                "valid, but I could not bring it into service "
                f"({{detail}}), so the {product_} tools will still fail. "
                f"No sign-in link has been created. Run {setup_} "
                "again, or restart the plugin, once that is resolved."),
            setup_retryable=(
                f"{product_}'s stored authorization for {{account}} is in "
                "place, but I could not confirm it just now ({detail}). "
                "Nothing has changed; do not start a new sign-in now. Run "
                f"{setup_} again shortly: it says whether anything is needed."),
            setup_configuration=(
                f"{product_}'s stored authorization for {{account}} is "
                "intact and does not need replacing, but Google rejected this "
                "plugin's OAuth client credentials ({detail}). This is a "
                "configuration problem, not a revoked connection: check "
                f"that {env_}_CLIENT_ID and {env_}_CLIENT_SECRET in casa's "
                "plugin environment still match the Google OAuth client. "
                "No authorization link has been created — a new one could "
                "not complete either, because it would use the same "
                "rejected credentials. Do not start one. Correcting those "
                "values is not enough on its own: I read them once when "
                f"this session started, so {setup_} will keep reporting "
                "this until a new session (or a plugin restart) picks up "
                "the corrected values."),
            setup_callback_closed=(
                f"{product_} could not be connected yet: {{detail}} No sign-in link was "
                f"created. Once that is resolved, run {setup_} again."),
            setup_dead=(
                f"The stored {product_} connection is no longer valid "
                "({detail}), so it must be authorized again — the link "
                "handed to Casa does that."),
            setup_dead_no_link=(
                f"The stored {product_} connection is no longer valid "
                "({detail}), so it does need authorizing again."),
            setup_permissions=(
                f"{product_}'s sign-in is kept, but Google says it does not carry every "
                f"permission the plugin needs, and the {product_} tools will not work without "
                "them (needed: {names}). The link handed to Casa asks for them "
                "once; the user should open it and leave every permission ticked."),
            setup_permissions_no_link=(
                "The stored sign-in is kept, but Google says it does not carry every "
                f"permission the plugin needs, and the {product_} tools will not work without "
                "them (needed: {names})."),
            setup_scope_refused=(
                "Google refused the refresh ({detail}); re-consent is needed to renew "
                "access{named}. The link handed to Casa asks for it once; the user should "
                "open it and leave every permission ticked."),
            setup_scope_refused_no_link=(
                "Google refused the refresh ({detail}); re-consent is needed to renew "
                "access{named}."),
            setup_link_not_handed_over=(
                f"A sign-in link for {product_} was created, but Casa did not accept it "
                f"({{code}}), so no link reached the user. Run {setup_} again "
                "for a fresh one."),

            nothing_held=f"{product} held no data here.",
            erase_uninspectable=(
                f"Nothing was erased: the {product_} data directory could not be read "
                f"({{detail}}); run the erase again. {apps}"),
            erase_outer_busy=(
                f"Nothing was erased: {{reason}}; run the erase again in a moment. {apps}"),
            erase_busy=(
                f"Nothing was erased: another {product} sign-in step is running; "
                f"run the erase again in a moment. {apps}"),
            erase_epoch_failed=(
                "The erase stopped at its first step (see the plugin log): no file was "
                "deleted, but the current sign-in may already have stopped working here; "
                f"run the erase again. {apps}"),
            erase_done=(
                f"The stored {product} sign-in is deleted. "
                f"{product}'s access at Google was not withdrawn: Casa held the only copy of "
                f"the sign-in. To withdraw it, remove the app at {PERMISSIONS_PAGE} "
                f"({shared}), or delete {product}'s OAuth client in the Google Cloud console "
                f"(this ends {product}'s access only; a deleted client can be restored within "
                "30 days)."),
            erase_data_done=(
                f"The {product} sign-in files are kept; whatever else the plugin stored "
                "is deleted. "
                f"{apps}"),
            erase_incomplete=(
                "The erase is not complete: could not delete {items}. Run it again; if it "
                f"stays that way, remove the app's access at {PERMISSIONS_PAGE} ({shared})."),
            erase_data_incomplete=(
                "The erase is not complete: could not delete {items}. Run it again."),
        )


@dataclass(frozen=True)
class PluginConfig:
    product: str               # "Example": the noun in every text
    slug: str                  # "example": the kind of its links at Casa is "example-oauth"
    env_prefix: str            # "EXAMPLE" -> EXAMPLE_CLIENT_ID, EXAMPLE_CLIENT_SECRET, EXAMPLE_USER_EMAIL
    scopes: tuple[str, ...]    # in the order the plugin asks for them
    # Whose grant this is. Called with the just-refreshed
    # google.oauth2.credentials.Credentials; returns the address Google
    # verified for them, or "" when Google names none.
    identity: Callable[[Credentials], str]
    tools: ToolNames
    mcp: McpConfig
    erase: EraseConfig = field(default_factory=EraseConfig)
    texts: Texts | None = None   # None: Texts.defaults for this product

    def __post_init__(self):
        _text("PluginConfig", "product", self.product)
        if not isinstance(self.slug, str) or not _SLUG.fullmatch(self.slug):
            raise ValueError(f"PluginConfig.slug must match {_SLUG.pattern}, not {self.slug!r}")
        if not isinstance(self.env_prefix, str) or not _ENV_PREFIX.fullmatch(self.env_prefix):
            raise ValueError(f"PluginConfig.env_prefix must match {_ENV_PREFIX.pattern}, "
                             f"not {self.env_prefix!r}")
        if not callable(self.identity):
            raise TypeError("PluginConfig.identity must be callable")
        if not isinstance(self.erase, EraseConfig):
            raise TypeError("PluginConfig.erase must be an EraseConfig")
        if not isinstance(self.scopes, tuple) or not self.scopes:
            raise ValueError("PluginConfig.scopes must be a non-empty tuple")
        for scope in self.scopes:
            _text("PluginConfig", "scopes", scope)
        if len(set(self.scopes)) != len(self.scopes):
            raise ValueError("PluginConfig.scopes lists a scope twice")
        if not isinstance(self.tools, ToolNames):
            raise TypeError("PluginConfig.tools must be a ToolNames")
        if not isinstance(self.mcp, McpConfig):
            raise TypeError("PluginConfig.mcp must be a McpConfig")
        if self.texts is None:
            object.__setattr__(self, "texts", Texts.defaults(
                self.product, self.tools, self.env_prefix, self.mcp.server_name))
        elif not isinstance(self.texts, Texts):
            raise TypeError("PluginConfig.texts must be a Texts or None")

    @property
    def mint_kind(self) -> str:
        """The kind of the sign-in links this plugin mints at Casa."""
        return records.mint_kind(self.slug)

    @property
    def client_id_env(self) -> str:
        return f"{self.env_prefix}_CLIENT_ID"

    @property
    def client_secret_env(self) -> str:
        return f"{self.env_prefix}_CLIENT_SECRET"

    @property
    def user_email_env(self) -> str:
        return f"{self.env_prefix}_USER_EMAIL"

    @property
    def log_prefix(self) -> str:
        """How the plugin's log lines start."""
        return f"{self.product} plugin"

    def missing_scopes(self, granted) -> list[str]:
        """Every configured scope `granted` lacks, in configured order. A
        grant that recorded no scopes lacks all of them."""
        return [scope for scope in self.scopes if scope not in granted]
