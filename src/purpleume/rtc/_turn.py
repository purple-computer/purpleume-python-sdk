"""Which TURN server to use.

aiortc takes one TURN address and waits five seconds for one that does not
answer. The addresses the server names are therefore tried here first, all at
once; the first in the server's order (UDP, TCP, TLS) that answers is used.
"""

from __future__ import annotations

import asyncio
import os
import re
import ssl
import struct
from dataclasses import dataclass
from typing import Any, Collection, List, Optional

from ._types import JSON, text

_COOKIE = 0x2112A442
_TIMEOUT = 1.5
_RESEND = (0.1, 0.2, 0.4)
_URL = re.compile(r"(turns?|stun):(\[[^\]]+\]|[^:?\[\]]+)(?::(\d{1,5}))?(?:\?transport=(udp|tcp))?")


@dataclass(frozen=True)
class Server:
    url: str
    username: str = ""
    credential: str = ""

    def __repr__(self) -> str:  # never the credential
        return "Server(%r)" % self.url


@dataclass(frozen=True)
class _Address:
    host: str
    port: int
    transport: str  # udp, tcp, tls


def _parse(url: str) -> Optional[_Address]:
    m = _URL.fullmatch(url)
    if not m:
        return None
    scheme, host, port, transport = m.groups()
    kind = "tls" if scheme == "turns" else transport or "udp"
    return _Address(host.strip("[]"), int(port or (5349 if kind == "tls" else 3478)), kind)


async def choose(ice_servers: List[JSON], skip: Collection[str] = ()) -> List[Server]:
    """What to give to aiortc: at most one STUN and one TURN server, both known
    to answer. ``skip`` are TURN addresses that did not lead to a connection."""
    stun: List[Server] = []
    turn: List[Server] = []
    for s in ice_servers:
        urls = s.get("urls")
        for url in [urls] if isinstance(urls, str) else urls if isinstance(urls, list) else []:
            if isinstance(url, str) and _parse(url):
                server = Server(url, text(s, "username"), text(s, "credential"))
                (stun if url.startswith("stun") else turn).append(server)
    turn = [s for s in turn if s.url not in skip] or turn
    out = []
    for servers in await asyncio.gather(_first(stun[:1]), _first(turn)):
        out += servers
    return out


async def _first(servers: List[Server]) -> List[Server]:
    tasks = [asyncio.ensure_future(_answers(s.url)) for s in servers]
    try:
        for server, task in zip(servers, tasks):
            if await task:
                return [server]
        return []
    finally:
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


async def _answers(url: str) -> bool:
    a = _parse(url)
    assert a is not None
    try:
        return await asyncio.wait_for(_ask_udp(a) if a.transport == "udp" else _ask_stream(a), _TIMEOUT)
    except (OSError, asyncio.TimeoutError, asyncio.IncompleteReadError):
        return False


def _binding() -> bytes:
    return struct.pack("!HHI", 0x0001, 0, _COOKIE) + os.urandom(12)


class _Reply(asyncio.DatagramProtocol):
    def __init__(self, request: bytes) -> None:
        self.request = request
        self.done: "asyncio.Future[bool]" = asyncio.get_running_loop().create_future()

    def datagram_received(self, data: bytes, addr: Any) -> None:
        if data[4:20] == self.request[4:20] and not self.done.done():
            self.done.set_result(True)

    def error_received(self, exc: Exception) -> None:
        if not self.done.done():
            self.done.set_result(False)


async def _ask_udp(a: _Address) -> bool:
    request = _binding()
    transport, reply = await asyncio.get_running_loop().create_datagram_endpoint(
        lambda: _Reply(request), remote_addr=(a.host, a.port)
    )
    try:
        for wait in _RESEND:
            transport.sendto(request)
            done, _ = await asyncio.wait({reply.done}, timeout=wait)
            if done:
                break
        return await reply.done
    finally:
        transport.abort()  # close() during a write leaves the socket open on Windows


async def _ask_stream(a: _Address) -> bool:
    context = ssl.create_default_context() if a.transport == "tls" else None
    reader, writer = await asyncio.open_connection(a.host, a.port, ssl=context)
    try:
        request = _binding()
        writer.write(request)
        return (await reader.readexactly(20))[4:20] == request[4:20]
    finally:
        writer.transport.abort()
