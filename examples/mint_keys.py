"""
A server: makes a room and mints a stream key for a device and one for a
viewer. Hand each key to the app that connects; the API key stays here.

    pip install droidhub
    DROIDHUB_API_KEY=dh_api_... python examples/mint_keys.py
"""

import asyncio
import os

from droidhub import DroidHub


async def main() -> None:
    async with DroidHub(os.environ["DROIDHUB_API_KEY"], base_url=os.environ.get("DROIDHUB_URL")) as dh:
        room = await dh.room.create(name="Device demo")
        handle = dh.room(room["id"])
        device = await handle.keys.create(
            identity="device", can=["video.publish", "data.publish"], label="device", expires_in="1d"
        )
        viewer = await handle.keys.create(can=["video.receive", "data.publish"], label="viewer", expires_in="1d")
        print(f"Room      {room['id']}")
        print(f"Device    DEVICE_KEY={device['streamKey']}")
        print(f"Viewer    {viewer['streamKey']}")
        print(f"Revoke    await dh.keys.revoke({device['key']['id']!r})")


asyncio.run(main())
