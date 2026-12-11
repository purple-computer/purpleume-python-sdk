"""Sending messages while the connection for them is first opened (#234)."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Awaitable, Callable, List

import pytest

pytest.importorskip("aiortc")
pytest.importorskip("websockets")

from websockets.asyncio.server import ServerConnection, serve

from purpleume import rtc
from purpleume.rtc import _messages


def run(test: Callable[[], Awaitable[None]]) -> Callable[[], None]:
    def wrapped() -> None:
        asyncio.run(asyncio.wait_for(test(), 20))

    wrapped.__name__ = getattr(test, "__name__")
    return wrapped


class FakeRoom:
    def __init__(self) -> None:
        self.events: List[Any] = []
        self.tasks: List["asyncio.Future[Any]"] = []

    def _emit(self, ev: Any) -> None:
        self.events.append(ev)

    def _keep(self, task: "asyncio.Future[Any]") -> None:
        self.tasks.append(task)

    async def _deliver(self, m: Any) -> None:
        pass


class DataServer:
    """Answers the hello of its first socket with ready once ``ready`` is set
    (later sockets never get ready), acks every message, and closes the socket
    once ``drop`` is set."""

    def __init__(self) -> None:
        self.ready = asyncio.Event()
        self.drop = asyncio.Event()
        self.sockets = 0
        self.url = ""

    async def handle(self, ws: ServerConnection) -> None:
        await ws.recv()  # hello
        self.sockets += 1
        if self.sockets > 1:
            await asyncio.Event().wait()
        await self.ready.wait()
        await ws.send(json.dumps({"type": "ready", "pingIntervalMs": 25000}))

        async def dropper() -> None:
            await self.drop.wait()
            await ws.close(1011, "gone")

        task = asyncio.get_running_loop().create_task(dropper())
        try:
            async for raw in ws:
                m = json.loads(raw)
                if m.get("type") == "message":
                    await ws.send(json.dumps({"type": "ack", "replyTo": m["id"], "recipients": 2}))
        except Exception:
            pass
        finally:
            task.cancel()


class Joined:
    def __init__(self) -> None:
        self.server = DataServer()
        self.room = FakeRoom()
        self.msgs: _messages.Messages

    async def __aenter__(self) -> "Joined":
        self._srv = await serve(self.server.handle, "127.0.0.1", 0)
        port = list(self._srv.sockets)[0].getsockname()[1]
        room: Any = self.room
        self.msgs = _messages.Messages(room)
        self.msgs.update("ws://127.0.0.1:%d/rtc?v=1" % port, "PA_1", {"ticket": "t"})
        return self

    async def __aexit__(self, *exc: Any) -> None:
        self.msgs.stop()
        for t in self.room.tasks:
            t.cancel()
        await asyncio.gather(*self.room.tasks, return_exceptions=True)
        self._srv.close()


async def until(check: Callable[[], bool]) -> None:
    for _ in range(500):
        if check():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("never happened")


@run
async def test_send_waits_for_first_ready() -> None:
    async with Joined() as j:
        assert j.msgs.state == "connecting"
        send = asyncio.ensure_future(j.msgs.send("hi", None, None))
        await asyncio.sleep(0.2)
        assert not send.done()
        j.server.ready.set()
        sent = await asyncio.wait_for(send, 5)
        assert sent.recipients == 2


@run
async def test_send_gives_up_waiting() -> None:
    old, _messages.OPEN_WAIT = _messages.OPEN_WAIT, 0.15
    try:
        async with Joined() as j:  # never ready
            start = time.monotonic()
            with pytest.raises(rtc.RTCError) as e:
                await j.msgs.send("hi", None, None)
            assert e.value.code == "not_connected"
            assert 0.14 <= time.monotonic() - start < 3
    finally:
        _messages.OPEN_WAIT = old


@run
async def test_send_waiting_ends() -> None:
    for end in ("stop", "pause"):
        async with Joined() as j:  # never ready
            send = asyncio.ensure_future(j.msgs.send("hi", None, None))
            await asyncio.sleep(0.1)
            assert not send.done()
            j.msgs.stop() if end == "stop" else j.msgs.pause()
            with pytest.raises(rtc.RTCError) as e:
                await asyncio.wait_for(send, 3)
            assert e.value.code == "not_connected", end
    async with Joined() as j:  # the caller gives up
        send = asyncio.ensure_future(j.msgs.send("hi", None, None))
        await asyncio.sleep(0.1)
        send.cancel()
        with pytest.raises(asyncio.CancelledError):
            await send


@run
async def test_send_fails_at_once_after_break() -> None:
    async with Joined() as j:
        j.server.ready.set()
        await until(lambda: j.msgs.state == "open")
        j.server.drop.set()  # the next socket is never ready
        await until(lambda: j.msgs.state == "connecting")
        start = time.monotonic()
        with pytest.raises(rtc.RTCError) as e:
            await j.msgs.send("hi", None, None)
        assert e.value.code == "not_connected" and time.monotonic() - start < 0.1
