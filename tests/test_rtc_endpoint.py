"""Choosing a server, reading tokens, and what comes after a lost connection."""

from __future__ import annotations

import asyncio
import base64
import json
import time
from typing import Any, Callable, Coroutine, Dict, List, Tuple

import pytest

pytest.importorskip("aiortc")
pytest.importorskip("websockets")

from conftest import SECRET, Stub, load

from purpleume import create_token, rtc
from purpleume.rtc import _endpoint, _room, _signal
from purpleume.rtc._endpoint import Endpoint


def test_urls() -> None:
    f = _endpoint.signaling_url
    assert f("https://x.example") == "wss://x.example/rtc?v=1"
    assert f("http://127.0.0.1:80/") == "ws://127.0.0.1:80/rtc?v=1"
    assert f("wss://x.example/a/rtc?k=2") == "wss://x.example/a/rtc?k=2&v=1"
    assert f("ws://localhost:8081/rtc") == "ws://localhost:8081/rtc?v=1"
    assert f("ws://[::1]:8081") == "ws://[::1]:8081/rtc?v=1"
    # Plain ws:// to anything but loopback would send the token in the clear.
    for bad in ("", "x.example", "ftp://x.example", "wss://", "wss://[::1", "ws://x.example/rtc", "http://192.0.2.1:8081", "ws://localhost.example"):
        with pytest.raises(rtc.RTCError) as e:
            f(bad)
        assert e.value.code == "invalid_request"
    assert _endpoint.data_url("wss://x.example/rtc?v=1") == "wss://x.example/data?v=1"
    assert _endpoint.data_url("ws://x.example:1/a/rtc?v=1") == "ws://x.example:1/a/data?v=1"


def test_claims() -> None:
    token = create_token(SECRET, room="r", identity="i", region="sjc", ttl=60)
    claims = _endpoint.read_claims(token)
    assert claims.region == "sjc" and not claims.expired and abs(claims.exp - time.time() - 60) < 5
    assert claims.room == "r"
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


def test_placement_weights() -> None:
    vectors = load("edge_placement_vectors.json")
    assert vectors["weights"]
    for v in vectors["weights"]:
        assert _endpoint.placement_weight(v["room"], v["edge"]) == v["weight"], (v["room"], v["edge"])


def test_placement_orders() -> None:
    vectors = load("edge_placement_vectors.json")
    assert vectors["orders"]
    for v in vectors["orders"]:
        edges = [(e["id"], e["pop"], float(e["score"])) for e in v["edges"]]
        got = [edges[i][0] for i in _endpoint.rank_edges(edges, v["room"])]
        assert got == v["order"], v


def test_ranking_places_the_room() -> None:
    def edge(ident: str, pop: str) -> Endpoint:
        return Endpoint("wss://%s.example/rtc?v=1" % ident, False, ident, pop)

    nrt1, nrt2, nrt3, sin1, core = edge("nrt1", "nrt"), edge("nrt2", "nrt"), edge("nrt3", "nrt"), edge("sin1", "sin"), Endpoint("c", True)
    measured = [(sin1, 0.070, 0.0), (nrt1, 0.012, 0.0), (nrt2, 0.011, 0.0), (nrt3, 0.030, 0.0), (core, 0.001, 0.0)]
    # Without a room: by score, the location of the best edge first.
    assert _endpoint.rank(measured) == [nrt2, nrt1, nrt3, sin1, core]
    # With one: every client puts the same edge of the location first (the vectors' "team-standup").
    assert _endpoint.rank(measured, "team-standup") == [nrt3, nrt1, nrt2, sin1, core]
    assert _endpoint.rank(list(reversed(measured)), "team-standup") == [nrt3, nrt1, nrt2, sin1, core]
    # An overloaded edge is left out of its location while others answer.
    assert _endpoint.rank([(nrt3, 0.030, 95.0)] + measured[1:3], "team-standup") == [nrt1, nrt2]
    # Load counts in the score that orders the locations.
    assert _endpoint.rank([(nrt1, 0.012, 80.0), (sin1, 0.040, 0.0)], "team-standup") == [sin1, nrt1]
    # Edges without a pop (an older server) are each a location of their own.
    a, b = edge("nrt1", ""), edge("nrt2", "")
    assert _endpoint.rank([(a, 0.012, 0.0), (b, 0.011, 0.0)], "team-standup") == [b, a]


def test_the_list_carries_id_and_pop() -> None:
    body = {
        "data": [
            {
                "id": "global",
                "rtcUrl": "wss://home.example",
                "edges": [
                    {"id": "nrt1", "pop": "nrt", "rtcUrl": "wss://nrt1.example", "pingUrl": "https://nrt1.example/ping"},
                    {"id": "sin1", "rtcUrl": "wss://sin1.example", "pingUrl": "https://sin1.example/ping"},
                ],
                "cores": [{"id": "sjc", "pop": "sjc", "rtcUrl": "wss://core.example", "pingUrl": "https://core.example/ping"}],
            }
        ]
    }
    cands, _ = _endpoint._candidates(body, "global")
    assert [(e.id, e.pop, e.core) for e, _ in cands] == [("nrt1", "nrt", False), ("sin1", "", False), ("", "", True)]


def test_choosing_places_the_room(stub: Stub) -> None:
    edges = [
        {"id": i, "pop": "nrt", "rtcUrl": "wss://%s.example" % i, "pingUrl": stub.url + "/" + i, "status": "available"}
        for i in ("nrt1", "nrt2", "nrt3")
    ]
    region = {"id": "global", "rtcUrl": "wss://home.example", "edges": edges}
    stub.routes["/v1/regions"] = (200, {}, json.dumps({"data": [region]}).encode())
    for i in ("nrt1", "nrt2", "nrt3"):
        stub.routes["/" + i] = (200, {}, b"")

    async def choose(room: str) -> List[str]:
        got = await _endpoint.choose_endpoints("global", None, stub.url, True, room=room)
        return [e.url.split("/")[2] for e in got]

    assert asyncio.run(choose("team-standup")) == ["nrt3.example", "nrt1.example", "nrt2.example", "home.example"]
    assert asyncio.run(choose("lobby")) == ["nrt1.example", "nrt2.example", "nrt3.example", "home.example"]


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
    # "sjc" is the old name of "global": a list without "sjc" gives the entry of "global".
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


def test_a_retryable_close_after_kicked_ends_the_room() -> None:
    cases = {
        "kicked": "kicked",
        "banned": "kicked",
        "moderation": "kicked",
        "new_reason": "kicked",
        "room_closed": "room_closed",
        "replaced": "replaced",
        "account_suspended": "forbidden",
        "free_allowance_exhausted": "forbidden",
        "spending_limit": "forbidden",
    }
    for reason, want in cases.items():
        for code in (_signal.ABNORMAL, 1001, 4408, 4002):
            e = _room.classify(_signal.CloseInfo(code, kicked={"type": "kicked", "reason": reason, "message": "bye"}))
            assert (e.kind, e.reason) == ("final", want), (reason, code)
            assert e.error is not None and (e.error.code, e.error.reason) == ("forbidden", reason)
    assert _room.classify(_signal.CloseInfo(_signal.ABNORMAL)).kind == "resume"


class _Sent:
    def __init__(self) -> None:
        self.sent: List[Dict[str, Any]] = []

    def send(self, m: Dict[str, Any]) -> int:
        self.sent.append(m)
        return len(self.sent)


def _mute_room(monkeypatch: pytest.MonkeyPatch) -> Any:
    from purpleume.rtc._peer import LocalTrack
    from purpleume.rtc._types import ModerationStatus, Participant

    room = _room.Room.__new__(_room.Room)
    room._pending_mutes, room._parts, room._subs = {}, [], []
    room._local = Participant("PA_L", "me", True)
    room._mod_status = ModerationStatus()
    room._conn = conn = _Sent()  # type: ignore[assignment]
    room._peer = None
    events: List[Any] = []
    monkeypatch.setattr(room, "_emit", events.append)
    audio = rtc.AudioSource()
    audio._in_use = True
    t = LocalTrack(audio, "microphone")
    room._locals = [t]
    room._establish(conn, t, "TR_1")  # type: ignore[arg-type]
    return room, audio, t, conn, events


def _in_loop(test: Callable[..., Coroutine[Any, Any, None]]) -> Callable[..., None]:
    def run(monkeypatch: pytest.MonkeyPatch) -> None:
        asyncio.run(test(monkeypatch))

    run.__name__ = test.__name__
    return run


def _server_mute(room: Any, muted: bool) -> None:
    room._on_track_muted(None, {"type": "trackMuted", "participantSid": "PA_L", "trackSid": "TR_1", "muted": muted})


def _state(pub: Any) -> Tuple[bool, bool, bool]:
    return (pub.muted, pub.muted_by_publisher, pub.muted_by_server)


@_in_loop
async def test_the_server_mute_is_kept_apart(monkeypatch: pytest.MonkeyPatch) -> None:
    room, audio, t, conn, events = _mute_room(monkeypatch)
    pub = t.pub
    _server_mute(room, True)
    assert _state(pub) == (True, False, True)
    # Unmuting while the server mutes is refused and changes nothing.
    with pytest.raises(rtc.RTCError) as x:
        room.set_muted(audio, False)
    assert x.value.code == "forbidden" and conn.sent == [] and _state(pub) == (True, False, True)
    # Muting is said even while the server mutes: the server keeps it.
    room.set_muted(audio, True)
    assert conn.sent == [{"type": "mute", "trackSid": "TR_1", "muted": True}]
    assert _state(pub) == (True, True, True)
    # The server lifts its mute; it still holds ours.
    _server_mute(room, True)
    assert _state(pub) == (True, True, False) and audio._muted
    room.set_muted(audio, False)
    assert _state(pub) == (False, False, False) and not audio._muted
    assert events == [rtc.TrackMuted(room._local, pub, True), rtc.TrackMuted(room._local, pub, True)]


@_in_loop
async def test_a_lift_keeps_an_own_unmute(monkeypatch: pytest.MonkeyPatch) -> None:
    room, audio, t, conn, _ = _mute_room(monkeypatch)
    _server_mute(room, True)
    _server_mute(room, True)  # the lift; the server still holds a mute of the publisher's
    assert _state(t.pub) == (False, False, False) and not audio._muted
    assert conn.sent == [{"type": "mute", "trackSid": "TR_1", "muted": False}]


@_in_loop
async def test_the_server_mute_across_reconnects(monkeypatch: pytest.MonkeyPatch) -> None:
    room, audio, t, conn, _ = _mute_room(monkeypatch)
    room._reconcile_local(conn, {"sid": "TR_1", "muted": True, "mutedBy": "server"})
    assert _state(t.pub) == (True, False, True) and conn.sent == []
    room._reconcile_local(conn, {"sid": "TR_1", "muted": False})
    assert _state(t.pub) == (False, False, False)
    # A new session: the server's mute was about the old track and does not become the publisher's.
    _server_mute(room, True)
    room._drop_server_mutes()
    room._establish(conn, t, "TR_2")
    assert _state(t.pub) == (False, False, False) and not audio._muted


@_in_loop
async def test_moderation_off(monkeypatch: pytest.MonkeyPatch) -> None:
    from purpleume.rtc._types import Moderation, Participant, Publication

    room, _, _, _, events = _mute_room(monkeypatch)
    part = Participant("PA_R", "them", False)
    room._parts = [part]
    pub = Publication(room, part, "TR_V", "video", "camera")
    pub._mod = Moderation("flagged", "blur")
    part._pubs.append(pub)
    assert pub.concealed
    off = {"participantSid": "PA_R", "trackSid": "TR_V", "moderation": "off", "failMode": "open"}
    room._on_track_status(None, {"type": "trackModerationStatus", **off})
    assert pub.moderation == Moderation("off") and not pub.concealed
    room._on_moderation_status(None, {"type": "moderationStatus", "available": False, "failMode": "closed"})
    assert pub.moderation.state == "off"
    changed = [e for e in events if isinstance(e, rtc.TrackModerationChanged)]
    assert changed == [rtc.TrackModerationChanged(part, pub, Moderation("off"))]


def _mod_room(monkeypatch: pytest.MonkeyPatch, track: Dict[str, Any]) -> Any:
    """_mute_room with another participant, PA_R, who publishes the camera TR_V as described by track."""
    from purpleume.rtc._types import Participant, Permissions

    room, _, _, _, events = _mute_room(monkeypatch)
    room._subscribe_mode, room._perms = "none", Permissions()
    part = Participant("PA_R", "them", False)
    room._parts = [part]
    room._add_publication(part, {"sid": "TR_V", "kind": "video", "source": "camera", **track}, {})
    events.clear()
    return room, part, part._find("TR_V"), events


def _moderation(room: Any, **m: Any) -> None:
    room._on_moderation(None, {"type": "moderation", "participantSid": "PA_R", "trackSid": "TR_V", **m})


_RESUMES_AT = "2027-01-07T00:00:00Z"


def _at() -> Any:
    import datetime as dt

    return dt.datetime(2027, 1, 7, tzinfo=dt.timezone.utc)


@_in_loop
async def test_moderation_paused_and_resumed(monkeypatch: pytest.MonkeyPatch) -> None:
    from purpleume.rtc._types import Moderation, ModerationPause

    room, part, pub, events = _mod_room(monkeypatch, {"moderation": "clear"})
    _moderation(room, state="paused", reason="quota", resumesAt=_RESUMES_AT)
    pause = ModerationPause("quota", _at())
    assert pub.moderation == Moderation("paused", pause=pause)
    assert pub.moderation_pause == pause
    assert not pub.concealed
    # Fail mode closed does not apply to a paused track: its video flows.
    room._mod_status = rtc.ModerationStatus(True, "closed")
    assert not pub.concealed
    _moderation(room, state="resumed")
    assert pub.moderation == Moderation("clear") and pub.moderation_pause is None
    assert events == [
        rtc.ModerationChanged(part, pub, "paused", "", "", "", "quota", _at()),
        rtc.ModerationChanged(part, pub, "resumed", "", "", ""),
    ]
    assert events[1].reason is None and events[1].resumes_at is None


@_in_loop
async def test_moderation_paused_unknown_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    from purpleume.rtc._types import ModerationPause

    room, part, pub, events = _mod_room(monkeypatch, {"moderation": "clear"})
    _moderation(room, state="paused", reason="something_new")
    assert pub.moderation.state == "paused" and pub.moderation_pause == ModerationPause("something_new", None)
    assert events == [rtc.ModerationChanged(part, pub, "paused", "", "", "", "something_new", None)]


@_in_loop
async def test_moderation_paused_in_track_objects(monkeypatch: pytest.MonkeyPatch) -> None:
    from purpleume.rtc._types import ModerationPause

    room, part, pub, events = _mod_room(monkeypatch, {"moderation": "paused", "moderationPause": {"reason": "review"}})
    assert pub.moderation.state == "paused" and pub.moderation_pause == ModerationPause("review", None)
    assert not pub.concealed
    track: Dict[str, Any] = {"sid": "TR_S", "kind": "video", "source": "screen", "moderation": "paused"}
    track["moderationPause"] = {"reason": "quota", "resumesAt": _RESUMES_AT}
    room._on_track_published(None, {"type": "trackPublished", "participantSid": "PA_R", "track": track})
    screen = part._find("TR_S")
    assert screen is not None and screen.moderation.state == "paused" and not screen.concealed
    assert screen.moderation_pause == ModerationPause("quota", _at())
    assert not [e for e in events if isinstance(e, rtc.ModerationChanged)]


@_in_loop
async def test_moderation_status_leaves_a_paused_track(monkeypatch: pytest.MonkeyPatch) -> None:
    room, part, pub, _ = _mod_room(monkeypatch, {"moderation": "paused", "moderationPause": {"reason": "quota"}})
    room._on_moderation_status(None, {"type": "moderationStatus", "available": False, "failMode": "closed"})
    assert pub.moderation.state == "paused" and pub.moderation_pause is not None and not pub.concealed
    room._on_moderation_status(None, {"type": "moderationStatus", "available": True, "failMode": "closed"})
    assert pub.moderation.state == "paused" and pub.moderation_pause is not None
    # trackModerationStatus replaces the pause.
    status = {"participantSid": "PA_R", "trackSid": "TR_V", "moderation": "unavailable", "reason": "codec", "failMode": "open"}
    room._on_track_status(None, {"type": "trackModerationStatus", **status})
    assert pub.moderation.state == "unavailable" and pub.moderation_pause is None and pub.moderation.reason == "codec"


@_in_loop
async def test_moderation_paused_clears_the_fail_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    from purpleume.rtc._types import Moderation, ModerationPause

    room, part, pub, _ = _mod_room(monkeypatch, {"moderation": "clear"})
    status = {"participantSid": "PA_R", "trackSid": "TR_V", "moderation": "unavailable", "reason": "codec", "failMode": "closed"}
    room._on_track_status(None, {"type": "trackModerationStatus", **status})
    assert pub.concealed
    _moderation(room, state="paused", reason="quota")
    assert pub.moderation == Moderation("paused", pause=ModerationPause("quota")) and not pub.concealed


@_in_loop
async def test_moderation_states_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    from purpleume.rtc._types import Moderation

    room, part, pub, events = _mod_room(monkeypatch, {"moderation": "clear"})
    _moderation(room, state="someday")
    assert pub.moderation == Moderation("clear") and events == []
    _moderation(room, state="flagged", category="violence", action="blur", incidentId="in_1")
    assert pub.moderation == Moderation("flagged", "blur") and pub.concealed
    _moderation(room, state="clear")
    assert pub.moderation == Moderation("clear")
    assert events == [
        rtc.ModerationChanged(part, pub, "flagged", "violence", "blur", "in_1"),
        rtc.ModerationChanged(part, pub, "clear", "", "notify", ""),
    ]
