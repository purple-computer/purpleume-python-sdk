from __future__ import annotations

import asyncio
import builtins
import datetime as dt
from typing import Any, Awaitable, Callable, List, TypeVar

import pytest

httpx = pytest.importorskip("httpx")

from purpleume import (  # noqa: E402
    APIConnectionError,
    APIError,
    AsyncClient,
    NotFoundError,
    RateLimitError,
    ServerError,
    ValidationError,
)

from conftest import KEY_ID, SECRET, FakeSleep, Stub, closed_port_url  # noqa: E402
from test_client import DELIVERY, ENDPOINT, EVENT, ROOM, SETTINGS  # noqa: E402

T = TypeVar("T")


async def _done(call: Awaitable[None]) -> str:
    await call
    return "done"


def run(stub_url: str, sleep: FakeSleep, body: Callable[[AsyncClient], Awaitable[T]], **kwargs: Any) -> T:
    async def main() -> T:
        async with AsyncClient(SECRET, base_url=stub_url, sleep=sleep.aio, rand=lambda: 1.0, **kwargs) as client:
            return await body(client)

    return asyncio.run(main())


def test_request_shape_matches_the_sync_client(stub: Stub, sleep: FakeSleep) -> None:
    stub.reply(200, ROOM)
    stub.reply(204)
    stub.reply(204)
    stub.reply(204)
    stub.reply(200, {"data": []})

    async def body(c: AsyncClient) -> str:
        room = await c.rooms.get("town.hall:2026-11_a", region="ams1")
        await c.participants.remove("standup", "user-42", ban=True)
        await c.participants.mute("standup", "user-42", muted=False, sources=["camera"])
        await c.rooms.send_message("standup", "x", topic="chat", to=["user-42"])
        await c.regions.list()
        return room.sid

    assert run(stub.url, sleep, body) == "rm_1"
    assert [(r.method, r.target) for r in stub.requests] == [
        ("GET", "/v1/rooms/town.hall%3A2026-11_a?region=ams1"),
        ("DELETE", "/v1/rooms/standup/participants/user-42?ban=true"),
        ("POST", "/v1/rooms/standup/participants/user-42/mute"),
        ("POST", "/v1/rooms/standup/messages"),
        ("GET", "/v1/regions"),
    ]
    assert stub.requests[0].headers["authorization"] == "Bearer " + SECRET
    assert stub.requests[0].headers["user-agent"].startswith("purpleume-python/")
    assert stub.requests[2].json() == {"muted": False, "sources": ["camera"]}
    assert stub.requests[2].headers["content-type"] == "application/json"
    assert stub.requests[3].json() == {"payload": "x", "topic": "chat", "to": ["user-42"]}
    assert "authorization" not in stub.requests[4].headers


def test_every_group_is_callable(stub: Stub, sleep: FakeSleep) -> None:
    token = {"token": "t", "expiresAt": "2026-11-15T11:00:00Z", "region": "sjc", "rtcUrl": "wss://x"}
    usage = {"from": "2026-11-01", "to": "2026-11-02", "granularity": "day", "data": [],
             "totals": {"participantMinutes": 0, "moderationMinutes": 0}}  # fmt: skip
    for status, payload in [
        (201, token), (200, {"data": [ROOM], "nextCursor": None}), (204, None), (200, {"data": [], "nextCursor": "n"}),
        (200, usage), (200, {"data": [ENDPOINT]}), (201, {**ENDPOINT, "secret": "whsec_x"}), (200, ENDPOINT),
        (200, ENDPOINT), (204, None), (200, {**ENDPOINT, "secret": "whsec_y"}), (202, DELIVERY),
        (200, {"data": [DELIVERY], "nextCursor": None}), (202, DELIVERY),
        (200, {"data": [EVENT], "nextCursor": None}), (200, SETTINGS), (200, SETTINGS),
        (200, {"data": [], "nextCursor": None}),
    ]:  # fmt: skip
        stub.reply(status, payload)

    async def body(c: AsyncClient) -> List[Any]:
        return [
            (await c.tokens.create(room="r", identity="i")).region,
            len((await c.rooms.list()).data),
            await _done(c.rooms.close("standup")),
            (await c.participants.list("standup")).next_cursor,
            (await c.usage.get(from_date="2026-11-01", to_date="2026-11-02")).granularity,
            len(await c.webhooks.list()),
            (await c.webhooks.create(url="https://example.com/hook")).secret,
            (await c.webhooks.get("wh_1")).id,
            (await c.webhooks.update("wh_1", enabled=True)).id,
            await _done(c.webhooks.delete("wh_1")),
            (await c.webhooks.rotate_secret("wh_1")).secret,
            (await c.webhooks.test("wh_1")).id,
            len((await c.webhooks.list_deliveries("wh_1")).data),
            (await c.webhooks.resend_delivery("wh_1", "del_1")).id,
            (await c.events.list()).data[0].type,
            (await c.moderation.get_settings()).fail_mode,
            (await c.moderation.update_settings(enabled=True)).enabled,
            (await c.moderation.list_incidents()).next_cursor,
        ]

    assert run(stub.url, sleep, body) == [
        "sjc", 1, "done", "n", "day", 1, "whsec_x", "wh_1", "wh_1", "done", "whsec_y", "del_1", 1, "del_1",
        "room.started", "open", True, None,
    ]  # fmt: skip
    assert [(r.method, r.target) for r in stub.requests] == [
        ("POST", "/v1/tokens"), ("GET", "/v1/rooms"), ("DELETE", "/v1/rooms/standup"),
        ("GET", "/v1/rooms/standup/participants"), ("GET", "/v1/usage?from=2026-11-01&to=2026-11-02"),
        ("GET", "/v1/webhooks"), ("POST", "/v1/webhooks"), ("GET", "/v1/webhooks/wh_1"),
        ("PATCH", "/v1/webhooks/wh_1"), ("DELETE", "/v1/webhooks/wh_1"),
        ("POST", "/v1/webhooks/wh_1/rotate-secret"), ("POST", "/v1/webhooks/wh_1/test"),
        ("GET", "/v1/webhooks/wh_1/deliveries"), ("POST", "/v1/webhooks/wh_1/deliveries/del_1/resend"),
        ("GET", "/v1/events"), ("GET", "/v1/moderation/settings"), ("PATCH", "/v1/moderation/settings"),
        ("GET", "/v1/moderation/incidents"),
    ]  # fmt: skip


def test_async_tokens_revoke_all(stub: Stub, sleep: FakeSleep) -> None:
    stub.reply(200, {"tokensValidFrom": "2026-12-20T05:37:51Z"})

    async def body(c: AsyncClient) -> Any:
        return (await c.tokens.revoke_all()).tokens_valid_from

    assert run(stub.url, sleep, body) == dt.datetime(2026, 12, 20, 5, 37, 51, tzinfo=dt.timezone.utc)
    assert [(r.method, r.target) for r in stub.requests] == [("POST", "/v1/tokens/revoke-all")]


def test_async_iterators(stub: Stub, sleep: FakeSleep) -> None:
    stub.reply(200, {"data": [{**ROOM, "name": "a"}], "nextCursor": "c1"})
    stub.reply(200, {"data": [{**ROOM, "name": "b"}], "nextCursor": None})
    stub.reply(200, {"data": [DELIVERY], "nextCursor": None})
    stub.reply(200, {"data": [EVENT], "nextCursor": None})
    stub.reply(200, {"data": [], "nextCursor": None})
    part = {"sid": "pa_1", "identity": "p1", "joinedAt": "2026-11-15T10:00:00Z", "tracks": []}
    stub.reply(200, {"data": [part], "nextCursor": "q2"})
    stub.reply(200, {"data": [{**part, "identity": "p2"}], "nextCursor": None})

    async def body(c: AsyncClient) -> List[Any]:
        out: List[Any] = [r.name async for r in c.rooms.list_all(limit=1)]
        out += [d.id async for d in c.webhooks.list_all_deliveries("wh_1")]
        out += [e.id async for e in c.events.list_all()]
        out += [i.id async for i in c.moderation.list_all_incidents()]
        out += [p.identity async for p in c.participants.list_all("standup", limit=1)]
        with pytest.raises(ValidationError):
            c.rooms.list_all(limit=0)
        with pytest.raises(ValidationError):
            c.participants.list_all("standup", limit=501)
        return out

    assert run(stub.url, sleep, body) == ["a", "b", "del_1", "evt_1", "p1", "p2"]
    assert [r.target for r in stub.requests[-2:]] == [
        "/v1/rooms/standup/participants?limit=1",
        "/v1/rooms/standup/participants?cursor=q2&limit=1",
    ]
    assert [r.target for r in stub.requests[:2]] == ["/v1/rooms?limit=1", "/v1/rooms?cursor=c1&limit=1"]


def test_retry_policy_is_shared(stub: Stub, sleep: FakeSleep) -> None:
    stub.error(429, "rate_limited", headers={"Retry-After": "4"})
    stub.error(503, "region_at_capacity")
    stub.reply(200, ROOM)
    assert run(stub.url, sleep, lambda c: c.rooms.get("standup")).name == "standup"
    assert sleep.calls == [4.0, 1.0]

    sleep.calls.clear()
    stub.error(500, "internal")
    with pytest.raises(ServerError):
        run(stub.url, sleep, lambda c: c.webhooks.create(url="https://example.com/hook"))
    assert sleep.calls == []  # unsafe POST is not retried

    for _ in range(3):
        stub.error(429, "rate_limited", retryAfter=1)
    with pytest.raises(RateLimitError) as e:
        run(stub.url, sleep, lambda c: c.webhooks.test("wh_1"))
    assert e.value.retry_after == 1.0 and sleep.calls == [1.0, 1.0]


def test_errors_and_network_failures(stub: Stub, sleep: FakeSleep) -> None:
    stub.error(404, "not_found", "no such room", requestId="req_7")
    with pytest.raises(NotFoundError) as e:
        run(stub.url, sleep, lambda c: c.rooms.get("standup"))
    assert (e.value.status, e.value.code, e.value.request_id) == (404, "not_found", "req_7")

    with pytest.raises(APIConnectionError) as e2:
        run(closed_port_url(), sleep, lambda c: c.rooms.get("standup"), timeout=2)
    assert e2.value.code == "network_error" and SECRET not in str(e2.value)
    assert sleep.calls == [0.5, 1.0]


def test_connection_error_keeps_the_cause(sleep: FakeSleep) -> None:
    with pytest.raises(APIConnectionError) as e:
        run(closed_port_url(), sleep, lambda c: c.rooms.get("standup"), timeout=2, max_retries=0)
    assert e.value.__cause__ is not None
    assert "request failed without a response: " in str(e.value) and "127.0.0.1" not in str(e.value)


def test_a_response_larger_than_16_mib_is_not_read_or_retried(stub: Stub, sleep: FakeSleep) -> None:
    stub.reply(503, b"x" * ((16 << 20) + 1), {"X-Request-Id": "req_big"})
    stub.reply(200, ROOM)  # would be served if a retry happened
    with pytest.raises(APIError) as e:
        run(stub.url, sleep, lambda c: c.rooms.get("standup"))
    assert (e.value.code, e.value.status, e.value.request_id) == ("invalid_response", 503, "req_big")
    assert len(stub.requests) == 1 and sleep.calls == []


def test_redirects_are_not_followed(stub: Stub, sleep: FakeSleep) -> None:
    stub.reply(302, b"", {"Location": stub.url + "/elsewhere"})
    with pytest.raises(Exception) as e:
        run(stub.url, sleep, lambda c: c.rooms.get("standup"))
    assert getattr(e.value, "status", None) == 302 and len(stub.requests) == 1


def test_caller_supplied_http_client_is_used_and_not_closed(stub: Stub, sleep: FakeSleep) -> None:
    stub.reply(200, ROOM)

    async def main() -> bool:
        async with httpx.AsyncClient(follow_redirects=True) as http:
            async with AsyncClient(SECRET, base_url=stub.url, http_client=http) as c:
                assert KEY_ID in repr(c) and SECRET not in repr(c)
                await c.rooms.get("standup")
            return bool(http.is_closed)

    assert asyncio.run(main()) is False


def test_helpful_import_error_without_httpx(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = builtins.__import__

    def fake_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "httpx":
            raise ImportError("No module named 'httpx'")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(ImportError, match=r"purpleume\[async\]"):
        AsyncClient(SECRET)


def test_a_404_after_an_uncertain_delete_is_its_success(stub: Stub, sleep: FakeSleep) -> None:
    # As in the sync client.
    stub.error(502, "internal")
    stub.error(404, "not_found")
    assert run(stub.url, sleep, lambda c: _done(c.rooms.close("standup"))) == "done"
    stub.error(502, "internal")
    stub.error(404, "not_found")
    with pytest.raises(NotFoundError):
        run(stub.url, sleep, lambda c: c.participants.remove("standup", "user-42", ban=True))


def test_iterator_stops_when_a_cursor_comes_back(stub: Stub, sleep: FakeSleep) -> None:
    # As in the sync client.
    for cursor in ("a", "b", "a", "b"):
        stub.reply(200, {"data": [ROOM], "nextCursor": cursor})

    async def body(c: AsyncClient) -> int:
        return len([r async for r in c.rooms.list_all()])

    assert run(stub.url, sleep, body) == 3
    assert len(stub.requests) == 3


def test_timeout_limits_the_whole_attempt(sleep: FakeSleep) -> None:
    import socket
    import threading
    import time

    # Headers at once, then one byte of the body every 0.1 s.
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)
    stop = threading.Event()

    def serve() -> None:
        conn, _ = listener.accept()
        conn.recv(65536)
        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: 1000\r\n\r\n")
        try:
            while not stop.is_set():
                conn.sendall(b" ")
                time.sleep(0.1)
        except OSError:
            pass
        finally:
            conn.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        started = time.monotonic()
        with pytest.raises(APIConnectionError) as e:
            run("http://127.0.0.1:%d" % listener.getsockname()[1], sleep, lambda c: c.rooms.get("standup"), timeout=0.5, max_retries=0)
        assert time.monotonic() - started < 2.0
        assert "timed out" in str(e.value)
    finally:
        stop.set()
        t.join(5)
        listener.close()
