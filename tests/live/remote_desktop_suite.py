"""
The SDK end to end, shaped like a remote desktop: the app server makes a room
and mints a stream key for each side, the host publishes its screen, and the
viewer watches it and sends pointer data back. A port of sdk-js test/node.test.mjs.

    DROIDHUB_URL=... DROIDHUB_API_KEY=... python tests/live/remote_desktop_suite.py
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import sys
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, List, Optional

sys.path.insert(0, os.path.dirname(__file__))
from live_check import API_KEY, BASE_URL, check, rejects, summary, wait_for  # noqa: E402

from droidhub import DroidHub, DroidHubError  # noqa: E402

assert BASE_URL and API_KEY


def ts(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def now() -> float:
    return datetime.now(timezone.utc).timestamp()


class Host:
    """tests/live/host.py in its own process. Everything it prints collects in ``out``."""

    def __init__(self, proc: asyncio.subprocess.Process) -> None:
        self.proc = proc
        self.out = ""
        self._reader = asyncio.ensure_future(self._read())

    async def _read(self) -> None:
        assert self.proc.stdout
        while True:
            line = await self.proc.stdout.readline()
            if not line:
                return
            self.out += line.decode(errors="replace")

    @classmethod
    async def start(cls, stream_key: str, room_id: str) -> "Host":
        proc = await asyncio.create_subprocess_exec(
            sys.executable,
            os.path.join(os.path.dirname(__file__), "host.py"),
            BASE_URL or "",
            stream_key,
            room_id,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        host = cls(proc)
        await wait_for("the host to connect", lambda: "HOST READY" in host.out or proc.returncode is not None, 20000)
        return host

    def kill(self) -> None:
        if self.proc.returncode is None:
            self.proc.terminate()


async def main() -> None:
    cleanup: List[Callable[[], Awaitable[Any]]] = []
    host: Optional[Host] = None
    try:
        # ------------------------------------------------- the app server
        dh = DroidHub(API_KEY, base_url=BASE_URL)
        room = await dh.room.create(name="SDK test", hls="off")
        cleanup.append(lambda: dh.room(room["id"]).delete())
        check("dh.room.create", room["id"] and room["name"] == "SDK test" and room["hls"] == "off")
        check("dh.room.list", any(r["id"] == room["id"] for r in await dh.room.list()))
        check("dh.room(id).update", (await dh.room(room["id"]).update(name="SDK test 1"))["name"] == "SDK test 1")

        host_key = await dh.room(room["id"]).keys.create(
            identity="host-laptop", can=["video.publish"], expires_in="30m"
        )
        minutes = (ts(host_key["key"]["expiresAt"] or "") - now()) / 60
        check(
            'keys.create with expires_in "30m"',
            host_key["streamKey"].startswith("dh_sk_") and 28 < minutes <= 31,
            f"{minutes:.1f} min",
        )
        viewer_key = await dh.room(room["id"]).keys.create(can=["video.receive", "data.publish"], label="viewer")
        check("dh.room(id).keys.list", len(await dh.room(room["id"]).keys.list()) == 2)
        grant = await dh.room(room["id"]).grant(identity="inspector", can=["data.publish"])
        check(
            "dh.room(id).grant returns a grant without joining",
            grant["transport"]["kind"] == "livekit" and grant["can"] == ["data.publish"],
        )
        plain = await dh.room(room["id"]).grant(identity="logger")
        check(
            "an API key's connection receives and sends data unless it asks to publish",
            plain["can"] == ["video.receive", "audio.receive", "data.publish"] and plain["video"] is None,
            ",".join(plain["can"]),
        )
        brief = await dh.room(room["id"]).keys.create(can=["video.receive"], expires_in=120)
        brief_grant = await DroidHub(brief["streamKey"], base_url=BASE_URL).room(room["id"]).grant()
        outlives = ts(brief_grant["expiresAt"]) - ts(brief["key"]["expiresAt"] or "")
        check(
            "a grant never outlives its key",
            outlives <= 0 and ts(brief_grant["expiresAt"]) - now() > 60,
            f"{outlives * 1000:.0f} ms past the key",
        )

        # ------------------------------------------------------ the host
        host = await Host.start(host_key["streamKey"], room["id"])
        check(
            "the host connects with its stream key and publishes its screen",
            "HOST READY host-laptop video.publish" in host.out,
            host.out.strip()[-300:],
        )

        # ---------------------------------------------------- the viewer
        chose = await rejects(
            DroidHub(viewer_key["streamKey"], base_url=BASE_URL).room(room["id"]).connect(identity="host-laptop")
        )
        check(
            "a stream key without an identity can't choose one",
            isinstance(chose, DroidHubError) and chose.code == "identity_not_allowed" and chose.status == 403,
            getattr(chose, "code", chose),
        )
        viewer = await DroidHub(viewer_key["streamKey"], base_url=BASE_URL).room(room["id"]).connect()
        viewer_id = viewer.identity
        check(
            "the viewer connects as a made-up guest",
            re.match(r"^guest_", viewer_id) and list(viewer.can) == ["video.receive", "data.publish"],
            viewer_id,
        )
        left: List[str] = []
        viewer.on("participant.left", lambda p: left.append(p.identity))
        ended: List[str] = []
        viewer.video.on("ended", lambda v: ended.append(v.from_))

        loop = asyncio.get_running_loop()
        arrived: asyncio.Future[Any] = loop.create_future()
        existing = viewer.video.streams()
        if existing:
            arrived.set_result(existing[0])
        else:
            viewer.video.on("stream", lambda v: arrived.done() or arrived.set_result(v))
        screen = await arrived
        check("the viewer gets the host's video stream", screen.from_ == "host-laptop" and screen.name == "main")
        first = None
        count = 0
        frames = screen.frames()
        async for frame in frames:
            first = first or frame
            count += 1
            if count >= 10:
                break
        await frames.aclose()
        assert first is not None
        data = bytes(first.data)
        check(
            "frames arrive as RGBA at the host's size",
            first.width == 320 and first.height == 180 and len(data) == 320 * 180 * 4,
            f"{first.width}x{first.height}",
        )
        middle = (90 * 320 + 160) * 4
        pixel = list(data[middle : middle + 3])
        check(
            "and look like the host's screen",
            abs(pixel[0] - 200) < 40 and abs(pixel[1] - 40) < 40 and abs(pixel[2] - 40) < 40,
            ",".join(map(str, pixel)),
        )
        host_info = next((p for p in viewer.participants() if p.identity == "host-laptop"), None)
        check(
            "participants() shows the host and what it may do",
            host_info and host_info.video == "main" and host_info.can == ["video.publish"],
            host_info,
        )

        # Sent before the room has announced the viewer: delivered, maybe without a sender.
        await viewer.data.send(
            "pointer", json.dumps({"x": 0.1, "y": 0.1, "buttons": 0}, separators=(",", ":")), reliable=True
        )
        await wait_for("the early pointer message", lambda: '{"x":0.1,"y":0.1,"buttons":0}' in host.out, 5000)
        check("a newcomer's first message arrives even before it's announced", True)
        # Once the host knows the viewer, every message names its sender.
        await wait_for("the host to see the viewer", lambda: f"JOINED {viewer_id}" in host.out, 10000)
        await viewer.data.send(
            "pointer", json.dumps({"x": 0.5, "y": 0.25, "buttons": 1}, separators=(",", ":")), reliable=False
        )
        await wait_for("the pointer message", lambda: '{"x":0.5,"y":0.25,"buttons":1}' in host.out, 5000)
        check(
            "pointer data reaches the host, from the viewer",
            f'POINTER {viewer_id} {{"x":0.5,"y":0.25,"buttons":1}}' in host.out,
        )

        refused = await rejects(viewer.video.publish({"width": 10, "height": 10}))
        check(
            "the SDK refuses what the connection may not do",
            isinstance(refused, DroidHubError) and refused.code == "insufficient_capability",
            refused,
        )

        # ---------------------------------------------------- revocation
        revoked = await dh.keys.revoke(host_key["key"]["id"])
        check("dh.keys.revoke disconnects the holder", revoked["disconnected"] == 1 and revoked["key"]["revokedAt"])
        await wait_for("the host to be told", lambda: "HOST DISCONNECTED" in host.out, 10000)
        check("the host's connection hears it was disconnected", True)
        await wait_for("the viewer to be told", lambda: "host-laptop" in left and "host-laptop" in ended, 10000)
        check("the viewer sees the host leave and its video end", True)
        again = await rejects(DroidHub(host_key["streamKey"], base_url=BASE_URL).room(room["id"]).connect())
        check("the revoked key can't connect", isinstance(again, DroidHubError) and again.status == 401)
        await viewer.disconnect()

        # -------------------------------------------------------- errors
        bad_key = None
        try:
            DroidHub("nope")
        except DroidHubError as error:
            bad_key = error
        check("a malformed key is refused up front", bad_key is not None and bad_key.code == "invalid_key")
        missing = await rejects(dh.room("no-such-room").get())
        check(
            "API errors come back typed",
            isinstance(missing, DroidHubError) and missing.status == 404 and missing.code == "not_found",
        )
        other = await dh.room.create(name="SDK test elsewhere", hls="off")
        cleanup.append(lambda: dh.room(other["id"]).delete())
        wrong = await rejects(DroidHub(viewer_key["streamKey"], base_url=BASE_URL).room(other["id"]).connect())
        check(
            "a stream key can't open another room",
            isinstance(wrong, DroidHubError) and wrong.code == "wrong_room" and wrong.status == 403,
        )

        # ----------------------------------------------------------- org
        check("dh.org.get", (await dh.org.get())["id"])
        made = await dh.org.keys.create(name="SDK test", permissions={"rooms": ["read"]})
        cleanup.append(lambda: dh.org.keys.delete(made["key"]["id"]))
        check(
            "dh.org.keys.create",
            made["apiKey"].startswith("dh_api_") and (made["key"]["permissions"] or {})["rooms"][0] == "read",
        )
        narrow = DroidHub(made["apiKey"], base_url=BASE_URL)
        listed = await narrow.room.list()
        too_far = await rejects(narrow.room.create(name="x"))
        check(
            "the new key works within its scope",
            any(r["id"] == room["id"] for r in listed)
            and isinstance(too_far, DroidHubError)
            and too_far.code == "insufficient_scope",
        )
        await dh.org.keys.delete(made["key"]["id"])
        gone = await rejects(narrow.room.list())
        check("dh.org.keys.delete", isinstance(gone, DroidHubError) and gone.status == 401)
        check("dh.org.members.list", any(m["role"] == "owner" for m in await dh.org.members.list()))
        hook = await dh.org.webhooks.create("https://example.com/droidhub-sdk-test")
        cleanup.append(lambda: dh.org.webhooks.delete(hook["id"]))
        check(
            "dh.org.webhooks.create returns the secret once",
            hook["secret"].startswith("whsec_") and not any("secret" in h for h in await dh.org.webhooks.list()),
        )
        await dh.org.webhooks.delete(hook["id"])

        # ------------------------------------------------------ webhooks
        body = json.dumps(
            {
                "id": "evt_1",
                "type": "camera.connected",
                "createdAt": datetime.now(timezone.utc).isoformat(),
                "data": {"streamId": room["id"]},
            }
        )
        signature = hmac.new(hook["secret"].encode(), body.encode(), hashlib.sha256).hexdigest()
        event = DroidHub.verify_webhook(body, signature, hook["secret"])
        check("DroidHub.verify_webhook accepts a real signature", event["type"] == "camera.connected")
        try:
            DroidHub.verify_webhook(body.replace("evt_1", "evt_2"), signature, hook["secret"])
            tampered: Any = None
        except DroidHubError as error:
            tampered = error
        check("and refuses a tampered body", tampered is not None and tampered.code == "invalid_signature")

        await dh.room(room["id"]).delete()
        deleted = await rejects(dh.room(room["id"]).get())
        check("dh.room(id).delete", isinstance(deleted, DroidHubError) and deleted.status == 404)
    except Exception as error:  # noqa: BLE001
        import traceback

        check("run completed", False, "".join(traceback.format_exception(error))[-800:])
    finally:
        if host:
            host.kill()
        for undo in reversed(cleanup):
            try:
                await undo()
            except Exception:  # noqa: BLE001
                pass
    await asyncio.sleep(0.3)


asyncio.run(main())
sys.exit(1 if summary() else 0)
