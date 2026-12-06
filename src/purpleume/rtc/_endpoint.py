"""Which server to connect to."""

from __future__ import annotations

import asyncio
import logging
import re
import statistics
import time
from dataclasses import dataclass
from typing import List, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from .._version import __version__
from ..errors import ValidationError
from ..token import decode_token
from ._errors import RTCError
from ._types import JSON, objs, text

log = logging.getLogger("purpleume.rtc")

API_URL = "https://api.purpleume.com"
_BUDGET = 1.5  # seconds for the whole choice
_SAMPLES = 3
_LOAD_WEIGHT = 0.0005  # seconds of round-trip time that a percent of load is worth
_OVERLOADED = 90.0
_REGION = re.compile(r"[a-z]{3}[0-9]?|global")


@dataclass(frozen=True)
class Claims:
    region: str
    exp: float

    @property
    def expired(self) -> bool:
        return self.exp > 0 and time.time() >= self.exp


def read_claims(token: str) -> Claims:
    """What the client needs of a connection token. Only the server can verify
    it. Errors never quote the token."""
    try:
        claims = decode_token(token).claims
    except ValidationError as e:
        raise RTCError("invalid_token", "the connection token cannot be read: " + e.message) from None
    region, exp = claims.get("region"), claims.get("exp")
    if not isinstance(region, str) or not _REGION.fullmatch(region):
        raise RTCError("invalid_token", "the connection token carries no region")
    return Claims(region, float(exp) if isinstance(exp, (int, float)) else 0.0)


@dataclass(frozen=True)
class Endpoint:
    """A server to connect to: an edge normally, a core when no edge can be
    used, the region's own URL as the last resort."""

    url: str
    core: bool = False


def signaling_url(url: str) -> str:
    """A server address in the form that is dialled (wss://host/rtc?v=1)."""
    try:
        u = urlsplit(url)
    except ValueError:
        u = urlsplit("")
    scheme = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}.get(u.scheme)
    if not scheme or not u.netloc:
        raise RTCError("invalid_request", "the server URL must start with wss:// or https://")
    query = dict(parse_qsl(u.query))
    query["v"] = "1"
    return urlunsplit((scheme, u.netloc, u.path if u.path not in ("", "/") else "/rtc", urlencode(query), ""))


def data_url(signaling: str) -> str:
    """The address for messages on the same host."""
    u = urlsplit(signaling)
    path = u.path.rstrip("/")
    return urlunsplit((u.scheme, u.netloc, (path[:-4] if path.endswith("/rtc") else path) + "/data", "v=1", ""))


async def choose_endpoints(
    region: str, url: Optional[str], api_url: str, edges: bool, exclude: str = ""
) -> List[Endpoint]:
    """Where to connect, best first, always ending with the region's URL.
    Whatever goes wrong here ends there too, within the budget."""
    if url:
        return [Endpoint(signaling_url(url))]
    home = "wss://%s.rtc.purpleume.com/rtc?v=1" % region
    if not edges:
        return [Endpoint(home)]
    deadline = time.monotonic() + _BUDGET
    measured: List[Tuple[Endpoint, float, float]] = []
    async with httpx.AsyncClient(
        timeout=_BUDGET, headers={"User-Agent": "purpleume-python-rtc/" + __version__}
    ) as http:
        try:
            response = await asyncio.wait_for(http.get(api_url.rstrip("/") + "/v1/regions"), _BUDGET)
            response.raise_for_status()
            body = response.json()
            candidates, listed = _candidates(body if isinstance(body, dict) else {}, region)
        except (httpx.HTTPError, httpx.InvalidURL, asyncio.TimeoutError, ValueError, RTCError) as e:
            log.info("the list of servers could not be loaded: %s", type(e).__name__)
            return [Endpoint(home)]
        home = listed or home

        async def measure(endpoint: Endpoint, ping: str) -> None:
            samples: List[float] = []
            load = 0.0
            try:
                # The first request pays for DNS, TCP and TLS and does not count.
                for i in range(_SAMPLES + 1):
                    start = time.monotonic()
                    r = await asyncio.wait_for(http.get(ping), deadline - start)
                    r.raise_for_status()
                    load = server_load(r.headers.get("Server-Timing", ""), load)
                    if i:
                        samples.append(time.monotonic() - start)
            except (httpx.HTTPError, httpx.InvalidURL, asyncio.TimeoutError):
                pass  # what was measured in time counts
            if samples:
                measured.append((endpoint, statistics.median_high(samples), load))

        wanted = [(e, p) for e, p in candidates if e.url not in (exclude, home)]
        await asyncio.gather(*(measure(e, p) for e, p in wanted))
    return rank(measured) + [Endpoint(home)]


def rank(measured: List[Tuple[Endpoint, float, float]]) -> List[Endpoint]:
    """Edges by score, overloaded ones only when there is nothing else, then
    cores by round-trip time."""
    edges = [m for m in measured if not m[0].core]
    edges = [m for m in edges if m[2] < _OVERLOADED] or edges
    cores = [m for m in measured if m[0].core]
    edges.sort(key=lambda m: m[1] + m[2] * _LOAD_WEIGHT)
    cores.sort(key=lambda m: m[1])
    return [m[0] for m in edges + cores]


def _candidates(body: JSON, region: str) -> Tuple[List[Tuple[Endpoint, str]], str]:
    out: List[Tuple[Endpoint, str]] = []
    home = ""
    entries = objs(body, "data")
    # "sjc" is the old name of "global" (a room joined with either is the same
    # room): a list without an "sjc" entry gives the one of "global".
    if region == "sjc" and not any(r.get("id") == region for r in entries):
        region = "global"
    for r in entries:
        if r.get("id") != region:
            continue
        if text(r, "rtcUrl"):
            home = signaling_url(text(r, "rtcUrl"))
        for key, core, statuses in (
            ("edges", False, ("", "available")),
            ("cores", True, ("", "available", "degraded")),
        ):
            for n in objs(r, key):
                if text(n, "rtcUrl") and text(n, "pingUrl") and text(n, "status") in statuses:
                    out.append((Endpoint(signaling_url(text(n, "rtcUrl")), core), text(n, "pingUrl")))
    return out, home


def server_load(header: str, default: float = 0.0) -> float:
    """The load in percent of ``Server-Timing: load;dur=42``."""
    for entry in header.split(","):
        name, *params = [x.strip() for x in entry.split(";")]
        if name.lower() != "load":
            continue
        for p in params:
            if p.startswith("dur="):
                try:
                    return min(100.0, max(0.0, float(p[4:])))
                except ValueError:
                    pass
    return default
