"""Choosing a server, reading tokens, and what comes after a lost connection."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from typing import Any, Dict, List

import pytest

pytest.importorskip("aiortc")
pytest.importorskip("websockets")

from conftest import SECRET, Stub

from purpleume import create_token, rtc
from purpleume.rtc import _endpoint, _room, _signal
from purpleume.rtc._endpoint import Endpoint


def test_urls() -> None:
    f = _endpoint.signaling_url
    assert f("https://x.example") == "wss://x.example/rtc?v=1"
    assert f("http://127.0.0.1:80/") == "ws://127.0.0.1:80/rtc?v=1"
    assert f("wss://x.example/a/rtc?k=2") == "wss://x.example/a/rtc?k=2&v=1"
    for bad in ("", "x.example", "ftp://x.example", "wss://", "wss://[::1"):
        with pytest.raises(rtc.RTCError) as e:
            f(bad)
        assert e.value.code == "invalid_request"
    assert _endpoint.data_url("wss://x.example/rtc?v=1") == "wss://x.example/data?v=1"
    assert _endpoint.data_url("ws://x.example:1/a/rtc?v=1") == "ws://x.example:1/a/data?v=1"


def test_claims() -> None:
    token = create_token(SECRET, room="r", identity="i", region="sjc", ttl=60)
    claims = _endpoint.read_claims(token)
    assert claims.region == "sjc" and not claims.expired and abs(claims.exp - time.time() - 60) < 5
    body = base64.urlsafe_b64encode(json.dumps({"region": "../evil"}).encode()).decode().rstrip("=")
    for bad in ("", "secret-text", "a.b.c", token.split(".")[0] + "." + body + "." + token.split(".")[2]):
        with pytest.raises(rtc.RTCError) as e:
            _endpoint.read_claims(bad)
        assert e.value.code == "invalid_token"
        assert not bad or bad not in str(e.value)


def test_ranking() -> None:
    near, far, full, core = (Endpoint(x, x == "core") for x in ("near", "far", "full", "core"))
    measured = [(core, 0.001, 0.0), (far, 0.050, 0.0), (full, 0.001, 95.0), (near, 0.010, 20.0)]
    assert _endpoint.rank(measured) == [near, far, core]
    assert _endpoint.rank([(full, 0.001, 95.0), (core, 0.001, 0.0)]) == [full, core]
    # 100 % of load weighs as much as 50 ms
    assert _endpoint.rank([(near, 0.010, 80.0), (far, 0.040, 0.0)]) == [far, near]
    assert _endpoint.server_load("edge, load;dur=42") == 42.0
    assert _endpoint.server_load("load;desc=x;dur=999") == 100.0
    assert _endpoint.server_load("load;dur=x", 7.0) == 7.0


def test_choosing(stub: Stub) -> None:
    region: Dict[str, Any] = {
        "id": "sjc",
        "rtcUrl": "wss://home.example",
        "edges": [
            {"rtcUrl": "wss://busy.example", "pingUrl": stub.url + "/busy", "status": "available"},
            {"rtcUrl": "wss://idle.example", "pingUrl": stub.url + "/idle", "status": "available"},
            {"rtcUrl": "wss://down.example", "pingUrl": stub.url + "/down", "status": "unavailable"},
            {"rtcUrl": 5},
        ],
        "cores": [{"rtcUrl": "wss://core.example", "pingUrl": stub.url + "/core", "status": "degraded"}],
    }
    stub.routes["/v1/regions"] = (200, {}, json.dumps({"data": [{"id": "nrt"}, region]}).encode())
    for target, load in (("/busy", 99), ("/idle", 1), ("/core", 0)):
        stub.routes[target] = (200, {"Server-Timing": "load;dur=%d" % load}, b"")

    async def choose(**kw: Any) -> List[str]:
        args = {"region": "sjc", "url": None, "api_url": stub.url, "edges": True, **kw}
        return [e.url.split("/")[2] for e in await _endpoint.choose_endpoints(**args)]

    assert asyncio.run(choose()) == ["idle.example", "core.example", "home.example"]
    assert asyncio.run(choose(exclude="wss://idle.example/rtc?v=1")) == ["busy.example", "core.example", "home.example"]
    assert asyncio.run(choose(edges=False)) == ["sjc.rtc.purpleume.com"]
    assert asyncio.run(choose(url="ws://127.0.0.1:1")) == ["127.0.0.1:1"]
    assert asyncio.run(choose(region="fra")) == ["fra.rtc.purpleume.com"]
    assert asyncio.run(choose(api_url="http://127.0.0.1:1")) == ["sjc.rtc.purpleume.com"]
    assert all("purpleume-python-rtc/" in r.headers["user-agent"] for r in stub.requests)


def test_an_sjc_token_uses_the_global_entry() -> None:
    # "sjc" is the old name of "global": a list without "sjc" gives the entry of "global" (O3 S-15).
    def entry(rid: str) -> Dict[str, Any]:
        return {
            "id": rid,
            "rtcUrl": "wss://%s.example" % rid,
            "edges": [{"rtcUrl": "wss://%s-e1.example" % rid, "pingUrl": "https://%s-e1.example/ping" % rid, "status": "available"}],
        }

    def hosts(body: Dict[str, Any], region: str) -> List[str]:
        cands, home = _endpoint._candidates(body, region)
        return [e.url.split("/")[2] for e, _ in cands] + [home.split("/")[2] if home else ""]

    assert hosts({"data": [entry("global")]}, "sjc") == ["global-e1.example", "global.example"]
    assert hosts({"data": [entry("global"), entry("sjc")]}, "sjc") == ["sjc-e1.example", "sjc.example"]
    assert hosts({"data": [entry("global")]}, "global") == ["global-e1.example", "global.example"]
    assert hosts({"data": [entry("global")]}, "fra") == [""]


def test_what_a_close_code_means() -> None:
    def kind(code: int) -> str:
        return _room.classify(_signal.CloseInfo(code)).kind

    assert [kind(c) for c in (1000, 4000, 4001, 4003, 4400, 4403, 4999)] == ["final"] * 7
    assert [kind(c) for c in (1001, 1006, 1011, 4408)] == ["resume"] * 4
    assert [kind(c) for c in (4002, 4401, 4429, 4503)] == ["fresh", "token", "rate_limit", "capacity"]


def test_delays() -> None:
    p = rtc.ReconnectPolicy()
    for attempt in range(1, 40):
        assert 0 <= _room.backoff(attempt, 0.3, 5.0) <= min(5.0, 0.3 * 2.0 ** (attempt - 1))
    error = rtc.RTCError("rate_limited", "x", retry_after=7)
    assert 7 <= _room._delay(_room._Ending("rate_limit", "", error), 1, p) <= 7.3
    assert _room._delay(_room._Ending("resume", "", now=True), 1, p) == 0
    assert max(_room._delay(_room._Ending("fresh", ""), 1, p) for _ in range(99)) <= 0.25
    assert max(_room._delay(_room._Ending("capacity", ""), 9, p) for _ in range(99)) > 5


def test_a_fatal_error_without_a_close_frame() -> None:
    def settled(code: str) -> int:
        info = _signal.CloseInfo(_signal.ABNORMAL, fatal={"type": "error", "code": code, "fatal": True})
        info.settle(None)
        return info.code

    assert [settled(c) for c in ("forbidden", "account_suspended", "banned", "limit_exceeded")] == [4403] * 4
    assert [settled(c) for c in ("unauthorized", "token_expired", "region_mismatch")] == [4401] * 3
    assert [settled(c) for c in ("invalid_request", "rate_limited", "region_at_capacity", "new")] == [
        4400,
        4429,
        4503,
        1011,
    ]
    info = _signal.CloseInfo(_signal.ABNORMAL, fatal={"code": "forbidden"})
    info.settle(4000)  # a close frame wins
    assert info.code == 4000
    info = _signal.CloseInfo(_signal.ABNORMAL)
    info.settle(1006)
    assert info.code == 1006

    from websockets.asyncio.server import ServerConnection, serve

    async def run(joined: bool) -> _signal.CloseInfo:
        async def handler(ws: ServerConnection) -> None:
            await ws.recv()
            if joined:
                await ws.send(json.dumps({"type": "joined", "participant": {"sid": "PA_1", "identity": "a"}}))
            await ws.send(json.dumps({"type": "error", "code": "account_suspended", "message": "s", "fatal": True}))
            await asyncio.sleep(0.2)  # an abort drops what is still buffered
            ws.transport.abort()  # no close frame

        async with serve(handler, "127.0.0.1", 0) as server:
            port = list(server.sockets)[0].getsockname()[1]
            url = "ws://127.0.0.1:%d/rtc?v=1" % port
            if not joined:
                with pytest.raises(_signal.JoinError) as x:
                    await _signal.dial_and_join(url, "t", None)
                assert not x.value.unavailable and x.value.error.code == "account_suspended"
                return x.value.info
            conn, _ = await _signal.dial_and_join(url, "t", None)
            conn.start(lambda m: None, 10.0)
            await asyncio.wait_for(conn.ended, 5)
            await conn.close(leave=False)
            return conn.info

    for joined in (False, True):
        e = _room.classify(asyncio.run(run(joined)))
        assert (e.kind, e.reason) == ("final", "forbidden"), joined
        assert e.error is not None and e.error.code == "account_suspended"


def test_the_kicked_reason() -> None:
    for reason, code in (("banned", 4000), ("moderation", 4000), ("free_allowance_exhausted", 4403)):
        e = _room.classify(_signal.CloseInfo(code, kicked={"type": "kicked", "reason": reason, "message": "bye"}))
        assert e.error is not None and (e.error.code, e.error.reason) == ("forbidden", reason)
        assert e.error.message.startswith("bye")
    e = _room.classify(_signal.CloseInfo(4403))
    assert e.error is not None and e.error.reason is None


def test_limits_and_pushback(monkeypatch: pytest.MonkeyPatch) -> None:
    from purpleume.rtc._types import parse_limits

    assert parse_limits({"maxMessageBytes": 65536, "maxResolution": "2160p"}).max_message_bytes == 65536

    room = _room.Room.__new__(_room.Room)
    room._pending_mutes = {}
    events: List[Any] = []
    monkeypatch.setattr(room, "_emit", events.append)
    for m in (
        {"type": "error", "code": "limit_exceeded", "limit": "video_resolution", "message": "too large"},
        {"type": "error", "code": "limit_exceeded"},
        {"type": "error", "code": "rate_limited", "retryAfter": 2},
        {"type": "error", "code": "internal"},
        {"type": "error", "code": "limit_exceeded", "fatal": True},  # the close that follows tells
    ):
        room._on_error(None, m)  # type: ignore[arg-type]
    room._note_limit(_peer_refused({"code": "limit_exceeded"}))
    room._note_limit(_peer_refused({"code": "forbidden"}))
    assert events == [
        rtc.LimitExceeded("video_resolution", "too large"),
        rtc.LimitExceeded("unknown", "a limit was exceeded"),
        rtc.RateLimited(2.0),
        rtc.LimitExceeded("publish_tracks", "publishing the camera was refused (limit_exceeded)"),
    ]


def _peer_refused(rejection: Dict[str, Any]) -> rtc.RTCError:
    from purpleume.rtc._peer import refused

    return refused(rejection, "publishing the camera", "publish_tracks")
