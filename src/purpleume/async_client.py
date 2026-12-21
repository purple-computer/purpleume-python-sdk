"""Asynchronous REST client. Needs ``httpx`` (``pip install "purpleume[async]"``).

Importing this module does not import httpx; constructing :class:`AsyncClient` does.
"""

from __future__ import annotations

import asyncio
import random
import time
from types import TracebackType
from typing import (
    TYPE_CHECKING,
    AsyncIterator,
    Awaitable,
    Callable,
    List,
    Mapping,
    Optional,
    Sequence,
    Set,
    Type,
    TypeVar,
)

from . import _ops as ops
from . import models as m
from ._core import DEFAULT_BASE_URL, DEFAULT_MAX_RETRIES, DEFAULT_TIMEOUT, MAX_RESPONSE_BYTES, Core, Op, Prepared, Response
from .events import Event
from .token import Grants

if TYPE_CHECKING:
    import httpx

__all__ = ["AsyncClient"]

T = TypeVar("T")


async def _read_capped(r: "httpx.Response") -> Response:
    """The response, reading at most :data:`MAX_RESPONSE_BYTES` of the body."""
    headers = {k.lower(): v for k, v in r.headers.items()}
    chunks: List[bytes] = []
    total = 0
    async for chunk in r.aiter_bytes():
        total += len(chunk)
        if total > MAX_RESPONSE_BYTES:
            return Response(r.status_code, headers, b"", too_large=True)
        chunks.append(chunk)
    return Response(r.status_code, headers, b"".join(chunks))


class AsyncClient:
    """purpleUMe REST API client for asyncio. Same methods as :class:`purpleume.Client`.

    >>> async with AsyncClient("pum_sk_...") as client:
    ...     async for room in client.rooms.list():
    ...         print(room.name)

    ``base_url`` must be https; plain ``http://`` is accepted for loopback
    hosts only, unless ``allow_insecure_http=True``. Pass ``http_client`` to reuse your own ``httpx.AsyncClient`` (it is then
    not closed by :meth:`aclose`). Redirects are never followed.
    ``timeout`` is in seconds and limits each attempt as a whole (connecting,
    sending, reading the whole response), as in the Go and Node SDKs.
    """

    def __init__(
        self,
        api_secret: str,
        *,
        base_url: str = DEFAULT_BASE_URL,
        timeout: float = DEFAULT_TIMEOUT,
        max_retries: int = DEFAULT_MAX_RETRIES,
        allow_insecure_http: bool = False,
        http_client: Optional["httpx.AsyncClient"] = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.time,
        rand: Callable[[], float] = random.random,
    ) -> None:
        try:
            import httpx
        except ImportError:
            raise ImportError(
                'purpleume.AsyncClient needs httpx: pip install "purpleume[async]" '
                "(the synchronous purpleume.Client has no dependencies)"
            ) from None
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
        self._httpx = httpx
        self._owns_http = http_client is None
        self._http = http_client if http_client is not None else httpx.AsyncClient(follow_redirects=False)
        self.tokens = AsyncTokens(self)
        self.regions = AsyncRegions(self)
        self.rooms = AsyncRooms(self)
        self.participants = AsyncParticipants(self)
        self.usage = AsyncUsage(self)
        self.webhooks = AsyncWebhooks(self)
        self.events = AsyncEvents(self)
        self.moderation = AsyncModeration(self)

    def __repr__(self) -> str:
        return "AsyncClient(%r)" % self._core

    @property
    def base_url(self) -> str:
        return self._core.base_url

    @property
    def key_id(self) -> str:
        """Id of the API key in use (``key_...``). Safe to log, unlike the secret."""
        return self._core.key_id

    async def aclose(self) -> None:
        """Close the HTTP connection pool (unless ``http_client`` was passed in)."""
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> "AsyncClient":
        return self

    async def __aexit__(
        self,
        exc_type: Optional[Type[BaseException]],
        exc: Optional[BaseException],
        tb: Optional[TracebackType],
    ) -> None:
        await self.aclose()

    async def _attempt(self, prepared: Prepared, timeout: float) -> Response:
        """Sends once and reads the whole response (httpx's timeout limits each operation)."""
        request = self._http.build_request(
            prepared.method,
            prepared.url,
            headers=prepared.headers,
            content=prepared.body,
            timeout=timeout,
        )
        r = await self._http.send(request, follow_redirects=False, stream=True)
        try:
            return await _read_capped(r)
        finally:
            await r.aclose()

    async def _run(self, op: Op[T]) -> T:
        core = self._core
        prepared = core.prepare(op.request)
        attempt = 0
        uncertain = False  # an earlier try may have been applied
        while True:
            try:
                response = await asyncio.wait_for(self._attempt(prepared, core.timeout), core.timeout)
            except (self._httpx.HTTPError, asyncio.TimeoutError) as e:
                delay = core.delay_after_failure(op.request, attempt)
                if delay is None:
                    raise core.connection_error(op.request.method, e) from e
                uncertain = True
            else:
                if core.done_if_gone(op.request, uncertain, response):
                    return op.parse(None)
                # A body too large to read is final: the same request gets the same answer.
                delay = None if response.too_large else core.delay_after_response(op.request, attempt, response)
                if delay is None:
                    return op.parse(core.decode(response))
                uncertain = uncertain or response.status >= 500
            await self._sleep(delay)
            attempt += 1

    def _pages(self, make: Callable[[Optional[str]], Op[m.Page[T]]]) -> AsyncIterator[T]:
        first = make(None)  # built now, so bad arguments raise at the call, not at the first step

        async def generate() -> AsyncIterator[T]:
            op, cursor = first, None
            seen: Set[str] = set()  # a cursor that comes back would go round for ever
            while True:
                page = await self._run(op)
                for item in page.data:
                    yield item
                if not page.next_cursor or page.next_cursor == cursor or page.next_cursor in seen:
                    return
                seen.add(page.next_cursor)
                cursor = page.next_cursor
                op = make(cursor)

        return generate()


class _Resource:
    def __init__(self, client: AsyncClient) -> None:
        self._c = client


class AsyncTokens(_Resource):
    async def create(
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
        return await self._c._run(
            ops.create_token(
                room=room, identity=identity, region=region, name=name,
                metadata=metadata, ttl=ttl, grants=grants, moderation=moderation,
                max_resolution=max_resolution, moderation_mode=moderation_mode,
            )  # fmt: skip
        )

    async def revoke_all(self) -> m.TokensRevoked:
        return await self._c._run(ops.revoke_all_tokens())


class AsyncRegions(_Resource):
    async def list(self) -> List[m.Region]:
        return await self._c._run(ops.list_regions())


class AsyncRooms(_Resource):
    async def list(
        self, *, region: Optional[str] = None, cursor: Optional[str] = None, limit: Optional[int] = None
    ) -> m.Page[m.Room]:
        """One page of active rooms."""
        return await self._c._run(ops.list_rooms(region=region, cursor=cursor, limit=limit))

    def list_all(self, *, region: Optional[str] = None, limit: Optional[int] = None) -> AsyncIterator[m.Room]:
        """``async for room in client.rooms.list_all()``: every active room, page by page."""
        return self._c._pages(lambda cursor: ops.list_rooms(region=region, cursor=cursor, limit=limit))

    async def get(self, room: str, *, region: Optional[str] = None) -> m.Room:
        return await self._c._run(ops.get_room(room, region=region))

    async def close(self, room: str, *, region: Optional[str] = None) -> None:
        return await self._c._run(ops.close_room(room, region=region))

    async def send_message(
        self,
        room: str,
        payload: str,
        *,
        topic: Optional[str] = None,
        to: Optional[Sequence[str]] = None,
        region: Optional[str] = None,
    ) -> None:
        return await self._c._run(ops.send_message(room, payload, topic=topic, to=to, region=region))


class AsyncParticipants(_Resource):
    async def list(
        self, room: str, *, region: Optional[str] = None, cursor: Optional[str] = None, limit: Optional[int] = None
    ) -> m.Page[m.Participant]:
        """One page of the participants of a room (``limit`` 1-500, default 100)."""
        return await self._c._run(ops.list_participants(room, region=region, cursor=cursor, limit=limit))

    def list_all(
        self, room: str, *, region: Optional[str] = None, limit: Optional[int] = None
    ) -> AsyncIterator[m.Participant]:
        """``async for p in client.participants.list_all(room)``: every participant, page by page."""
        return self._c._pages(lambda cursor: ops.list_participants(room, region=region, cursor=cursor, limit=limit))

    async def remove(self, room: str, identity: str, *, ban: bool = False, region: Optional[str] = None) -> None:
        return await self._c._run(ops.remove_participant(room, identity, ban=ban, region=region))

    async def mute(
        self,
        room: str,
        identity: str,
        *,
        muted: bool = True,
        sources: Optional[Sequence[str]] = None,
        region: Optional[str] = None,
    ) -> None:
        return await self._c._run(
            ops.mute_participant(room, identity, muted=muted, sources=sources, region=region)
        )


class AsyncUsage(_Resource):
    async def get(
        self,
        *,
        from_date: ops.DateLike,
        to_date: ops.DateLike,
        granularity: Optional[str] = None,
        region: Optional[str] = None,
    ) -> m.UsageReport:
        return await self._c._run(
            ops.get_usage(from_date=from_date, to_date=to_date, granularity=granularity, region=region)
        )


class AsyncWebhooks(_Resource):
    async def list(self) -> List[m.WebhookEndpoint]:
        return await self._c._run(ops.list_webhooks())

    async def create(
        self,
        *,
        url: str,
        events: Optional[Sequence[str]] = None,
        description: Optional[str] = None,
        enabled: Optional[bool] = None,
    ) -> m.WebhookEndpointWithSecret:
        return await self._c._run(
            ops.create_webhook(url=url, events=events, description=description, enabled=enabled)
        )

    async def get(self, webhook_id: str) -> m.WebhookEndpoint:
        return await self._c._run(ops.get_webhook(webhook_id))

    async def update(
        self,
        webhook_id: str,
        *,
        url: Optional[str] = None,
        events: Optional[Sequence[str]] = None,
        description: Optional[str] = None,
        enabled: Optional[bool] = None,
    ) -> m.WebhookEndpoint:
        return await self._c._run(
            ops.update_webhook(webhook_id, url=url, events=events, description=description, enabled=enabled)
        )

    async def delete(self, webhook_id: str) -> None:
        return await self._c._run(ops.delete_webhook(webhook_id))

    async def rotate_secret(self, webhook_id: str) -> m.WebhookEndpointWithSecret:
        return await self._c._run(ops.rotate_webhook_secret(webhook_id))

    async def test(self, webhook_id: str) -> m.WebhookDelivery:
        return await self._c._run(ops.test_webhook(webhook_id))

    async def list_deliveries(
        self,
        webhook_id: str,
        *,
        status: Optional[str] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> m.Page[m.WebhookDelivery]:
        """One page of delivery attempts."""
        return await self._c._run(
            ops.list_webhook_deliveries(webhook_id, status=status, cursor=cursor, limit=limit)
        )

    def list_all_deliveries(
        self, webhook_id: str, *, status: Optional[str] = None, limit: Optional[int] = None
    ) -> AsyncIterator[m.WebhookDelivery]:
        """Every delivery attempt of an endpoint, page by page."""
        return self._c._pages(
            lambda cursor: ops.list_webhook_deliveries(webhook_id, status=status, cursor=cursor, limit=limit)
        )

    async def resend_delivery(self, webhook_id: str, delivery_id: str) -> m.WebhookDelivery:
        return await self._c._run(ops.resend_webhook_delivery(webhook_id, delivery_id))


class AsyncEvents(_Resource):
    async def list(
        self,
        *,
        type: Optional[str] = None,
        since: Optional[ops.TimeLike] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> m.Page[Event]:
        """One page of recent events, oldest first."""
        return await self._c._run(ops.list_events(type=type, since=since, cursor=cursor, limit=limit))

    def list_all(
        self, *, type: Optional[str] = None, since: Optional[ops.TimeLike] = None, limit: Optional[int] = None
    ) -> AsyncIterator[Event]:
        """Every recent event that matches, page by page."""
        return self._c._pages(lambda cursor: ops.list_events(type=type, since=since, cursor=cursor, limit=limit))


class AsyncModeration(_Resource):
    async def get_settings(self) -> m.ModerationSettings:
        return await self._c._run(ops.get_moderation_settings())

    async def update_settings(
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
        return await self._c._run(
            ops.update_moderation_settings(
                enabled=enabled, actions=actions, thresholds=thresholds, sources=sources, fail_mode=fail_mode,
                allow_token_override=allow_token_override, allow_remote_processing=allow_remote_processing,
                allow_external_processing=allow_external_processing, mode=mode,
                allow_distillation=allow_distillation,
            )  # fmt: skip
        )

    async def list_incidents(
        self,
        *,
        region: Optional[str] = None,
        room: Optional[str] = None,
        since: Optional[ops.TimeLike] = None,
        cursor: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> m.Page[m.ModerationIncident]:
        """One page of moderation incidents, newest first."""
        return await self._c._run(
            ops.list_moderation_incidents(region=region, room=room, since=since, cursor=cursor, limit=limit)
        )

    def list_all_incidents(
        self,
        *,
        region: Optional[str] = None,
        room: Optional[str] = None,
        since: Optional[ops.TimeLike] = None,
        limit: Optional[int] = None,
    ) -> AsyncIterator[m.ModerationIncident]:
        """Every moderation incident that matches, page by page."""
        return self._c._pages(
            lambda cursor: ops.list_moderation_incidents(
                region=region, room=room, since=since, cursor=cursor, limit=limit
            )
        )
