# purpleume (Python server SDK)

> **HS256 tokens are no longer accepted (since 2026-12-05).** Do not use `algorithm="HS256"`; the default, EdDSA, works. The next release removes the option.

Server-side helpers for [purpleUMe](https://purpleume.com), real-time video (SFU) with built-in
video moderation:

- **Connection tokens**, signed locally with your API secret. No network call.
- **REST API client**: rooms, participants, usage, webhooks, events, moderation.
- **Webhook verification** and typed events.

This package runs on *your server*. It does not send or receive media (the Web, iOS and Android
SDKs do), and the API secret (`pum_sk_...`) must never reach a browser or a mobile app.

## Install

```
pip install purpleume            # tokens, sync client, webhooks: no dependencies
pip install "purpleume[async]"   # adds AsyncClient (uses httpx)
```

Python 3.9 or later. Fully typed (`py.typed`).

Preview release (`0.1.0b0`) during beta testing: the API can still change between preview versions.
While only preview versions exist, `pip install purpleume` installs the latest one. The first
published version already supports the region `global` (the default for locally signed tokens).

## Mint a token for a browser client

Your backend authenticates the user, mints a token and hands it to the client, which passes it to
`Room.connect(token)`.

```python
import os
from purpleume import AccessToken, Grants

tokens = AccessToken(os.environ["PURPLEUME_API_SECRET"])

token = tokens.mint(
    room="standup",
    identity="user-42",          # your id for the participant; unique within the room
    ttl=3600,                    # seconds, 60..86400 (default 3600)
    name="Aiko",                 # optional display name (at most 128 characters)
    metadata='{"role":"host"}',  # optional opaque string (at most 1024 characters)
    grants=Grants(publish=True, subscribe=True, sources=["camera", "microphone"]),
)
```

- `region` is normally left out: it defaults to `"global"`, purpleUMe places the room and the client
  connects to `wss://global.rtc.purpleume.com/rtc`. `client.regions.list()` returns the regions.
- Omitted grants mean "allowed". `Grants(sources=[])` is different from leaving `sources` out: the
  empty list means no source may be published.
- A viewer: `grants=Grants(publish=False)`.
- `moderation=True/False` overrides the project's moderation default for this participant (only if
  the project allows token overrides).
- `create_token(api_secret, room=..., identity=...)` is the same as a one-liner.
- `decode_token(token)` returns the header and claims for debugging. It verifies nothing.
- Expiry only matters when joining: a participant who is already in the room is not disconnected
  when the token expires.

Inputs are validated with the server's rules and a `purpleume.ValidationError` (a `ValueError`) is
raised before anything is signed.

`client.tokens.create(...)` mints the same kind of token on the server instead (`POST /v1/tokens`);
there `region` may be left out and defaults to the project's default region.

Tokens are EdDSA (Ed25519) JWTs. The signing key is not the API secret but an Ed25519 key derived
from it: `verify_key = HMAC-SHA256(secret, "rtc-token-v1")`, then the 32-byte seed
`HMAC-SHA256(verify_key, "rtc-token-ed25519-v1")`. purpleUMe's media servers hold only the public
key (`tokens.public_key`, `derive_public_key`), which verifies tokens but cannot create them. The
SDK has no dependencies: Ed25519 (RFC 8032) is implemented in pure Python in `purpleume._ed25519`
and checked against the RFC's test vectors. `AccessToken(secret, algorithm="HS256")` signs the
legacy HS256 format, which **the platform no longer accepts (since 2026-12-05): such tokens are
refused when joining a room.** Use the default.

## Mint a token for WHIP ingest (OBS, GStreamer, FFmpeg)

For WHIP the connection token is the stream key. Give it a lifetime that covers the whole stream
plus reconnects (the token is checked on every reconnect), and one token per encoder.

```python
token = tokens.mint(
    room="town-hall",
    identity="obs-main",
    ttl=4 * 3600,  # event length + 1 hour; the maximum is 24 hours
    grants=Grants(publish=True, subscribe=False, sources=["camera", "microphone"]),
)
whip_url = "https://global.rtc.purpleume.com/whip"   # same region as the token (default "global")
# OBS: Settings -> Stream -> Service "WHIP", Server = whip_url, Bearer Token = token
```

To cut a stream off, remove the participant with a ban (see below); a ban also refuses the token
afterwards.

## REST API

```python
from purpleume import Client, NotFoundError

client = Client(os.environ["PURPLEUME_API_SECRET"])   # base_url, timeout=30.0, max_retries=2

# list rooms: one page (as in the Node and Go SDKs, `list` is always a single request)
page = client.rooms.list(limit=50)
page.data, page.next_cursor          # pass cursor=page.next_cursor for the next page

# or every room: the iterator fetches pages as needed
for room in client.rooms.list_all():
    print(room.name, room.participant_count, room.created_at)

# participants: one page (default 100, at most 500) or all of them
page = client.participants.list("standup", limit=500)
for p in client.participants.list_all("standup"):
    print(p.identity, [t.source for t in p.tracks])

# remove (kick) a participant; ban=True keeps the identity out until its tokens expire
try:
    client.participants.remove("standup", "user-42", ban=True)
except NotFoundError:
    pass  # already gone

client.participants.mute("standup", "user-42", muted=True, sources=["microphone"])
client.rooms.close("standup")
```

Every room-addressed call takes `region=`; without it the project's default region is used.

| Group | Methods |
| --- | --- |
| `client.tokens` | `create` |
| `client.regions` | `list` (each `Region` has `edges`, which users normally connect through, and `cores`, the sites where rooms live (`global`: Fremont, Amsterdam), a cover the client SDKs connect to only when no edge can be used) |
| `client.rooms` | `list` (one page), `list_all` (iterator), `get`, `close` |
| `client.participants` | `list(room, cursor=, limit=)` (one page), `list_all(room)` (iterator), `remove(room, identity, ban=False)`, `mute(room, identity, muted=True, sources=None)` |
| `client.usage` | `get(from_date=, to_date=, granularity=, region=)` (`free_tier` is per billing period: `period_start` / `period_end`) |
| `client.webhooks` | `list`, `create`, `get`, `update`, `delete`, `rotate_secret`, `test`, `list_deliveries` (one page), `list_all_deliveries` (iterator), `resend_delivery` |
| `client.events` | `list` (one page), `list_all` (iterator) |
| `client.moderation` | `get_settings`, `update_settings`, `list_incidents` (one page), `list_all_incidents` (iterator) |

The naming is the one of the Node and Go SDKs: a paginated `list...` returns one `Page` (`.data`,
`.next_cursor`) and takes `cursor=`; the matching `list_all...` iterates over every item across
pages and fetches lazily. `regions.list` and `webhooks.list` are not paginated and return plain
lists.

Results are frozen dataclasses with snake_case attributes (`room.participant_count`); timestamps
are timezone-aware `datetime` objects; `.raw` holds the JSON object as received. Enumerated values
(`status`, `reason`, ...) are plain strings, so a value added later does not break your code.

### Async

```python
from purpleume import AsyncClient

async with AsyncClient(api_secret) as client:
    page = await client.rooms.list(limit=50)
    async for room in client.rooms.list_all():
        ...
    await client.participants.remove("standup", "user-42")
```

Same groups and methods as `Client`. Requires `httpx` (`pip install "purpleume[async]"`).

### Errors

Every error is a `purpleume.PurpleumeError` with `code` (stable, machine-readable), `message`,
`status` (HTTP status or `None`), `request_id` and `retry_after` (seconds, when the server sent it).

| Exception | When |
| --- | --- |
| `ValidationError` (also a `ValueError`) | An argument was rejected locally; nothing was sent |
| `InvalidRequestError` | 400 |
| `AuthenticationError` | 401: missing, wrong or revoked API key |
| `PermissionDeniedError` | 403: `forbidden`, `account_suspended`, `limit_exceeded`, ... (see `code`) |
| `NotFoundError` | 404 |
| `ConflictError` | 409, and every `webhook_disabled` (test send or resend to a disabled endpoint) |
| `RateLimitError` | 429 after the retries were used up |
| `ServerError` | 5xx after the retries were used up |
| `APIError` | Base of the seven above; also any other status, or a body that is not what the API documents (`code="invalid_response"`) |
| `APIConnectionError` | No response: DNS, TCP, TLS, timeout (`code="network_error"`) |
| `WebhookSignatureError` | Webhook verification failed (`reason`) |

`purpleume.ErrorCode` holds the documented REST codes as `str` constants (`ErrorCode.NOT_FOUND`,
`ErrorCode.WEBHOOK_DISABLED`, ...; `ErrorCode.ALL` lists them). `e.code` stays a plain `str`: the API
may add codes, and an unknown one is passed through unchanged (`ErrorCode.is_known(e.code)` is then
`False`) with the exception class chosen by the HTTP status.

```python
from purpleume import PurpleumeError, RateLimitError

try:
    client.rooms.get("standup")
except RateLimitError as e:
    print("slow down for", e.retry_after, "seconds")
except PurpleumeError as e:
    print(e.status, e.code, e.message, e.request_id)   # give request_id to support
```

### Retries

A failed call is retried up to `max_retries` times (default 2, so at most 3 attempts):

- **429** is retried for every call. The client waits as long as `Retry-After` says; if that is more
  than 60 seconds it raises `RateLimitError` at once instead of blocking.
- **5xx, network errors and timeouts** are retried only for calls that are safe to repeat: every
  `GET`, `DELETE` and `PATCH`, plus `tokens.create` and `participants.mute`. They wait
  0.5 s, 1 s, 2 s, ... (capped at 8 s) with random jitter.
- `webhooks.create`, `rotate_secret`, `test` and `resend_delivery` are **never** retried after a 5xx
  or a network error, because the first attempt may have been applied. If one of them fails that
  way, check the state (`webhooks.list()`) before repeating it.

`Client(..., max_retries=0)` turns retries off. `timeout` applies to each attempt. Redirects are
not followed. The API secret is never logged and does not appear in `repr(client)` or in exception
messages.

## Webhooks

purpleUMe POSTs events as JSON with a `Purpleume-Signature: t=<unix>,v1=<hex>` header.
`verify_webhook` checks the signature against the **raw request body** and returns a typed `Event`.

```python
from purpleume import verify_webhook, WebhookSignatureError, ParticipantEventData

event = verify_webhook(raw_body, signature_header, webhook_secret)   # tolerance=300 seconds

if event.type == "participant.left" and isinstance(event.data, ParticipantEventData):
    print(event.data.participant.identity, event.data.reason, event.data.duration_seconds)
```

- Pass the body **as bytes, exactly as received**. A body that was parsed and re-serialised does
  not verify.
- A timestamp more than `tolerance` seconds old *or* in the future is rejected.
- During a secret rotation deliveries carry two `v1` values for 24 hours; a match on either is
  accepted, so switching your configured secret at any point in that window works.
- An event type this SDK version does not know is returned with `event.data` as `UnknownEventData`
  (`event.data.raw`, `event.raw`) instead of raising. Ignore the types you do not handle.
- Deliveries can repeat and are not ordered: de-duplicate on `event.id`.
- Answer with a 2xx within 10 seconds; do slow work after responding.
- `verify_webhook_request(raw_body, headers, secret)` finds the header for you;
  `sign_webhook(body, secret, timestamp)` produces a header for testing your receiver.

| `event.type` | `event.data` |
| --- | --- |
| `room.started`, `room.finished` | `RoomEventData` (`room`, `usage` on finished) |
| `participant.joined`, `participant.left` | `ParticipantEventData` (`room`, `participant`, `reason`, `duration_seconds`) |
| `track.published`, `track.unpublished` | `TrackEventData` (`room`, `participant`, `track`) |
| `moderation.flagged` | `ModerationFlaggedData` (`incident_id`, `category`, `score`, `action`, ...) |
| `moderation.unavailable`, `moderation.recovered` | `ModerationAvailabilityData` (`fail_mode`, `affected_rooms`) |
| `usage.free_tier_threshold` | `FreeTierThresholdData` (`meter`, `percent`, `used`, `included`, and the billing period `period_start` / `period_end` as aware UTC datetimes) |
| `webhook.test` | `WebhookTestData` (`message`) |

### Flask

```python
from flask import Flask, request
from purpleume import verify_webhook, WebhookSignatureError

app = Flask(__name__)

@app.post("/webhooks/purpleume")
def purpleume_webhook():
    raw = request.get_data()   # bytes; call this instead of request.json / request.form
    try:
        event = verify_webhook(raw, request.headers.get("Purpleume-Signature", ""), WEBHOOK_SECRET)
    except WebhookSignatureError:
        return "", 400
    handle(event)
    return "", 204
```

### FastAPI / Starlette

```python
from fastapi import FastAPI, Request, Response
from purpleume import verify_webhook, WebhookSignatureError

app = FastAPI()

@app.post("/webhooks/purpleume")
async def purpleume_webhook(request: Request) -> Response:
    raw = await request.body()   # bytes; do not declare a Pydantic body parameter for this route
    try:
        event = verify_webhook(raw, request.headers.get("purpleume-signature", ""), WEBHOOK_SECRET)
    except WebhookSignatureError:
        return Response(status_code=400)
    handle(event)
    return Response(status_code=204)
```

### Django

```python
from django.http import HttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from purpleume import verify_webhook, WebhookSignatureError

@csrf_exempt
@require_POST
def purpleume_webhook(request):
    raw = request.body   # bytes; read it before touching request.POST
    try:
        event = verify_webhook(raw, request.headers.get("Purpleume-Signature", ""), WEBHOOK_SECRET)
    except WebhookSignatureError:
        return HttpResponse(status=400)
    handle(event)
    return HttpResponse(status=204)
```

(With Django REST Framework, read `request.body` before `request.data`.)

## Example without a framework

[`examples/server.py`](examples/server.py) is a token endpoint plus a webhook receiver on the
standard library's `http.server`.

## Development

```
python -m venv .venv
.venv/Scripts/python -m pip install -e ".[dev]"     # POSIX: .venv/bin/python
.venv/Scripts/python -m pytest
.venv/Scripts/python -m mypy
.venv/Scripts/python -m build
```

`tests/data/` holds copies of the canonical test vectors of the main repository
(`internal/token/testdata/vectors.json`, `internal/webhook/testdata/signature_vectors.json`).
`tests/test_vectors_in_sync.py` fails when a copy differs from the original.

## License

Apache License 2.0 (`Apache-2.0`). Copyright 2026 Purple Computer, Inc. See [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE).
Copyright 2026 Purple Computer, Inc.
