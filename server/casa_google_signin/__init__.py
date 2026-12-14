"""Google sign-in for Casa's Google plugins, carried by each plugin as a copy
of one tagged release (see the repository's README).

A plugin's server holds one `SignIn`, built from its `PluginConfig`:

    signin = SignIn(CONFIG, data_dir=..., plugin_root=...,
                    on_activate=build_runtime, on_leave=drop_runtime)
    signin.startup()                  # when the server starts: settings only

    with signin.serving(ctx):         # around every tool call the server serves
        signin.require()              # first line of every product tool
    signin.setup()                    # the setup tool's answer
    signin.collect()                  # the collect tool's answer
    signin.erase(keep_sign_in=False)  # the two erase tools' answers
    signin.google_mcp()               # the client for Google's MCP server
    signin.access_token()             # the access token, for a transfer the plugin sends
"""
from __future__ import annotations

import os
from contextlib import AbstractContextManager
from pathlib import Path
from typing import Callable

from . import casa_broker, erasure
from .access_token import AccessToken
from .auth import GoogleAuth
from .casa_callback import CasaCallback
from .config import EraseConfig, McpConfig, PluginConfig, Texts, ToolNames
from .errors import (ActivationHookFailed, ConfirmationRequired, GoogleQuotaExceeded,
                     GoogleSignInNeeded, GoogleToolError, GoogleUnavailable,
                     GoogleWriteUnconfirmed, NotConnected, SignInUnreadable)
from .google_mcp import GoogleMcp, _usable_token
from .service import Service
from .token_store import TokenStore

__all__ = [
    "SignIn", "__version__",
    "PluginConfig", "ToolNames", "McpConfig", "EraseConfig", "Texts",
    "GoogleMcp", "AccessToken",
    "NotConnected", "SignInUnreadable", "ActivationHookFailed",
    "ConfirmationRequired", "GoogleSignInNeeded", "GoogleQuotaExceeded", "GoogleUnavailable",
    "GoogleWriteUnconfirmed", "GoogleToolError",
]

__version__ = (Path(__file__).with_name("VERSION")).read_text(encoding="utf-8").strip()


class SignIn:
    """One plugin process's Google sign-in: everything its server needs,
    behind eight calls.

    `on_activate` runs each time a sign-in comes into service, inside the
    activation and with the grant already in place: the plugin builds there
    what it derives from the grant. If it raises, the process is not in
    service, the sign-in is not reported as connected, and `on_leave` runs,
    so the plugin drops whatever the hook built before it failed. It must
    not call Google: an activation can run under the sign-in lock. `on_leave` runs
    each time the process stops serving (the sign-in was erased, replaced
    by another session's, or is gone), after the grant is out: the plugin
    drops there what it built. If it raises, the call or the erase that
    left service goes on.

    Both hooks can run under the sign-in lock, and `on_leave`, in an erase,
    inside the plugin's `EraseConfig.outer_context` too. Neither waits for
    anything that another process, or another call in this one, has to do
    first: a lock (one attempt, and on without it if it is not free), a
    process ending, a reply from one. Neither calls `require`, `setup`,
    `collect` or `erase`. The one thing a hook may wait for is an innermost
    lock, which nobody waits under (`EraseConfig` says why, and the same
    for `before_delete`).

    What either hook raises is named by its type alone, never its text, in
    every answer and every log line: the text is the plugin's, a token
    included.

    Three read-only facts go with them: `account` (the configured address,
    as the library compares it), `data_dir` and `plugin_root`. None of them
    is a token, the client secret or the credentials.

    Building the object reads and creates nothing, so a server can build it
    when its module is imported.
    """

    def __init__(self, config: PluginConfig, *, data_dir: str, plugin_root: str,
                 on_activate: Callable[[], None] | None = None,
                 on_leave: Callable[[], None] | None = None,
                 spool_root: str | None = None):
        self.config = config
        self._data_dir = data_dir
        self._plugin_root = plugin_root
        self.auth = GoogleAuth(config, data_dir)
        self.auth.on_activate = on_activate
        self.store: TokenStore = self.auth.store
        # `plugin_root` is the plugin's own directory: Casa lists the
        # plugin's callback route under it. `spool_root` is where Casa
        # keeps the callback spool; None is Casa's own place.
        self.cb = CasaCallback(plugin_root, product=config.product, spool_root=spool_root)
        self.service = Service(self.auth, self.cb, on_leave=on_leave)

    # ── Read-only facts ──────────────────────────────────────────────────────

    @property
    def account(self) -> str | None:
        """The configured address, stripped and lower-cased: the address
        every stored sign-in is compared with. None until `startup()` has
        read the settings."""
        return self.auth.subject_email

    @property
    def data_dir(self) -> str:
        """The plugin's data directory, as the server gave it."""
        return self._data_dir

    @property
    def plugin_root(self) -> str:
        """The plugin's own directory, as the server gave it: Casa lists
        the plugin's callback route under it."""
        return self._plugin_root

    # ── The calls ────────────────────────────────────────────────────────────

    def startup(self) -> None:
        """Run once when the server starts: make the data directory and
        read the three settings from the environment. A missing, empty or
        unexpanded setting ends the process.

        Nothing else. Casa starts a plugin's server to list its tools as
        well as to use them, often at the same moment as a session's own
        server: reading the store, taking the sign-in lock or asking Google
        here would hold up the handshake, and the process that lost the
        lock would stay signed out. The stored sign-in comes into service
        when a tool first needs it (`require`, `setup`, `collect`).
        """
        os.makedirs(self._data_dir, exist_ok=True)
        self.auth.read_env()

    def serving(self, ctx) -> AbstractContextManager[None]:
        """`with signin.serving(ctx):` around every tool call the server
        serves, `ctx` being the `mcp` server's Context for that call. While
        the block runs, a link handed to Casa names the call being served
        (Claude Code's id for it, from the request's `_meta`), and Casa
        posts it under that call. Without it the link goes to Casa with no
        call named.

        Nothing else: no sign-in file is read and no lock is taken. The call
        is forgotten when the block ends, also when the tool raised."""
        return casa_broker.serving(ctx)

    def require(self) -> None:
        """The gate before every product tool: returns when this call can
        be served, otherwise raises NotConnected with the sentence that
        says why and what to do."""
        self.service.require()

    def setup(self) -> dict:
        """The setup tool's answer (see `Service.setup`)."""
        return self.service.setup()

    def collect(self) -> dict:
        """The collect tool's answer: `status`, `messages`, `promoted`."""
        return self.service.collect()

    def erase(self, *, keep_sign_in: bool, before_delete: Callable[[], None] | None = None) -> dict:
        """One of the two erases: the full one (`keep_sign_in=False`), which
        also ends the sign-in, or the data-only one. `before_delete` is the
        plugin's own last step before anything is deleted, run under the
        sign-in lock and inside the plugin's two `EraseConfig` contexts; like
        the hooks, it waits for nothing another process has to do first.
        The answer is
        `{"erasure": "complete" | "incomplete", "report": ...}`."""
        return erasure.erase(self.service, keep_sign_in=keep_sign_in, before_delete=before_delete)

    def google_mcp(self, *, timeout: float = 60.0) -> GoogleMcp:
        """A client for Google's MCP server of this product. It holds no
        grant: it asks for the one in service at each call, so it is built
        once (in `on_activate`) and keeps working across a replaced
        sign-in."""
        return GoogleMcp(self.auth.google_grant, self.config, timeout=timeout)

    def access_token(self, *, refresh: bool = False) -> AccessToken:
        """The access token of the grant in service, for a transfer the
        plugin sends itself. It runs the check every product tool starts
        with (NotConnected), then takes the token as a call to Google's MCP
        server does: refreshed when it has expired, and a grant that lacks
        a configured scope refused before Google is asked (GoogleSignInNeeded;
        GoogleUnavailable when a refresh settled nothing: no answer, a busy
        or failing token endpoint, an answer that names no error).

        `refresh=True` asks Google for a new one whatever the age of the
        one held: for one use, after Google answered 401 to the token.

        One token per transfer, taken just before it. The value comes out
        through `reveal()`; the README says what the caller owes it."""
        self.service.require()
        return AccessToken(_usable_token(self.auth.google_grant, self.config,
                                         force_refresh=refresh))
