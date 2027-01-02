"""The way out to allowed hosts. Nothing here leaves the machine: addresses are replaced."""

import asyncio
import contextlib
import socket
import threading

import pytest

from veil import egress


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("pypi.org", True),
        ("PyPI.org.", True),
        ("a.example.com", True),
        ("example.com", False),
        ("badexample.com", False),
        ("pypi.org.attacker.example", False),
        ("xpypi.org", False),
        ("127.0.0.1", False),
        ("", False),
    ],
)
def test_only_listed_hosts(host, expected):
    assert egress.allowed(host, ["pypi.org", "*.example.com"]) is expected


@pytest.mark.parametrize("address", ["93.184.215.14", "2606:4700::6810:1", "64:ff9b::5db8:d70e"])
def test_a_public_address_is_taken(monkeypatch, address):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: [(0, 0, 0, "", (address, 443))])
    assert asyncio.run(egress._address("pypi.org")) == address


@pytest.mark.parametrize(
    "address",
    [
        "127.0.0.1",
        "10.0.0.1",
        "169.254.169.254",
        "224.0.0.1",
        "::1",
        "fd00::1",
        "fec0::1",
        "::ffff:10.0.0.1",
        "::10.0.0.1",
        "64:ff9b::10.0.0.1",
        "64:ff9b::127.0.0.1",
        "2002:a00:1::1",
    ],
)
def test_a_name_that_leads_inside_is_not_followed(monkeypatch, address):
    monkeypatch.setattr(socket, "getaddrinfo", lambda *_a, **_k: [(0, 0, 0, "", (address, 443))])
    assert asyncio.run(egress._address("pypi.org")) is None


@contextlib.contextmanager
def _far_end():
    """Stands for the allowed host: answers what it gets, in capitals."""
    with socket.create_server(("127.0.0.1", 0)) as server:

        def answer() -> None:
            with contextlib.suppress(OSError):
                connection, _ = server.accept()
                with connection:
                    connection.sendall(connection.recv(100).upper())

        threading.Thread(target=answer, daemon=True).start()
        yield server.getsockname()[1]


def _ask(port: int, head: bytes, then: bytes = b"") -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        client.sendall(head + b"\r\n\r\n")
        got = client.recv(4096)
        if then and got.startswith(b"HTTP/1.1 200"):
            client.sendall(then)
            client.shutdown(socket.SHUT_WR)
            while more := client.recv(4096):
                got += more
        return got


@pytest.mark.parametrize(
    ("head", "status"),
    [
        (b"CONNECT pypi.org:443 HTTP/1.1\r\nHost: pypi.org:443", b"200"),
        (b"CONNECT other.example:443 HTTP/1.1", b"403"),
        (b"CONNECT api.never.example:443 HTTP/1.1", b"403"),
        (b"CONNECT pypi.org:22 HTTP/1.1", b"403"),
        (b"GET http://pypi.org/ HTTP/1.1", b"403"),
        (b"CONNECT other.example:443 HTTP/1.1\r\nHost: pypi.org", b"403"),
    ],
)
def test_what_gets_through(monkeypatch, head, status):
    real = asyncio.open_connection
    with _far_end() as far:

        async def address(_host: str) -> str:
            return "203.0.113.1"

        async def connect(where: str, port: int):
            assert (where, port) == ("203.0.113.1", 443)
            return await real("127.0.0.1", far)

        monkeypatch.setattr(egress, "_address", address)
        monkeypatch.setattr(asyncio, "open_connection", connect)
        listener = egress.listen()
        hosts = ["pypi.org", "*.never.example"]
        with egress.serving(listener, hosts, ["api.never.example"]):
            got = _ask(listener.getsockname()[1], head, b"hello")
    assert got.split()[1] == status
    assert got.endswith(b"HELLO") is (status == b"200")


def test_without_hosts_nothing_listens():
    with egress.serving(None, []):
        pass


def test_it_ends_with_the_session():
    listener = egress.listen()
    with egress.serving(listener, ["pypi.org"]):
        pass
    assert not [t for t in threading.enumerate() if t.name == "veil-egress"]
