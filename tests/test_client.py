from __future__ import annotations

import datetime as dt
import json
import logging
from typing import Any, Callable, Dict, List

import pytest

import purpleume
from purpleume import (
    APIConnectionError,
    APIError,
    AuthenticationError,
    Client,
    ConflictError,
    ErrorCode,
    Grants,
    InvalidRequestError,
    NotFoundError,
    PermissionDeniedError,
    PurpleumeError,
    RateLimitError,
    ServerError,
    ValidationError,
)

from conftest import KEY_ID, SECRET, FakeSleep, Stub, closed_port_url

UTC = dt.timezone.utc

ROOM = {
    "name": "standup", "region": "sjc", "sid": "rm_1", "createdAt": "2026-11-15T10:00:00Z",
    "participantCount": 2, "moderated": True,
}  # fmt: skip
ENDPOINT = {
    "id": "wh_1", "url": "https://example.com/hook", "events": ["room.started"], "enabled": True,
    "createdAt": "2026-11-15T10:00:00.123456789+09:00", "disabledReason": None, "lastSuccessAt": None,
}  # fmt: skip
DELIVERY = {
    "id": "del_1", "eventId": "evt_1", "eventType": "webhook.test", "status": "pending",
    "attempts": 0, "createdAt": "2026-11-15T10:00:00Z", "responseStatus": None, "nextAttemptAt": None,
}  # fmt: skip
SETTINGS = {
    "enabled": True, "actions": {"sexual": "block"}, "thresholds": {"sexual": 0.9, "violence": 1},
    "sources": ["camera"], "failMode": "open", "allowTokenOverride": False, "allowRemoteProcessing": False,
}  # fmt: skip
EVENT = {
    "id": "evt_1", "type": "room.started", "created": 1763164800, "region": "sjc", "project": "prj_1",
    "apiVersion": "2026-11-15", "data": {"room": {"name": "standup", "sid": "rm_1"}},
}  # fmt: skip


@pytest.fixture()
def client(stub: Stub, sleep: FakeSleep) -> Client:
    # rand=1.0 makes the jitter factor exactly 1, so backoff delays are 0.5, 1, 2, ...
    return Client(SECRET, base_url=stub.url, sleep=sleep, rand=lambda: 1.0)


# --- request shape ---------------------------------------------------------


def test_headers_auth_and_user_agent(stub: Stub, client: Client) -> None:
    stub.reply(200, {"data": [], "nextCursor": None})
    assert client.rooms.list().data == []
    r = stub.requests[0]
    assert r.headers["authorization"] == "Bearer " + SECRET
    assert r.headers["user-agent"] == "purpleume-python/" + purpleume.__version__
    assert r.headers["accept"] == "application/json"
    assert "content-type" not in r.headers
    assert purpleume.__version__ == "0.1.0b5"


def test_public_endpoint_does_not_receive_the_secret(stub: Stub, client: Client) -> None:
    stub.reply(
        200,
        {
            "data": [
                {
                    "id": "ams", "name": "Amsterdam, NL", "status": "available",
                    "rtcUrl": "wss://ams.rtc.purpleume.com/rtc", "pingUrl": "https://ams.rtc.purpleume.com/ping",
                    "moderation": {"mode": "remote", "processedIn": "sjc"},
                }  # fmt: skip
            ]
        },
    )
    (region,) = client.regions.list()
    assert (region.id, region.status, region.moderation.mode, region.moderation.processed_in) == (
        "ams", "available", "remote", "sjc",
    )  # fmt: skip
    r = stub.requests[0]
    assert (r.method, r.target) == ("GET", "/v1/regions")
    assert "authorization" not in r.headers


def test_regions_cores_and_edges(stub: Stub, client: Client) -> None:
    stub.reply(200, json.loads('{"data":[{"id":"global","name":"Global","status":"available","rtcUrl":"wss://global.rtc.purpleume.com/rtc","pingUrl":"https://sjc.rtc.purpleume.com/ping","moderation":{"mode":"local"},"cores":[{"id":"sjc","name":"Fremont","status":"available","rtcUrl":"wss://sjc.rtc.purpleume.com/rtc","pingUrl":"https://sjc.rtc.purpleume.com/ping"},{"id":"ams","name":"Amsterdam","status":"degraded","rtcUrl":"wss://ams.rtc.purpleume.com/rtc","pingUrl":"https://ams.rtc.purpleume.com/ping"}],"edges":[{"id":"nrt","name":"Tokyo, JP","rtcUrl":"wss://nrt.rtc.purpleume.com/rtc","pingUrl":"https://nrt.rtc.purpleume.com/ping"},{"id":"nrt2","name":"Tokyo, JP","rtcUrl":"wss://nrt2.rtc.purpleume.com/rtc","pingUrl":"https://nrt2.rtc.purpleume.com/ping","pop":"nrt"}]}]}'))
    (g,) = client.regions.list()
    assert [(c.id, c.name, c.status, c.rtc_url, c.ping_url) for c in g.cores] == [
        ("sjc", "Fremont", "available", "wss://sjc.rtc.purpleume.com/rtc", "https://sjc.rtc.purpleume.com/ping"),
        ("ams", "Amsterdam", "degraded", "wss://ams.rtc.purpleume.com/rtc", "https://ams.rtc.purpleume.com/ping"),
    ]
    # An older server sends no pop: it is then empty.
    assert [(e.id, e.name, e.ping_url, e.pop) for e in g.edges] == [
        ("nrt", "Tokyo, JP", "https://nrt.rtc.purpleume.com/ping", ""),
        ("nrt2", "Tokyo, JP", "https://nrt2.rtc.purpleume.com/ping", "nrt"),
    ]


def test_regions_without_cores(stub: Stub, client: Client) -> None:
    stub.reply(
        200,
        {
            "data": [
                {
                    "id": "global", "name": "Global", "status": "available",
                    "rtcUrl": "wss://global.rtc.purpleume.com/rtc", "pingUrl": "https://sjc.rtc.purpleume.com/ping",
                    "moderation": {"mode": "local"},
                }
            ]
        },
    )  # fmt: skip
    (g,) = client.regions.list()
    assert (g.cores, g.edges) == ([], [])


def test_tokens_create(stub: Stub, client: Client) -> None:
    stub.reply(
        201,
        {"token": "a.b.c", "expiresAt": "2026-11-15T11:00:00Z", "region": "sjc", "rtcUrl": "wss://sjc.rtc.purpleume.com/rtc"},
    )
    res = client.tokens.create(
        room="standup", identity="user-42", region="sjc", name="山田", metadata="m", ttl=120,
        grants=Grants(publish=False, sources=[]), moderation=False,
    )  # fmt: skip
    assert res.token == "a.b.c" and res.region == "sjc"
    assert res.expires_at == dt.datetime(2026, 11, 15, 11, tzinfo=UTC)
    assert "a.b.c" not in repr(res)
    r = stub.requests[0]
    assert (r.method, r.target) == ("POST", "/v1/tokens")
    assert r.headers["content-type"] == "application/json"
    assert r.json() == {
        "room": "standup", "identity": "user-42", "region": "sjc", "name": "山田", "metadata": "m",
        "ttl": 120, "grants": {"publish": False, "sources": []}, "moderation": False,
    }  # fmt: skip
    assert "山田".encode("utf-8") in r.body  # sent as UTF-8, not \u-escaped

    stub.reply(201, {"token": "t", "expiresAt": "2026-11-15T11:00:00Z", "region": "sjc", "rtcUrl": "wss://x"})
    client.tokens.create(room="r", identity="i")
    assert stub.requests[1].json() == {"room": "r", "identity": "i"}  # optional members are left out

    stub.reply(201, {"token": "t", "expiresAt": "2026-11-15T11:00:00Z", "region": "sjc", "rtcUrl": "wss://x"})
    client.tokens.create(room="r", identity="i", max_resolution="1080p", moderation_mode="fixed")
    assert stub.requests[2].json() == {"room": "r", "identity": "i", "maxResolution": "1080p", "moderationMode": "fixed"}

    stub.reply(201, {"token": "t", "expiresAt": "2026-11-15T11:00:00Z", "region": "sjc", "rtcUrl": "wss://x"})
    client.tokens.create(room="r", identity="i", max_resolution="", moderation_mode="")
    assert stub.requests[3].json() == {"room": "r", "identity": "i"}  # "" = not set, as in the Go SDK


def test_tokens_revoke_all(stub: Stub, client: Client) -> None:
    stub.reply(200, {"tokensValidFrom": "2026-12-20T05:37:51Z"})
    res = client.tokens.revoke_all()
    assert res.tokens_valid_from == dt.datetime(2026, 12, 20, 5, 37, 51, tzinfo=UTC)
    r = stub.requests[0]
    assert (r.method, r.target, r.body) == ("POST", "/v1/tokens/revoke-all", b"")


def test_tokens_revoke_all_is_retried_after_a_5xx(stub: Stub, client: Client, sleep: FakeSleep) -> None:
    # Safe to repeat: a repeat only returns the same or a later instant.
    stub.error(502, "internal")
    stub.reply(200, {"tokensValidFrom": "2026-12-20T05:37:51Z"})
    client.tokens.revoke_all()
    assert len(stub.requests) == 2 and sleep.calls == [0.5]


def test_rooms_get_and_close_paths_and_query(stub: Stub, client: Client) -> None:
    stub.reply(200, ROOM)
    room = client.rooms.get("town.hall:2026-11_a", region="ams1")
    assert (room.name, room.sid, room.participant_count, room.moderated) == ("standup", "rm_1", 2, True)
    assert room.created_at == dt.datetime(2026, 11, 15, 10, tzinfo=UTC)
    assert room.raw["sid"] == "rm_1"
    stub.reply(204)
    client.rooms.close("standup")
    assert [(r.method, r.target) for r in stub.requests] == [
        ("GET", "/v1/rooms/town.hall%3A2026-11_a?region=ams1"),
        ("DELETE", "/v1/rooms/standup"),
    ]


def test_participants(stub: Stub, client: Client) -> None:
    stub.reply(
        200,
        {
            "data": [
                {
                    "sid": "pa_1", "identity": "user-42", "name": "Aiko", "joinedAt": "2026-11-15T10:00:00.5Z",
                    "connection": "relay",
                    "tracks": [
                        {
                            "sid": "tr_1", "kind": "video", "source": "camera", "muted": False, "moderation": "clear",
                            "layers": [
                                {"rid": "q", "width": 320, "height": 180, "active": True},
                                {"rid": "f", "active": False},
                            ],
                        },
                        {"sid": "tr_2", "kind": "audio", "source": "microphone", "muted": False},
                    ],
                },  # fmt: skip
                {"sid": "pa_2", "identity": "v", "joinedAt": "2026-11-15T10:00:01Z", "tracks": []},
            ],
            "nextCursor": "pc2",
        },
    )
    page = client.participants.list("standup", region="sjc", cursor="pc1", limit=500)
    assert page.next_cursor == "pc2"
    a, b = page.data
    assert (a.identity, a.name, a.connection, a.joined_at.microsecond) == ("user-42", "Aiko", "relay", 500000)
    assert (a.tracks[0].source, a.tracks[0].muted, a.tracks[0].moderation) == ("camera", False, "clear")
    q, f = a.tracks[0].layers or []
    assert (q.rid, q.width, q.height, q.active) == ("q", 320, 180, True)
    assert (f.rid, f.width, f.height, f.active) == ("f", None, None, False)
    assert a.tracks[1].layers is None
    assert (b.name, b.metadata, b.connection, b.tracks) == (None, None, None, [])

    stub.reply(204)
    client.participants.remove("standup", "viewer:7@example.com")
    stub.reply(204)
    client.participants.remove("standup", "user-42", ban=True, region="sjc")
    stub.reply(204)
    client.participants.mute("standup", "user-42")
    stub.reply(204)
    client.participants.mute("standup", "user-42", muted=False, sources=["microphone", "screen"], region="sjc")

    assert [(r.method, r.target) for r in stub.requests] == [
        ("GET", "/v1/rooms/standup/participants?region=sjc&cursor=pc1&limit=500"),
        ("DELETE", "/v1/rooms/standup/participants/viewer%3A7%40example.com"),
        ("DELETE", "/v1/rooms/standup/participants/user-42?region=sjc&ban=true"),
        ("POST", "/v1/rooms/standup/participants/user-42/mute"),
        ("POST", "/v1/rooms/standup/participants/user-42/mute?region=sjc"),
    ]
    assert stub.requests[1].body == b""
    assert stub.requests[3].json() == {"muted": True}
    assert stub.requests[4].json() == {"muted": False, "sources": ["microphone", "screen"]}


def test_send_message(stub: Stub, client: Client) -> None:
    stub.reply(204)
    client.rooms.send_message("standup", "日本", topic="agent.state", to=["user-42"], region="sjc")
    stub.reply(204)
    client.rooms.send_message("standup", "x")
    assert [(r.method, r.target) for r in stub.requests] == [
        ("POST", "/v1/rooms/standup/messages?region=sjc"),
        ("POST", "/v1/rooms/standup/messages"),
    ]
    assert stub.requests[0].json() == {"payload": "日本", "topic": "agent.state", "to": ["user-42"]}
    assert stub.requests[1].json() == {"payload": "x"}
    for bad in (dict(payload=""), dict(payload=1), dict(payload="x", to="user-42"), dict(payload="x", topic=1)):
        with pytest.raises(ValidationError):
            client.rooms.send_message("standup", **bad)
    assert len(stub.requests) == 2


def test_usage(stub: Stub, client: Client) -> None:
    report = {
        "from": "2026-11-01", "to": "2026-11-15", "granularity": "day",
        "data": [{"period": "2026-11-01", "participantMinutes": 10, "moderationMinutes": 2,
                  "meters": {"participant_minutes": 6, "participant_minutes_audio": 4, "moderation_minutes": 2}}],
        "totals": {"participantMinutes": 10, "moderationMinutes": 2,
                   "meters": {"participant_minutes": 6, "participant_minutes_audio": 4, "moderation_minutes": 2}},
        "freeTier": {
            "periodStart": "2026-10-31T09:30:00Z", "periodEnd": "2026-11-30T09:30:00Z",
            "participantMinutesIncluded": 10000, "participantMinutesUsed": 10,
        },
    }  # fmt: skip
    stub.reply(200, report)
    u = client.usage.get(from_date=dt.date(2026, 11, 1), to_date="2026-11-15", granularity="day", region="sjc")
    assert (u.from_date, u.to_date) == (dt.date(2026, 11, 1), dt.date(2026, 11, 15))
    assert u.data[0].participant_minutes == 10 and u.totals.moderation_minutes == 2
    assert u.data[0].meters == {"participant_minutes": 6, "participant_minutes_audio": 4, "moderation_minutes": 2}
    assert u.totals.meters["participant_minutes_audio"] == 4
    assert u.free_tier is not None
    assert u.free_tier.participant_minutes_included == 10000 and u.free_tier.moderation_minutes_used is None
    utc = dt.timezone.utc
    assert u.free_tier.period_start == dt.datetime(2026, 10, 31, 9, 30, tzinfo=utc)
    assert u.free_tier.period_end == dt.datetime(2026, 11, 30, 9, 30, tzinfo=utc)
    assert (u.free_tier.plan, u.free_tier.billable_usd, u.free_tier.spending_limit_reached) == (None, None, False)
    stub.reply(200, {**report, "freeTier": {
        "participantMinutesUsed": 1, "moderationMinutesUsed": 0, "usedUsd": "350.00", "allowanceUsd": "300.00",
        "baseAllowanceUsd": "100.00", "alphaCreditUsd": "200.00", "creditsAvailableUsd": "50.00",
        "creditsUsedUsd": "0.00", "billableUsd": "0.00", "spendingLimitUsd": "500.00",
        "spendingLimitReached": True, "allowanceExceeded": False, "pro": True, "plan": "business",
        "planCreditUsd": "200.00", "planCreditUsedUsd": "50.00",
    }})  # fmt: skip
    paid = client.usage.get(from_date="2026-11-01", to_date="2026-11-15").free_tier
    assert paid is not None
    assert (paid.base_allowance_usd, paid.alpha_credit_usd, paid.credits_available_usd, paid.credits_used_usd) == (
        "100.00", "200.00", "50.00", "0.00",
    )  # fmt: skip
    assert (paid.billable_usd, paid.spending_limit_usd, paid.spending_limit_reached) == ("0.00", "500.00", True)
    assert (paid.pro, paid.plan, paid.plan_credit_usd, paid.plan_credit_used_usd) == (True, "business", "200.00", "50.00")
    stub.reply(200, {**report, "freeTier": {"participantMinutesUsed": 1}})
    free = client.usage.get(from_date="2026-11-01", to_date="2026-11-15").free_tier
    assert free is not None and free.period_start is None and free.period_end is None
    stub.reply(200, {k: v for k, v in report.items() if k != "freeTier"})
    assert client.usage.get(from_date="2026-11-01", to_date=dt.datetime(2026, 11, 15, 23, 0)).free_tier is None
    assert [r.target for r in stub.requests] == [
        "/v1/usage?from=2026-11-01&to=2026-11-15&granularity=day&region=sjc",
        "/v1/usage?from=2026-11-01&to=2026-11-15",
        "/v1/usage?from=2026-11-01&to=2026-11-15",
        "/v1/usage?from=2026-11-01&to=2026-11-15",
    ]


def test_webhooks_crud(stub: Stub, client: Client) -> None:
    stub.reply(200, {"data": [ENDPOINT]})
    (ep,) = client.webhooks.list()
    assert (ep.id, ep.events, ep.enabled, ep.description, ep.disabled_reason) == (
        "wh_1", ["room.started"], True, None, None,
    )  # fmt: skip
    # nanosecond fraction and a numeric offset parse on every supported Python
    assert ep.created_at == dt.datetime(2026, 11, 15, 1, 0, 0, 123456, tzinfo=UTC)

    stub.reply(201, {**ENDPOINT, "secret": "whsec_shown_once"})
    created = client.webhooks.create(
        url="https://example.com/hook", events=["room.started"], description="d", enabled=False
    )
    assert created.secret == "whsec_shown_once" and created.id == "wh_1"
    assert "whsec_shown_once" not in repr(created) and "secret" not in created.raw

    stub.reply(201, {**ENDPOINT, "secret": "whsec_x"})
    client.webhooks.create(url="https://example.com/hook")
    stub.reply(200, ENDPOINT)
    assert client.webhooks.get("wh_1").url == "https://example.com/hook"
    stub.reply(200, {**ENDPOINT, "enabled": False, "disabledReason": "manual"})
    assert client.webhooks.update("wh_1", enabled=False, events=[]).disabled_reason == "manual"
    stub.reply(204)
    client.webhooks.delete("wh/1 x")
    stub.reply(200, {**ENDPOINT, "secret": "whsec_new"})
    assert client.webhooks.rotate_secret("wh_1").secret == "whsec_new"
    stub.reply(202, DELIVERY)
    d = client.webhooks.test("wh_1")
    assert (d.id, d.event_id, d.event_type, d.status, d.attempts, d.response_status, d.error) == (
        "del_1", "evt_1", "webhook.test", "pending", 0, None, None,
    )  # fmt: skip
    stub.reply(202, {**DELIVERY, "status": "retrying", "responseStatus": 500, "durationMs": 12, "error": "http_5xx"})
    d = client.webhooks.resend_delivery("wh_1", "del_1")
    assert (d.status, d.response_status, d.duration_ms, d.error) == ("retrying", 500, 12, "http_5xx")

    assert [(r.method, r.target) for r in stub.requests] == [
        ("GET", "/v1/webhooks"),
        ("POST", "/v1/webhooks"),
        ("POST", "/v1/webhooks"),
        ("GET", "/v1/webhooks/wh_1"),
        ("PATCH", "/v1/webhooks/wh_1"),
        ("DELETE", "/v1/webhooks/wh%2F1%20x"),
        ("POST", "/v1/webhooks/wh_1/rotate-secret"),
        ("POST", "/v1/webhooks/wh_1/test"),
        ("POST", "/v1/webhooks/wh_1/deliveries/del_1/resend"),
    ]
    assert stub.requests[1].json() == {
        "url": "https://example.com/hook", "events": ["room.started"], "description": "d", "enabled": False,
    }  # fmt: skip
    assert stub.requests[2].json() == {"url": "https://example.com/hook"}
    assert stub.requests[4].json() == {"events": [], "enabled": False}
    assert stub.requests[6].body == b"" and stub.requests[6].headers.get("content-length") == "0"


def test_moderation_settings(stub: Stub, client: Client) -> None:
    stub.reply(200, SETTINGS)
    s = client.moderation.get_settings()
    assert (s.enabled, s.actions, s.fail_mode, s.sources) == (True, {"sexual": "block"}, "open", ["camera"])
    assert s.thresholds == {"sexual": 0.9, "violence": 1.0}
    assert (s.allow_token_override, s.allow_remote_processing) == (False, False)
    assert s.mode == "auto"  # absent from an older server
    assert s.allow_distillation is False  # absent from an older server
    stub.reply(200, {**SETTINGS, "failMode": "closed", "mode": "fixed", "allowDistillation": True})
    s = client.moderation.update_settings(
        enabled=False, actions={"violence": "disconnect"}, thresholds={"violence": 0.75}, sources=["screen"],
        fail_mode="closed", allow_token_override=True, allow_remote_processing=True, mode="fixed",
        allow_distillation=True,
    )  # fmt: skip
    assert s.fail_mode == "closed" and s.mode == "fixed" and s.allow_distillation is True
    assert [(r.method, r.target) for r in stub.requests] == [
        ("GET", "/v1/moderation/settings"),
        ("PATCH", "/v1/moderation/settings"),
    ]
    assert stub.requests[1].json() == {
        "enabled": False, "actions": {"violence": "disconnect"}, "thresholds": {"violence": 0.75},
        "sources": ["screen"], "failMode": "closed", "allowTokenOverride": True, "allowRemoteProcessing": True,
        "mode": "fixed", "allowDistillation": True,
    }  # fmt: skip


# --- pagination ------------------------------------------------------------


def test_rooms_iterator_walks_every_page(stub: Stub, client: Client) -> None:
    stub.reply(200, {"data": [{**ROOM, "name": "a"}, {**ROOM, "name": "b"}], "nextCursor": "c 1/+="})
    stub.reply(200, {"data": [], "nextCursor": "c2"})  # an empty page in the middle is not the end
    stub.reply(200, {"data": [{**ROOM, "name": "c"}], "nextCursor": None})
    it = client.rooms.list_all(region="sjc", limit=2)
    assert stub.requests == []  # lazy: nothing is fetched until iteration starts
    assert [r.name for r in it] == ["a", "b", "c"]
    assert [r.target for r in stub.requests] == [
        "/v1/rooms?region=sjc&limit=2",
        "/v1/rooms?region=sjc&cursor=c+1%2F%2B%3D&limit=2",
        "/v1/rooms?region=sjc&cursor=c2&limit=2",
    ]


def test_iterator_stops_fetching_when_the_consumer_stops(stub: Stub, client: Client) -> None:
    stub.reply(200, {"data": [ROOM, ROOM], "nextCursor": "c1"})
    for _room in client.rooms.list_all():
        break
    assert len(stub.requests) == 1


def test_iterator_does_not_loop_on_a_repeated_cursor(stub: Stub, client: Client) -> None:
    stub.reply(200, {"data": [ROOM], "nextCursor": "same"})
    stub.reply(200, {"data": [ROOM], "nextCursor": "same"})
    assert len(list(client.rooms.list_all())) == 2
    assert len(stub.requests) == 2


def test_iterator_stops_when_a_cursor_comes_back(stub: Stub, client: Client) -> None:
    # A -> B -> A would go round for ever.
    stub.reply(200, {"data": [ROOM], "nextCursor": "a"})
    stub.reply(200, {"data": [ROOM], "nextCursor": "b"})
    stub.reply(200, {"data": [ROOM], "nextCursor": "a"})
    stub.reply(200, {"data": [ROOM], "nextCursor": "b"})
    assert len(list(client.rooms.list_all())) == 3
    assert len(stub.requests) == 3


def test_single_page_calls(stub: Stub, client: Client) -> None:
    stub.reply(200, {"data": [ROOM], "nextCursor": "next"})
    page = client.rooms.list(cursor="cur", limit=1)
    assert len(page.data) == 1 and page.next_cursor == "next"
    stub.reply(200, {"data": [DELIVERY], "nextCursor": None})
    dpage = client.webhooks.list_deliveries("wh_1", status="failed", cursor="c", limit=200)
    assert dpage.next_cursor is None and dpage.data[0].id == "del_1"
    stub.reply(200, {"data": [EVENT, {**EVENT, "id": "evt_2", "type": "future.type", "data": {"x": 1}}], "nextCursor": ""})
    epage = client.events.list(type="room.started", since=dt.datetime(2026, 11, 15, 19, 0, tzinfo=dt.timezone(dt.timedelta(hours=9))))
    assert epage.next_cursor is None
    assert isinstance(epage.data[0].data, purpleume.RoomEventData)
    assert epage.data[1].data == purpleume.UnknownEventData(raw={"x": 1})
    incident = {
        "id": "inc_1", "createdAt": "2026-11-15T10:00:00Z", "region": "sjc",
        "room": {"name": "standup", "sid": "rm_1"}, "participant": {"sid": "pa_1", "identity": "user-42"},
        "track": {"sid": "tr_1", "source": "camera"}, "category": "sexual", "score": 0.93, "action": "blur",
    }  # fmt: skip
    stub.reply(200, {"data": [incident], "nextCursor": None})
    ipage = client.moderation.list_incidents(region="sjc", room="standup", since="2026-11-01T00:00:00Z", limit=10)
    inc = ipage.data[0]
    assert (inc.id, inc.room.name, inc.participant.identity, inc.track.source, inc.score, inc.processed_in) == (
        "inc_1", "standup", "user-42", "camera", 0.93, None,
    )  # fmt: skip
    assert [r.target for r in stub.requests] == [
        "/v1/rooms?cursor=cur&limit=1",
        "/v1/webhooks/wh_1/deliveries?status=failed&cursor=c&limit=200",
        "/v1/events?type=room.started&since=2026-11-15T10%3A00%3A00Z",
        "/v1/moderation/incidents?region=sjc&room=standup&since=2026-11-01T00%3A00%3A00Z&limit=10",
    ]


def test_list_is_one_page_and_list_all_iterates_as_in_the_node_and_go_sdks(stub: Stub, client: Client) -> None:
    stub.reply(200, {"data": [ROOM], "nextCursor": "next"})
    page = client.rooms.list()
    assert isinstance(page, purpleume.Page) and page.next_cursor == "next"
    assert len(stub.requests) == 1  # eager: exactly one request, no iteration needed
    for resource, one_page, every_item in [
        (client.rooms, "list", "list_all"),
        (client.events, "list", "list_all"),
        (client.webhooks, "list_deliveries", "list_all_deliveries"),
        (client.moderation, "list_incidents", "list_all_incidents"),
    ]:
        assert callable(getattr(resource, one_page)) and callable(getattr(resource, every_item))
    # The old spellings are gone, not aliased.
    for resource, gone in [
        (client.rooms, "list_page"),
        (client.events, "list_page"),
        (client.webhooks, "list_deliveries_page"),
        (client.moderation, "list_incidents_page"),
    ]:
        assert not hasattr(resource, gone)


def test_other_iterators(stub: Stub, client: Client) -> None:
    stub.reply(200, {"data": [DELIVERY], "nextCursor": "d2"})
    stub.reply(200, {"data": [{**DELIVERY, "id": "del_2"}], "nextCursor": None})
    assert [d.id for d in client.webhooks.list_all_deliveries("wh_1", status="failed")] == ["del_1", "del_2"]
    stub.reply(200, {"data": [EVENT], "nextCursor": "e2"})
    stub.reply(200, {"data": [{**EVENT, "id": "evt_2"}], "nextCursor": None})
    assert [e.id for e in client.events.list_all(limit=1)] == ["evt_1", "evt_2"]
    stub.reply(200, {"data": [], "nextCursor": None})
    assert list(client.moderation.list_all_incidents(room="standup")) == []
    assert [r.target for r in stub.requests] == [
        "/v1/webhooks/wh_1/deliveries?status=failed",
        "/v1/webhooks/wh_1/deliveries?status=failed&cursor=d2",
        "/v1/events?limit=1",
        "/v1/events?cursor=e2&limit=1",
        "/v1/moderation/incidents?room=standup",
    ]


# --- retries ---------------------------------------------------------------


def test_429_waits_as_retry_after_says_then_succeeds(stub: Stub, client: Client, sleep: FakeSleep) -> None:
    stub.error(429, "rate_limited", retryAfter=7, headers={"Retry-After": "7"})
    stub.reply(200, ROOM)
    assert client.rooms.get("standup").name == "standup"
    assert sleep.calls == [7.0]
    assert len(stub.requests) == 2


def test_429_is_retried_even_for_calls_that_are_not_retry_safe(stub: Stub, client: Client, sleep: FakeSleep) -> None:
    stub.error(429, "rate_limited", headers={"Retry-After": "0"})  # 0: the backoff, not an instant retry
    stub.error(429, "rate_limited", retryAfter=3)  # no header: the body value is used
    stub.reply(201, {**ENDPOINT, "secret": "whsec_x"})
    assert client.webhooks.create(url="https://example.com/hook").secret == "whsec_x"
    assert sleep.calls == [0.5, 3.0]
    assert [r.json() for r in stub.requests] == [{"url": "https://example.com/hook"}] * 3


def test_429_without_any_hint_uses_backoff(stub: Stub, client: Client, sleep: FakeSleep) -> None:
    stub.error(429, "rate_limited")
    stub.error(429, "rate_limited")
    stub.reply(200, ROOM)
    client.rooms.get("standup")
    assert sleep.calls == [0.5, 1.0]


def test_429_gives_up_after_max_retries(stub: Stub, client: Client, sleep: FakeSleep) -> None:
    for _ in range(3):
        stub.error(429, "rate_limited", "slow down", retryAfter=2, requestId="req_9", headers={"Retry-After": "2"})
    with pytest.raises(RateLimitError) as e:
        client.rooms.get("standup")
    err = e.value
    assert (err.status, err.code, err.message, err.retry_after, err.request_id) == (
        429, "rate_limited", "slow down", 2.0, "req_9",
    )  # fmt: skip
    assert sleep.calls == [2.0, 2.0]
    assert len(stub.requests) == 3


def test_429_with_a_long_retry_after_is_raised_at_once(stub: Stub, client: Client, sleep: FakeSleep) -> None:
    stub.error(429, "rate_limited", headers={"Retry-After": "61"})
    with pytest.raises(RateLimitError) as e:
        client.rooms.get("standup")
    assert e.value.retry_after == 61.0
    assert sleep.calls == [] and len(stub.requests) == 1


def test_retry_after_as_http_date_uses_the_injected_clock(stub: Stub, sleep: FakeSleep) -> None:
    now = dt.datetime(2026, 11, 15, 10, 0, 0, tzinfo=UTC).timestamp()
    c = Client(SECRET, base_url=stub.url, sleep=sleep, clock=lambda: now)
    stub.error(429, "rate_limited", headers={"Retry-After": "Sun, 15 Nov 2026 10:00:20 GMT"})
    stub.reply(200, ROOM)
    c.rooms.get("standup")
    assert sleep.calls == [20.0]


def test_429_with_retry_after_zero_or_past_backs_off(stub: Stub, sleep: FakeSleep) -> None:
    # As Go and Node: a wait of 0 would retry at once, in a tight loop against a busy server.
    now = dt.datetime(2026, 11, 15, 10, 0, 0, tzinfo=UTC).timestamp()
    c = Client(SECRET, base_url=stub.url, sleep=sleep, clock=lambda: now, rand=lambda: 1.0, max_retries=3)
    stub.error(429, "rate_limited", headers={"Retry-After": "0"})
    stub.error(429, "rate_limited", headers={"Retry-After": "Sun, 15 Nov 2026 09:59:00 GMT"})
    stub.error(429, "rate_limited", retryAfter=0)
    stub.reply(200, ROOM)
    c.rooms.get("standup")
    assert sleep.calls == [0.5, 1.0, 2.0]


def test_5xx_is_retried_with_capped_exponential_backoff(stub: Stub, sleep: FakeSleep) -> None:
    c = Client(SECRET, base_url=stub.url, sleep=sleep, rand=lambda: 1.0, max_retries=6)
    for _ in range(6):
        stub.error(503, "region_at_capacity")
    stub.reply(200, ROOM)
    c.rooms.get("standup")
    assert sleep.calls == [0.5, 1.0, 2.0, 4.0, 8.0, 8.0]


def test_backoff_jitter_range(stub: Stub, sleep: FakeSleep) -> None:
    c = Client(SECRET, base_url=stub.url, sleep=sleep, rand=lambda: 0.0)
    stub.error(500, "internal")
    stub.error(500, "internal")
    stub.reply(200, ROOM)
    c.rooms.get("standup")
    assert sleep.calls == [0.25, 0.5]  # half of the full delay at most


def test_5xx_honours_a_longer_retry_after(stub: Stub, client: Client, sleep: FakeSleep) -> None:
    stub.error(503, "region_at_capacity", headers={"Retry-After": "5"})
    stub.reply(200, ROOM)
    client.rooms.get("standup")
    assert sleep.calls == [5.0]


def test_5xx_gives_up_after_max_retries(stub: Stub, client: Client, sleep: FakeSleep) -> None:
    for _ in range(3):
        stub.error(500, "internal", "boom", requestId="req_1")
    with pytest.raises(ServerError) as e:
        client.rooms.get("standup")
    assert (e.value.status, e.value.code, e.value.request_id) == (500, "internal", "req_1")
    assert len(stub.requests) == 3 and sleep.calls == [0.5, 1.0]


RETRY_SAFE: List[Callable[[Client], Any]] = [
    lambda c: c.rooms.close("standup"),
    lambda c: c.participants.remove("standup", "user-42", ban=True),
    lambda c: c.participants.mute("standup", "user-42"),
    lambda c: c.webhooks.delete("wh_1"),
]
NOT_RETRY_SAFE: List[Callable[[Client], Any]] = [
    lambda c: c.rooms.send_message("standup", "x"),
    lambda c: c.webhooks.create(url="https://example.com/hook"),
    lambda c: c.webhooks.rotate_secret("wh_1"),
    lambda c: c.webhooks.test("wh_1"),
    lambda c: c.webhooks.resend_delivery("wh_1", "del_1"),
]


@pytest.mark.parametrize("call", RETRY_SAFE)
def test_5xx_retry_of_repeatable_writes(stub: Stub, client: Client, sleep: FakeSleep, call: Callable[[Client], Any]) -> None:
    stub.error(502, "internal")
    stub.reply(204)
    call(client)
    assert len(stub.requests) == 2 and sleep.calls == [0.5]


GONE_IS_DONE: List[Callable[[Client], Any]] = [
    lambda c: c.rooms.close("standup"),
    lambda c: c.participants.remove("standup", "user-42"),
    lambda c: c.webhooks.delete("wh_1"),
]


@pytest.mark.parametrize("call", GONE_IS_DONE)
def test_a_404_after_an_uncertain_delete_is_its_success(stub: Stub, client: Client, sleep: FakeSleep, call: Callable[[Client], Any]) -> None:
    # The first try may have been applied before the 502: the 404 of the second is that success.
    stub.error(502, "internal")
    stub.error(404, "not_found")
    assert call(client) is None
    assert len(stub.requests) == 2


@pytest.mark.parametrize("call", GONE_IS_DONE)
def test_a_404_at_the_first_try_is_still_an_error(stub: Stub, client: Client, call: Callable[[Client], Any]) -> None:
    stub.error(404, "not_found")
    with pytest.raises(NotFoundError):
        call(client)


def test_a_404_after_a_429_or_an_uncertain_ban_is_still_an_error(stub: Stub, client: Client, sleep: FakeSleep) -> None:
    # A 429 was not processed; a kick with a ban may not have written the ban.
    stub.error(429, "rate_limited")
    stub.error(404, "not_found")
    with pytest.raises(NotFoundError):
        client.rooms.close("standup")
    stub.error(502, "internal")
    stub.error(404, "not_found")
    with pytest.raises(NotFoundError):
        client.participants.remove("standup", "user-42", ban=True)


def test_a_404_after_a_network_failure_is_the_delete_s_success(sleep: FakeSleep) -> None:
    import socket
    import threading

    # The first connection is dropped without an answer, the second gets a 404.
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)

    def serve() -> None:
        first, _ = listener.accept()
        first.recv(65536)
        first.close()
        second, _ = listener.accept()
        second.recv(65536)
        body = b'{"error":{"code":"not_found","message":"no such room"}}'
        second.sendall(b"HTTP/1.1 404 Not Found\r\nContent-Type: application/json\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s" % (len(body), body))
        second.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        c = Client(SECRET, base_url="http://127.0.0.1:%d" % listener.getsockname()[1], sleep=sleep, timeout=5)
        c.rooms.close("standup")  # no NotFoundError
    finally:
        t.join(5)
        listener.close()


def test_timeout_limits_the_whole_attempt(sleep: FakeSleep) -> None:
    import socket
    import threading
    import time as _time

    # Headers at once, then one byte of the body every 0.1 s: each read is quick, the whole is not.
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
                _time.sleep(0.1)
        except OSError:
            pass
        finally:
            conn.close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    try:
        c = Client(SECRET, base_url="http://127.0.0.1:%d" % listener.getsockname()[1], sleep=sleep, timeout=0.5, max_retries=0)
        started = _time.monotonic()
        with pytest.raises(APIConnectionError) as e:
            c.rooms.get("standup")
        assert _time.monotonic() - started < 2.0
        assert "timed out" in str(e.value)
    finally:
        stop.set()
        t.join(5)
        listener.close()


def test_5xx_retry_of_patch_and_token_mint(stub: Stub, client: Client, sleep: FakeSleep) -> None:
    stub.error(500, "internal")
    stub.reply(200, ENDPOINT)
    client.webhooks.update("wh_1", enabled=True)
    stub.error(500, "internal")
    stub.reply(201, {"token": "t", "expiresAt": "2026-11-15T11:00:00Z", "region": "sjc", "rtcUrl": "wss://x"})
    client.tokens.create(room="r", identity="i")
    assert [r.method for r in stub.requests] == ["PATCH", "PATCH", "POST", "POST"]


@pytest.mark.parametrize("call", NOT_RETRY_SAFE)
def test_unsafe_post_is_not_retried_on_5xx(stub: Stub, client: Client, sleep: FakeSleep, call: Callable[[Client], Any]) -> None:
    stub.error(503, "internal", headers={"Retry-After": "1"})
    stub.reply(200, {**ENDPOINT, "secret": "whsec_x"})  # would be served if a retry happened
    with pytest.raises(ServerError) as e:
        call(client)
    assert e.value.retry_after == 1.0
    assert len(stub.requests) == 1 and sleep.calls == []


def test_max_retries_zero(stub: Stub, sleep: FakeSleep) -> None:
    c = Client(SECRET, base_url=stub.url, sleep=sleep, max_retries=0)
    stub.error(429, "rate_limited", headers={"Retry-After": "1"})
    with pytest.raises(RateLimitError):
        c.rooms.get("standup")
    assert len(stub.requests) == 1 and sleep.calls == []


def test_network_error_retry_policy(sleep: FakeSleep) -> None:
    c = Client(SECRET, base_url=closed_port_url(), sleep=sleep, rand=lambda: 1.0, timeout=2)
    with pytest.raises(APIConnectionError) as e:
        c.rooms.get("standup")
    assert (e.value.code, e.value.status) == ("network_error", None)
    assert SECRET not in str(e.value) and "127.0.0.1" not in str(e.value)
    assert sleep.calls == [0.5, 1.0]  # safe call: retried

    sleep.calls.clear()
    with pytest.raises(APIConnectionError):
        c.webhooks.create(url="https://example.com/hook")
    assert sleep.calls == []  # unsafe POST: not retried


def test_connection_error_keeps_the_cause_and_names_the_kind(sleep: FakeSleep) -> None:
    c = Client(SECRET, base_url=closed_port_url(), sleep=sleep, max_retries=0, timeout=2)
    with pytest.raises(APIConnectionError) as e:
        c.rooms.get("standup")
    # Refused at once on Linux; Windows retries the SYN until the timeout.
    assert "connection refused" in str(e.value) or "timed out" in str(e.value)
    assert e.value.__cause__ is not None
    assert SECRET not in str(e.value) and "127.0.0.1" not in str(e.value)


def test_failure_kind() -> None:
    import socket
    import ssl
    import urllib.error

    from purpleume._core import failure_kind

    assert failure_kind(urllib.error.URLError(socket.gaierror(-2, "Name or service not known"))) == "DNS lookup failed"
    assert failure_kind(urllib.error.URLError(ssl.SSLCertVerificationError(1, "bad cert"))) == "TLS certificate verification failed"
    assert failure_kind(urllib.error.URLError(ssl.SSLError(1, "handshake"))) == "TLS error"
    assert failure_kind(socket.timeout("timed out")) == "timed out"
    assert failure_kind(urllib.error.URLError(ConnectionRefusedError(111, "refused"))) == "connection refused"
    assert failure_kind(ConnectionResetError(104, "reset")) == "connection reset"

    class ProxyError(Exception):
        pass

    try:
        try:
            raise OSError("tunnel failed")
        except OSError as inner:
            raise ProxyError("proxy said 407") from inner
    except ProxyError as outer:
        assert failure_kind(outer) == "proxy error"
    assert failure_kind(OSError("something else")) == "network error"


def test_a_response_larger_than_16_mib_is_not_read_or_retried(stub: Stub, sleep: FakeSleep) -> None:
    c = Client(SECRET, base_url=stub.url, sleep=sleep)
    stub.reply(503, b"x" * ((16 << 20) + 1), {"X-Request-Id": "req_big"})
    stub.reply(200, ROOM)  # would be served if a retry happened
    with pytest.raises(APIError) as e:
        c.rooms.get("standup")
    assert (e.value.code, e.value.status, e.value.request_id) == ("invalid_response", 503, "req_big")
    assert len(stub.requests) == 1 and sleep.calls == []
    # Exactly the limit is still read.
    import io

    from purpleume.client import _read_capped

    whole = _read_capped(200, {"X-Request-Id": "r"}, io.BytesIO(b" " * (16 << 20)))
    assert not whole.too_large and len(whole.body) == 16 << 20 and whole.headers == {"x-request-id": "r"}
    over = _read_capped(200, {}, io.BytesIO(b" " * ((16 << 20) + 1)))
    assert over.too_large and over.body == b""


def test_timeout_is_a_connection_error(sleep: FakeSleep) -> None:
    import socket

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(8)  # accepts connections in the backlog but never answers
    try:
        c = Client(SECRET, base_url="http://127.0.0.1:%d" % listener.getsockname()[1], sleep=sleep, timeout=0.2, max_retries=1)
        with pytest.raises(APIConnectionError):
            c.rooms.get("standup")
        assert len(sleep.calls) == 1
    finally:
        listener.close()


def test_participants_list_all(stub: Stub, client: Client) -> None:
    def p(identity: str) -> Dict[str, Any]:
        return {"sid": "pa_" + identity, "identity": identity, "joinedAt": "2026-11-15T10:00:00Z", "tracks": []}

    stub.reply(200, {"data": [p("a"), p("b")], "nextCursor": "q2"})
    stub.reply(200, {"data": [p("c")], "nextCursor": None})
    assert [x.identity for x in client.participants.list_all("standup", region="sjc", limit=2)] == ["a", "b", "c"]
    assert [r.target for r in stub.requests] == [
        "/v1/rooms/standup/participants?region=sjc&limit=2",
        "/v1/rooms/standup/participants?region=sjc&cursor=q2&limit=2",
    ]
    # Bad arguments raise at the call, not at the first next().
    with pytest.raises(ValidationError):
        client.participants.list_all("a b")
    with pytest.raises(ValidationError):
        client.participants.list("standup", limit=501)


# --- error mapping ---------------------------------------------------------


@pytest.mark.parametrize(
    "status, code, cls",
    [
        (400, "invalid_request", InvalidRequestError),
        (401, "unauthorized", AuthenticationError),
        (403, "forbidden", PermissionDeniedError),
        (403, "account_suspended", PermissionDeniedError),
        (403, "limit_exceeded", PermissionDeniedError),
        (404, "not_found", NotFoundError),
        (409, "conflict", ConflictError),
        (409, "webhook_disabled", ConflictError),
        (400, "webhook_disabled", ConflictError),  # the code decides, whatever the status
        (403, "a_code_from_the_future", PermissionDeniedError),
        (422, "region_unknown", APIError),
    ],
)
def test_error_mapping(stub: Stub, client: Client, sleep: FakeSleep, status: int, code: str, cls: type) -> None:
    stub.error(status, code, "explained", requestId="req_42")
    with pytest.raises(PurpleumeError) as e:
        client.rooms.get("standup")
    err = e.value
    assert type(err) is cls and isinstance(err, APIError)
    assert (err.status, err.code, err.message, err.request_id, err.retry_after) == (
        status, code, "explained", "req_42", None,
    )  # fmt: skip
    assert "explained" in str(err) and code in str(err) and "req_42" in str(err)
    assert len(stub.requests) == 1 and sleep.calls == []  # 4xx is never retried


def test_error_codes_are_constants() -> None:
    assert ErrorCode.WEBHOOK_DISABLED == "webhook_disabled"
    assert ErrorCode.MODERATION_UNAVAILABLE_IN_REGION in ErrorCode.ALL
    assert len(set(ErrorCode.ALL)) == len(ErrorCode.ALL)
    assert ErrorCode.is_known("not_found") and not ErrorCode.is_known("a_code_from_the_future")
    assert not ErrorCode.is_known(None)


def test_error_without_the_envelope(stub: Stub, client: Client) -> None:
    stub.reply(404, b"<html>not here</html>", {"X-Request-Id": "req_hdr"})
    with pytest.raises(NotFoundError) as e:
        client.rooms.get("standup")
    assert (e.value.code, e.value.request_id) == ("not_found", "req_hdr")
    assert "404" in e.value.message

    c0 = Client(SECRET, base_url=client.base_url, max_retries=0)
    stub.reply(502, b"")
    with pytest.raises(ServerError) as e2:
        c0.rooms.get("standup")
    assert (e2.value.status, e2.value.code) == (502, "internal")


def test_redirects_are_not_followed(stub: Stub, client: Client) -> None:
    stub.reply(302, b"", {"Location": stub.url + "/elsewhere"})
    with pytest.raises(APIError) as e:
        client.rooms.get("standup")
    assert e.value.status == 302
    assert len(stub.requests) == 1  # the secret was not sent to the redirect target


@pytest.mark.parametrize(
    "body",
    [b"not json", b"[]", b'{"name":"standup"}', b'{"data":{}}', b"\xff"],
)
def test_unexpected_success_body(stub: Stub, client: Client, body: bytes) -> None:
    stub.reply(200, body)
    with pytest.raises(APIError) as e:
        client.rooms.get("standup") if not body.startswith(b'{"data"') else client.rooms.list()
    assert e.value.code == "invalid_response"


def test_unknown_members_and_enum_values_are_tolerated(stub: Stub, client: Client) -> None:
    stub.reply(200, {**ROOM, "newField": {"a": 1}, "region": "hnd2"})
    room = client.rooms.get("standup")
    assert room.region == "hnd2" and room.raw["newField"] == {"a": 1}


# --- local validation ------------------------------------------------------


def test_arguments_are_validated_before_anything_is_sent(stub: Stub, client: Client) -> None:
    bad: List[Callable[[], Any]] = [
        lambda: client.rooms.get(""),
        lambda: client.rooms.get("a/b"),
        lambda: client.rooms.get("../webhooks"),
        lambda: client.rooms.get("standup", region="SJC"),
        lambda: client.rooms.list_all(limit=0),  # raises at the call, not at the first next()
        lambda: client.rooms.list(limit=201),
        lambda: client.rooms.list(cursor=""),
        lambda: client.participants.remove("standup", ""),
        lambda: client.participants.remove("standup", "a b"),
        lambda: client.participants.remove("standup", "user-42", ban="yes"),  # type: ignore[arg-type]
        lambda: client.participants.mute("standup", "user-42", muted=1),  # type: ignore[arg-type]
        lambda: client.participants.mute("standup", "user-42", sources=["speaker"]),
        lambda: client.tokens.create(room="standup", identity="user-42", ttl=10),
        lambda: client.tokens.create(room="standup", identity="user-42", metadata="m" * 1025),
        lambda: client.usage.get(from_date="", to_date="2026-11-15"),
        lambda: client.usage.get(from_date="2026-11-01", to_date="2026-11-15", granularity="hour"),
        lambda: client.webhooks.get(""),
        lambda: client.webhooks.create(url=""),
        lambda: client.webhooks.create(url="https://example.com", events="room.started"),
        lambda: client.webhooks.create(url="https://example.com", description="d" * 257),
        lambda: client.webhooks.resend_delivery("wh_1", ""),
        lambda: client.events.list(since=dt.datetime(2026, 11, 15)),  # naive datetime
        lambda: client.moderation.update_settings(fail_mode="ajar"),
        lambda: client.moderation.update_settings(mode="adaptive"),
        lambda: client.tokens.create(room="r", identity="i", moderation_mode="sometimes"),
        lambda: client.moderation.update_settings(thresholds={"sexual": 0.2}),
        lambda: client.moderation.update_settings(sources=["microphone"]),
        lambda: client.moderation.list_incidents(room="a b"),
    ]
    for i, call in enumerate(bad):
        with pytest.raises(ValidationError):
            call()
            pytest.fail("case %d did not raise" % i)
    assert stub.requests == []


@pytest.mark.parametrize(
    "kwargs",
    [
        {"base_url": "ftp://api.purpleume.com"},
        {"base_url": "file:///etc/passwd"},
        {"base_url": "api.purpleume.com"},
        {"base_url": "https://api.purpleume.com/?x=1"},
        {"timeout": 0},
        {"timeout": -1},
        {"timeout": "30"},
        {"max_retries": -1},
        {"max_retries": 1.5},
        {"max_retries": 11},
        {"base_url": "http://api.purpleume.com"},
        {"base_url": "http://10.0.0.1:8080"},
        {"base_url": "https://user:pw@api.purpleume.com"},
    ],
)
def test_constructor_validation(kwargs: Dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        Client(SECRET, **kwargs)


def test_constructor_http_only_for_loopback_unless_allowed() -> None:
    # Same rule as the Go (WithInsecureHTTP) and Node (allowInsecureHttp) SDKs.
    for url in ("http://localhost:8080", "http://127.0.0.1", "http://127.1.2.3:9", "http://[::1]:8080"):
        assert Client(SECRET, base_url=url).base_url == url
    c = Client(SECRET, base_url="http://api.internal:8080/", allow_insecure_http=True)
    assert c.base_url == "http://api.internal:8080"
    assert Client(SECRET, max_retries=10)._core.max_retries == 10


def test_constructor_rejects_a_bad_secret() -> None:
    for secret in ("", "whsec_abc", "pum_sk_short"):
        with pytest.raises(ValidationError):
            Client(secret)


def test_defaults_and_base_url_normalisation() -> None:
    c = Client(SECRET)
    assert c.base_url == "https://api.purpleume.com"
    assert c.key_id == KEY_ID
    assert Client(SECRET, base_url="https://eu.example.com/api/").base_url == "https://eu.example.com/api"


def test_base_url_with_a_path_prefix(stub: Stub, sleep: FakeSleep) -> None:
    c = Client(SECRET, base_url=stub.url + "/proxy/", sleep=sleep)
    stub.reply(200, ROOM)
    c.rooms.get("standup")
    assert stub.requests[0].target == "/proxy/v1/rooms/standup"


# --- secrecy ---------------------------------------------------------------


def test_repr_redacts_the_secret(stub: Stub, client: Client) -> None:
    random_part = SECRET.rsplit("_", 1)[1]
    for obj in (client, client._core, client.rooms, client._core.prepare(purpleume._ops.list_rooms().request)):
        text = repr(obj) + str(obj)
        assert SECRET not in text and random_part not in text
    assert KEY_ID in repr(client) and stub.url in repr(client)
    assert SECRET not in repr(vars(client))


def test_secret_never_reaches_logs_or_error_text(
    stub: Stub, client: Client, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    stub.error(401, "unauthorized", "invalid API key")
    with pytest.raises(AuthenticationError) as e:
        client.rooms.get("standup")
    stub.reply(200, ROOM)
    client.rooms.get("standup")
    assert SECRET not in caplog.text
    assert SECRET not in str(e.value) and SECRET not in repr(e.value)
    assert e.value.__cause__ is None and e.value.__context__ is None


def test_context_manager(stub: Stub) -> None:
    with Client(SECRET, base_url=stub.url) as c:
        stub.reply(200, ROOM)
        assert c.rooms.get("standup").sid == "rm_1"
