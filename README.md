# purpleume (Python SDK)

The Python package for [purpleUMe](https://purpleume.com), real-time video (SFU) with built-in
video moderation:

- **Connection tokens**, signed locally with your API secret. No network call.
- **REST API client**: rooms, participants, usage, webhooks, events, moderation.
- **Webhook verification** and typed events.
- **Taking part in rooms** from a Python program: AI voice agents, transcribers (`purpleume[rtc]`).

This package runs on *your server*. Users join with the Web, iOS and Android SDKs, and the API secret
(`pum_sk_...`) must never reach a browser or a mobile app.

## Install

```
pip install purpleume            # tokens, sync client, webhooks: no dependencies
pip install "purpleume[async]"   # adds AsyncClient (uses httpx)
pip install "purpleume[rtc]"     # adds purpleume.rtc (uses aiortc and PyAV)
```

Python 3.9 or later, 3.11 or later for `purpleume.rtc`. Fully typed (`py.typed`).

Preview release (`0.1.0b5`) during beta testing: the API can still change between preview versions.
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
- `moderation=True` turns moderation on for this participant even where the project's setting is
  off; `moderation=False` turns it off only if the project allows token overrides.
- `max_resolution` is the room's maximum resolution: `"audio"`, `"720p"` (the default when left
  out), `"1080p"` (Business plan) or `"2160p"` (4K, Enterprise plan). The first participant fixes
  the room's class; a value above the project's plan is refused when joining. `""` is the same as
  leaving it out.
- `moderation_mode` is the room's moderation mode: `"auto"` (one frame every 1-5 seconds) or
  `"fixed"` (one frame every second, paid plans). Left out (or `""`) it keeps the project's
  setting. It is honoured only if the project allows token overrides; the first participant fixes
  the room's mode.
- `Grants(message=True)` allows sending messages to the room (receiving needs no grant).
- `create_token(api_secret, room=..., identity=...)` is the same as a one-liner.
- `decode_token(token)` returns the header and claims for debugging. It verifies nothing.
- Expiry only matters when joining: a participant who is already in the room is not disconnected
  when the token expires.

Inputs are validated with the server's rules and a `purpleume.ValidationError` (a `ValueError`) is
raised before anything is signed.

`client.tokens.create(...)` mints the same kind of token on the server instead (`POST /v1/tokens`);
there `region` may be left out and defaults to the project's default region.

`client.tokens.revoke_all()` ends every token of the project issued so far, however it was made
(`POST /v1/tokens/revoke-all`): a join with a token issued before `tokens_valid_from` is refused.
Participants already connected stay; close their rooms to end those sessions too.

Tokens are EdDSA (Ed25519) JWTs. The signing key is not the API secret but an Ed25519 key derived
from it: `key_material = HMAC-SHA256(secret, "rtc-token-v1")` (`derive_token_key_material`), then the
32-byte seed `HMAC-SHA256(key_material, "rtc-token-ed25519-v1")`. The key material signs tokens: keep it
as secret as the API secret. `derive_verify_key` is its deprecated old name (it warns with a
`DeprecationWarning`) and will be removed in a later version. purpleUMe's media servers hold only the
public key (`tokens.public_key`, `derive_public_key`), which verifies tokens but cannot create them.

**Install `cryptography` on a server that mints tokens** (`pip install "purpleume[crypto]"`; the
`rtc` extra brings it too). The SDK then signs with OpenSSL, in constant time. Without it, the SDK
keeps having no dependencies and signs with its own Ed25519 (RFC 8032) in `purpleume._ed25519`,
checked against the RFC's test vectors; both give the same bytes. That code walks every bit of the
secret scalars the same way, but Python's big integers do not run in constant time, so how long a
signature takes can still depend a little on secret values. Someone who can call your token endpoint
very many times and measure each answer closely could, in principle, learn about the signing key
from the timings (this has not been demonstrated against this SDK). Either way, put the endpoint that
mints tokens behind your login and a per-user and per-IP rate limit, and do not mint a token for a
request that is not authenticated.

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
| `client.regions` | `list` (each `Region` has `edges`, which users normally connect through (`pop` is an edge's location), and `cores`, the sites where rooms live (`global`: Fremont, Amsterdam), a cover the client SDKs connect to only when no edge can be used) |
| `client.rooms` | `list` (one page), `list_all` (iterator), `get`, `close`, `send_message(room, payload, topic=None, to=None)` |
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
| `APIError` | Base of the seven above; also any other status, or a body that is not what the API documents or is larger than 16 MiB (`code="invalid_response"`) |
| `APIConnectionError` | No response: DNS, TCP, TLS, proxy, timeout (`code="network_error"`). The message names the kind (for example `DNS lookup failed`, `TLS certificate verification failed`); the original exception is `__cause__` |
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
  than 60 seconds it raises `RateLimitError` at once instead of blocking. Without `Retry-After`, or
  with `0`, it waits as for a 5xx (below).
- **5xx, network errors and timeouts** are retried only for calls that are safe to repeat: every
  `GET`, `DELETE` and `PATCH`, plus `tokens.create`, `tokens.revoke_all` and `participants.mute`.
  They wait 0.5 s, 1 s, 2 s, ... (capped at 8 s) with random jitter.
- `webhooks.create`, `rotate_secret`, `test` and `resend_delivery` are **never** retried after a 5xx
  or a network error, because the first attempt may have been applied. If one of them fails that
  way, check the state (`webhooks.list()`) before repeating it.
- `rooms.close`, `participants.remove` (without `ban`) and `webhooks.delete` return normally when a
  retry gets `404` after a 5xx or a network error: the first attempt did the work. A `404` at the
  first attempt, or after a kick with `ban=True` (the ban may not have been written), raises
  `NotFoundError`.

`Client(..., max_retries=0)` turns retries off (at most 10). `timeout` limits each attempt, from
sending the request to the last byte of the response, as in the Go and Node SDKs. A response body
larger than 16 MiB is not read.
Redirects are not followed. `base_url` must be `https://`; plain `http://` is accepted for loopback
hosts only, unless `allow_insecure_http=True`. The API secret is never logged and does not appear in `repr(client)` or in exception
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
| `moderation.paused` | `ModerationPausedData` (`account`, `reason` `quota` / `review`, `room`, `resumes_at`, `used_minutes`, `limit_minutes`; no video is analysed; it keeps flowing with fail mode `open`) |
| `moderation.resumed` | `ModerationResumedData` (`account`, `reason`, `room`) |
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

## Take part in rooms (AI agents)

`purpleume.rtc` lets an asyncio program join a room like any participant: voice agents, transcribers,
bridges to other systems. It gives you the sound of every participant as 16-bit PCM, plays PCM into
the room, receives video and exchanges messages.

```
pip install "purpleume[rtc]"
```

This part needs Python 3.11 or later and runs on Linux, macOS and Windows. It uses
[aiortc](https://github.com/aiortc/aiortc) and [PyAV](https://github.com/PyAV-Org/PyAV); the rest of
the package still has no dependencies.

> **PyAV and x264 / x265.** The PyAV packages on PyPI contain the libraries x264 and x265, which are
> licensed under the GPL (version 2 or later). `pip install "purpleume[rtc]"` installs them from
> PyPI. If you distribute a product that includes them, such as an app, a device or a container
> image, check the license terms that apply to it.

### Join

```python
import asyncio, os
from purpleume import AccessToken, rtc

tokens = AccessToken(os.environ["PURPLEUME_API_SECRET"])

async def mint() -> str:
    return tokens.mint(room="standup", identity="agent")

async def listen(track: rtc.RemoteAudioTrack) -> None:
    async for chunk in track.stream(sample_rate=16000):
        recognizer.feed(chunk.data)          # 16-bit mono PCM, 20 ms

async def main() -> None:
    tasks = set()

    def on_event(room: rtc.Room, event: rtc.Event) -> None:
        if isinstance(event, rtc.TrackSubscribed) and isinstance(event.track, rtc.RemoteAudioTrack):
            tasks.add(asyncio.create_task(listen(event.track)))   # ends with the track

    room = await rtc.connect(await mint(), subscribe="audio", on_event=on_event, get_token=mint)
    async with room:
        await room.wait_closed()

asyncio.run(main())
```

- `on_event` is called for everything that happens, one event at a time and in order. Participants
  and tracks that were there first are reported like new ones, so this one function is enough. It may
  be a coroutine function; later events wait for it, so start a task for work that takes long.
- `subscribe` is `"all"` (the default), `"audio"` or `"none"`; with `"none"` ask for what you want
  with `await room.subscribe(publication)`.
- `get_token` is called when the room has to connect again and the token has expired. Set it for
  programs that stay longer than one token is valid.
- The room connects through the edge of its region that answers best (round-trip time and load). When
  a location has several edges, every participant of a room takes the same one, chosen from the
  room name in the token.
- The program is an ordinary participant: it is listed, counts towards the limits of the room, is
  billed like any participant, and can be removed with the REST API. Restrict what it can do with the
  grants of its token (a transcriber needs no `publish`).
- A room belongs to the event loop it was connected on. One process carries about 15 rooms with a
  speaking agent each, depending on the machine and on what else runs on the loop. Run speech models
  in other threads or processes: 20 ms of sound are due every 20 ms.

### Speak

```python
audio = rtc.AudioSource(sample_rate=24000)   # the rate of your text-to-speech
await room.publish(audio)

await audio.push(pcm)      # any length, as fast as it is synthesised
await audio.drain()        # wait until it has been played
audio.clear()              # somebody talks over the agent: drop the rest
```

The source sends at the speed the sound is played, and silence in between. `push` waits while more
than ten seconds are queued (`buffer=`). When you call `clear()`, cancel the task that pushes first;
the sound stops after about 30 ms plus the delay of the listener's network.

`room.set_muted(audio, True)` mutes it, `room.unpublish(audio)` ends the track. When the server mutes
it (the REST API, for example a host), `publication.muted_by_server` is true and only the server can
lift it: `set_muted(audio, False)` raises `forbidden` and changes nothing. The program's own mute is
kept apart (`publication.muted_by_publisher`): muting works while the server mutes the track, and the
track then stays muted when the server lifts its mute. `publication.muted` is true while either holds.
A new session does not turn the server's mute into the program's.

### Listen

`track.stream(sample_rate)` gives the sound of one participant at any rate from 8000 to 48000. The
timeline has no holes: where packets were lost or nothing was sent for up to two seconds, a chunk of
silence takes their place (`chunk.lost` for lost ones). It arrives with the sound that follows: while
somebody is muted, nothing arrives, so end an utterance by the clock too. While there is no stream nothing is decoded.
A reader that falls behind by more than ten seconds loses the oldest sound (`stream.dropped`).

### Messages

```python
def on_message(room: rtc.Room, message: rtc.Message) -> None:
    print(message.sender, message.topic, message.payload)

room = await rtc.connect(token, messages=True, on_message=on_message)
...
await room.send_message('{"text":"Hello"}', topic="chat")           # or to=["user-42"]
```

A payload is text of at most 4096 bytes. Messages are not stored: whoever is not connected at that
moment does not get them. Sending works once `room.messages_state` is `"open"`
(`MessagesStateChanged`).

Two topics have a fixed form, so that apps and agents understand each other. Both payloads are JSON
objects; readers ignore members they do not know.

| Topic | Payload | Helper |
| --- | --- | --- |
| `transcript` | `{"segment": "12", "text": "Hello", "final": true, "speaker": "user-42", "language": "en"}` | `rtc.send_transcript(room, text, segment=, final=, speaker=, language=)` |
| `agent.state` | `{"state": "listening"}`, `"thinking"` or `"speaking"` | `rtc.send_agent_state(room, state)` |

`segment` names an utterance of the sender: text with the same `segment` replaces what was sent
before, until `final` is true. `speaker` is the identity of who spoke, and the sender when it is
missing. `language` is a BCP 47 tag and optional.

### Video

Video is received, not published.

```python
async for frame in track.stream():          # track is an rtc.RemoteVideoTrack
    if not track.publication.concealed:
        show(frame.to_rgb(), frame.width, frame.height)
```

**A program that shows, records or forwards video must check `publication.concealed` for every frame
and leave the picture out while it is true.** With the moderation action `blur` the media keeps
arriving, because viewers blur it on their screens; a recording has no such screen. The events
`ModerationChanged`, `TrackModerationChanged` and `ModerationStatusChanged` tell why.
`TrackModerationChanged` with the state `off` says that a change of the project's moderation settings
no longer moderates the track.

When the account's moderation is paused (`reason` `quota`: a Free account has used the billing
period's free moderation; `review`: its sign-up is being reviewed), `ModerationChanged` comes with the
state `paused`, `reason` and `resumes_at` (`None` when not known), and the track's
`moderation.state` is `paused` with `publication.moderation_pause` set and `concealed` false. No
video is analysed: with fail mode `open` it keeps flowing, and what to do with it (hold it back from
public view, show a notice, or let it play) is your choice; with `closed` the server forwards no
video that has not been analysed. `ModerationChanged` with the
state `resumed` ends the pause; the track is `clear` again. Tracks of others that are paused when you
join are `paused` without an event.

### Interruptions

A lost connection comes back by itself (`Reconnecting`, `Reconnected`), and what you have published
keeps working. If the server had to start a new session (`Reconnected.resumed` is false), subscribed
tracks end and `TrackSubscribed` comes again with new ones. That also happens when the media path
dies, which is noticed after about six seconds, and once a day while media goes through a TURN
server. `Disconnected` is always the last event; its `reason` and `error` say why the room ended.
`reconnect=` changes how often and how soon it is tried, `reconnect=None` turns it off.

Errors are `rtc.RTCError`, a `PurpleumeError` with `code`: `invalid_token`, `invalid_request`,
`unauthorized`, `forbidden`, `account_suspended`, `limit_exceeded` (see `limit`), `rate_limited` (see
`retry_after`), `region_at_capacity`, `not_connected`, `not_found`, `connection_failed`, `timeout`,
`internal`.

When the server removed the participant, `Disconnected.error.reason` says why: `kicked`, `banned` or
`moderation`, `room_closed`, `replaced`, `account_suspended`, `free_allowance_exhausted` (a Free
account has used up its allowance), or `spending_limit` (a Pro or Business account stayed at its
spending limit). Once the server has said so, a close that would otherwise be retried (the connection
dropping before the close frame) ends the room the same way.

The room stays connected when the server refuses something for a limit; `on_event` gets
`LimitExceeded` with the server's name for the limit (`publish_tracks`, `subscribe_tracks`, and
`video_resolution` or `video_bitrate` when a published video is larger or faster than the room's class
allows). `RateLimited` means a request was dropped because the program sent too many.

### Network

The program opens outgoing connections only: HTTPS to `*.purpleume.com`, and UDP for the media. Where
UDP is blocked, media goes through TURN; `relay_only=True` forces that.

The logger `purpleume.rtc` never writes tokens, message payloads or TURN credentials. aiortc and
aioice log every packet at `DEBUG`, so their loggers stay at `WARNING` unless you set their level
yourself.

### Examples

[`examples/echo.py`](examples/echo.py) says back what it hears,
[`examples/transcribe.py`](examples/transcribe.py) cuts speech into utterances and sends transcripts;
add your speech recognition to it.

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

The tests of `purpleume.rtc` run when its extra is installed (`-e ".[rtc,dev]"`) and are skipped
otherwise.

`tests/data/` holds copies of the canonical test vectors of the main repository
(`internal/token/testdata/vectors.json`, `internal/webhook/testdata/signature_vectors.json`) and of
the Go SDK (`sdk/go/testdata/extra_token_vectors.json`, `sdk/go/testdata/edge_placement_vectors.json`).
`tests/test_vectors_in_sync.py` fails when a copy differs from the original.

## License

Apache License 2.0 (`Apache-2.0`). Copyright 2026 Purple Computer, Inc. See [`LICENSE`](LICENSE) and [`NOTICE`](NOTICE).
Copyright 2026 Purple Computer, Inc.
The packages that the extras install have licenses of their own.
