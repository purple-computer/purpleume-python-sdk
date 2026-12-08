"""Which server to connect to."""

from __future__ import annotations

import asyncio
import logging
import re
import statistics
import time
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import httpx

from .._core import _is_loopback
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
    room: str = ""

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
    region, exp, room = claims.get("region"), claims.get("exp"), claims.get("room")
    if not isinstance(region, str) or not _REGION.fullmatch(region):
        raise RTCError("invalid_token", "the connection token carries no region")
    return Claims(region, float(exp) if isinstance(exp, (int, float)) else 0.0, room if isinstance(room, str) else "")


@dataclass(frozen=True)
class Endpoint:
    """A server to connect to: an edge normally, a core when no edge can be
    used, the region's own URL as the last resort. ``id`` and ``pop`` (the
    edge's location) are known for edges only and play no part in equality."""

    url: str
    core: bool = False
    id: str = field(default="", compare=False)
    pop: str = field(default="", compare=False)


def signaling_url(url: str) -> str:
    """A server address in the form that is dialled (wss://host/rtc?v=1).

    Plain ws:// (or http://) is accepted for a loopback host only: the join
    message carries the token. The REST client draws the same line."""
    try:
        u = urlsplit(url)
        host = u.hostname or ""
    except ValueError:
        u, host = urlsplit(""), ""
    scheme = {"http": "ws", "https": "wss", "ws": "ws", "wss": "wss"}.get(u.scheme)
    if not scheme or not u.netloc:
        raise RTCError("invalid_request", "the server URL must start with wss:// or https://")
    if scheme == "ws" and not _is_loopback(host):
        raise RTCError("invalid_request", "the server URL must use wss:// (ws:// is accepted for loopback hosts only)")
    query = dict(parse_qsl(u.query))
    query["v"] = "1"
    return urlunsplit((scheme, u.netloc, u.path if u.path not in ("", "/") else "/rtc", urlencode(query), ""))


def data_url(signaling: str) -> str:
    """The address for messages on the same host."""
    u = urlsplit(signaling)
    path = u.path.rstrip("/")
    return urlunsplit((u.scheme, u.netloc, (path[:-4] if path.endswith("/rtc") else path) + "/data", "v=1", ""))


async def choose_endpoints(
    region: str, url: Optional[str], api_url: str, edges: bool, exclude: str = "", room: str = ""
) -> List[Endpoint]:
    """Where to connect, best first, always ending with the region's URL.
    Whatever goes wrong here ends there too, within the budget. ``room`` (the
    token's room) places the room on one edge of a location (see rank)."""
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
    return rank(measured, room) + [Endpoint(home)]


def rank(measured: List[Tuple[Endpoint, float, float]], room: str = "") -> List[Endpoint]:
    """Edges by location and the room's place in it (rank_edges), overloaded
    ones only when there is nothing else, then cores by round-trip time."""
    edges = [m for m in measured if not m[0].core]
    edges = [m for m in edges if m[2] < _OVERLOADED] or edges
    cores = [m for m in measured if m[0].core]
    cores.sort(key=lambda m: m[1])
    placed = [(m[0].id, m[0].pop, m[1] + m[2] * _LOAD_WEIGHT) for m in edges]
    return [edges[i][0] for i in rank_edges(placed, room)] + [m[0] for m in cores]


# Room placement inside a location.
#
# A location (pop) may hold several edges with the same round-trip time. Left
# to RTT and load, the participants of one room would spread over them and the
# edges would have to relay the room to each other. Instead every client
# orders the edges of one location by the same rendezvous weight of the room
# name, so the participants of a room meet on one edge, and the rooms of a
# location spread over its edges. Every SDK computes the same weight:
# tests/data/edge_placement_vectors.json is a copy of the vectors of sdk/go.

_M32 = 0xFFFFFFFF


def placement_weight(room: str, edge_id: str) -> int:
    """The rendezvous weight of an edge for a room: FNV-1a (32 bits) over the
    UTF-8 bytes of room, a line feed and edge_id, then the MurmurHash3
    finaliser."""
    h = 0x811C9DC5
    for b in room.encode("utf-8") + b"\n" + edge_id.encode("utf-8"):
        h = ((h ^ b) * 0x01000193) & _M32
    h ^= h >> 16
    h = (h * 0x85EBCA6B) & _M32
    h ^= h >> 13
    h = (h * 0xC2B2AE35) & _M32
    h ^= h >> 16
    return h


def rank_edges(edges: Sequence[Tuple[str, str, float]], room: str) -> List[int]:
    """Orders edges that answered, given as (id, pop, score) with the lower
    score better: locations by their best score, and inside a location the
    edges by their weight for room (highest first, then by id), or by score
    when room is empty. An edge without a pop is a location of its own.
    Returns indexes into edges."""
    groups: Dict[object, List[int]] = {}
    for i, (_, pop, _) in enumerate(edges):
        groups.setdefault(pop if pop else (i,), []).append(i)
    ordered = sorted(groups.values(), key=lambda g: min(edges[i][2] for i in g))  # stable
    out: List[int] = []
    for members in ordered:
        if room:
            members.sort(key=lambda i: (-placement_weight(room, edges[i][0]), edges[i][0]))
        else:
            members.sort(key=lambda i: edges[i][2])
        out.extend(members)
    return out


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
                    # An edge's pop is its location; a list without one (an
                    # older server) makes every edge a location of its own.
                    ident, pop = ("", "") if core else (text(n, "id"), text(n, "pop"))
                    out.append((Endpoint(signaling_url(text(n, "rtcUrl")), core, ident, pop), text(n, "pingUrl")))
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
