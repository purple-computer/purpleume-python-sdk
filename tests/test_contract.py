"""Contract with the REST API document, api/openapi.yaml.

The SDK has no YAML dependency, so the few facts needed are read from the
text. Skipped when the document is not reachable (tests run from an sdist).
"""

from __future__ import annotations

import re
from typing import Any, Callable, Dict, List
from urllib.parse import parse_qs, urlsplit

import pytest

from purpleume import Client, ErrorCode

from conftest import REPO, SECRET, Stub

SPEC = REPO / "api" / "openapi.yaml"


def _spec() -> str:
    if not SPEC.is_file():
        pytest.skip("api/openapi.yaml not reachable")
    return SPEC.read_text(encoding="utf-8").replace("\r\n", "\n")


def _error_codes(text: str) -> List[str]:
    start = text.index("\n    ErrorCode:\n")
    block = text[start + 1 :]
    marker = "\n      enum:\n"
    rest = block[block.index(marker) + len(marker) :]
    codes: List[str] = []
    for line in rest.split("\n"):
        match = re.match(r"^ {8}- ([a-z_]+)\s*$", line)
        if not match:
            break
        codes.append(match.group(1))
    return codes


def _paged_operations(text: str) -> List[str]:
    paths = text[text.index("\npaths:\n") : text.index("\ncomponents:\n")]
    parts = re.split(r"\n\s+operationId: ", paths)[1:]
    return [part.split("\n", 1)[0].strip() for part in parts if "nextCursor" in part]


# The paged method of the SDK for each paged operation of the API.
PAGED: Dict[str, Callable[[Client, str, int], Any]] = {
    "listRooms": lambda c, cursor, limit: c.rooms.list(cursor=cursor, limit=limit),
    "listParticipants": lambda c, cursor, limit: c.participants.list("standup", cursor=cursor, limit=limit),
    "listWebhookDeliveries": lambda c, cursor, limit: c.webhooks.list_deliveries("wh_1", cursor=cursor, limit=limit),
    "listEvents": lambda c, cursor, limit: c.events.list(cursor=cursor, limit=limit),
    "listModerationIncidents": lambda c, cursor, limit: c.moderation.list_incidents(cursor=cursor, limit=limit),
}


def test_every_error_code_has_a_constant() -> None:
    codes = _error_codes(_spec())
    assert len(codes) > 5, codes
    missing = [c for c in codes if c not in ErrorCode.ALL]
    assert missing == [], "ErrorCode lacks %s" % missing
    for code in codes:
        assert getattr(ErrorCode, code.upper()) == code


def test_every_paginated_operation_has_a_paged_method(stub: Stub) -> None:
    ops = _paged_operations(_spec())
    assert "listParticipants" in ops, ops
    missing = [op for op in ops if op not in PAGED]
    assert missing == [], "no paged SDK method for %s" % missing
    client = Client(SECRET, base_url=stub.url, max_retries=0)
    for op in ops:
        stub.reply(200, {"data": [], "nextCursor": "next"})
        page = PAGED[op](client, "c1", 7)
        assert (page.data, page.next_cursor) == ([], "next"), op
        query = parse_qs(urlsplit(stub.requests[-1].target).query)
        assert (query.get("cursor"), query.get("limit")) == (["c1"], ["7"]), op
