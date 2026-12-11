"""Messages travel on a connection of their own (docs/data.md). Nothing that
goes wrong here reaches the call."""

from __future__ import annotations

import asyncio
import datetime as _dt
import json
import logging
import random
import re
import time
from typing import TYPE_CHECKING, Dict, Optional, Sequence

import websockets
from websockets.asyncio.client import ClientConnection

from ..models import parse_datetime
from ._endpoint import data_url
from ._errors import RTCError, wire_error
from ._signal import ABNORMAL, abandon, open_socket, parse
from ._types import JSON, Message, MessageSender, MessagesStateChanged, SentMessage, number, obj, text

if TYPE_CHECKING:
    from ._room import Room

log = logging.getLogger("purpleume.rtc")

HELLO_TIMEOUT = 10.0
ACK_TIMEOUT = 10.0
#: How long a send waits for the connection of a session that is being opened
#: for the first time (#234).
OPEN_WAIT = 10.0
PROBE_TIMEOUT = 5.0
FIRST_DELAY = 0.5
MAX_DELAY = 30.0
STABLE_AFTER = 10.0
MAX_PAYLOAD = 4096
MAX_RECIPIENTS = 16
INBOX = 1024

_TOPIC = re.compile(r"[A-Za-z0-9_.:-]{1,64}")


class Messages:
    def __init__(self, room: "Room") -> None:
        self._room = room
        self.state = "off"
        self._session: Optional[_Session] = None
        #: Set while the call is connected. New attempts wait for it.
        self.call_connected = asyncio.Event()
        self._stopped = False
        #: Set and replaced whenever the state changes, the call is lost or
        #: messages stop. Sends that wait for the connection to open watch it.
        self._changed = asyncio.Event()

    def set_state(self, state: str) -> None:
        if self.state != state and not self._stopped:
            self.state = state
            self._room._emit(MessagesStateChanged(state))
            self._wake()

    def _wake(self) -> None:
        self._changed.set()
        self._changed = asyncio.Event()

    def _opening(self) -> bool:
        """The connection of this session is being opened for the first time
        (right after joined), and the call is there."""
        s = self._session
        return (
            s is not None
            and not s.been_open
            and s.ws is None
            and self.state == "connecting"
            and not self._stopped
            and self.call_connected.is_set()
        )

    def update(self, signaling: str, sid: str, offer: JSON) -> None:
        """The call is (again) connected at ``signaling`` as participant ``sid``."""
        self.call_connected.set()
        ticket = text(offer, "ticket")
        if not ticket:
            self._end_session()
            self.set_state("unavailable")
            return
        url = data_url(signaling)
        limit = int(number(offer, "maxPayloadBytes")) or MAX_PAYLOAD
        s = self._session
        if s is not None and s.url == url and s.sid == sid and not s.task.done():
            # Resumed: the network has probably changed under the socket.
            s.ticket, s.max_payload = ticket, limit
            s.probe()
            return
        self._end_session()
        self.set_state("connecting")
        self._session = _Session(self, url, sid, ticket, limit)

    def pause(self) -> None:
        """The call is away. An open socket is kept, it may outlive that."""
        self.call_connected.clear()
        self._wake()

    def _end_session(self) -> None:
        if self._session is not None:
            self._session.cancel()
            self._room._keep(self._session.task)
            self._session = None

    def stop(self) -> None:
        self._end_session()
        self.state, self._stopped = "off", True
        self._wake()

    async def send(self, payload: str, topic: Optional[str], to: Optional[Sequence[str]]) -> SentMessage:
        try:
            size = len(payload.encode())
        except (AttributeError, UnicodeEncodeError):
            size = 0
        if not size:
            raise RTCError("invalid_request", "the payload must be text and not empty")
        if topic is not None and not _TOPIC.fullmatch(topic):
            raise RTCError("invalid_request", "a topic has 1 to 64 letters, digits or _ . : -")
        if isinstance(to, str):
            raise RTCError("invalid_request", "to must be a list of identities")
        if to is not None and len(to) > MAX_RECIPIENTS:
            raise RTCError("invalid_request", "at most %d identities can be addressed" % MAX_RECIPIENTS)
        if self._opening():
            # Being opened for the first time in this session (right after
            # joined): wait for it a moment rather than fail. After a break the
            # send fails at once, as before (docs/data.md 6). Nothing was sent
            # yet, so this cannot deliver a message twice.
            loop = asyncio.get_running_loop()
            deadline = loop.time() + OPEN_WAIT
            while self._opening():
                left = deadline - loop.time()
                if left <= 0:
                    break
                try:
                    await asyncio.wait_for(self._changed.wait(), left)
                except asyncio.TimeoutError:
                    break
        s = self._session
        if s is not None and size > s.max_payload:
            raise RTCError("invalid_request", "the payload is longer than %d bytes" % s.max_payload)
        if s is None or s.ws is None:
            raise RTCError("not_connected", "messages are not connected")
        if not s.can_send:
            raise RTCError("forbidden", "the token does not allow sending messages")
        m: JSON = {"type": "message", "payload": payload}
        if topic:
            m["topic"] = topic
        if to:
            m["to"] = list(to)
        return await s.send(m)


class _Session:
    """The message connection of one participant session, over as many sockets
    as it takes."""

    def __init__(self, owner: Messages, url: str, sid: str, ticket: str, max_payload: int) -> None:
        self._owner = owner
        self.url, self.sid, self.ticket, self.max_payload = url, sid, ticket, max_payload
        self.can_send = True
        self.ws: Optional[ClientConnection] = None  # while it is ready
        self.been_open = False  # a socket of this session has been ready once
        self._next_id = 0
        self._last_seen = 0.0
        self._pending: "Dict[int, asyncio.Future[SentMessage]]" = {}
        self._probe = asyncio.Event()
        self._opened = 0.0  # when the current socket became ready, or 0
        self.task = asyncio.get_running_loop().create_task(self._run())

    def cancel(self) -> None:
        self._detach()
        self.task.cancel()

    def probe(self) -> None:
        self._probe.set()

    def _detach(self) -> None:
        self.ws = None
        pending, self._pending = self._pending, {}
        for f in pending.values():
            if not f.done():
                f.set_exception(
                    RTCError("connection_failed", "the connection for messages was lost; the message may have been delivered")
                )

    async def send(self, m: JSON) -> SentMessage:
        ws = self.ws
        assert ws is not None
        self._next_id += 1
        m["id"] = n = self._next_id
        reply: "asyncio.Future[SentMessage]" = asyncio.get_running_loop().create_future()
        self._pending[n] = reply
        try:
            await ws.send(json.dumps(m, ensure_ascii=False, separators=(",", ":")))
            done, _ = await asyncio.wait({reply}, timeout=ACK_TIMEOUT)
            if not done:
                raise RTCError("timeout", "the server did not confirm the message; it may have been delivered")
            return reply.result()
        except (OSError, websockets.ConnectionClosed):
            raise RTCError("connection_failed", "the connection for messages was lost") from None
        finally:
            self._pending.pop(n, None)
            if reply.done() and not reply.cancelled():
                reply.exception()

    async def _ping(self) -> None:
        if self.ws is not None:
            self._next_id += 1
            await self.ws.send(json.dumps({"type": "ping", "id": self._next_id}))

    async def _run(self) -> None:
        attempt = 0
        while True:
            await self._owner.call_connected.wait()
            self._opened = 0.0
            code = await self._serve()
            self._detach()
            log.info("messages: the connection ended (%d)", code)
            if not _retries(code):
                # The next joined brings a new ticket, or the call is ending.
                self._owner.set_state("unavailable")
                return
            self._owner.set_state("connecting")
            if self._opened and time.monotonic() - self._opened >= STABLE_AFTER:
                attempt = 0
            attempt += 1
            await asyncio.sleep(random.uniform(0, min(MAX_DELAY, FIRST_DELAY * 2.0 ** min(attempt - 1, 20))))

    async def _serve(self) -> int:
        """Opens one socket and serves it until it closes."""
        ws: Optional[ClientConnection] = None
        keepalive: "Optional[asyncio.Task[None]]" = None
        try:
            ws = await open_socket(self.url, HELLO_TIMEOUT)
            await ws.send(json.dumps({"type": "hello", "participantSid": self.sid, "ticket": self.ticket}))
            ready = await asyncio.wait_for(self._ready(ws), HELLO_TIMEOUT)
            self.ws, self._next_id = ws, 0
            self.can_send = ready.get("canSend") is not False
            self._opened = self._last_seen = time.monotonic()
            self._probe.clear()
            self.been_open = True
            keepalive = asyncio.get_running_loop().create_task(
                self._keepalive(ws, number(ready, "pingIntervalMs") / 1000 or 25.0)
            )
            self._owner.set_state("open")
            while True:
                raw = await ws.recv()
                self._last_seen = time.monotonic()
                m = parse(raw)
                if m is not None:
                    await self._handle(m)
        except websockets.ConnectionClosed:
            return (ws.close_code if ws is not None else None) or ABNORMAL
        except (OSError, asyncio.TimeoutError, websockets.WebSocketException):
            return ABNORMAL
        finally:
            if ws is not None:
                abandon(ws)
            if keepalive is not None:
                keepalive.cancel()
                await asyncio.gather(keepalive, return_exceptions=True)

    async def _ready(self, ws: ClientConnection) -> JSON:
        while True:
            m = parse(await ws.recv())
            if m is not None and m["type"] == "ready":
                return m

    async def _handle(self, m: JSON) -> None:
        if m["type"] == "message":
            if isinstance(m.get("payload"), str):
                await self._owner._room._deliver(_message(m))
            return
        f = self._pending.get(m["replyTo"]) if isinstance(m.get("replyTo"), int) else None
        if f is None or f.done():
            return
        if m["type"] == "ack":
            f.set_result(SentMessage(int(number(m, "recipients"))))
        elif m["type"] == "error":
            e = wire_error(m)
            if m.get("code") == "not_found":  # here: nobody addressed is in the room
                e.code = "not_found"
            f.set_exception(e)

    async def _keepalive(self, ws: ClientConnection, interval: float) -> None:
        """Closes a socket that has gone silent."""
        try:
            while True:
                try:
                    await asyncio.wait_for(self._probe.wait(), interval)
                except asyncio.TimeoutError:
                    if time.monotonic() - self._last_seen >= 2 * interval:
                        break
                    await self._ping()
                    continue
                self._probe.clear()
                asked = time.monotonic()
                await self._ping()
                await asyncio.sleep(PROBE_TIMEOUT)
                if self._last_seen < asked:
                    break
        except (OSError, websockets.ConnectionClosed):
            return
        abandon(ws)


def _message(m: JSON) -> Message:
    sender = obj(m, "from")
    try:
        sent_at = parse_datetime(text(m, "sentAt"))
    except ValueError:
        sent_at = _dt.datetime.now(_dt.timezone.utc)
    return Message(
        m["payload"],
        text(m, "topic"),
        MessageSender(text(sender, "sid"), text(sender, "identity")) if sender else None,
        sent_at,
    )


def _retries(code: int) -> bool:
    """Connect again after this close code (docs/data.md, section 6)."""
    return code in (4002, 4404, 4408, 4413, 4503) or not 4000 <= code <= 4999
