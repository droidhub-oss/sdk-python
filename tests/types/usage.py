"""
Type-checked, never run: the public API as an app uses it. ``pyright`` and
``mypy tests/types`` must pass with no errors. A port of sdk-js test/types.
"""

from __future__ import annotations

import array
from typing import List, Optional

from droidhub import (
    AudioFormat,
    AudioFrame,
    DataMessage,
    DroidHub,
    DroidHubError,
    FrameSource,
    Participant,
    RpcContext,
    VideoFrame,
)
from droidhub.types import Capability, DroidHubWebhookEvent, Room, StreamKey, WhoAmI


async def server() -> None:
    async with DroidHub("dh_api_x") as dh:
        room: Room = await dh.room.create(name="Lab", hls="off", settings={"video": {"codec": "h264"}})
        rooms: List[Room] = await dh.room.list()
        handle = dh.room(room["id"])
        created = await handle.keys.create(can=["video.publish"], identity="cam", expires_in="1h")
        secret: str = created["streamKey"]
        key: StreamKey = created["key"]
        can: List[Capability] = key["can"]
        participant = await handle.participants.get("cam")
        if participant is not None:
            print(participant["identity"], participant["can"])
        await handle.participants.update("cam", can=["video.receive"])
        state = await handle.pause("drill")
        print(state["at"], state["reason"])
        await handle.resume()
        view = await handle.settings.update({"hls": {"keep": True}})
        keep: Optional[bool] = view["settings"].get("hls", {}).get("keep")
        print(keep)
        sent = await handle.data.send("cmd", b"\x01", to=["cam"], reliable=False)
        print(sent["sent"], rooms, secret, can)
        me: WhoAmI = await dh.whoami()
        if me["kind"] == "stream":
            print(me["roomId"])
        async for event in dh.events.iterate(room_id=room["id"], type="stream.live", page_size=50):
            print(event["type"], event["data"])
        async for entry in dh.org.audit.iterate(category="keys"):
            print(entry["action"], entry["actor"]["type"])
        made = await dh.org.keys.create(name="CI", permissions={"rooms": ["read"]}, expires_in="30d", server=True)
        print(made["apiKey"], made["key"]["server"])
        rolled = await dh.org.keys.roll(made["key"]["id"], expire_old_in="1h")
        print(rolled["previous"]["expiresAt"])
        usage = await dh.org.usage(from_="2026-12-01")
        print(usage["from"], usage["total"]["requests"])
        hook = await dh.org.webhooks.create("https://example.com/hook", events=["participant.joined"])
        print(hook["secret"])
        await dh.org.webhooks.update(hook["id"], events=None)


def webhook(body: bytes, signature: Optional[str], secret: str) -> None:
    event: DroidHubWebhookEvent = DroidHub.verify_webhook(body, signature, secret)
    if event["type"] == "participant.joined":
        print(event["data"]["identity"], event["data"]["kind"])
    elif event["type"] == "stream.ended":
        print(event["data"]["hlsPlaybackUrl"])


async def device() -> None:
    dh = DroidHub("dh_sk_x")
    conn = await dh.room("room").connect()
    print(conn.room_id, conn.identity, conn.state, conn.paused, conn.media)
    caps: tuple[Capability, ...] = conn.can
    print(caps)
    video = await conn.video.publish(FrameSource(640, 360), resolution="720p", codec="h264")
    video.push_frame(VideoFrame(640, 360, bytes(640 * 360 * 4)))
    mic = await conn.audio.publish(AudioFormat(48000, 1), quality="speech")
    await mic.push_frame(AudioFrame(48000, 1, array.array("h", [0] * 480)))
    for remote in conn.video.streams():
        async for frame in remote.frames():
            print(remote.from_, frame.width, len(frame.data))
    for sound in conn.audio.streams():
        async for chunk in sound.frames(sample_rate=16000):
            print(chunk.sample_rate, chunk.channels)

    def on_message(message: DataMessage) -> None:
        print(message.topic, message.from_, message.text(), message.json())

    off = conn.data.on("drive", on_message)
    off()

    @conn.on("participant.joined")
    def joined(participant: Participant) -> None:
        print(participant.identity, participant.can, participant.video)

    async def add(payload: dict[str, int], ctx: RpcContext) -> int:
        print(ctx.from_)
        return payload["a"] + payload["b"]

    conn.rpc.handle("add", add)
    total = await conn.rpc.call("other", "add", {"a": 1, "b": 2}, timeout_ms=500)
    print(total)
    failsafe = conn.failsafe(topics=["drive"], timeout_ms=500)
    failsafe.on("stop", lambda reason: print("stop", reason))
    print(failsafe.state, failsafe.reason)
    failsafe.close()
    try:
        await conn.data.send("drive", '{"x":1}')
    except DroidHubError as error:
        print(error.code, error.status, error.retry_after, error.request_id)
    await conn.disconnect()
