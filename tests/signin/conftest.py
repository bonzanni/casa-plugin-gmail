"""Path setup for the library's tests, in either of their two homes, and
the fixtures several test files share.

In this repository the tests sit in `tests/` and the package in
`src/casa_google_signin/`, with the runtime requirements installed in the
environment. A plugin carries the same files as `tests/signin/` and
`server/casa_google_signin/`, with the requirements in `server/vendor/`.
Every test asks the `signin_home` fixture which of the two it runs in, so
none of them hard-codes a layout.
"""
import http.server
import json
import sys
import threading
import types
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent


@dataclass(frozen=True)
class SignInHome:
    package: Path          # the casa_google_signin package directory
    tests: Path            # this directory
    vendor: Path | None    # the plugin's server/vendor, None in the library repository

    @property
    def in_plugin(self) -> bool:
        return self.vendor is not None


def _find_home() -> SignInHome:
    library_src = _HERE.parent / "src"
    if (library_src / "casa_google_signin").is_dir():
        return SignInHome(library_src / "casa_google_signin", _HERE, None)
    server = _HERE.parent.parent / "server"
    if (server / "casa_google_signin").is_dir():
        return SignInHome(server / "casa_google_signin", _HERE, server / "vendor")
    raise RuntimeError(f"no casa_google_signin package found near {_HERE}")


_HOME = _find_home()

# Appended after anything already on the path, never inserted in front: in a
# plugin the root conftest has already put server/ and server/vendor/ first.
for _path in (_HOME.package.parent, _HOME.vendor):
    if _path is not None and str(_path) not in sys.path:
        sys.path.append(str(_path))

from casa_google_signin.testing.fixtures import *  # noqa: E402,F401,F403


@pytest.fixture
def signin_home() -> SignInHome:
    return _HOME


@pytest.fixture(autouse=True)
def no_leaks(leak_guard):
    """Every test of the library runs under the leak guard: a token the
    test's Google issued, or one the test registered, in a log record or in
    the captured output fails it."""
    yield



@pytest.fixture
def serve():
    """`serve(answer, ...)`: an HTTP server on this machine that gives its
    answers in order, the last one again to every further request. An answer
    is (status, body), (status, body, location) for a redirect, or None for
    a request that is read and then dropped without an answer. `host` is
    the name the returned URL uses for this machine.

    Returns the server's URL and the list of what it was asked: (method,
    path, the posted form as a dict).
    """
    servers = []

    def start(*answers, host="127.0.0.1"):
        asked = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def answer(self):
                posted = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                answer = answers[min(len(asked), len(answers) - 1)]
                asked.append((self.command, self.path, dict(urllib.parse.parse_qsl(posted.decode()))))
                if answer is None:
                    return                       # the connection closes with nothing sent
                status, body, *location = answer
                self.send_response(status)
                for url in location:
                    self.send_header("Location", url)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            do_GET = do_POST = answer

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01},
                         daemon=True).start()
        servers.append(server)
        return f"http://{host}:{server.server_address[1]}/token", asked
    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


@pytest.fixture
def refresh_answered(monkeypatch):
    """`refresh_answered(answer, ...)`: from now on Google's token endpoint
    gives these answers to a refresh, in order, the last one again to every
    further request, in place of whatever answered a refresh before (in a
    sign-in world, its Google stand-in). An answer is (status, body), the
    body as bytes or as an object sent as JSON, or None for a request that
    gets no answer.

    The answers are given in google-auth's own transport, so its parsing,
    its repeats and the library's reading of the answer all run above them;
    its waits between repeats are skipped. A request for any other URL goes
    on to the transport installed before. Returns the list of the forms
    the refreshes posted.
    """
    from google.auth import _exponential_backoff
    from google.auth.exceptions import TransportError
    from google.auth.transport.requests import Request as AuthRequest

    from casa_google_signin import auth

    monkeypatch.setattr(_exponential_backoff.time, "sleep", lambda _seconds: None)

    def install(*answers) -> list:
        posted = []
        installed = AuthRequest.__call__

        def transport(request, *args, **kwargs):
            url = args[0] if args else kwargs.get("url")
            if url != auth.TOKEN_URI:
                return installed(request, *args, **kwargs)
            answer = answers[min(len(posted), len(answers) - 1)]
            body = kwargs.get("body")
            posted.append(dict(urllib.parse.parse_qsl(
                body.decode() if isinstance(body, bytes) else body or "")))
            if answer is None:
                raise TransportError("the connection was reset")
            status, said = answer
            data = said if isinstance(said, bytes) else json.dumps(said).encode()
            return types.SimpleNamespace(status=status, data=data, headers={})
        monkeypatch.setattr(AuthRequest, "__call__", transport)
        return posted
    return install
