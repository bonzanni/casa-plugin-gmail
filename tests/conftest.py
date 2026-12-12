import os
import socket
import sys
import urllib.request

import pytest

_SERVER = os.path.join(os.path.dirname(__file__), "..", "server")
# `server/` for the plugin's own modules; `server/vendor/` for its vendored
# dependencies (google-auth, googleapiclient, mcp). Without vendor the suite
# only imports when PYTHONPATH happens to be set externally.
sys.path.insert(0, _SERVER)
sys.path.insert(1, os.path.join(_SERVER, "vendor"))

_LOCAL_HOSTS = {"127.0.0.1", "::1", "localhost"}


class NetworkBlocked(OSError):
    """A test tried to reach a host that is not this machine."""


@pytest.fixture(autouse=True)
def no_network(monkeypatch):
    """No test reaches Google or any other host.

    `urllib.request.urlopen` refuses every request, and so does a socket
    connection or name lookup for anything but this machine (Unix sockets and
    loopback stay usable: the broker and Google MCP tests run local servers).
    A test that patches urlopen itself answers locally and is unaffected.
    Every refused attempt also fails the test, so one swallowed by a broad
    `except` cannot pass unnoticed.
    """
    attempts = []

    def refuse(what):
        attempts.append(what)
        raise NetworkBlocked(f"tests may not reach the network ({what})")

    def urlopen(req, *args, **kwargs):
        refuse(getattr(req, "full_url", req))

    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex
    real_getaddrinfo = socket.getaddrinfo

    def _local(sock, address) -> bool:
        return sock.family == socket.AF_UNIX or (
            isinstance(address, tuple) and address[0] in _LOCAL_HOSTS)

    def connect(sock, address):
        if not _local(sock, address):
            refuse(address)
        return real_connect(sock, address)

    def connect_ex(sock, address):
        if not _local(sock, address):
            refuse(address)
        return real_connect_ex(sock, address)

    def getaddrinfo(host, *args, **kwargs):
        if host is not None and host not in _LOCAL_HOSTS:
            refuse(host)
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    yield attempts
    assert attempts == [], f"the test tried to reach the network: {attempts}"
