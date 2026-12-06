"""Synchronous REST client. Standard library only (``urllib.request``)."""

from __future__ import annotations

import http.client
import random
import time
import urllib.error
import urllib.request
from types import TracebackType
from typing import Any, Callable, Iterator, List, Mapping, Optional, Sequence, Type, TypeVar

from . import _ops as ops
from . import models as m
from ._core import DEFAULT_BASE_URL, DEFAULT_MAX_RETRIES, DEFAULT_TIMEOUT, MAX_RESPONSE_BYTES, Core, Op, Prepared, Response
from .events import Event
from .token import Grants

__all__ = ["Client"]

T = TypeVar("T")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Refuse redirects: following one would send the API secret to another host."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _read_capped(status: int, headers: Any, stream: Any) -> Response:
    """The response, reading at most :data:`MAX_RESPONSE_BYTES` of the body."""
    body = stream.read(MAX_RESPONSE_BYTES + 1)
    lowered = {k.lower(): v for k, v in headers.items()}
    if len(body) > MAX_RESPONSE_BYTES:
        return Response(status, lowered, b"", too_large=True)
    return Response(status, lowered, body)


def _urllib_send(prepared: Prepared, timeout: float, opener: urllib.request.OpenerDirector) -> Response:
    req = urllib.request.Request(prepared.url, data=prepared.body, headers=prepared.headers, method=prepared.method)
    try:
        with opener.open(req, timeout=timeout) as resp:
            return _read_capped(resp.status, resp.headers, resp)
    except urllib.error.HTTPError as e:
        # A non-2xx answer is still a response; the core maps it to an exception.
        with e:
            return _read_capped(e.code, e.headers, e)


# What a failed send can raise: URLError and timeouts are OSErrors.
_TRANSPORT_ERRORS = (OSError, http.client.HTTPException)


class Client:
    """purpleUMe REST API client (blocking).

    >>> client = Client("pum_sk_...")
    >>> for room in client.rooms.list():
    ...     print(room.name, room.participant_count)

    ``base_url`` must be https; plain ``http://`` is accepted for loopback
    hosts only, unless ``allow_insecure_http=True``.
    ``timeout`` is in seconds and applies to each socket operation of an
    attempt (connecting, and each read of the response), not to the attempt
    as a whole: a server that keeps sending slowly can make one attempt last
    longer. (The Go and Node SDKs limit the whole attempt.) Failed calls are retried up to
    ``max_retries`` (0 to 10) times: a 429 always (waiting as ``Retry-After`` says),
    a 5xx or a network failure only for calls that are safe to repeat.
    ``sleep``, ``clock`` and ``rand`` exist so tests can control time.
    Instances are safe to share between threads.
    """

    def __init__(
        self,
        api_secret: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        allow_insecure_http: bool = False,
        sleep: Callable[[float], None] = time.sleep,
        clock: Callable[[], float] = time.time,
        rand: Callable[[], float] = random.random,
    ) -> None:
        self._core = Core(
            api_secret,
            base_url=base_url,
            timeout=timeout,
            max_retries=max_retries,
            allow_insecure_http=allow_insecure_http,
            clock=clock,
            rand=rand,
        )
        self._sleep = sleep
        self._opener = urllib.request.build_opener(_NoRedirect)
        self.tokens = Tokens(self)
        self.regions = Regions(self)
        self.rooms = Rooms(self)
        self.participants = Participants(self)
        self.usage = Usage(self)
        self.webhooks = Webhooks(self)
        self.events = Events(self)
        self.moderation = Moderation(self)

    def __repr__(self) -> str:
        return "Client(%r)" % self._core

    @property
    def base_url(self) -> str:
        return self._core.base_url

    @property
    def key_id(self) -> str:
        """Id of the API key in use (``key_...``). Safe to log, unlike the secret."""
        return self._core.key_id

    def close(self) -> None:
        """Release resources. (Connections are per request; this exists for symmetry with AsyncClient.)"""
        self._opener.close()

    def __enter__(self) -> "Client":
        return self

    def __exit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc: Optional[BaseException],
        tb: Optional[TracebackType],
    ) -> None:
        self.close()

    def _run(self, op: Op[T]) -> T:
        core = self._core
        prepared = core.prepare(op.request)
        attempt = 0
        while True:
            try:
                response = _urllib_send(prepared, core.timeout, self._opener)
            except _TRANSPORT_ERRORS as e:
                delay = core.delay_after_failure(op.request, attempt)
                if delay is None:
                    raise core.connection_error(op.request.method, e) from e
            else:
                # A body too large to read is final: the same request gets the same answer.
                delay = None if response.too_large else core.delay_after_response(op.request, attempt, response)
                if delay is None:
                    return op.parse(core.decode(response))
            self._sleep(delay)
            attempt += 1

    def _pages(self, make: Callable[[Optional[str]], Op[m.Page[T]]]) -> Iterator[T]:
        first = make(None)  # built now, so bad arguments raise at the call, not at the first next()

        def generate() -> Iterator[T]:
            op, cursor = first, None
            while True:
                page = self._run(op)
                yield from page.data
                if not page.next_cursor or page.next_cursor == cursor:
                    return
                cursor = page.next_cursor
                op = make(cursor)

        return generate()


class _Resource:
    def __init__(self, client: Client) -> None:
        self._c = client


class Tokens(_Resource):
    def create(
        self,
        *,
        room: str,
        identity: str,
        region: Optional[str] = None,
        name: Optional[str] = None,
        metadata: Optional[str] = None,
        ttl: Optional[int] = None,
        grants: Optional[Grants] = None,
        moderation: Optional[bool] = None,
        max_resolution: Optional[str] = None,
        moderation_mode: Optional[str] = None,
    ) -> m.TokenResponse:
        """Mint a connection token on the server (``POST /v1/tokens``).

        ``region`` defaults to the project's default region. To sign without a
        network call use :class:`purpleume.AccessToken`.
        """
        return self._c._run(
            ops.create_token(
                room=room, identity=identity, region=region, name=name,
                metadata=metadata, ttl=ttl, grants=grants, moderation=moderation,
                max_resolution=max_resolution, moderation_mode=moderation_mode,
            )  # fmt: skip
        )


class Regions(_Resource):
    def list(self) -> List[m.Region]:
        """List regions (public endpoint; the API secret is not sent)."""
        return self._c._run(ops.list_regions())


class Rooms(_Resource):
    def list(
        self, *, region: Optional[str] = None, cursor: Optional[str] = None, limit: Optional[int] = None
    ) -> m.Page[m.Room]:
        """Fetch one page of active rooms. Pass ``page.next_cursor`` as ``cursor`` for the next one."""
        return self._c._run(ops.list_rooms(region=region, cursor=cursor, limit=limit))

    def list_all(self, *, region: Optional[str] = None, limit: Optional[int] = None) -> Iterator[m.Room]:
        """Iterate over every active room, fetching pages (of ``limit`` items) as needed."""
        return self._c._pages(lambda cursor: ops.list_rooms(region=region, cursor=cursor, limit=limit))

    def get(self, room: str, *, region: Optional[str] = None) -> m.Room:
        """Get an active room. Raises ``NotFoundError`` if nobody is in it."""
        return self._c._run(ops.get_room(room, region=region))

    def close(self, room: str, *, region: Optional[str] = None) -> None:
        """Disconnect every participant. The room can be re-created by joining again."""
        return self._c._run(ops.close_room(room, region=region))

    def send_message(
        self,
        room: str,
        payload: str,
        *,
        topic: Optional[str] = None,
        to: Optional[Sequence[str]] = None,
        region: Optional[str] = None,
    ) -> None:
        """Send a small message to the participants who have messages open.

        They receive it without a sender. It is not stored: nobody gets it
        later. ``payload`` is at most 4096 bytes of UTF-8, ``to`` names 1-16
        identities (default: everybody in the room). Raises ``NotFoundError``
        if the room is not open or none of ``to`` is in it. After the code
        ``unavailable`` or a network error the message may have been
        delivered, so it is not sent again automatically.
        """
        return self._c._run(ops.send_message(room, payload, topic=topic, to=to, region=region))


class Participants(_Resource):
    def list(
        self, room: str, *, region: Optional[str] = None, cursor: Optional[str] = None, limit: Optional[int] = None
    ) -> m.Page[m.Participant]:
        """Fetch one page of the participants of a room, earliest join first.

        ``limit`` is 1-500 (default 100). Pass ``page.next_cursor`` as ``cursor`` for the next page.
        """
        return self._c._run(ops.list_participants(room, region=region, cursor=cursor, limit=limit))

    def list_all(
        self, room: str, *, region: Optional[str] = None, limit: Optional[int] = None
    ) -> Iterator[m.Participant]:
        """Iterate over every participant of a room, fetching pages (of ``limit`` items) as needed."""
        return self._c._pages(lambda cursor: ops.list_participants(room, region=region, cursor=cursor, limit=limit))

    def remove(self, room: str, identity: str, *, ban: bool = False, region: Optional[str] = None) -> None:
        """Disconnect (kick) a participant. With ``ban=True`` the identity cannot
        rejoin this room until its current tokens expire."""
        return self._c._run(ops.remove_participant(room, identity, ban=ban, region=region))

    def mute(
        self,
        room: str,
        identity: str,
        *,
        muted: bool = True,
        sources: Optional[Sequence[str]] = None,
        region: Optional[str] = None,
    ) -> None:
        """Stop (``muted=True``) or resume forwarding a participant's tracks; ``sources`` limits it."""
        return self._c._run(ops.mute_participant(room, identity, muted=muted, sources=sources, region=region))


class Usage(_Resource):
    def get(
        self,
        *,
        from_date: ops.DateLike,
        to_date: ops.DateLike,
        granularity: Optional[str] = None,
        region: Optional[str] = None,
    ) -> m.UsageReport:
        """Usage of the project between two inclusive UTC dates (at most 92 days apart)."""
        return self._c._run(
            ops.get_usage(from_date=from_date, to_date=to_date, granularity=granularity, region=region)
        )


class Webhooks(_Resource):
    def list(self) -> List[m.WebhookEndpoint]:
        """List webhook endpoints (not paginated)."""
        return self._c._run(ops.list_webhooks())

    def create(
        self,
        *,
        url: str,
        events: Optional[Sequence[str]] = None,
        description: Optional[str] = None,
        enabled: Optional[bool] = None,
    ) -> m.WebhookEndpointWithSecret:
        """Create an endpoint. The signing secret is only in this result. Never retried
        after a 5xx or network failure (it could create two endpoints)."""
        return self._c._run(ops.create_webhook(url=url, events=events, description=description, enabled=enabled))

    def get(self, webhook_id: str) -> m.WebhookEndpoint:
        return self._c._run(ops.get_webhook(webhook_id))

    def update(
        self,
        webhook_id: str,
        *,
        url: Optional[str] = None,
        events: Optional[Sequence[str]] = None,
        description: Optional[str] = None,
        enabled: Optional[bool] = None,
    ) -> m.WebhookEndpoint:
        """Change the given members; the ones left ``None`` are not touched."""
        return self._c._run(
            ops.update_webhook(webhook_id, url=url, events=events, description=description, enabled=enabled)
        )

    def delete(self, webhook_id: str) -> None:
        return self._c._run(ops.delete_webhook(webhook_id))

    def rotate_secret(self, webhook_id: str) -> m.WebhookEndpointWithSecret:
        """Issue a new signing secret. For 24 hours deliveries carry signatures of both."""
        return self._c._run(ops.rotate_webhook_secret(webhook_id))

    def test(self, webhook_id: str) -> m.WebhookDelivery:
        """Queue a ``webhook.test`` event for this endpoint."""
        return self._c._run(ops.test_webhook(webhook_id))

    def list_deliveries(
        self,
        webhook_id: str,
        *,
        status: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> m.Page[m.WebhookDelivery]:
        """Fetch one page of delivery attempts (kept 30 days)."""
        return self._c._run(ops.list_webhook_deliveries(webhook_id, status=status, cursor=cursor, limit=limit))

    def list_all_deliveries(
        self, webhook_id: str, *, status: Optional[str] = None, limit: Optional[int] = None
    ) -> Iterator[m.WebhookDelivery]:
        """Iterate over every delivery attempt of an endpoint, fetching pages as needed."""
        return self._c._pages(
            lambda cursor: ops.list_webhook_deliveries(webhook_id, status=status, cursor=cursor, limit=limit)
        )

    def resend_delivery(self, webhook_id: str, delivery_id: str) -> m.WebhookDelivery:
        """Resend a delivery. The event keeps its ``id``, so receivers can de-duplicate."""
        return self._c._run(ops.resend_webhook_delivery(webhook_id, delivery_id))


class Events(_Resource):
    def list(
        self,
        *,
        type: Optional[str] = None,
        since: Optional[ops.TimeLike] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> m.Page[Event]:
        """Fetch one page of recent events, oldest first (kept 30 days)."""
        return self._c._run(ops.list_events(type=type, since=since, cursor=cursor, limit=limit))

    def list_all(
        self, *, type: Optional[str] = None, since: Optional[ops.TimeLike] = None, limit: Optional[int] = None
    ) -> Iterator[Event]:
        """Iterate over every recent event that matches, oldest first, fetching pages as needed."""
        return self._c._pages(lambda cursor: ops.list_events(type=type, since=since, cursor=cursor, limit=limit))


class Moderation(_Resource):
    def get_settings(self) -> m.ModerationSettings:
        return self._c._run(ops.get_moderation_settings())

    def update_settings(
        self,
        *,
        enabled: Optional[bool] = None,
        actions: Optional[Mapping[str, str]] = None,
        thresholds: Optional[Mapping[str, float]] = None,
        sources: Optional[Sequence[str]] = None,
        fail_mode: Optional[str] = None,
        allow_token_override: Optional[bool] = None,
        allow_remote_processing: Optional[bool] = None,
        allow_external_processing: Optional[bool] = None,
        mode: Optional[str] = None,
        allow_distillation: Optional[bool] = None,
    ) -> m.ModerationSettings:
        """Change the given settings; the ones left ``None`` are not touched."""
        return self._c._run(
            ops.update_moderation_settings(
                enabled=enabled, actions=actions, thresholds=thresholds, sources=sources, fail_mode=fail_mode,
                allow_token_override=allow_token_override, allow_remote_processing=allow_remote_processing,
                allow_external_processing=allow_external_processing, mode=mode,
                allow_distillation=allow_distillation,
            )  # fmt: skip
        )

    def list_incidents(
        self,
        *,
        region: Optional[str] = None,
        room: Optional[str] = None,
        since: Optional[ops.TimeLike] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> m.Page[m.ModerationIncident]:
        """Fetch one page of moderation incidents, newest first (metadata only)."""
        return self._c._run(
            ops.list_moderation_incidents(region=region, room=room, since=since, cursor=cursor, limit=limit)
        )

    def list_all_incidents(
        self,
        *,
        region: Optional[str] = None,
        room: Optional[str] = None,
        since: Optional[ops.TimeLike] = None,
        limit: Optional[int] = None,
    ) -> Iterator[m.ModerationIncident]:
        """Iterate over every moderation incident that matches, newest first, fetching pages as needed."""
        return self._c._pages(
            lambda cursor: ops.list_moderation_incidents(
                region=region, room=room, since=since, cursor=cursor, limit=limit
            )
        )
