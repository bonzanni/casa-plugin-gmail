"""Path setup, and the world the server's tests run in.

The sign-in fixtures are the shared library's (`casa_google_signin.testing`):
`no_network`, which runs under every test of this directory (no connection
leaves the machine, and a request to a revoke endpoint fails the test),
`leak_guard`, which `no_leaks` below turns on for every test, and
`make_signin_world`, the real sign-in code on a temporary data directory
with stand-ins for Google's account side and for Casa. The library's own
tests are carried in `tests/signin/` and run with the plugin's.

Nothing here replaces anything for every test: a test that does not ask for
`server_world` runs the server module as it was imported.
"""
import dataclasses
import os
import sys
from unittest.mock import MagicMock

import pytest

_SERVER = os.path.join(os.path.dirname(__file__), "..", "server")
# `server/` for the plugin's own modules and the sign-in library it carries;
# `server/vendor/` for its vendored dependencies (google-auth,
# googleapiclient, mcp). Without vendor the suite only imports when
# PYTHONPATH happens to be set externally.
sys.path.insert(0, _SERVER)
sys.path.insert(1, os.path.join(_SERVER, "vendor"))

from casa_google_signin import GoogleMcp  # noqa: E402  (needs the two paths above)
from casa_google_signin.testing.fixtures import *  # noqa: E402,F401,F403
from helpers import OP, send_as  # noqa: E402


@pytest.fixture(autouse=True)
def no_leaks(leak_guard):
    """Every test of this directory runs under the library's leak guard: a
    refresh token or an access token the test's Google issued, in a log
    record that reaches the root logger or in the output pytest captured,
    fails the test. So does one in what a served tool answered or failed
    with, for every call a test makes through `helpers.call` and
    `helpers.call_error`. A test that catches an exception or reads output
    any other way hands it to `leak_guard.check`."""
    import helpers
    helpers.GUARD = leak_guard
    yield
    helpers.GUARD = None


class ServerWorld:
    """The server module as one process of the library's sign-in world.

    `world` is that world: `world.google` is Google's account side (which
    sign-ins work, and whose they are), `world.casa` is Casa (the callback
    spool and the broker that takes a link), `world.dir` the data directory,
    and `world.interleave(point, run)` states the order of two processes'
    steps.

    The server holds the world's first session, started with the server's
    own hooks, so a test that calls `server.<tool>` runs the real sign-in
    code under the real wrappers. `auth` is that session. Any other session
    of the world (`other_process`) is another server process on the same
    data directory.

    What the server builds when a sign-in comes into service is real, on
    the world's data directory (the attachment store and the sent log), with
    two exceptions. The Gmail API client is `rest`, a mock that records what
    it is asked, for an account that can send from OP and alias@example.com; `rest_builds` lists the credentials of each build. The
    client for Google's Gmail MCP server is the library's real one, pointed
    at a `FakeGoogleMcp` on this machine once a test calls `use`; until then
    it points at Google, which the network guard refuses.

    The world's configuration is the plugin's, except for how it learns
    whose sign-in it holds: Gmail's profile call is answered by the world's
    Google (see the `server_world` fixture).
    """

    def __init__(self, world, server, monkeypatch):
        self.world = world
        self.server = server
        self.rest = MagicMock(name="rest")
        self.rest.list_send_as.return_value = send_as(OP, "alias@example.com")
        self.rest_builds = []          # the credentials each Gmail API client was built from
        self.mcp = None                # the FakeGoogleMcp the server's Google client talks to
        self.mcp_builds = 0            # how often the server built its Google client
        self._monkeypatch = monkeypatch
        monkeypatch.setattr(server, "PLUGIN_DATA", str(world.dir))
        monkeypatch.setattr(server, "GmailClient", self._rest)
        self._serve(world.auth)

    def _rest(self, credentials):
        self.rest_builds.append(credentials)
        return self.rest

    def _serve(self, auth) -> None:
        """A server process starts as the session `auth`: nothing in
        service, nothing built."""
        signin = self.world.signin(auth)
        self._monkeypatch.setattr(signin, "google_mcp", self._build)
        self._monkeypatch.setattr(self.server, "_signin", signin)
        for built in ("_client", "_att", "_log", "_google"):
            self._monkeypatch.setattr(self.server, built, None)
        self.auth = auth

    def _build(self, **kwargs):
        self.mcp_builds += 1
        config = self.world.config
        if self.mcp is not None:
            config = dataclasses.replace(
                config, mcp=dataclasses.replace(config.mcp, url=self.mcp.url))
        return GoogleMcp(self.server._signin.auth.google_grant, config, timeout=5.0)

    def use(self, mcp) -> None:
        """Google's Gmail MCP server is `mcp`, a FakeGoogleMcp being served
        at `mcp.url`. It accepts the access tokens the world's Google issued
        for a grant that still works, as Google accepts its own. Called
        before the sign-in comes into service."""
        assert self.server._google is None, "the Google client is built already"
        google = self.world.google
        mcp.accepts = lambda token: google.behind(token) is not None and google.works(
            google.behind(token))
        self.mcp = mcp

    def restart(self, address: str | None = None, client: str | None = None) -> None:
        """The server starts again on the same data directory, with
        `address` or `client` configured when given."""
        self._serve(self.world.configure(
            address or self.auth.subject_email, client or self.auth.client_id,
            on_activate=self.server._rebuild_runtime, on_leave=self.server._drop_runtime))

    def other_process(self, address: str | None = None, client: str | None = None):
        """Another server process on the same data directory: another Casa
        session's, with the same settings unless `address` or `client` say
        otherwise. From here on `world.connect`, `world.active`,
        `world.stage` and `world.attempt` are its doing. Returns its
        session, for `world.erase(auth=...)`."""
        return self.world.configure(address or self.auth.subject_email,
                                    client or self.auth.client_id)

    @property
    def left(self) -> int:
        """How often the server's own session was taken out of service."""
        return sum(1 for auth in self.world.leaves if auth is self.auth)

    def warm(self, token: str = "rt-1") -> None:
        """In service on a stored sign-in of the server's own session, as
        after a first call."""
        self.world.active(token)
        self.server._signin.require()
        assert self.auth.in_service and self.auth.active_refresh_token == token
        assert self.server._client is self.rest


@pytest.fixture
def server_world(make_signin_world, monkeypatch):
    """The server module over the library's sign-in world, for this
    plugin's configuration (see `ServerWorld`)."""
    import server
    from signin_config import CONFIG
    made = []
    # Whose sign-in it is: the plugin asks Gmail's profile call, which needs
    # Google. Here the world's Google answers for the credentials it issued;
    # every other value is the plugin's own configuration.
    config = dataclasses.replace(
        CONFIG, identity=lambda credentials: made[0].google.identity(credentials))
    made.append(make_signin_world(config, on_activate=server._rebuild_runtime,
                                  on_leave=server._drop_runtime))
    return ServerWorld(made[0], server, monkeypatch)


@pytest.fixture
def in_service(server_world):
    """The server in service on a stored sign-in; returns the server world.
    A test that replaces `server._client`, `server._google`, `server._log`
    or `server._att` does so after this, since coming into service builds
    them."""
    server_world.warm()
    return server_world
