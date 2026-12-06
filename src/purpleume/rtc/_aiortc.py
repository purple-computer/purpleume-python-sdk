"""Everything that touches private parts of aiortc and aioice.

Nothing outside this file may use a name of theirs that starts with an
underscore. ``SUPPORTED`` are the versions this was written and tested against;
it has to match the ranges in pyproject.toml (tests/test_rtc_compat.py checks
that, and that every private name below still exists).
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from importlib.metadata import version
from typing import Any, Callable, Dict, List, Tuple

import aioice.stun
from aiortc.jitterbuffer import JitterBuffer

from ._audio import AudioJitterBuffer

SUPPORTED: Dict[str, Tuple[str, str]] = {"aiortc": ("1.17.2", "1.18"), "aioice": ("0.15.1", "0.16")}

# How soon a dead path is noticed: aioice checks every 5 seconds and gives up
# after 6 failures, which is half a minute of silence.
CONSENT_INTERVAL = 2.0
CONSENT_FAILURES = 3

_CLOSE_TIMEOUT = 2.0
_CLOSE_POLL = 0.02
_KEYFRAME_INTERVAL = 0.5


def _parts(v: str) -> Tuple[int, ...]:
    return tuple(int(x) for x in v.split(".")[:3] if x.isdigit())


def check_versions(installed: Callable[[str], str] = version) -> None:
    for name, (low, high) in SUPPORTED.items():
        found = installed(name)
        if not _parts(low) <= _parts(found) < _parts(high):
            raise ImportError(
                "purpleume.rtc works with %s >= %s, < %s, but %s is installed. "
                'Install the right one with: pip install "purpleume[rtc]"' % (name, low, high, found)
            )


check_versions()

# At DEBUG they log every packet, which no call survives, and SDP and TURN
# names; at INFO every network path they try. A program that wants that can set
# their level itself.
for _name in ("aiortc", "aioice"):
    if logging.getLogger(_name).level == logging.NOTSET:
        logging.getLogger(_name).setLevel(logging.WARNING)


# --- receiving ----------------------------------------------------------------


class _VideoTap(JitterBuffer):  # type: ignore[misc]
    """Hands complete frames to ``sink(codec, data, rtp_time, broken)`` while
    ``wanted()``, and nothing to the decoder thread of aiortc."""

    def __init__(self, receiver: Any, wanted: Callable[[], bool], sink: Callable[[str, bytes, int, bool], bool]) -> None:
        super().__init__(capacity=512, is_video=True)
        self._receiver, self._wanted, self._sink = receiver, wanted, sink
        self._asked = 0.0

    def add(self, packet: Any, retransmitted: bool = False) -> Tuple[bool, List[Any]]:
        broken, frames = super().add(packet, retransmitted=retransmitted)
        if not self._wanted():
            return False, []
        codec = self._receiver._RTCRtpReceiver__codecs.get(packet.payload_type)
        ask = broken
        for f in frames:
            if codec is not None:
                ask = self._sink(codec.name.lower(), f.data, f.timestamp, broken) or ask
                broken = False
        now = time.monotonic()
        if not ask or now - self._asked < _KEYFRAME_INTERVAL:
            return False, []
        self._asked = now
        return True, []  # makes aiortc send a PLI


def tap_audio(transceiver: Any, sink: Callable[[int, bytes, int], None]) -> None:
    """Hands the Opus packets of a receiver to ``sink(rtp_time, data, lost)``, in order."""
    transceiver.receiver._RTCRtpReceiver__jitter_buffer = AudioJitterBuffer(
        lambda packet, lost: sink(packet.timestamp, packet._data, lost)
    )


def tap_video(transceiver: Any, wanted: Callable[[], bool], sink: Callable[[str, bytes, int, bool], bool]) -> None:
    receiver = transceiver.receiver
    receiver._RTCRtpReceiver__jitter_buffer = _VideoTap(receiver, wanted, sink)


# --- the path -----------------------------------------------------------------


def _connection(transceiver: Any) -> Any:
    return transceiver.receiver.transport.transport._connection


def watch_path(transceiver: Any, on_dead: Callable[[], None]) -> None:
    """Calls ``on_dead`` about six seconds after the server stops answering.

    It takes the place of Connection.query_consent, which also closes the
    connection, and that waits for a TURN server that may be gone too.
    """
    c = _connection(transceiver)

    async def query_consent() -> None:
        failures = 0
        while not c._closing:  # connect() may start this behind a close()
            await asyncio.sleep(CONSENT_INTERVAL * (0.8 + 0.4 * random.random()))
            for pair in list(c._nominated.values()):
                try:
                    await c._pair_request(pair, c.build_request(pair, nominate=False), consent=True)
                    failures = 0
                except aioice.stun.TransactionError:
                    failures += 1
            if failures >= CONSENT_FAILURES:
                on_dead()
                return

    c.query_consent = query_consent


def is_relayed(transceiver: Any) -> bool:
    """Whether media goes through a TURN server."""
    return any(p.local_candidate.type == "relay" for p in _connection(transceiver)._nominated.values())


def _finish_closing(connections: Any) -> None:
    """Ends the closing of sockets that hang in it.

    On Windows a datagram transport (_ProactorDatagramTransport) that is closed
    during a write never calls connection_lost. aioice waits for that for ever,
    and the TURN allocation, whose turn to be closed comes next, stays on the
    server until it expires.
    """
    for c in connections:
        for p in list(c._protocols):
            inner = getattr(p.transport, "_TurnTransport__inner_protocol", None)
            transport = p.transport if inner is None else inner.transport
            if transport.is_closing():
                transport.abort()


async def close_peer(pc: Any) -> None:
    """Closes a PeerConnection and everything it has opened.

    With a TURN server that does not answer, pc.close() alone takes a minute.
    """
    connections = {id(c): c for c in (_connection(t) for t in pc.getTransceivers())}
    task = asyncio.ensure_future(pc.close())
    end = time.monotonic() + _CLOSE_TIMEOUT
    try:
        while not task.done() and time.monotonic() < end:
            await asyncio.wait({task}, timeout=_CLOSE_POLL)
            _finish_closing(connections.values())
    finally:
        if not task.done():
            # Cancelling the deletion of the allocation closes its socket.
            for c in connections.values():
                for p in c._protocols:
                    deletion = getattr(p.transport, "_TurnTransport__close_task", None)
                    if deletion is not None:
                        deletion.cancel()
    await asyncio.wait({task}, timeout=_CLOSE_TIMEOUT)
    if task.done() and not task.cancelled():
        task.exception()  # nothing can be done about it


#: Private names this file relies on, for tests/test_rtc_compat.py.
PRIVATE = (
    "aiortc.rtcrtpreceiver.RTCRtpReceiver: __jitter_buffer, __codecs, add(packet, retransmitted=)",
    "aiortc.rtcicetransport.RTCIceTransport: _connection",
    "aioice.ice.Connection: _nominated, _protocols, _closing, _pair_request, query_consent (called by connect)",
    "aioice.turn.TurnTransport: __close_task, __inner_protocol",
    "aiortc.rtp.RtpPacket: _data",
)
