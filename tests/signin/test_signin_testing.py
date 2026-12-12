"""The network guard every library and plugin test runs under.

No test may reach Google, and nothing may ever ask Google to revoke a token:
Google's revoke endpoint ends every sign-in of the Google Cloud project the
plugins share. The guard is checked here directly, outside the autouse
fixture, so a failing teardown can be observed instead of failing this test.
"""
import http.client
import os
import select
import socket
import subprocess
import sys
import tempfile
import threading
import urllib.request
from contextlib import contextmanager

import pytest
import requests

from casa_google_signin.testing import NetworkBlocked, is_this_machine, network_guard

REVOKE_URLS = [
    "https://oauth2.googleapis.com/revoke?token=x",
    "https://accounts.google.com/o/oauth2/revoke",
    "https://example.org/some/path/revoke/",
]


@pytest.mark.parametrize("url", REVOKE_URLS)
def test_a_revoke_through_urlopen_is_answered_and_recorded(url):
    with network_guard() as guard:
        with urllib.request.urlopen(urllib.request.Request(url, data=b"token=x")) as answer:
            assert answer.status == 200
    assert guard.revokes == [url]
    with pytest.raises(AssertionError, match="revoke"):
        guard.check()


def test_any_other_urlopen_is_refused_and_recorded():
    with network_guard() as guard:
        with pytest.raises(NetworkBlocked):
            urllib.request.urlopen("https://oauth2.googleapis.com/token")
    assert guard.attempts == ["https://oauth2.googleapis.com/token"]
    assert guard.revokes == []
    with pytest.raises(AssertionError, match="network"):
        guard.check()


_LOCAL_OK = b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\nConnection: close\r\n\r\nlocal"


@pytest.mark.parametrize("host", ["127.0.0.1", "127.0.0.2"])
def test_a_server_on_this_machine_is_reachable_through_every_client(host):
    """One rule: a destination on this machine (any loopback address) is
    allowed, whatever the client."""
    with _loopback_proxy(_LOCAL_OK, host=host) as (url, seen):
        with network_guard() as guard:
            socket.getaddrinfo(host, 80)
            with urllib.request.urlopen(f"{url}/urlopen", timeout=5) as answer:
                assert answer.read() == b"local"
            assert requests.get(f"{url}/requests", timeout=5).text == "local"
            conn = http.client.HTTPConnection(host, int(url.rsplit(":", 1)[1]), timeout=5)
            conn.request("GET", "/http-client")
            assert conn.getresponse().read() == b"local"
            conn.close()
            assert guard.attempts == [] and guard.revokes == []
            # The same guard refuses another host: it is on, not a no-op.
            # 192.0.2.1 is a documentation-only address (RFC 5737), never routed.
            with pytest.raises(NetworkBlocked):
                requests.get("http://192.0.2.1:9/elsewhere", timeout=1)
            with pytest.raises(NetworkBlocked):
                socket.create_connection(("192.0.2.1", 9), timeout=1)
        assert guard.attempts == ["http://192.0.2.1:9/elsewhere", "192.0.2.1"]   # the lookup
    assert seen == ["GET /urlopen HTTP/1.1", "GET /requests HTTP/1.1", "GET /http-client HTTP/1.1"]


def test_a_host_given_as_bytes_is_judged_like_text():
    """The MCP client (httpx2) resolves names as bytes (b"localhost"), and a
    socket address may carry its host as bytes."""
    import anyio
    import httpx2

    async def fetch(url):
        async with httpx2.AsyncClient(timeout=5) as client:
            return (await client.get(url)).text

    with _loopback_proxy(_LOCAL_OK) as (url, seen):
        port = int(url.rsplit(":", 1)[1])
        with network_guard() as guard:
            assert anyio.run(fetch, f"http://localhost:{port}/async") == "local"
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(5)
            try:
                sock.connect((b"127.0.0.1", port))
                sock.sendall(b"GET /raw HTTP/1.1\r\nHost: x\r\n\r\n")
                assert sock.recv(4096).endswith(b"local")
            finally:
                sock.close()
            guard.check()
            other = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                with pytest.raises(NetworkBlocked):
                    other.connect((b"192.0.2.1", 9))      # documentation-only, never routed
            finally:
                other.close()
        assert guard.attempts == [(b"192.0.2.1", 9)]
    assert seen == ["GET /async HTTP/1.1", "GET /raw HTTP/1.1"]


@pytest.mark.parametrize("host, local", [
    (b"localhost", True), (b"127.0.0.2", True), (b"::1", True),
    (b"192.0.2.1", False), (b"oauth2.googleapis.com", False), (b"\xff\xfe", False),
])
def test_a_bytes_host_is_read_as_ascii(host, local):
    assert is_this_machine(host) is local


@pytest.mark.parametrize("form", ["positional", "keyword"])
def test_urlopen_takes_its_url_positionally_or_by_keyword(form):
    """The wrapper keeps urlopen's own signature: `url` and `timeout` as the
    caller passed them."""
    def call(target, **kwargs):
        if form == "keyword":
            return urllib.request.urlopen(url=target, **kwargs)
        return urllib.request.urlopen(target, **kwargs)

    with _loopback_proxy(_LOCAL_OK) as (url, seen):
        with network_guard() as guard:
            with call(f"{url}/local", timeout=5) as answer:
                assert answer.read() == b"local"
            with call(urllib.request.Request(f"{url}/revoke", data=b"t=x")) as answer:
                assert answer.status == 200
            with pytest.raises(NetworkBlocked):
                call("https://oauth2.googleapis.com/token", timeout=5)
    assert seen == ["GET /local HTTP/1.1"]
    assert guard.revokes == [f"{url}/revoke"]
    assert guard.attempts == ["https://oauth2.googleapis.com/token"]


def test_a_revoke_on_this_machine_through_urlopen_is_recorded_and_never_sent():
    with _loopback_proxy(_LOCAL_OK) as (url, seen):
        with network_guard() as guard:
            with urllib.request.urlopen(urllib.request.Request(f"{url}/revoke", data=b"t=x")) as answer:
                assert answer.status == 200
    assert seen == []
    assert guard.revokes == [f"{url}/revoke"]


def test_a_redirect_from_this_machine_to_another_host_is_refused():
    redirect = (b"HTTP/1.1 302 Found\r\nLocation: https://www.googleapis.com/oauth2/v3/userinfo\r\n"
                b"Content-Length: 0\r\nConnection: close\r\n\r\n")
    with _loopback_proxy(redirect) as (url, seen):
        with network_guard() as guard:
            with pytest.raises(OSError):
                urllib.request.urlopen(f"{url}/start", timeout=5)
            with pytest.raises(NetworkBlocked):
                requests.get(f"{url}/start", timeout=5)
    assert seen == ["GET /start HTTP/1.1", "GET /start HTTP/1.1"]
    assert guard.attempts == ["www.googleapis.com",
                              "https://www.googleapis.com/oauth2/v3/userinfo"]


def test_a_refusal_swallowed_by_the_code_still_fails_the_check():
    with network_guard() as guard:
        try:
            urllib.request.urlopen("https://www.googleapis.com/x")
        except OSError:
            pass                     # the code under test hid it
    with pytest.raises(AssertionError):
        guard.check()


@pytest.mark.parametrize("form", ["positional", "keyword"])
def test_a_swallowed_revoke_is_seen_with_the_sign_in_world_installed(signin_world, no_network, form):
    """The world's stand-in for Google wraps urlopen over the guard; a
    revoke passed through it, in either of urlopen's forms, still reaches
    the guard, also when the code under test hides whatever came back."""
    url = "https://oauth2.googleapis.com/revoke?token=x"
    request = urllib.request.Request(url, data=b"token=x")
    try:
        if form == "keyword":
            urllib.request.urlopen(url=request, timeout=1)
        else:
            urllib.request.urlopen(request, timeout=1)
    except Exception:
        pass                         # the code under test hid it
    assert no_network.revokes == [url]
    with pytest.raises(AssertionError, match="revoke"):
        no_network.check()
    no_network.revokes.clear()       # seen here; the fixture's own check would fail this test


def test_a_revoke_through_requests_is_recorded_and_never_sent():
    with network_guard() as guard:
        with pytest.raises(NetworkBlocked):
            requests.post("https://oauth2.googleapis.com/revoke", data={"token": "x"}, timeout=1)
    assert guard.revokes == ["https://oauth2.googleapis.com/revoke"]


def test_a_revoke_through_http_client_is_recorded_and_never_sent():
    with network_guard() as guard:
        conn = http.client.HTTPSConnection("oauth2.googleapis.com", timeout=1)
        with pytest.raises(NetworkBlocked):
            conn.request("POST", "/revoke", body="token=x")
        conn.close()
    assert guard.revokes == ["oauth2.googleapis.com/revoke"]
    assert guard.attempts == []


def test_a_request_to_another_host_through_requests_is_refused():
    with network_guard() as guard:
        with pytest.raises(NetworkBlocked):
            requests.get("https://www.googleapis.com/oauth2/v3/userinfo", timeout=1)
    assert guard.attempts == ["https://www.googleapis.com/oauth2/v3/userinfo"]
    with pytest.raises(AssertionError):
        guard.check()


@contextmanager
def _loopback_proxy(answer=b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\n"
                           b"Connection: close\r\n\r\n", host="127.0.0.1"):
    """An HTTP server on this machine: records each request line it receives
    and gives every one the same `answer`. As a proxy (the default answer,
    403) it never forwards anything."""
    try:
        listener = socket.create_server((host, 0))
    except OSError as exc:
        pytest.skip(f"this platform cannot bind {host}: {exc}")
    stop, wake = socket.socketpair()
    seen = []

    def serve():
        while True:
            ready, _, _ = select.select([listener, stop], [], [])
            if stop in ready:
                return
            conn, _ = listener.accept()
            with conn:
                data = b""
                while b"\r\n\r\n" not in data:
                    chunk = conn.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                seen.append(data.split(b"\r\n", 1)[0].decode())
                conn.sendall(answer)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    try:
        yield f"http://{host}:{listener.getsockname()[1]}", seen
    finally:
        wake.send(b"x")
        thread.join()
        for sock in (listener, stop, wake):
            sock.close()


_PROXY_NAMES = ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY")


@pytest.fixture
def https_proxy(monkeypatch):
    """A loopback proxy, and `point(name)` to set HTTPS_PROXY (or another
    spelling) at it. Through such
    a proxy the socket guard alone would see only a permitted local
    connection. Every proxy variable starts unset."""
    for name in list(os.environ):
        if name.upper() in _PROXY_NAMES:
            monkeypatch.delenv(name)
    with _loopback_proxy() as (url, seen):
        yield url, seen, lambda name="HTTPS_PROXY": monkeypatch.setenv(name, url)


# The guard clears proxy settings when it starts, so the requests tests set
# one only once it is running: the requests hook is checked on its own.

def test_a_request_to_google_through_a_loopback_proxy_is_refused_before_it_is_sent(https_proxy):
    from google.auth.transport.requests import Request

    _, seen, point = https_proxy
    with network_guard() as guard:
        point()
        with pytest.raises(NetworkBlocked):
            Request()("https://oauth2.googleapis.com/token", method="POST",
                      body=b"grant_type=refresh_token", timeout=5)
    assert seen == [], "the proxy was asked to reach Google"
    assert guard.attempts == ["https://oauth2.googleapis.com/token"]
    assert guard.revokes == []


def test_a_revoke_through_a_loopback_proxy_is_recorded_and_never_sent(https_proxy):
    _, seen, point = https_proxy
    with network_guard() as guard:
        point()
        with pytest.raises(NetworkBlocked):
            requests.post("https://oauth2.googleapis.com/revoke", data={"token": "x"}, timeout=5)
    assert seen == []
    assert guard.revokes == ["https://oauth2.googleapis.com/revoke"]
    assert guard.attempts == []


def test_a_request_to_this_machine_through_requests_still_goes_through(https_proxy):
    url, seen, point = https_proxy
    with network_guard() as guard:
        point()
        assert requests.get(f"{url}/local", timeout=5).status_code == 403
    assert seen == ["GET /local HTTP/1.1"]
    guard.check()


@pytest.mark.parametrize("name", ["HTTPS_PROXY", "https_proxy", "Https_Proxy"])
def test_a_proxy_set_before_the_guard_is_not_used_by_any_client(https_proxy, name):
    """The MCP client (httpx2) has no hook of its own: with the proxy
    settings cleared it connects to the real destination, which the socket
    guard refuses. httpx2 reads a proxy variable in any letter case."""
    import httpx2

    url, seen, point = https_proxy
    point(name)
    with network_guard() as guard:
        with httpx2.Client(timeout=5) as client:
            with pytest.raises((NetworkBlocked, httpx2.TransportError)):
                client.get("https://calendarmcp.googleapis.com/mcp/v1")
    assert seen == [], "the proxy was asked to reach Google"
    assert guard.attempts == ["calendarmcp.googleapis.com"]
    assert os.environ[name] == url


@pytest.mark.parametrize("name", _PROXY_NAMES + tuple(n.lower() for n in _PROXY_NAMES)
                         + ("Https_Proxy", "No_Proxy"))
def test_proxy_settings_are_cleared_for_the_guard_and_restored_after(monkeypatch, name):
    monkeypatch.setenv(name, "http://127.0.0.1:9")
    with network_guard():
        assert name not in os.environ
        os.environ[name] = "http://127.0.0.1:8"      # set while running: dropped
    assert os.environ[name] == "http://127.0.0.1:9"


@pytest.mark.parametrize("name", ["HTTPS_PROXY", "https_proxy", "Https_Proxy"])
def test_a_proxy_variable_set_while_the_guard_runs_is_gone_after(monkeypatch, name):
    for existing in list(os.environ):
        if existing.upper() in _PROXY_NAMES:
            monkeypatch.delenv(existing)
    with network_guard():
        os.environ[name] = "http://127.0.0.1:8"
    assert name not in os.environ


def test_a_name_lookup_for_another_host_is_refused():
    with network_guard() as guard:
        with pytest.raises(NetworkBlocked):
            socket.getaddrinfo("oauth2.googleapis.com", 443)
    assert guard.attempts == ["oauth2.googleapis.com"]


def test_a_socket_connection_to_another_host_is_refused():
    with network_guard() as guard:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            with pytest.raises(NetworkBlocked):
                sock.connect(("192.0.2.1", 443))
            with pytest.raises(NetworkBlocked):
                sock.connect_ex(("192.0.2.1", 443))
        finally:
            sock.close()
    assert guard.attempts == [("192.0.2.1", 443), ("192.0.2.1", 443)]


def test_unix_sockets_and_loopback_stay_usable():
    """Casa's broker is a Unix socket and the MCP tests run local servers."""
    with network_guard() as guard:
        with tempfile.TemporaryDirectory() as d:
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            server.bind(f"{d}/s")
            server.listen(1)
            client = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            client.connect(f"{d}/s")
            client.close()
            server.close()
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        client = socket.create_connection(listener.getsockname(), timeout=1)
        client.close()
        listener.close()
        socket.getaddrinfo("localhost", 80)
    guard.check()
    assert guard.attempts == [] and guard.revokes == []


def test_everything_is_restored_when_the_guard_ends():
    before = (urllib.request.urlopen, socket.socket.connect, socket.socket.connect_ex,
              socket.getaddrinfo, requests.adapters.HTTPAdapter.send,
              http.client.HTTPConnection.putrequest)
    with network_guard():
        pass
    after = (urllib.request.urlopen, socket.socket.connect, socket.socket.connect_ex,
             socket.getaddrinfo, requests.adapters.HTTPAdapter.send,
             http.client.HTTPConnection.putrequest)
    # The autouse fixture is still active around this test, so "restored"
    # means: back to what was in place before this guard started.
    assert before == after


# The fixture as a plugin gets it: a conftest that star-imports the fixtures
# and a test that never names `no_network`. It runs as its own pytest in a
# subprocess, so its teardown failure is observed here rather than failing
# this run. The URLs are on a documentation-only address (RFC 5737) that is
# never routed: were the fixture ever off, nothing would reach anything.
_INNER_CONFTEST = "from casa_google_signin.testing.fixtures import *  # noqa: F401,F403\n"
_INNER_TEST = """\
import urllib.request


def test_it():
    try:
        urllib.request.urlopen({url!r}, timeout=1)
    except OSError:
        pass                     # the code under test hid it
"""


def _run_inner(signin_home, tmp_path, url):
    (tmp_path / "conftest.py").write_text(_INNER_CONFTEST)
    (tmp_path / "test_inner.py").write_text(_INNER_TEST.format(url=url))
    paths = [str(signin_home.package.parent)]
    if signin_home.vendor is not None:
        paths.append(str(signin_home.vendor))
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(paths)}
    return subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", str(tmp_path)],
        cwd=tmp_path, env=env, capture_output=True, text=True, timeout=60)


@pytest.mark.parametrize("url, words", [
    ("http://192.0.2.1:9/revoke", "revoke"),
    ("http://192.0.2.1:9/token", "network"),
])
def test_the_fixture_is_autouse_and_fails_a_test_that_swallowed_the_refusal(
        signin_home, tmp_path, url, words):
    result = _run_inner(signin_home, tmp_path, url)
    out = result.stdout + result.stderr
    assert result.returncode != 0, out
    assert "1 passed, 1 error" in out, out    # the body passed; the teardown failed it
    assert words in out, out


# ── What a plugin's tests use by name ────────────────────────────────────────

def test_the_names_a_plugins_tests_arrange_situations_with_are_offered_here():
    """The sign-in lock, the owner key of a record, Casa's name for a flow
    and the key of setup's link: the same objects the library uses."""
    from casa_google_signin import locks, records, service, testing
    from casa_google_signin.testing import fake_casa
    assert testing.collect_lock is locks.collect_lock
    assert testing.Owner is records.Owner
    assert testing.state_hash is fake_casa.state_hash
    assert testing.AUTH_SLOT == service.AUTH_SLOT == "auth_url"
    assert {"collect_lock", "Owner", "state_hash", "AUTH_SLOT"} <= set(testing.__all__)


def test_the_lock_waits_are_patched_where_the_library_reads_them(signin_world):
    """`service.RECOVERY_WAIT_S` and `erasure.ERASE_LOCK_WAIT_S` are read
    each time they are used, so a test patches them in their own module.
    The testing package offers no copy of them: patching a copy would
    change nothing, and say nothing about it."""
    from casa_google_signin import auth_flow, erasure, service, testing
    assert not hasattr(testing, "RECOVERY_WAIT_S") and not hasattr(testing, "ERASE_LOCK_WAIT_S")
    world = signin_world
    world.active("rt-A")
    waits = []
    real = service.collect_lock

    def recording(directory, wait=0.0):
        waits.append(wait)
        return real(directory, wait)
    with world.patched(service, "RECOVERY_WAIT_S", 0.01), \
            world.patched(erasure, "ERASE_LOCK_WAIT_S", 0.02), \
            world.patched(auth_flow, "collect_lock", recording), \
            world.patched(erasure, "collect_lock", recording):
        world.service().require()
        world.erase()
    assert 0.01 in waits and 0.02 in waits


def test_the_file_names_and_stand_ins_a_plugins_tests_use_are_offered_here():
    """The names of the data directory's files a test looks for, the key a
    queued notice is filed under, and the two stand-ins, for a test that
    builds them itself (two sessions with fresh server modules). The same
    objects the library uses; none of them is a value a test patches."""
    from casa_google_signin import erasure, locks, records, testing, token_store
    from casa_google_signin.testing import fake_casa, fake_google_accounts
    assert testing.EPOCH_NAME is token_store.EPOCH_NAME
    assert testing.SIGN_IN_FILES is erasure.SIGN_IN_FILES
    assert testing.LOCK_NAME is locks.LOCK_NAME
    assert testing.notice_key is records.notice_key
    assert testing.FakeGoogleAccounts is fake_google_accounts.FakeGoogleAccounts
    assert testing.FakeCasa is fake_casa.FakeCasa
    assert {"EPOCH_NAME", "SIGN_IN_FILES", "LOCK_NAME", "notice_key", "FakeGoogleAccounts",
            "FakeCasa"} <= set(testing.__all__)
