"""The way out to the hosts the user allowed, for programs in the sandbox.

The sandbox itself can only allow addresses, not names. So it allows one port on this Mac, and
behind it this small HTTP proxy connects to the listed hosts, on port 443 only. It runs outside
the sandbox. It doesn't look into the encrypted connection.
"""

import asyncio
import contextlib
import ipaddress
import re
import socket
import threading
from collections.abc import Iterator, Mapping, Sequence

_REQUEST = re.compile(rb"CONNECT ([A-Za-z0-9.-]{1,253}):([0-9]{1,5}) HTTP/1\.[01]\r\n")
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
_IPV6_IN_USE = ipaddress.IPv6Network("2000::/3")  # all public addresses so far
_LONGEST_HEAD = 16384
_PATIENCE = 15
_MANY = 256
_REFUSED = b"HTTP/1.1 403 Blocked-by-veil\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
_UNREACHABLE = b"HTTP/1.1 502 Unreachable\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"


def allowed(host: str, hosts: Sequence[str]) -> bool:
    """`*.example.com` covers the subdomains, not `example.com` itself."""
    host = host.lower().removesuffix(".")
    return any(host.endswith(h[1:]) if h.startswith("*.") else host == h for h in hosts)


def environment(port: int) -> Mapping[str, str]:
    url = f"http://127.0.0.1:{port}"
    return {
        **dict.fromkeys(("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"), url),
        **dict.fromkeys(("NO_PROXY", "no_proxy"), "127.0.0.1,localhost"),
        # pip would ask a service of macOS, which the sandbox can't reach. Its own list works.
        "PIP_USE_DEPRECATED": "legacy-certs",
    }


def _public(address: str) -> bool:
    ip = ipaddress.ip_address(address)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip in _NAT64:  # an IPv4 address in the last 32 bits, which the network connects to
            ip = ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF)
        elif ip not in _IPV6_IN_USE:
            return False
    return ip.is_global and not ip.is_multicast


async def _address(host: str) -> str | None:
    """A public address of the host. A name that leads into your own network stays closed."""
    found = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    addresses = [str(entry[4][0]) for entry in found]
    return next((a for a in addresses if _public(a)), None)


async def _pass_on(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    with contextlib.suppress(OSError):
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
        writer.write_eof()


class _Filter:
    def __init__(self, hosts: Sequence[str], never: Sequence[str]) -> None:
        self._hosts = hosts
        self._never = never
        self._open = 0

    async def serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        self._open += 1
        try:
            if self._open <= _MANY:
                await self._connect(reader, writer)
        except (OSError, TimeoutError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            pass
        finally:
            self._open -= 1
            writer.close()

    async def _connect(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), _PATIENCE)
        request = _REQUEST.match(head)
        host = request[1].decode() if request else ""
        if (
            request is None
            or int(request[2]) != 443
            or not allowed(host, self._hosts)
            or allowed(host, self._never)
        ):
            writer.write(_REFUSED)
            await writer.drain()
            return
        try:
            address = await asyncio.wait_for(_address(host), _PATIENCE)
            if address is None:
                raise OSError
            far_reader, far_writer = await asyncio.wait_for(
                asyncio.open_connection(address, 443), _PATIENCE
            )
        except (OSError, TimeoutError):
            writer.write(_UNREACHABLE)
            await writer.drain()
            return
        try:
            writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
            await asyncio.gather(_pass_on(reader, far_writer), _pass_on(far_reader, writer))
        finally:
            far_writer.close()


def listen() -> socket.socket:
    return socket.create_server(("127.0.0.1", 0))


@contextlib.contextmanager
def serving(
    listener: socket.socket | None, hosts: Sequence[str], never: Sequence[str] = ()
) -> Iterator[None]:
    """Serve in a thread. If it fails, nothing gets out. None: no host is allowed. `never` are
    hosts that stay closed whatever `hosts` says."""
    if listener is None:
        yield
        return
    loop = asyncio.new_event_loop()
    ready = threading.Event()
    stop = asyncio.Event()

    async def main() -> None:
        server = await asyncio.start_server(
            _Filter(tuple(h.lower() for h in hosts), never).serve,
            sock=listener,
            limit=_LONGEST_HEAD,
        )
        ready.set()
        await stop.wait()
        server.close()

    def run() -> None:
        try:
            with asyncio.Runner(loop_factory=lambda: loop) as runner:
                runner.run(main())
        finally:
            ready.set()

    thread = threading.Thread(target=run, name="veil-egress", daemon=True)
    thread.start()
    ready.wait()
    try:
        yield
    finally:
        with contextlib.suppress(RuntimeError):  # it ended already
            loop.call_soon_threadsafe(stop.set)
        thread.join(timeout=2)
