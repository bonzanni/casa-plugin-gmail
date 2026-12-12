"""Google sign-in for Casa's Google plugins, carried by each plugin as a copy
of one tagged release (see the repository's README).

A plugin's server holds one `SignIn`, built from its `PluginConfig`:

    signin = SignIn(CONFIG, data_dir=..., plugin_root=...,
                    on_activate=build_runtime, on_leave=drop_runtime)
    signin.startup()                  # when the server starts: settings only

    signin.require()                  # first line of every product tool
    signin.setup()                    # the setup tool's answer
    signin.collect()                  # the collect tool's answer
    signin.erase(keep_sign_in=False)  # the two erase tools' answers
    signin.google_mcp()               # the client for Google's MCP server
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Callable

from . import erasure
from .auth import GoogleAuth
from .casa_callback import CasaCallback
from .config import EraseConfig, McpConfig, PluginConfig, Texts, ToolNames
from .errors import (ConfirmationRequired, GoogleQuotaExceeded, GoogleSignInNeeded,
                     GoogleToolError, GoogleUnavailable, GoogleWriteUnconfirmed, NotConnected,
                     SignInUnreadable)
from .google_mcp import GoogleMcp
from .service import Service
from .token_store import TokenStore

__all__ = [
    "SignIn", "__version__",
    "PluginConfig", "ToolNames", "McpConfig", "EraseConfig", "Texts",
    "GoogleMcp",
    "NotConnected", "SignInUnreadable",
    "ConfirmationRequired", "GoogleSignInNeeded", "GoogleQuotaExceeded", "GoogleUnavailable",
    "GoogleWriteUnconfirmed", "GoogleToolError",
]

__version__ = (Path(__file__).with_name("VERSION")).read_text(encoding="utf-8").strip()


class SignIn:
    """One plugin process's Google sign-in: everything its server needs,
    behind six calls.

    `on_activate` runs each time a sign-in comes into service, inside the
    activation and with the grant already in place: the plugin builds there
    what it derives from the grant. If it raises, the process is not in
    service and the sign-in is not reported as connected. It must not call
    Google: an activation can run under the sign-in lock. `on_leave` runs
    each time the process stops serving (the sign-in was erased, replaced
    by another session's, or is gone), after the grant is out: the plugin
    drops there what it built. If it raises, the exception's type is logged
    (never its text) and the call or the erase that left service goes on.

    Building the object reads and creates nothing, so a server can build it
    when its module is imported.
    """

    def __init__(self, config: PluginConfig, *, data_dir: str, plugin_root: str,
                 on_activate: Callable[[], None] | None = None,
                 on_leave: Callable[[], None] | None = None,
                 spool_root: str | None = None):
        self.config = config
        self._data_dir = data_dir
        self.auth = GoogleAuth(config, data_dir)
        self.auth.on_activate = on_activate
        self.store: TokenStore = self.auth.store
        # `plugin_root` is the plugin's own directory: Casa lists the
        # plugin's callback route under it. `spool_root` is where Casa
        # keeps the callback spool; None is Casa's own place.
        self.cb = CasaCallback(plugin_root, product=config.product, spool_root=spool_root)
        self.service = Service(self.auth, self.cb, on_leave=on_leave)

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
        sign-in lock. The answer is `{"erasure": "complete" | "incomplete",
        "report": ...}`."""
        return erasure.erase(self.service, keep_sign_in=keep_sign_in, before_delete=before_delete)

    def google_mcp(self, *, timeout: float = 60.0) -> GoogleMcp:
        """A client for Google's MCP server of this product. It holds no
        grant: it asks for the one in service at each call, so it is built
        once (in `on_activate`) and keeps working across a replaced
        sign-in."""
        return GoogleMcp(self.auth.google_grant, self.config, timeout=timeout)
