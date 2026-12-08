"""Take part in purpleUMe rooms: AI voice agents, transcribers, bridges.

    pip install "purpleume[rtc]"

For asyncio, with Python 3.11 or later. The README has a guide.
"""

from __future__ import annotations

import importlib as _importlib
import sys as _sys

if _sys.version_info < (3, 11):
    raise ImportError("purpleume.rtc needs Python 3.11 or later")

for _name in ("av", "aiortc", "websockets", "httpx"):
    try:
        _importlib.import_module(_name)
    except ModuleNotFoundError as _e:
        raise ImportError(
            "purpleume.rtc needs the package %r, which \"pip install purpleume\" leaves out. "
            'Install everything it needs with: pip install "purpleume[rtc]"' % _name
        ) from _e

from ._agent import AGENT_STATE_TOPIC, TRANSCRIPT_TOPIC, AgentState, send_agent_state, send_transcript
from ._audio import AudioChunk, AudioSource, AudioStream, RemoteAudioTrack
from ._errors import RTCError
from ._room import Room, connect
from ._types import (
    ConnectionStats,
    Disconnected,
    Event,
    Layer,
    LimitExceeded,
    Limits,
    Message,
    MessageSender,
    MessagesStateChanged,
    Moderation,
    ModerationChanged,
    ModerationPause,
    ModerationStatus,
    ModerationStatusChanged,
    Participant,
    ParticipantJoined,
    ParticipantLeft,
    Permissions,
    Publication,
    RateLimited,
    Reconnected,
    Reconnecting,
    ReconnectPolicy,
    SentMessage,
    SubscriptionFailed,
    TrackModerationChanged,
    TrackMuted,
    TrackPaused,
    TrackPublished,
    TrackSubscribed,
    TrackUnpublished,
)
from ._video import RemoteVideoTrack, VideoFrame, VideoStream

__all__ = [
    "connect",
    "Room",
    "ReconnectPolicy",
    "RTCError",
    # who and what is there
    "Participant",
    "Publication",
    "Layer",
    "Limits",
    "Permissions",
    "Moderation",
    "ModerationPause",
    "ModerationStatus",
    "ConnectionStats",
    # media
    "AudioSource",
    "RemoteAudioTrack",
    "AudioStream",
    "AudioChunk",
    "RemoteVideoTrack",
    "VideoStream",
    "VideoFrame",
    # messages
    "Message",
    "MessageSender",
    "SentMessage",
    "send_transcript",
    "send_agent_state",
    "AgentState",
    "TRANSCRIPT_TOPIC",
    "AGENT_STATE_TOPIC",
    # events
    "Event",
    "ParticipantJoined",
    "ParticipantLeft",
    "TrackPublished",
    "TrackUnpublished",
    "TrackSubscribed",
    "SubscriptionFailed",
    "TrackMuted",
    "TrackPaused",
    "ModerationChanged",
    "TrackModerationChanged",
    "ModerationStatusChanged",
    "Reconnecting",
    "Reconnected",
    "MessagesStateChanged",
    "LimitExceeded",
    "RateLimited",
    "Disconnected",
]
