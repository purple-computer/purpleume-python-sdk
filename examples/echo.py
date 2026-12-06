"""An agent that says back what it hears, to try a connection out.

    pip install "purpleume[rtc]"
    PURPLEUME_API_SECRET=pum_sk_...  python examples/echo.py <room>

It echoes one participant at a time, half a second late.
"""

from __future__ import annotations

import asyncio
import os
import sys

from purpleume import AccessToken, rtc

DELAY = 0.5


async def main(room_name: str) -> None:
    tokens = AccessToken(os.environ["PURPLEUME_API_SECRET"])

    async def mint() -> str:
        return tokens.mint(room=room_name, identity="echo", name="Echo")

    voices: asyncio.Queue[rtc.RemoteAudioTrack] = asyncio.Queue()

    def on_event(room: rtc.Room, event: rtc.Event) -> None:
        if isinstance(event, rtc.TrackSubscribed) and isinstance(event.track, rtc.RemoteAudioTrack):
            voices.put_nowait(event.track)
        elif isinstance(event, (rtc.ParticipantJoined, rtc.ParticipantLeft)):
            print(type(event).__name__, event.participant.identity)
        elif isinstance(event, (rtc.Reconnecting, rtc.Reconnected, rtc.Disconnected)):
            print(event)

    async def echo(audio: rtc.AudioSource) -> None:
        while True:
            track = await voices.get()
            await audio.push(bytes(int(DELAY * audio.sample_rate) * 2))
            async for chunk in track.stream(sample_rate=audio.sample_rate):
                await audio.push(chunk.data)

    room = await rtc.connect(
        await mint(),
        subscribe="audio",
        on_event=on_event,
        get_token=mint,
        url=os.environ.get("PURPLEUME_URL"),  # only for a server of your own
    )
    async with room:
        audio = rtc.AudioSource()
        await room.publish(audio)
        echoing = asyncio.create_task(echo(audio))
        try:
            await room.wait_closed()
        finally:
            echoing.cancel()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    try:
        asyncio.run(main(sys.argv[1]))
    except KeyboardInterrupt:
        pass
