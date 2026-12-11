"""One signaling WebSocket (docs/protocol.md)."""

from __future__ import annotations

import asyncio
import json
import logging
import platform
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, Tuple
from urllib.parse import urlsplit

import websockets
from websockets.asyncio.client import ClientConnection, connect

from .._version import __version__
from ._errors import RTCError, describe, wire_error
from ._types import JSON

log = logging.getLogger("purpleume.rtc")

# websockets logs what it sends at DEBUG: tokens, tickets, messages.
_quiet = logging.getLogger("purpleume.rtc.websocket")
_quiet.setLevel(logging.WARNING)

DIAL_TIMEOUT = 10.0
JOIN_TIMEOUT = 15.0
CLOSE_TIMEOUT = 2.0
MAX_FRAME = 4 << 20
ABNORMAL = 1006  # the code of a connection that ended without one

CLIENT = {"sdk": "python", "version": __version__, "platform": "python%s; %s" % (platform.python_version(), platform.system().lower())}


@dataclass
class CloseInfo:
    """How a WebSocket ended. ``fatal`` is the error message that preceded the
    close, ``kicked`` the announcement of a removal."""

    code: int
    fatal: Optional[JSON] = None
    kicked: Optional[JSON] = None

    def error(self, message: str) -> RTCError:
        if self.fatal is not None:
            return wire_error(self.fatal)
        code = {
            4400: "invalid_request",
            4401: "unauthorized",
            4000: "forbidden",
            4001: "forbidden",
            4003: "forbidden",
            4403: "forbidden",
            4429: "rate_limited",
            4503: "region_at_capacity",
        }.get(self.code, "connection_failed")
        reason = None
        if self.kicked is not None:
            if isinstance(self.kicked.get("reason"), str):
                reason = self.kicked["reason"] or None
            if isinstance(self.kicked.get("message"), str):
                message = self.kicked["message"] or message
        return RTCError(code, "%s (close code %d)" % (message, self.code), reason=reason)

    def settle(self, code: Optional[int]) -> None:
        """Takes the close code, standing in for a close frame that did not
        arrive: a fatal error says what it would have been. Without it the
        connection would be taken as merely lost and resumed."""
        self.code = code or ABNORMAL
        if self.code == ABNORMAL and self.fatal is not None:
            self.code = close_code_for_wire(self.fatal.get("code"))


def close_code_for_wire(code: object) -> int:
    """The close code that follows a fatal error."""
    if code == "invalid_request":
        return 4400
    if code in ("unauthorized", "token_expired", "region_mismatch"):
        return 4401
    # Only fatal errors come here; a fatal forbidden is a refused join.
    if code in ("forbidden", "account_suspended", "banned", "limit_exceeded"):
        return 4403
    if code == "rate_limited":
        return 4429
    if code == "region_at_capacity":
        return 4503
    return 1011


class JoinError(Exception):
    def __init__(self, info: CloseInfo, error: RTCError) -> None:
        super().__init__(error.message)
        self.info, self.error = info, error

    @property
    def unavailable(self) -> bool:
        """This server cannot be used now, another one may."""
        return self.info.code == 4503 or 1001 <= self.info.code <= 1014


async def open_socket(url: str, timeout: float) -> ClientConnection:
    """Raises OSError, TimeoutError or WebSocketException."""
    return await connect(
        url,
        open_timeout=timeout,
        close_timeout=CLOSE_TIMEOUT,
        ping_interval=None,
        max_size=MAX_FRAME,
        logger=_quiet,
        user_agent_header="purpleume-python-rtc/" + __version__,
    )


def parse(raw: Any) -> Optional[JSON]:
    """None for a frame that is not a message."""
    if not isinstance(raw, str):
        return None
    try:
        m = json.loads(raw)
    except ValueError:
        return None
    return m if isinstance(m, dict) and isinstance(m.get("type"), str) else None


def abandon(ws: ClientConnection) -> None:
    """Lets go of a socket without a closing handshake."""
    ws.transport.abort()


class Connection:
    """Messages go out in the order of ``send``; incoming ones go to the
    handler given to ``start``, in order."""

    def __init__(self, ws: ClientConnection, url: str) -> None:
        self._ws, self.url = ws, url
        self._next_id = 0
        self._out: "asyncio.Queue[Optional[str]]" = asyncio.Queue()
        self._handler: Optional[Callable[[JSON], None]] = None
        self._last_seen = time.monotonic()
        self._tasks: "list[asyncio.Task[None]]" = []
        self._leaving = False
        self.info = CloseInfo(ABNORMAL)
        self.ended: "asyncio.Future[None]" = asyncio.get_running_loop().create_future()

    def send(self, m: JSON) -> int:
        self._next_id += 1
        m["id"] = self._next_id
        self._out.put_nowait(json.dumps(m, ensure_ascii=False, separators=(",", ":")))
        return self._next_id

    def start(self, handler: Callable[[JSON], None], ping_interval: float) -> None:
        self._handler = handler
        loop = asyncio.get_running_loop()
        self._tasks = [
            loop.create_task(self._read()),
            loop.create_task(self._write()),
            loop.create_task(self._ping(ping_interval)),
        ]

    def detach(self) -> None:
        """Ignores whatever arrives from now on."""
        self._handler = None

    async def recv(self) -> JSON:
        while True:
            m = parse(await self._ws.recv())
            if m is not None:
                return self._note(m)

    def _note(self, m: JSON) -> JSON:
        if m["type"] == "error" and m.get("fatal"):
            self.info.fatal = m
        elif m["type"] == "kicked":
            self.info.kicked = m
        return m

    async def _read(self) -> None:
        try:
            while True:
                raw = await self._ws.recv()
                self._last_seen = time.monotonic()
                m = parse(raw)
                if m is None or m["type"] == "pong":
                    continue
                self._note(m)
                if self._handler is not None:
                    try:
                        self._handler(m)
                    except Exception as e:
                        # Without the text: it may quote the message.
                        log.error("a %r message could not be handled: %s", m["type"], describe(e))
        except (OSError, websockets.ConnectionClosed):
            pass
        finally:
            self.info.settle(self._ws.close_code)
            if not self.ended.done():
                self.ended.set_result(None)

    async def _write(self) -> None:
        try:
            while True:
                data = await self._out.get()
                if data is None:
                    return
                await self._ws.send(data)
        except (OSError, websockets.ConnectionClosed):
            pass  # the reader reports it

    async def _ping(self, interval: float) -> None:
        while True:
            await asyncio.sleep(interval)
            if time.monotonic() - self._last_seen >= 2 * interval:
                log.info("the server went silent")
                abandon(self._ws)
                return
            self.send({"type": "ping", "ts": int(time.time() * 1000)})

    async def close(self, leave: bool) -> None:
        """Ends the session (``leave``), or lets go of the connection so that
        the session can still be resumed."""
        self.detach()
        try:
            if leave and not self._leaving:
                self._leaving = True
                self.send({"type": "leave"})
                self._out.put_nowait(None)
                if self._tasks:
                    await asyncio.wait({self._tasks[1]}, timeout=CLOSE_TIMEOUT)
                # Waits for the server's close, so that the leave is known to have arrived.
                await self._ws.close()
        except (OSError, websockets.ConnectionClosed):
            pass
        finally:
            abandon(self._ws)
            for t in self._tasks:
                t.cancel()
            await asyncio.gather(*self._tasks, return_exceptions=True)


async def dial_and_join(url: str, token: str, resume: Optional[JSON]) -> Tuple[Connection, JSON]:
    """Opens a connection and joins. Failures are JoinError."""
    try:
        ws = await open_socket(url, DIAL_TIMEOUT)
    except websockets.InvalidStatus as e:
        if e.response.status_code != 429:
            raise _unreachable(e, url) from None
        after = e.response.headers.get("Retry-After", "")
        error = RTCError(
            "rate_limited",
            "too many connections from this address",
            retry_after=float(after) if after.isdigit() and int(after) else None,
        )
        raise JoinError(CloseInfo(4429), error) from None
    except (OSError, asyncio.TimeoutError, websockets.WebSocketException) as e:
        raise _unreachable(e, url) from None
    conn = Connection(ws, url)
    join: JSON = {"type": "join", "id": 1, "token": token, "client": CLIENT}
    conn._next_id = 1
    if resume is not None:
        join["resume"] = resume
    deadline = time.monotonic() + JOIN_TIMEOUT
    ok = False
    try:
        await ws.send(json.dumps(join))
        m = await asyncio.wait_for(conn.recv(), JOIN_TIMEOUT)
        if m["type"] == "joined":
            ok = True
            return conn, m
        while True:  # the close code is authoritative; it follows the error at once
            await asyncio.wait_for(conn.recv(), max(0.0, deadline - time.monotonic()))
    except asyncio.TimeoutError:
        if conn.info.fatal is not None:  # refused, but the close did not follow
            conn.info.settle(None)
            raise JoinError(conn.info, conn.info.error("the server refused the connection")) from None
        raise JoinError(CloseInfo(ABNORMAL), RTCError("timeout", "the server did not answer in time")) from None
    except (OSError, websockets.ConnectionClosed):
        conn.info.settle(ws.close_code)
        raise JoinError(conn.info, conn.info.error("the server refused the connection")) from None
    finally:
        if not ok:
            abandon(ws)


def _unreachable(e: Exception, url: str) -> JoinError:
    # The text of some errors quotes the request; its type says enough. The
    # message names the host and the usual cause: where plain HTTPS passes, a
    # proxy or a firewall can still stop WebSocket connections.
    host = urlsplit(url).hostname or ""
    message = "the server could not be reached (%s)" % type(e).__name__
    if host:
        message += ": no WebSocket connection to %s" % host
    message += ". A proxy or a firewall may be blocking it"
    return JoinError(CloseInfo(ABNORMAL), RTCError("connection_failed", message))
