"""Listens to everybody in a room and sends what they say as messages.

    pip install "purpleume[rtc]"
    PURPLEUME_API_SECRET=pum_sk_...  python examples/transcribe.py <room>

This is the frame of a transcriber. Put your speech recognition into
``recognise``; until then the transcripts only say how long somebody spoke.
Speech is told from silence by its loudness, which is enough to try it out.
"""

from __future__ import annotations

import array
import asyncio
import itertools
import math
import os
import sys
from typing import Set

from purpleume import AccessToken, Grants, rtc

RATE = 16000
LOUD = 500.0  # of 32767
PAUSE = 0.7  # seconds of silence that end an utterance
LONGEST = 30.0  # seconds


def recognise(pcm: bytes) -> str:
    """16-bit mono PCM at 16 kHz -> text. Runs on a thread."""
    return "(%.1f seconds of speech)" % (len(pcm) / 2 / RATE)


def loudness(pcm: bytes) -> float:
    samples = array.array("h", pcm)
    return math.sqrt(sum(x * x for x in samples) / max(1, len(samples)))


async def transcribe(room: rtc.Room, track: rtc.RemoteAudioTrack) -> None:
    who = track.participant.identity
    speech = bytearray()
    quiet = 0.0

    async def say() -> None:
        if not speech:
            return
        pcm = bytes(speech)
        speech.clear()
        text = await asyncio.to_thread(recognise, pcm)
        print("%s: %s" % (who, text))
        try:
            await rtc.send_transcript(room, text, segment="%s-%d" % (who, next(numbers)), final=True, speaker=who)
        except rtc.RTCError as e:
            print("not sent:", e.code)

    stream = track.stream(sample_rate=RATE)
    while True:
        try:
            chunk = await asyncio.wait_for(anext(stream), PAUSE)
        except asyncio.TimeoutError:  # nothing arrives from somebody who is muted
            await say()
            continue
        except StopAsyncIteration:
            break
        if loudness(chunk.data) >= LOUD:
            quiet = 0.0
        else:
            quiet += chunk.duration
        if speech or not quiet:
            speech += chunk.data
        if quiet >= PAUSE or len(speech) >= LONGEST * RATE * 2:
            await say()
    await say()


numbers = itertools.count(1)


async def main(room_name: str) -> None:
    tokens = AccessToken(os.environ["PURPLEUME_API_SECRET"])

    async def mint() -> str:
        return tokens.mint(room=room_name, identity="transcriber", grants=Grants(publish=False))

    tasks: Set[asyncio.Task[None]] = set()

    def on_event(room: rtc.Room, event: rtc.Event) -> None:
        if isinstance(event, rtc.TrackSubscribed) and isinstance(event.track, rtc.RemoteAudioTrack):
            task = asyncio.create_task(transcribe(room, event.track))
            tasks.add(task)
            task.add_done_callback(tasks.discard)

    room = await rtc.connect(
        await mint(),
        subscribe="audio",
        messages=True,
        on_event=on_event,
        get_token=mint,
        url=os.environ.get("PURPLEUME_URL"),  # only for a server of your own
    )
    async with room:
        await room.wait_closed()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    try:
        asyncio.run(main(sys.argv[1]))
    except KeyboardInterrupt:
        pass
