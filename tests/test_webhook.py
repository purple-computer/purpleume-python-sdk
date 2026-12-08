from __future__ import annotations

import datetime as dt
import json
from typing import Any, Dict, List

import pytest

from purpleume import (
    Event,
    FreeTierThresholdData,
    ModerationAvailabilityData,
    ModerationFlaggedData,
    ModerationPausedData,
    ModerationResumedData,
    ParticipantEventData,
    RoomEventData,
    TrackEventData,
    UnknownEventData,
    ValidationError,
    WebhookSignatureError,
    WebhookTestData,
    parse_event,
    sign_webhook,
    verify_signature,
    verify_webhook,
    verify_webhook_request,
)

from conftest import load

DOC = load("webhook_signature_vectors.json")
VALID: List[Dict[str, Any]] = DOC["vectors"]
INVALID: List[Dict[str, Any]] = DOC["invalid"]
SECRET = "whsec_MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSwXz0oG5uT1vE"


def test_documented_constants() -> None:
    import purpleume

    assert DOC["headerName"] == purpleume.SIGNATURE_HEADER
    assert DOC["toleranceSeconds"] == purpleume.DEFAULT_TOLERANCE


@pytest.mark.parametrize("v", VALID, ids=[v["name"] for v in VALID])
def test_valid_vectors(v: Dict[str, Any]) -> None:
    body = v["body"].encode("utf-8")
    assert sign_webhook(body, v["secrets"], v["timestamp"]) == v["header"]
    for secret in v["secrets"]:
        # exactly at both edges of the tolerance window, and in the middle
        for now in (v["timestamp"], v["timestamp"] + 300, v["timestamp"] - 300):
            verify_signature(body, v["header"], secret, now=now)
        verify_signature(bytearray(body), v["header"], secret, now=v["timestamp"])
        verify_signature(memoryview(body), v["header"], secret, now=v["timestamp"])


@pytest.mark.parametrize("v", INVALID, ids=[v["name"] for v in INVALID])
def test_invalid_vectors(v: Dict[str, Any]) -> None:
    now = v.get("verifyAt", v["timestamp"])
    for check in (verify_signature, verify_webhook):
        with pytest.raises(WebhookSignatureError) as e:
            check(v["body"].encode("utf-8"), v["header"], v["secret"], now=now)
        assert e.value.reason == v["error"]
        assert e.value.code == "webhook_" + v["error"]


def test_verify_webhook_returns_typed_event() -> None:
    v = VALID[0]
    event = verify_webhook(v["body"].encode("utf-8"), v["header"], v["secrets"][0], now=v["timestamp"])
    assert isinstance(event, Event)
    assert event.id == "evt_01JCM4T8Z2Q0V7N3K5R9XB6DYE"
    assert event.type == "webhook.test"
    assert event.created == 1763164800 and event.created_at.year == 2025
    assert event.region is None
    assert event.project == "prj_01JCM4T8Z2Q0V7N3K5R9XB6DYE"
    assert event.api_version == "2026-11-15"
    assert event.data == WebhookTestData(message="This is a test event from purpleUMe.")
    assert event.raw["data"]["message"].startswith("This is")

    v = VALID[1]
    event = verify_webhook(v["body"].encode("utf-8"), v["header"], v["secrets"][0], now=v["timestamp"])
    assert event.region == "sjc"
    assert isinstance(event.data, ParticipantEventData)
    assert event.data.room.name == "会議室 A"
    assert event.data.participant.identity == "user-42"
    assert event.data.participant.name == "Zoë \U0001f3a5"
    assert event.data.reason is None


def test_default_clock_is_used_when_now_is_omitted() -> None:
    body = b'{"id":"evt_1","type":"webhook.test","created":1,"region":null,"project":"p","apiVersion":"v","data":{}}'
    assert verify_webhook(body, sign_webhook(body, SECRET), SECRET).id == "evt_1"
    with pytest.raises(WebhookSignatureError) as e:
        verify_webhook(body, sign_webhook(body, SECRET, 1763164800), SECRET)
    assert e.value.reason == "expired"


def test_tolerance_argument() -> None:
    body = b"{}"
    header = sign_webhook(body, SECRET, 1000)
    verify_signature(body, header, SECRET, tolerance=10, now=1010)
    verify_signature(body, header, SECRET, tolerance=10, now=990)
    for now in (1011, 989):
        with pytest.raises(WebhookSignatureError) as e:
            verify_signature(body, header, SECRET, tolerance=10, now=now)
        assert e.value.reason == "expired"
    # <= 0 means the default, never "no check"
    verify_signature(body, header, SECRET, tolerance=0, now=1300)
    with pytest.raises(WebhookSignatureError):
        verify_signature(body, header, SECRET, tolerance=-1, now=1301)
    # None is the default too, as in the Node and Go SDKs, not a TypeError.
    verify_signature(body, header, SECRET, tolerance=None, now=1300)
    with pytest.raises(WebhookSignatureError):
        verify_signature(body, header, SECRET, tolerance=None, now=1301)
    for bad in ("10", True, float("nan")):
        with pytest.raises(ValidationError):
            verify_signature(body, header, SECRET, tolerance=bad, now=1000)  # type: ignore[arg-type]


def test_rotation_any_v1_matches_and_unknown_keys_are_ignored() -> None:
    body = b'{"x":1}'
    old, new = SECRET, "whsec_dGhpcy1pcy1hLXRlc3Qtb25seS1zZWNyZXQtMDAwMDE"
    header = sign_webhook(body, [new, old], 500)
    verify_signature(body, header, old, now=500)
    verify_signature(body, header, new, now=500)
    t, v1a, v1b = header.split(",")
    verify_signature(body, ", ".join([v1b, "v2=abc", t, "v0=zz", v1a.upper().replace("V1", "v1")]), new, now=500)


@pytest.mark.parametrize(
    "header",
    [
        "",
        "garbage",
        "t=1000",
        "t=1000,v1=",
        "t=1000,v1=abcd",
        "t=1000,v1=" + "zz" * 32,
        "t=1000,v1=" + "ab" * 33,
        "t=,v1=" + "ab" * 32,
        "t=1_000,v1=" + "ab" * 32,
        "t= 1000,v1=" + "ab" * 32,
        "t=1e3,v1=" + "ab" * 32,
        "t=١٠٠٠,v1=" + "ab" * 32,  # non-ASCII digits
        "t=1000,t=1000,v1=" + "ab" * 32,
        "t=1000,v1=" + "ab" * 32 + ",",
        "t=1000;v1=" + "ab" * 32,
    ],
)
def test_malformed_headers(header: str) -> None:
    with pytest.raises(WebhookSignatureError) as e:
        verify_signature(b"{}", header, SECRET, now=1000)
    assert e.value.reason == "format"


def test_only_the_first_eight_signatures_are_examined() -> None:
    body = b"{}"
    good = sign_webhook(body, SECRET, 1000).split(",")[1]
    junk = ["v1=" + ("%02x" % i) * 32 for i in range(8)]
    verify_signature(body, ",".join(["t=1000"] + junk[:7] + [good]), SECRET, now=1000)
    with pytest.raises(WebhookSignatureError) as e:
        verify_signature(body, ",".join(["t=1000"] + junk + [good]), SECRET, now=1000)
    assert e.value.reason == "mismatch"


def test_body_must_be_bytes_and_inputs_must_be_present() -> None:
    header = sign_webhook(b"{}", SECRET, 1000)
    with pytest.raises(TypeError):
        verify_webhook("{}", header, SECRET, now=1000)  # type: ignore[arg-type]
    with pytest.raises(TypeError):
        verify_webhook({"id": "x"}, header, SECRET, now=1000)  # type: ignore[arg-type]
    with pytest.raises(WebhookSignatureError) as e:
        verify_webhook(b"{}", None, SECRET, now=1000)  # type: ignore[arg-type]
    assert e.value.reason == "format"


@pytest.mark.parametrize("secret", ["", None])
def test_empty_secret_is_a_configuration_error(secret: Any) -> None:
    # Like Go (ErrWebhookSecret) and Node (ValidationError): not a 400-style
    # signature failure that would hide a missing environment variable.
    header = sign_webhook(b"{}", SECRET, 1000)
    with pytest.raises(ValidationError):
        verify_webhook(b"{}", header, secret, now=1000)
    with pytest.raises(ValidationError):
        verify_signature(b"{}", header, secret, now=1000)
    with pytest.raises(ValidationError):
        verify_webhook_request(b"{}", {}, secret, now=1000)
    with pytest.raises(ValidationError):
        verify_webhook(b"{}", None, secret, now=1000)  # type: ignore[arg-type]


@pytest.mark.parametrize("body", [b"", b"not json", b"[]", b'"x"', b"\xff\xfe", b'{"type":"room.started"}'])
def test_signed_body_that_is_not_an_event(body: bytes) -> None:
    verify_signature(body, sign_webhook(body, SECRET, 1000), SECRET, now=1000)
    with pytest.raises(WebhookSignatureError) as e:
        verify_webhook(body, sign_webhook(body, SECRET, 1000), SECRET, now=1000)
    assert e.value.reason == "payload"


def test_verify_webhook_request_finds_the_header_in_any_case() -> None:
    body = b'{"id":"evt_1","type":"webhook.test","created":1,"region":null,"project":"p","apiVersion":"v","data":{}}'
    header = sign_webhook(body, SECRET, 1000)
    for name in ("Purpleume-Signature", "purpleume-signature", "PURPLEUME-SIGNATURE"):
        assert verify_webhook_request(body, {"Host": "x", name: header}, SECRET, now=1000).id == "evt_1"
    with pytest.raises(WebhookSignatureError) as e:
        verify_webhook_request(body, {"Host": "x"}, SECRET, now=1000)
    assert e.value.reason == "format"


def test_verify_webhook_request_refuses_a_repeated_header() -> None:
    import email.message

    body = b'{"id":"evt_1","type":"webhook.test","created":1,"region":null,"project":"p","apiVersion":"v","data":{}}'
    good = sign_webhook(body, SECRET, 1000)
    # http.server's headers keep every copy; the good signature first does not help.
    msg = email.message.Message()
    msg["Purpleume-Signature"] = good
    msg["purpleume-signature"] = "t=1000,v1=00"
    for headers in (msg, {"Purpleume-Signature": [good, "t=1000,v1=00"]}, {"Purpleume-Signature": good, "PURPLEUME-SIGNATURE": good}):
        with pytest.raises(WebhookSignatureError) as e:
            verify_webhook_request(body, headers, SECRET, now=1000)
        assert e.value.reason == "format"
    single = email.message.Message()
    single["Purpleume-Signature"] = good
    assert verify_webhook_request(body, single, SECRET, now=1000).id == "evt_1"
    assert verify_webhook_request(body, {"purpleume-signature": [good]}, SECRET, now=1000).id == "evt_1"


def _envelope(type_: str, data: Any, **over: Any) -> Dict[str, Any]:
    d: Dict[str, Any] = {
        "id": "evt_1", "type": type_, "created": 1763164800, "region": "sjc",
        "project": "prj_1", "apiVersion": "2026-11-15", "data": data,
    }  # fmt: skip
    d.update(over)
    return d


ROOM = {"name": "standup", "sid": "rm_1"}
PART = {"sid": "pa_1", "identity": "user-42"}


def test_every_event_type_is_typed() -> None:
    e = parse_event(_envelope("room.started", {"room": {**ROOM, "createdAt": "2026-11-15T10:00:00Z"}}))
    assert isinstance(e.data, RoomEventData)
    assert e.data.room.sid == "rm_1" and e.data.usage is None
    assert e.data.room.created_at is not None and e.data.room.created_at.hour == 10

    e = parse_event(
        _envelope(
            "room.finished",
            {"room": ROOM, "usage": {"durationSeconds": 90, "participantMinutes": 3, "peakParticipants": 2}},
        )
    )
    assert isinstance(e.data, RoomEventData) and e.data.usage is not None
    assert (e.data.usage.duration_seconds, e.data.usage.participant_minutes) == (90, 3)
    assert e.data.usage.moderation_minutes is None and e.data.usage.peak_participants == 2

    e = parse_event(_envelope("participant.joined", {"room": ROOM, "participant": {**PART, "metadata": "m"}}))
    assert isinstance(e.data, ParticipantEventData) and e.data.participant.metadata == "m"

    e = parse_event(
        _envelope("participant.left", {"room": ROOM, "participant": PART, "reason": "kicked", "durationSeconds": 61})
    )
    assert isinstance(e.data, ParticipantEventData)
    assert (e.data.reason, e.data.duration_seconds) == ("kicked", 61)

    for t in ("track.published", "track.unpublished"):
        e = parse_event(
            _envelope(
                t, {"room": ROOM, "participant": PART, "track": {"sid": "tr_1", "kind": "video", "source": "camera"}}
            )
        )
        assert isinstance(e.data, TrackEventData)
        assert (e.data.track.sid, e.data.track.kind, e.data.track.source) == ("tr_1", "video", "camera")

    e = parse_event(
        _envelope(
            "moderation.flagged",
            {
                "incidentId": "inc_1", "room": ROOM, "participant": PART,
                "track": {"sid": "tr_1", "source": "camera"},
                "category": "violence", "score": 1, "action": "block", "processedIn": "ams",
            },  # fmt: skip
        )
    )
    assert isinstance(e.data, ModerationFlaggedData)
    assert (e.data.incident_id, e.data.category, e.data.action, e.data.processed_in) == (
        "inc_1", "violence", "block", "ams",
    )  # fmt: skip
    assert e.data.score == 1.0 and isinstance(e.data.score, float)
    assert e.data.track.kind is None

    for t in ("moderation.unavailable", "moderation.recovered"):
        e = parse_event(_envelope(t, {"failMode": "closed", "affectedRooms": 4}))
        assert e.data == ModerationAvailabilityData(fail_mode="closed", affected_rooms=4)

    paused = {
        "account": "acct_1", "reason": "quota", "room": {"name": "standup", "sid": "rm_1"},
        "resumesAt": "2027-01-07T00:00:00Z", "usedMinutes": 60, "limitMinutes": 60,
    }  # fmt: skip
    e = parse_event(_envelope("moderation.paused", paused, region=None))
    assert isinstance(e.data, ModerationPausedData)
    assert (e.data.account, e.data.reason, e.data.used_minutes, e.data.limit_minutes) == ("acct_1", "quota", 60, 60)
    assert e.data.room is not None and e.data.room.sid == "rm_1"
    assert e.data.resumes_at == dt.datetime(2027, 1, 7, tzinfo=dt.timezone.utc)
    bare = {"account": "acct_1", "reason": "something_new", "room": None, "resumesAt": None}
    e = parse_event(_envelope("moderation.paused", bare, region=None))
    assert e.data == ModerationPausedData(account="acct_1", reason="something_new")
    e = parse_event(_envelope("moderation.resumed", {"account": "acct_1", "reason": "review", "room": None}, region=None))
    assert e.data == ModerationResumedData(account="acct_1", reason="review", room=None)

    e = parse_event(
        _envelope(
            "usage.free_tier_threshold",
            {
                "meter": "participant_minutes", "percent": 80, "used": 8000, "included": 10000,
                "periodStart": "2026-10-31T09:30:00Z", "periodEnd": "2026-11-30T09:30:00.5+00:00",
            },
            region=None,
        )
    )  # fmt: skip
    assert e.region is None
    utc = dt.timezone.utc
    assert e.data == FreeTierThresholdData(
        meter="participant_minutes", percent=80, used=8000, included=10000,
        period_start=dt.datetime(2026, 10, 31, 9, 30, tzinfo=utc),
        period_end=dt.datetime(2026, 11, 30, 9, 30, 0, 500000, tzinfo=utc),
    )  # fmt: skip
    assert isinstance(e.data, FreeTierThresholdData) and e.data.period_start.tzinfo is not None
    # the period is required by the schema: without it the data degrades
    e = parse_event(
        _envelope("usage.free_tier_threshold", {"meter": "participant_minutes", "percent": 80, "used": 1, "included": 2})
    )
    assert isinstance(e.data, UnknownEventData)

    assert parse_event(_envelope("webhook.test", {})).data == WebhookTestData(message=None)


def test_all_documented_event_types_have_a_parser() -> None:
    import purpleume
    from purpleume.events import _DATA_PARSERS

    assert set(_DATA_PARSERS) == set(purpleume.EVENT_TYPES)


def test_unknown_event_type_is_returned_generically() -> None:
    e = parse_event(_envelope("recording.finished", {"file": "x.mp4"}, extra="kept"))
    assert e.type == "recording.finished"
    assert e.data == UnknownEventData(raw={"file": "x.mp4"})
    assert e.raw["extra"] == "kept"
    # data of any JSON type, or none at all
    assert parse_event(_envelope("x.y", [1, 2])).data == UnknownEventData(raw=[1, 2])
    d = _envelope("x.y", None)
    del d["data"]
    assert parse_event(d).data == UnknownEventData(raw=None)


def test_known_type_with_unexpected_data_degrades_instead_of_raising() -> None:
    e = parse_event(_envelope("participant.left", {"room": "standup"}))
    assert e.data == UnknownEventData(raw={"room": "standup"})
    e = parse_event(_envelope("usage.free_tier_threshold", {"meter": "x", "percent": "80", "used": 1, "included": 2}))
    assert isinstance(e.data, UnknownEventData)
    # unknown enum values and extra members are fine
    e = parse_event(_envelope("participant.left", {"room": ROOM, "participant": PART, "reason": "new_reason", "z": 1}))
    assert isinstance(e.data, ParticipantEventData) and e.data.reason == "new_reason"


@pytest.mark.parametrize(
    "bad",
    [
        [],
        "x",
        {},
        {"id": "evt_1"},
        {"id": 5, "type": "webhook.test", "created": 1},
        {"id": "evt_1", "type": "webhook.test", "created": "yesterday"},
        {"id": "evt_1", "type": None, "created": 1},
    ],
)
def test_malformed_envelope_raises_value_error(bad: Any) -> None:
    with pytest.raises(ValueError):
        parse_event(bad)


def test_json_roundtrip_of_a_delivery() -> None:
    body = json.dumps(_envelope("participant.joined", {"room": ROOM, "participant": PART})).encode("utf-8")
    e = verify_webhook(body, sign_webhook(body, SECRET, 1000), SECRET, now=1000)
    assert isinstance(e.data, ParticipantEventData)
