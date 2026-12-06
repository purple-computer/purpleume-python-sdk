"""Two kinds of messages that voice agents send. The README has their form."""

from __future__ import annotations

import json
from typing import Dict, Literal, Optional, Sequence

from ._errors import RTCError
from ._room import Room
from ._types import SentMessage

TRANSCRIPT_TOPIC = "transcript"
AGENT_STATE_TOPIC = "agent.state"

AgentState = Literal["listening", "thinking", "speaking"]


async def send_transcript(
    room: Room,
    text: str,
    *,
    segment: str,
    final: bool,
    speaker: Optional[str] = None,
    language: Optional[str] = None,
    to: Optional[Sequence[str]] = None,
) -> SentMessage:
    """Sends what somebody has said on the topic ``transcript``.

    ``segment`` names the utterance: text with the same one replaces what was
    sent before, until it is ``final``. ``speaker`` is the identity of who
    spoke; without it that is the sender. ``language`` is a BCP 47 tag (``ja``).
    """
    if not segment:
        raise RTCError("invalid_request", "a transcript needs a segment")
    body: Dict[str, object] = {"segment": segment, "text": text, "final": final}
    if speaker is not None:
        body["speaker"] = speaker
    if language is not None:
        body["language"] = language
    return await room.send_message(_dump(body), topic=TRANSCRIPT_TOPIC, to=to)


async def send_agent_state(room: Room, state: AgentState, *, to: Optional[Sequence[str]] = None) -> SentMessage:
    """Tells what the agent is doing on the topic ``agent.state``."""
    if state not in ("listening", "thinking", "speaking"):
        raise RTCError("invalid_request", "unknown agent state %r" % (state,))
    return await room.send_message(_dump({"state": state}), topic=AGENT_STATE_TOPIC, to=to)


def _dump(body: Dict[str, object]) -> str:
    return json.dumps(body, ensure_ascii=False, separators=(",", ":"))
