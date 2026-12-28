"""
A remote desktop host, written only against the SDK: it publishes its
"screen" (a solid red frame) and logs the pointer messages it gets.
    python tests/live/host.py <base_url> <stream_key> <room_id>
A port of sdk-js test/host.mjs.
"""

import asyncio
import signal
import sys

from droidhub import DroidHub, DroidHubError, FrameSource, VideoFrame


async def main() -> None:
    base_url, key, room_id = sys.argv[1:4]
    host = None
    for attempt in range(1, 9):
        try:
            host = await DroidHub(key, base_url=base_url).room(room_id).connect()
            break
        except DroidHubError as error:
            if attempt >= 8 or error.code != "connect_failed":
                raise
    assert host is not None

    width, height = 320, 180
    screen = await host.video.publish(FrameSource(width, height))
    frame = bytes([200, 40, 40, 255]) * (width * height)
    done = asyncio.Event()

    async def pump() -> None:
        while not done.is_set():
            screen.push_frame(VideoFrame(width, height, frame))
            await asyncio.sleep(0.066)

    pumping = asyncio.ensure_future(pump())
    host.data.on("pointer", lambda m: print("POINTER", m.from_, m.text(), flush=True))
    host.on("participant.joined", lambda p: print("JOINED", p.identity, flush=True))

    def disconnected(reason: str) -> None:
        print("HOST DISCONNECTED", reason, flush=True)
        done.set()

    host.on("disconnected", disconnected)
    print("HOST READY", host.identity, ",".join(host.can), flush=True)

    loop = asyncio.get_running_loop()
    loop.add_signal_handler(signal.SIGTERM, done.set)
    await done.wait()
    pumping.cancel()
    if host.state != "disconnected":
        await host.disconnect()
    await asyncio.sleep(0.2)


asyncio.run(main())
