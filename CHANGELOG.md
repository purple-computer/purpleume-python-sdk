# Changelog

The website's changelog (https://purpleume.com/docs/changelog/) lists the changes that need action.

## 0.1.0b5 (2026-12-21)

- `client.tokens.revoke_all()` ends every connection token of the project issued
  so far (`POST /v1/tokens/revoke-all`), tokens signed locally included. Participants who are
  already connected stay connected. It is safe to repeat, so a server error or a broken
  connection is retried, in the async client too.

## 0.1.0b4 (2026-12-11)

- `purpleume.rtc`: when the signaling connection never opens, the error names the host and says
  that a proxy or a firewall may be blocking WebSocket connections. The code stays
  `connection_failed`.
- `purpleume.rtc`: a message sent while the message connection is still being opened waits until
  it is ready.
- `purpleume.rtc`: padding-only video frames are skipped, and a video decoder that failed is
  replaced.

## 0.1.0b3 (2026-12-09)

- The usage report's rows and totals carry `meters`, the minutes by meter, as `GET /v1/usage`
  returns them.

## 0.1.0b2 (2026-12-08)

- The webhook types `moderation.paused` and `moderation.resumed` (`ModerationPausedData`,
  `ModerationResumedData`).
- The region list type gives each edge's location in `pop`.
- A retried `DELETE` (closing a room, removing a participant without a ban, deleting a webhook
  endpoint) that gets 404 after a server error or a broken connection counts as done.
- Listing every page stops when a cursor comes back a second time.
- A webhook request with more than one `Purpleume-Signature` header is refused, as in the Node.js
  SDK.
- Tokens are signed with `cryptography` when it is installed (extra `purpleume[crypto]`).
- `purpleume.rtc`: while the account's moderation is paused (the Free plan's monthly limit, or a
  sign-up under review), the moderation event has the state `paused`, with `reason` and, for the
  monthly limit, `resumes_at`; `resumed` when video is analysed again. A track's moderation is
  `paused` meanwhile, with `Publication.moderation_pause` set.
- `purpleume.rtc`: a track that the project's moderation settings stop moderating gets the
  moderation state `off`.
- `purpleume.rtc`: the program's own mute and the server's are kept apart, with
  `Publication.muted_by_server` and `muted_by_publisher`. While the server mutes a track, unmuting
  it fails at once with `forbidden`; when the server lifts its mute, a track the program muted
  itself stays muted.
- `purpleume.rtc`: after the server removes the program, a connection that breaks no longer leads
  to a rejoin; the room ends with the reason the server gave. A room closed because the account
  reached its spending limit ends with the reason `spending_limit`.
- `purpleume.rtc`: when one location has several edge nodes, every participant of a room joins the
  same one of them, chosen from the room name.
- `purpleume.rtc`: `ws://` is accepted only for loopback hosts.

## 0.1.0b1 (2026-12-07)

- New: join rooms from a Python program with `purpleume.rtc` (extra `purpleume[rtc]`), for voice
  agents, recorders and transcribers, including messages (`messages=True`, `on_message`,
  `room.send_message()`).
- Messages: `client.rooms.send_message()` (`POST /v1/rooms/{room}/messages`) and the token grant
  `Grants(message=True)`.
- Tokens are signed with EdDSA only; the service no longer accepts HS256 tokens.
- New fields `ModerationSettings.allow_distillation`, `Track.layers` and `UsageReport.free_tier`.
- An empty `max_resolution` or `moderation_mode` means "not set".
- Plain `http://` is accepted only for loopback hosts unless `allow_insecure_http=True`.
- `max_retries` is at most 10.

## 0.1.0b0 (2026-11-30)

- First public release.
- Server SDK for Python: sign connection tokens locally, call the REST API (rooms, participants,
  usage, webhooks, events, moderation) and verify webhook deliveries.
