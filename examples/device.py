"""
A device: joins the room with its stream key, publishes a generated test
pattern, and moves or recolours a square in it when commands arrive. A
failsafe recentres the square when commands stop.

    pip install "droidhub[rtc]"
    DEVICE_KEY=dh_sk_... python examples/device.py

Send it data on the "key" topic ({"key": "ArrowUp"}...) and the "command"
topic ("reset", "color"), from a browser, another Python app, or your server
with dh.room(id).data.send().
"""

import asyncio
import json
import os
import signal

from droidhub import DroidHub, FrameSource, VideoFrame

WIDTH, HEIGHT, FPS, SIZE, STEP = 640, 360, 30, 60, 20
COLORS = [(255, 255, 255), (255, 64, 64), (64, 255, 96), (64, 160, 255)]
MOVES = {"ArrowUp": (0, -STEP), "ArrowDown": (0, STEP), "ArrowLeft": (-STEP, 0), "ArrowRight": (STEP, 0)}


def test_pattern() -> bytearray:
    """Eight dim vertical bars."""
    bars = [(96, 96, 96), (96, 96, 0), (0, 96, 96), (0, 96, 0), (96, 0, 96), (96, 0, 0), (0, 0, 96), (16, 16, 16)]
    row = bytearray()
    for x in range(WIDTH):
        row += bytes(bars[x * len(bars) // WIDTH]) + b"\xff"
    return row * HEIGHT


def fill(frame: bytearray, left: int, top: int, color: tuple) -> None:
    pixel = bytes(color) + b"\xff"
    for y in range(top, top + SIZE):
        start = (y * WIDTH + left) * 4
        frame[start : start + SIZE * 4] = pixel * SIZE


async def main() -> None:
    dh = DroidHub(os.environ["DEVICE_KEY"], base_url=os.environ.get("DROIDHUB_URL"))
    # A stream key belongs to one room: ask which.
    me = await dh.whoami()
    if me["kind"] != "stream":
        raise SystemExit("DEVICE_KEY must be a stream key (dh_sk_…).")
    conn = await dh.room(me["roomId"]).connect()
    print(f"Joined room {conn.room_id} as {conn.identity}")

    center = ((WIDTH - SIZE) // 2, (HEIGHT - SIZE) // 2)
    state = {"square": center, "color": 0}

    # Recentre when key presses stop for a second, the sender leaves, or the room is e-stopped.
    failsafe = conn.failsafe(topics=["key"], timeout_ms=1000)

    @failsafe.on("stop")
    def stopped(reason: str) -> None:
        state["square"] = center
        print(f"failsafe: {reason}, square recentred")

    @conn.data.on("key")
    def on_key(message) -> None:
        try:
            key = json.loads(message.text()).get("key")
        except (ValueError, AttributeError):
            return  # a bad message mustn't stop the device
        if key not in MOVES or failsafe.state != "active":
            return
        dx, dy = MOVES[key]
        x, y = state["square"]
        state["square"] = (min(max(x + dx, 0), WIDTH - SIZE), min(max(y + dy, 0), HEIGHT - SIZE))
        print(f"key {key} from {message.from_ or 'unknown'}: square at {state['square']}")

    @conn.data.on("command")
    def on_command(message) -> None:
        command = message.text()
        if command == "reset":
            state["square"] = center
        elif command == "color":
            state["color"] = (state["color"] + 1) % len(COLORS)
        else:
            return
        print(f"command {command} from {message.from_ or 'unknown'}")

    done = asyncio.Event()
    conn.on("disconnected", lambda reason: done.set())
    asyncio.get_running_loop().add_signal_handler(signal.SIGINT, done.set)

    # Raw RGBA frames: the test pattern with the square drawn on top.
    video = await conn.video.publish(FrameSource(WIDTH, HEIGHT))
    pattern = test_pattern()
    while not done.is_set():
        frame = bytearray(pattern)
        fill(frame, *state["square"], COLORS[state["color"]])
        video.push_frame(VideoFrame(WIDTH, HEIGHT, frame))
        await asyncio.sleep(1 / FPS)

    if conn.state != "disconnected":
        await conn.disconnect()
    print("Disconnected")


asyncio.run(main())
