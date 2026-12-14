"""Test support shared by the library's tests and every plugin's tests.

Never imported at run time: a plugin's server imports nothing from here.

What `network_guard` guarantees, and how:

1. No connection a test opens leaves this machine. This is enforced at the
   socket, for every client alike: a connection (TCP or Unix stream socket)
   or name lookup for anything but this machine (localhost, a loopback
   address, a Unix socket) is recorded and refused. Datagrams sent without
   connecting are not checked, because none of the clients the library uses
   sends any. Proxy settings are cleared on entry, so no client is sent
   through a proxy that would hide the real destination. This is the whole
   protection against the real network.

2. On top of that, the hooks on urlopen, requests and http.client recognise
   a request to a revoke endpoint and record it as a revoke, wherever it
   points, before anything is sent: an earlier and clearer error. Google's
   revoke endpoint is the one call that does harm beyond a test (it ends
   every sign-in of the Google Cloud project the plugins share). These hooks
   are a convenience, not the guarantee that the library never revokes; that
   is checked at the source, by a test that no library module holds a revoke
   URL.

The guard's `check()` fails on any recorded revoke or refused attempt, also
when the code under test swallowed the error.

The guard covers the process it runs in. A test that starts a plugin's server
as a separate process must give it nothing to sign in with, or run the guard
inside that process too.

`LeakGuard` (module `leak_guard`) is a different guard: it fails a test when
a token the test's Google issued reaches a log record, the captured output
or anything the test hands it. Its fixture is `leak_guard`, in `fixtures`.
"""
from __future__ import annotations

import ipaddress
import os
import socket
import urllib.parse
import urllib.request
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterator

# What a plugin's tests arrange situations with, under one name each. The
# same objects the library uses, re-exported. The lock waits are not here:
# a test patches `casa_google_signin.service.RECOVERY_WAIT_S` and
# `casa_google_signin.erasure.ERASE_LOCK_WAIT_S` in their own modules, where
# they are read each time they are used. A copy patched here would change
# nothing, and nothing would say so.
from ..erasure import SIGN_IN_FILES
from ..locks import LOCK_NAME, collect_lock
from ..records import Owner, notice_key
from ..service import AUTH_SLOT
from ..token_store import EPOCH_NAME
from .fake_casa import FakeCasa, state_hash
from .fake_google_accounts import FakeGoogleAccounts
from .leak_guard import LeakGuard

__all__ = [
    "network_guard", "NetworkGuard", "NetworkBlocked", "is_revoke", "is_this_machine",
    "collect_lock", "Owner", "state_hash", "AUTH_SLOT",
    "EPOCH_NAME", "SIGN_IN_FILES", "LOCK_NAME", "notice_key", "FakeGoogleAccounts", "FakeCasa",
    "LeakGuard",
]


# Cleared while the guard runs, in any letter case (clients read them so),
# so no HTTP client goes through a proxy.
PROXY_VARIABLES = frozenset({"http_proxy", "https_proxy", "all_proxy", "no_proxy"})


def _proxy_names() -> list[str]:
    """The proxy variables set now, each in its own spelling."""
    return [name for name in os.environ if name.lower() in PROXY_VARIABLES]


def is_this_machine(host) -> bool:
    """The one test of "this machine", for URLs, name lookups and sockets:
    localhost, or an IP literal that is a loopback address (127.0.0.0/8, ::1).
    (A Unix socket is this machine too; the socket check tests its family.)
    A host given as bytes (as some clients resolve names) is read as ASCII;
    bytes that are not ASCII are not this machine."""
    if isinstance(host, (bytes, bytearray)):
        try:
            host = bytes(host).decode("ascii")
        except UnicodeDecodeError:
            return False
    if not isinstance(host, str):
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _on_this_machine(url) -> bool:
    """An http(s) URL whose host is this machine."""
    parts = urllib.parse.urlsplit(str(url))
    return parts.scheme in ("http", "https") and is_this_machine(parts.hostname)


class NetworkBlocked(OSError):
    """A test tried to reach a host that is not this machine."""


def is_revoke(url) -> bool:
    """True for any URL whose path ends in /revoke: Google's endpoints
    (oauth2.googleapis.com/revoke, accounts.google.com/o/oauth2/revoke) and
    any other spelling of one."""
    return urllib.parse.urlsplit(str(url)).path.rstrip("/").endswith("/revoke")


@dataclass
class NetworkGuard:
    revokes: list = field(default_factory=list)    # revoke URLs, answered or refused, never sent
    attempts: list = field(default_factory=list)   # every other refused request, connection or lookup

    def check(self) -> None:
        assert self.revokes == [], f"asked Google to revoke a token {len(self.revokes)} time(s): {self.revokes}"
        assert self.attempts == [], f"the test tried to reach the network: {self.attempts}"


class _Ok:
    """What a revoke through urlopen gets back, so the code goes on and the
    test fails at its check rather than somewhere the code catches."""
    status = 200

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *args):
        return b""

    def getcode(self):
        return 200


@contextmanager
def network_guard() -> Iterator[NetworkGuard]:
    """Refuse every connection that leaves this machine while the block runs.

    - `urllib.request.urlopen`: a revoke is recorded and answered 200; an
      http(s) request to this machine goes through (a redirect elsewhere
      meets the socket guard); any other request is recorded and refused.
    - `requests` (the transport google-auth refreshes through): a revoke is
      recorded as one, and a request for any host but this machine is
      recorded and refused, both before anything is sent, also when a proxy
      would carry it.
    - `http.client`: a revoke is recorded and refused before anything is sent.
    - Sockets: a connection or name lookup for anything but this machine is
      recorded and refused. Unix sockets and loopback stay usable, because
      Casa's broker is a Unix socket and the MCP tests run local servers.
    - Proxy settings (HTTP_PROXY, HTTPS_PROXY, ALL_PROXY, NO_PROXY, in any
      letter case) are removed from the environment, so every client connects to
      its real destination, which the socket guard then sees; a proxy on
      this machine would otherwise hide it.

    Everything patched, and the proxy settings as they were (each in its
    own spelling), are restored when the block ends.
    """
    import http.client

    import requests.adapters

    guard = NetworkGuard()

    def refuse(what):
        guard.attempts.append(what)
        raise NetworkBlocked(f"tests may not reach the network ({what})")

    def refuse_revoke(url):
        guard.revokes.append(url)
        raise NetworkBlocked(f"tests may never ask Google to revoke a token ({url})")

    real_send = requests.adapters.HTTPAdapter.send
    real_putrequest = http.client.HTTPConnection.putrequest
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo
    real_urlopen = urllib.request.urlopen

    def urlopen(url, *args, **kwargs):           # urlopen's own signature
        target = str(getattr(url, "full_url", url))
        if is_revoke(target):
            guard.revokes.append(target)
            return _Ok()
        if not _on_this_machine(target):
            refuse(target)
        return real_urlopen(url, *args, **kwargs)  # a redirect still meets the socket guard

    def send(adapter, request, *args, **kwargs):
        if is_revoke(request.url):
            refuse_revoke(request.url)
        # The destination, not the socket: through a proxy on this machine
        # (HTTPS_PROXY) the socket guard sees only the local proxy address.
        if not _on_this_machine(request.url):
            refuse(request.url)
        return real_send(adapter, request, *args, **kwargs)

    def putrequest(conn, method, url, *args, **kwargs):
        if is_revoke(url):
            refuse_revoke(f"{conn.host}{url}")
        return real_putrequest(conn, method, url, *args, **kwargs)

    def _local(sock, address) -> bool:
        return sock.family == socket.AF_UNIX or (
            isinstance(address, tuple) and is_this_machine(address[0]))

    def connect(sock, address):
        if not _local(sock, address):
            refuse(address)
        return real_connect(sock, address)

    def connect_ex(sock, address):
        if not _local(sock, address):
            refuse(address)
        return real_connect_ex(sock, address)

    def getaddrinfo(host, *args, **kwargs):
        if host is not None and not is_this_machine(host):
            refuse(host)
        return real_getaddrinfo(host, *args, **kwargs)

    proxies = {name: os.environ.pop(name) for name in _proxy_names()}
    urllib.request.urlopen = urlopen
    requests.adapters.HTTPAdapter.send = send
    http.client.HTTPConnection.putrequest = putrequest
    socket.socket.connect = connect
    socket.socket.connect_ex = connect_ex
    socket.getaddrinfo = getaddrinfo
    try:
        yield guard
    finally:
        urllib.request.urlopen = real_urlopen
        requests.adapters.HTTPAdapter.send = real_send
        http.client.HTTPConnection.putrequest = real_putrequest
        socket.socket.connect = real_connect
        socket.socket.connect_ex = real_connect_ex
        socket.getaddrinfo = real_getaddrinfo
        for name in _proxy_names():
            del os.environ[name]
        os.environ.update(proxies)
