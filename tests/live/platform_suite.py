"""
What a server can do to a room it doesn't sit in, and what connections hear
about it: who's connected, changing what they may do, sending data from the
server, pausing, RPC between connections, audio, sessions, and the org
(keys, invitations, members, webhooks), media settings, the event log and
webhook deliveries. Needs an API key with every scope. A port of sdk-js
test/platform.test.mjs.

    DROIDHUB_URL=... DROIDHUB_API_KEY=... python tests/live/platform_suite.py
"""

from __future__ import annotations

import array
import asyncio
import json
import math
import os
import sys
import time
from datetime import datetime
from typing import Any, Awaitable, Callable, Dict, List, Optional

import httpx

sys.path.insert(0, os.path.dirname(__file__))
from live_check import API_KEY, BASE_URL, check, first_event, race, rejects, summary, wait_for  # noqa: E402

from droidhub import AudioFormat, AudioFrame, DroidHub, DroidHubError, FrameSource, VideoFrame  # noqa: E402

assert BASE_URL and API_KEY
dh = DroidHub(API_KEY, base_url=BASE_URL)
cleanup: List[Callable[[], Awaitable[Any]]] = []
opened: List[Any] = []


def ts(value: str) -> float:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


async def join(key: str, room_id: str, **options: Any) -> Any:
    """Join, retrying a join that never finishes connecting (same-machine ICE stalls on macOS)."""
    attempt = 1
    while True:
        try:
            conn = await DroidHub(key, base_url=BASE_URL).room(room_id).connect(**options)
            opened.append(conn)
            return conn
        except DroidHubError as error:
            if attempt >= 8 or error.code != "connect_failed":
                raise
            attempt += 1


def collect(conn: Any, topic: str) -> List[Dict[str, Any]]:
    """Every message on a topic, as text, with its sender."""
    got: List[Dict[str, Any]] = []
    conn.data.on(topic, lambda m: got.append({"from": m.from_, "text": m.text()}))
    return got


def play_tone(mic: Any) -> Callable[[], Awaitable[None]]:
    """A 440 Hz tone, 10 ms frames at 48 kHz mono, pushed at real time until stopped."""
    state = {"playing": True}

    async def run() -> None:
        t = 0
        while state["playing"]:
            samples = array.array(
                "h", (round(8000 * math.sin(2 * math.pi * 440 * (t + i) / 48000)) for i in range(480))
            )
            t += 480
            try:
                await mic.push_frame(AudioFrame(48000, 1, samples))
            except Exception:  # noqa: BLE001
                state["playing"] = False

    task = asyncio.ensure_future(run())

    async def stop() -> None:
        state["playing"] = False
        await task

    return stop


async def loudness(sound: Any, ms: float = 1500) -> Dict[str, Any]:
    """The loudest RMS level in about ``ms`` of received sound."""
    loudest = 0.0
    first = None
    until = time.monotonic() + ms / 1000
    frames = sound.frames()
    async for frame in frames:
        first = first or frame
        samples = memoryview(frame.samples).cast("B").cast("h")
        total = sum(v * v for v in samples)
        loudest = max(loudest, math.sqrt(total / max(1, len(samples))))
        if time.monotonic() > until:
            break
    await frames.aclose()
    return {"loudest": loudest, "first": first}


def first_of(conn: Any, kind: str, sender: Optional[str] = None) -> "asyncio.Future[Any]":
    future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()

    def pick(stream: Any) -> None:
        if (not sender or stream.from_ == sender) and not future.done():
            future.set_result(stream)

    namespace = getattr(conn, kind)
    for stream in namespace.streams():
        pick(stream)
    namespace.on("stream", pick)
    return future


def push_frames(video: Any, width: int = 160, height: int = 90) -> Callable[[], None]:
    """RGBA frames of one colour, pushed until stopped."""
    data = bytes([255]) * (width * height * 4)
    state = {"on": True}

    async def run() -> None:
        while state["on"]:
            try:
                video.push_frame(VideoFrame(width, height, data))
            except Exception:  # noqa: BLE001
                return
            await asyncio.sleep(0.05)

    asyncio.ensure_future(run())

    def stop() -> None:
        state["on"] = False

    return stop


async def main() -> None:
    try:
        room = await dh.room.create(name="SDK platform test", hls="off")
        cleanup.append(lambda: dh.room(room["id"]).delete())
        handle = dh.room(room["id"])

        # --------------------------------------------------------- whoami
        me = await dh.whoami()
        check(
            "dh.whoami() for an API key",
            me["kind"] == "api" and "rooms:write" in me["scopes"] and me["orgId"],
            " ".join(me.get("scopes", [])),
        )
        bob_key = await handle.keys.create(identity="bob", can=["video.receive", "data.publish"], label="bob")
        as_bob = await DroidHub(bob_key["streamKey"], base_url=BASE_URL).whoami()
        check(
            "dh.whoami() for a stream key",
            as_bob["kind"] == "stream"
            and as_bob["roomId"] == room["id"]
            and as_bob["identity"] == "bob"
            and as_bob["keyId"] == bob_key["key"]["id"],
        )
        check("dh.keys.get", (await dh.keys.get(bob_key["key"]["id"]))["label"] == "bob")
        check("a new room isn't paused", (await handle.get())["paused"] is None)

        # ----------------------------------------------- who's connected
        alice = await join(API_KEY, room["id"], identity="alice", name="Alice")
        bob = await join(bob_key["streamKey"], room["id"])
        listed = await handle.participants.list()
        check(
            "participants.list",
            sorted(p["identity"] for p in listed) == ["alice", "bob"],
            ",".join(p["identity"] for p in listed),
        )
        bob_info = await handle.participants.get("bob")
        check(
            "participants.get",
            bob_info
            and bob_info["keyId"] == bob_key["key"]["id"]
            and bob_info["can"] == ["video.receive", "data.publish"]
            and bob_info["video"] is None,
        )
        check("participants.get for nobody is None", (await handle.participants.get("nobody")) is None)
        via_key = await DroidHub(bob_key["streamKey"], base_url=BASE_URL).room(room["id"]).participants.list()
        check("a room's stream key sees who's connected", len(via_key) == 2)

        # ------------------------------------- changing what a connection may do
        await wait_for("alice to see bob", lambda: any(p.identity == "bob" for p in alice.participants()), 10000)
        bob_can: List[str] = []
        bob.on("capabilities", lambda can: bob_can.append(",".join(can)))
        alice_sees: List[str] = []
        alice.on("participant.updated", lambda p: alice_sees.append(f"{p.identity}:{','.join(p.can)}"))
        muted = await handle.participants.update("bob", can=["video.receive"])
        check("participants.update takes data.publish away", muted["can"] == ["video.receive"])
        await wait_for("bob to hear it", lambda: "video.receive" in bob_can)
        check('the connection hears it ("capabilities") and its can follows', list(bob.can) == ["video.receive"])
        refused = await rejects(bob.data.send("chat", "hi"))
        check(
            "and the SDK stops it sending",
            isinstance(refused, DroidHubError) and refused.code == "insufficient_capability",
        )
        await wait_for("alice to hear it", lambda: "bob:video.receive" in alice_sees)
        check('others hear it too ("participant.updated")', True)
        await handle.participants.update("bob", can=["video.receive", "data.publish"])
        await wait_for("bob to get data back", lambda: "data.publish" in bob.can)
        chat = collect(alice, "chat")
        await bob.data.send("chat", "back")
        await wait_for("bob's message", lambda: any(m["text"] == "back" for m in chat))
        check("given back, it sends again", next(m for m in chat if m["text"] == "back")["from"] == "bob")
        fixed = await rejects(handle.participants.update("bob", can=["video.publish", "video.receive"]))
        check(
            "video.publish can't change on a live connection",
            isinstance(fixed, DroidHubError) and fixed.code == "publish_fixed" and fixed.status == 409,
        )
        nobody = await rejects(handle.participants.update("nobody", can=["video.receive"]))
        check(
            "updating nobody is a 404",
            isinstance(nobody, DroidHubError) and nobody.code == "not_connected" and nobody.status == 404,
        )

        # ------------------------------------------- data from the server
        alice_cmd = collect(alice, "cmd")
        bob_cmd = collect(bob, "cmd")
        sent = await handle.data.send("cmd", "to everyone")
        await wait_for("the server's message", lambda: alice_cmd and bob_cmd)
        check(
            "room.data.send reaches everyone, from nobody",
            sent["sent"] and alice_cmd[0]["text"] == "to everyone" and alice_cmd[0]["from"] is None,
        )
        await handle.data.send("cmd", bytes([1, 2, 3]), to=["bob"])
        await wait_for("bob's bytes", lambda: len(bob_cmd) == 2)
        await asyncio.sleep(0.3)
        check("bytes, to one identity only", bob_cmd[1]["text"] == "\u0001\u0002\u0003" and len(alice_cmd) == 1)

        # -------------------------------------------------------- RPC
        alice.rpc.handle("add", lambda p, _ctx: p["a"] + p["b"])

        def fail(_p: Any, _ctx: Any) -> Any:
            raise DroidHubError("no_luck", "Nothing to see here.")

        alice.rpc.handle("fail", fail)
        everything: List[str] = []
        alice.data.on("*", lambda m: everything.append(m.topic))
        check("rpc.call gets the answer", (await bob.rpc.call("alice", "add", {"a": 2, "b": 3})) == 5)
        failed = await rejects(bob.rpc.call("alice", "fail"))
        check(
            "a handler's error reaches the caller",
            isinstance(failed, DroidHubError) and failed.code == "no_luck" and failed.message == "Nothing to see here.",
        )
        unknown = await rejects(bob.rpc.call("alice", "nope"))
        check(
            "an unknown method is refused", isinstance(unknown, DroidHubError) and unknown.code == "rpc_unknown_method"
        )
        silent = await rejects(bob.rpc.call("nobody", "add", {}, timeout_ms=500))
        check("a call nobody answers times out", isinstance(silent, DroidHubError) and silent.code == "rpc_timeout")
        check('RPC traffic stays out of "*"', "dh.rpc" not in everything)

        # ------------------------------------------------------- pausing
        bob_pause: List[Any] = []
        bob.on("paused", bob_pause.append)
        paused = await handle.pause("test pause")
        check(
            "room.pause pauses it",
            paused["reason"] == "test pause" and ((await handle.get())["paused"] or {}).get("reason") == "test pause",
        )
        await wait_for("bob to hear the pause", lambda: len(bob_pause) == 1)
        check(
            'connections hear it ("paused") and see it',
            (bob.paused or {}).get("reason") == "test pause" and bob_pause[0]["reason"] == "test pause",
        )
        held = await rejects(bob.data.send("chat", "during"))
        check("nobody can send meanwhile", isinstance(held, DroidHubError) and held.code == "room_paused")
        server_held = await rejects(handle.data.send("cmd", "during"))
        check(
            "not even the server",
            isinstance(server_held, DroidHubError) and server_held.code == "room_paused" and server_held.status == 409,
        )
        rooms = await dh.room.list()
        check(
            "rooms list shows it",
            (next(r for r in rooms if r["id"] == room["id"])["paused"] or {}).get("reason") == "test pause",
        )
        await handle.resume()
        await wait_for("bob to hear it's over", lambda: len(bob_pause) == 2)
        check("room.resume resumes it, and connections hear that", bob.paused is None and bob_pause[1] is None)
        after = collect(alice, "after")

        await bob.data.send("after", "ok")
        await wait_for("data after the pause", lambda: after)
        check("data flows again at once", after[0]["from"] == "bob")

        # ------------------------------ video.receive granted mid-connection
        cam = await join(API_KEY, room["id"], identity="cam", can=["video.publish"])
        video = await cam.video.publish(FrameSource(160, 90))
        stop_frames = push_frames(video)

        async def stop_frames_async() -> None:
            stop_frames()

        cleanup.append(stop_frames_async)
        carol = await join(API_KEY, room["id"], identity="carol", can=["audio.receive", "data.publish"])
        await asyncio.sleep(1.5)
        check("a connection without video.receive gets no video", len(carol.video.streams()) == 0)
        carol_stream = first_event(lambda fn: carol.video.on("stream", fn))
        await handle.participants.update("carol", can=["video.receive", "data.publish"])
        got = await race(carol_stream, 10000)
        check(
            "granted video.receive, it starts getting video",
            got is not None and got.from_ == "cam",
            getattr(got, "from_", None),
        )
        if got is not None:
            frames = got.frames()
            first = await race(frames.__anext__(), 10000)
            await frames.aclose()
            check("frames and all", first is not None and first.width == 160)

        # ------------------------------------------------------- data alone
        dan = await join(API_KEY, room["id"], identity="dan", can=["data.publish"])
        dan_info = await handle.participants.get("dan")
        check("a connection for data alone has no media", dan_info is not None and dan_info["media"] is False)
        given = await rejects(handle.participants.update("dan", can=["video.receive"]))
        check("and can't be given any", isinstance(given, DroidHubError) and given.code == "media_fixed")
        await handle.participants.update("dan", can=[])
        await wait_for("dan to only listen", lambda: dan.can == ())
        to_dan = collect(dan, "cmd")
        await handle.data.send("cmd", "still listening?", to=["dan"])
        await wait_for("dan's message", lambda: to_dan)
        check("with can=[] it only listens", True)

        # ------------------------------------------------------------ audio
        speaker_key = await handle.keys.create(identity="speaker", can=["audio.publish"])
        speaker = await join(speaker_key["streamKey"], room["id"])
        listener = await join(API_KEY, room["id"], identity="listener", can=["audio.receive"])
        watcher = await join(API_KEY, room["id"], identity="watcher", can=["video.receive"])
        heard = first_of(listener, "audio", "speaker")
        mic = await speaker.audio.publish(AudioFormat(48000, 1))
        stop_tone = play_tone(mic)
        cleanup.append(stop_tone)
        sound = await race(heard, 10000)
        check(
            "audio.publish in Python, heard by an audio.receive connection",
            sound is not None and sound.from_ == "speaker",
            getattr(sound, "from_", None),
        )
        level = await loudness(sound) if sound is not None else {"loudest": 0, "first": None}
        f = level["first"]
        check(
            "as 16-bit PCM at 48 kHz",
            f is not None
            and f.sample_rate == 48000
            and f.channels == 1
            and memoryview(f.samples).cast("B").cast("h").itemsize == 2,
        )
        check("and it's the tone, not silence", level["loudest"] > 2000, f"RMS {round(level['loudest'])}")
        check(
            "a video-only connection takes no audio",
            len(watcher.audio.streams()) == 0 and len(watcher.video.streams()) == 1,
        )
        check(
            "the API shows who may publish audio",
            ((await handle.participants.get("speaker")) or {}).get("can") == ["audio.publish"],
        )
        wrong_format = await rejects(mic.push_frame(AudioFrame(16000, 1, array.array("h", [0] * 160))))
        check(
            "frames must match the published format",
            isinstance(wrong_format, DroidHubError) and wrong_format.code == "invalid_request",
        )
        await mic.mute()
        check("mute() and muted", mic.muted is True)
        await mic.unmute()

        # Receiving follows capabilities, per kind.
        listener_ended = first_event(lambda fn: listener.audio.on("ended", fn))
        await handle.participants.update("listener", can=["video.receive"])
        gone = await race(listener_ended, 8000)
        check("taking audio.receive away ends the sound", gone is not None and gone.from_ == "speaker")
        check("and its video arrives instead", (await race(first_of(listener, "video"), 8000)) is not None)
        heard_again = first_of(listener, "audio", "speaker")
        await handle.participants.update("listener", can=["video.receive", "audio.receive"])
        back_sound = await race(heard_again, 8000)
        check("given back, the sound comes back", back_sound is not None and back_sound.from_ == "speaker")

        # Muting someone from the server.
        speaker_ended = first_event(lambda fn: listener.audio.on("ended", fn))
        await handle.participants.update("speaker", can=["data.publish"])
        silenced = await race(speaker_ended, 8000)
        check("taking audio.publish away mutes them for everyone", silenced is not None and silenced.from_ == "speaker")
        await stop_tone()
        refused_mic = await rejects(speaker.audio.publish(AudioFormat(48000, 1)))
        check(
            "and they can't publish again",
            isinstance(refused_mic, DroidHubError) and refused_mic.code == "insufficient_capability",
        )
        await handle.participants.update("speaker", can=["audio.publish"])
        back = first_of(listener, "audio", "speaker")
        await wait_for("speaker's audio.publish back", lambda: "audio.publish" in speaker.can, 8000)
        mic2 = await speaker.audio.publish(AudioFormat(48000, 1))
        stop_tone2 = play_tone(mic2)
        cleanup.append(stop_tone2)
        returned = await race(back, 10000)
        check("given back, they publish again", returned is not None and returned.from_ == "speaker")
        await stop_tone2()
        await mic2.stop()

        # ------------------------------------------------------ sessions
        async def some_sessions() -> Any:
            found = await handle.sessions()
            return found or None

        sessions = await wait_for("a session", some_sessions)
        check(
            "room.sessions shows the live period a video stream opened",
            sessions[0]["startedAt"] and sessions[0]["endedAt"] is None,
        )
        check("and the room is live", (await handle.get())["status"] == "live")
        stop_frames()

        # --------------------------------------------------- removing someone
        bob_gone = first_event(lambda fn: bob.on("disconnected", fn))
        await handle.participants.remove("bob")
        t_remove = time.monotonic()
        reason = await race(bob_gone, 5000)
        check(
            "participants.remove disconnects them",
            bob.state == "disconnected" and reason == "removed",
            f"{bob.state}, {reason!r}, {time.monotonic() - t_remove:.1f} s",
        )
        check(
            "and they're gone from the list", not any(p["identity"] == "bob" for p in await handle.participants.list())
        )
        remove_again = await rejects(handle.participants.remove("bob"))
        check(
            "removing someone who isn't there is a 404",
            isinstance(remove_again, DroidHubError) and remove_again.code == "not_connected",
        )

        # ------------------------------------------------------------ org
        org = await dh.org.get()
        renamed = await dh.org.update(name=f"{org['name']} (renamed)")
        check("dh.org.update", renamed["name"] == f"{org['name']} (renamed)")
        await dh.org.update(name=org["name"])
        bad_slug = await rejects(dh.org.update(slug="Not A Slug"))
        check("a bad slug is refused", isinstance(bad_slug, DroidHubError) and bad_slug.code == "invalid_request")

        monthly = await dh.org.keys.create(name="SDK expiring", permissions={"rooms": ["read"]}, expires_in="30d")
        cleanup.append(lambda: dh.org.keys.delete(monthly["key"]["id"]))
        days = (ts(monthly["key"]["expiresAt"] or "") - time.time()) / 86400
        check('org.keys.create with expires_in "30d"', 29.9 < days <= 30.01, f"{days:.2f}")
        check("org.keys.get", (await dh.org.keys.get(monthly["key"]["id"]))["name"] == "SDK expiring")
        too_short = await rejects(dh.org.keys.create(name="x", permissions={"rooms": ["read"]}, expires_in="1h"))
        check(
            "an API key lasts at least a day",
            isinstance(too_short, DroidHubError) and too_short.code == "invalid_request",
        )
        check("a new API key isn't a server key", monthly["key"]["server"] is False)
        backend = await dh.org.keys.create(name="SDK server", permissions={"rooms": ["read"]}, server=True)
        cleanup.append(lambda: dh.org.keys.delete(backend["key"]["id"]))
        check("org.keys.create with server=True", backend["key"]["server"] is True)
        check(
            "whoami says it's a server key",
            (await DroidHub(backend["apiKey"], base_url=BASE_URL).whoami())["server"] is True,
        )  # type: ignore[typeddict-item]
        check(
            "org.keys.update unticks it",
            (await dh.org.keys.update(backend["key"]["id"], server=False))["server"] is False,
        )

        email = f"sdk-test-{int(time.time() * 1000)}@example.com"
        invited = await dh.org.invitations.create(email=email, role="admin")
        cleanup.append(lambda: dh.org.invitations.cancel(invited["invitation"]["id"]))
        check(
            "org.invitations.create",
            invited["invitation"]["email"] == email
            and invited["invitation"]["role"] == "admin"
            and f"/invite/{invited['invitation']['id']}" in invited["acceptUrl"],
        )
        check(
            "org.invitations.list", any(i["id"] == invited["invitation"]["id"] for i in await dh.org.invitations.list())
        )
        twice = await rejects(dh.org.invitations.create(email=email))
        check(
            "one invitation per email at a time", isinstance(twice, DroidHubError) and twice.code == "already_invited"
        )
        await dh.org.invitations.cancel(invited["invitation"]["id"])
        check(
            "org.invitations.cancel",
            not any(i["id"] == invited["invitation"]["id"] for i in await dh.org.invitations.list()),
        )

        owner = next(m for m in await dh.org.members.list() if m["role"] == "owner")
        owner_safe = await rejects(dh.org.members.update(owner["userId"], role="member"))
        check(
            "owners can't be changed through the API",
            isinstance(owner_safe, DroidHubError) and owner_safe.code == "owner_protected",
        )
        narrow = await dh.org.keys.create(name="SDK narrow", permissions={"org": ["read", "write"]})
        cleanup.append(lambda: dh.org.keys.delete(narrow["key"]["id"]))
        too_narrow = await rejects(DroidHub(narrow["apiKey"], base_url=BASE_URL).org.invitations.create(email=email))
        check(
            "inviting takes a key with every scope",
            isinstance(too_narrow, DroidHubError) and too_narrow.code == "insufficient_scope",
        )

        hook = await dh.org.webhooks.create("https://example.com/droidhub-sdk-test")
        cleanup.append(lambda: dh.org.webhooks.delete(hook["id"]))
        paused = await dh.org.webhooks.update(hook["id"], enabled=False)
        hooks = await dh.org.webhooks.list()
        check(
            "org.webhooks.update pauses an endpoint",
            paused["enabled"] is False and next(h for h in hooks if h["id"] == hook["id"])["enabled"] is False,
        )
        tested = await dh.org.webhooks.test(hook["id"])
        check(
            "org.webhooks.test reports how it answered",
            isinstance(tested["ok"], bool) and (isinstance(tested["status"], int) or isinstance(tested["error"], str)),
            json.dumps(tested),
        )

        # -------------------------------------------------- media settings
        org_before = await dh.org.settings.get()

        async def put_org_back() -> None:
            await dh.org.settings.update(
                {
                    "video": {"codec": org_before["overrides"].get("video", {}).get("codec")},
                    "newRooms": {"hls": org_before["overrides"].get("newRooms", {}).get("hls")},
                }
            )

        cleanup.append(put_org_back)
        check(
            "org.settings.get returns the effective settings and the overrides",
            isinstance(org_before["settings"]["video"]["resolution"], str)
            and isinstance(org_before["overrides"], dict),
        )
        org_after = await dh.org.settings.update({"video": {"codec": "h264"}, "newRooms": {"hls": "off"}})
        check(
            "org.settings.update sets fields",
            org_after["settings"]["video"]["codec"] == "h264"
            and org_after["overrides"].get("video", {}).get("codec") == "h264"
            and org_after["settings"]["newRooms"]["hls"] == "off",
        )

        studio = await dh.room.create(
            name="SDK settings test",
            settings={"video": {"resolution": "1080p", "framerate": 15}, "audio": {"quality": "music"}},
        )
        cleanup.append(lambda: dh.room(studio["id"]).delete())
        check(
            "room.create with settings",
            (await dh.room(studio["id"]).settings.get())["overrides"].get("video", {}).get("resolution") == "1080p",
        )
        check("a new room takes the organisation's newRooms.hls", studio["hls"] == "off")
        studio_settings = await dh.room(studio["id"]).settings.get()
        check(
            "a room inherits what it doesn't set",
            studio_settings["settings"]["video"]["codec"] == "h264"
            and "codec" not in studio_settings["overrides"].get("video", {}),
        )
        studio_grant = await dh.room(studio["id"]).grant(identity="settings-probe", can=["video.publish"])
        gm = studio_grant.get("media")
        check(
            "the grant carries the room's media as numbers",
            gm is not None
            and gm["video"]["width"] == 1920
            and gm["video"]["height"] == 1080
            and gm["video"]["framerate"] == 15
            and gm["video"]["codec"] == "h264"
            and isinstance(gm["video"]["maxBitrateKbps"], int)
            and gm["audio"]["maxBitrateKbps"] == 48,
            json.dumps(gm),
        )
        inherited = await dh.room(studio["id"]).settings.update({"video": {"framerate": None}})
        check(
            "None inherits again",
            inherited["settings"]["video"]["framerate"] == org_after["settings"]["video"]["framerate"]
            and "framerate" not in inherited["overrides"].get("video", {}),
        )
        outside = await rejects(dh.room(studio["id"]).settings.update({"video": {"framerate": 25}}))
        check(
            "a value outside the choices is refused",
            isinstance(outside, DroidHubError) and outside.code == "invalid_request" and outside.status == 400,
        )
        via_stream_key = await rejects(DroidHub(bob_key["streamKey"], base_url=BASE_URL).org.settings.get())
        check(
            "a stream key can't read the organisation's settings",
            isinstance(via_stream_key, DroidHubError) and via_stream_key.code == "insufficient_scope",
        )

        probe = await join(API_KEY, studio["id"], identity="probe", can=["video.publish", "audio.publish"])
        check(
            "conn.media is the room's",
            probe.media
            and probe.media["video"]["resolution"] == "1080p"
            and probe.media["audio"]["quality"] == "music",
        )
        probe_video = await probe.video.publish(FrameSource(320, 180), framerate=30, codec="vp8")
        check("publishing with the room's settings and per-call options works", probe_video.name == "main")
        await probe_video.stop()

        await dh.room(studio["id"]).settings.update({"room": {"maxConnections": 1}})
        full = await rejects(dh.room(studio["id"]).grant(identity="second"))
        check(
            "a room at its maxConnections refuses another connection",
            isinstance(full, DroidHubError) and full.code == "room_full" and full.status == 409,
            getattr(full, "code", None),
        )
        check(
            "the identity already in it can still reconnect",
            (await dh.room(studio["id"]).grant(identity="probe"))["identity"] == "probe",
        )
        await probe.disconnect()
        await put_org_back()

        # ------------------------------------------------------------ events
        async def alice_joined() -> Any:
            page = await dh.events.list(room_id=room["id"], type="participant.joined")
            return next((e for e in page["events"] if e["data"].get("identity") == "alice"), None)

        joined_event = await wait_for("participant.joined in the event log", alice_joined, 20000)
        check(
            "events.list shows participant.joined",
            joined_event["roomId"] == room["id"]
            and joined_event["data"]["kind"] == "peer"
            and joined_event["id"].startswith("evt_"),
        )
        one_per_page = await dh.events.list(room_id=room["id"], limit=1)
        check("events.list pages", len(one_per_page["events"]) == 1 and isinstance(one_per_page["next"], str))
        walked: List[Any] = []
        async for event in dh.events.iterate(room_id=room["id"], page_size=2):
            walked.append(event)
            if len(walked) >= 5:
                break
        ordered = all(i == 0 or e["createdAt"] <= walked[i - 1]["createdAt"] for i, e in enumerate(walked))
        check(
            "events.iterate walks the pages, newest first",
            len(walked) == 5 and len({e["id"] for e in walked}) == 5 and ordered,
        )
        live = await dh.events.list(room_id=room["id"], type="stream.live")
        check(
            "events.list filters by type",
            len(live["events"]) > 0 and all(e["type"] == "stream.live" for e in live["events"]),
        )

        # ------------------------------------------- webhook events and deliveries
        listening = await dh.org.webhooks.create(
            "https://example.com/droidhub-sdk-events", events=["participant.joined", "stream.live"]
        )
        cleanup.append(lambda: dh.org.webhooks.delete(listening["id"]))
        check(
            "webhooks.create with events",
            listening["events"] == ["participant.joined", "stream.live"] and listening["secret"].startswith("whsec_"),
        )
        unknown_type = await rejects(dh.org.webhooks.create({"url": "https://example.com/x", "events": ["nope"]}))
        check(
            "an unknown event type is refused",
            isinstance(unknown_type, DroidHubError) and unknown_type.code == "invalid_request",
        )
        check(
            "webhooks.update resets events to the default",
            (await dh.org.webhooks.update(listening["id"], events=None))["events"] is None,
        )
        await dh.org.webhooks.update(listening["id"], events=["participant.joined"])
        caller = await join(API_KEY, room["id"], identity="event-probe")
        await caller.disconnect()

        async def a_delivery() -> Any:
            page = await dh.org.webhooks.deliveries(listening["id"])
            return next((d for d in page["deliveries"] if d["eventType"] == "participant.joined"), None)

        delivered = await wait_for("a delivery of participant.joined", a_delivery, 20000)
        check(
            "webhooks.deliveries lists the attempt",
            isinstance(delivered["ok"], bool)
            and delivered["attempt"] >= 1
            and isinstance(delivered["durationMs"], (int, float)),
        )
        detail = await dh.org.webhooks.delivery(listening["id"], delivered["id"])
        check(
            "webhooks.delivery has the body it sent",
            json.loads(detail["body"])["id"] == delivered["eventId"] and detail["endpointId"] == listening["id"],
        )
        resent = await dh.org.webhooks.redeliver(listening["id"], delivered["id"])
        check(
            "webhooks.redeliver makes a new attempt",
            resent["id"] != delivered["id"]
            and resent["eventId"] == delivered["eventId"]
            and resent["attempt"] > delivered["attempt"],
        )
        listed_hook = next((h for h in await dh.org.webhooks.list() if h["id"] == listening["id"]), None)
        last = (listed_hook or {}).get("lastDelivery") or {}
        check(
            "webhooks.list shows the latest delivery", isinstance(last.get("ok"), bool) and bool(last.get("createdAt"))
        )
        newest = await dh.org.webhooks.deliveries(listening["id"], limit=1)
        check("webhooks.deliveries pages", len(newest["deliveries"]) == 1)

        # -------------------------------------------------------- retries
        calls = {"n": 0}
        real = httpx.AsyncHTTPTransport()

        class Flaky(httpx.AsyncBaseTransport):
            async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
                calls["n"] += 1
                if calls["n"] == 1:
                    return httpx.Response(503, json={"error": {"code": "busy", "message": "busy"}})
                return await real.handle_async_request(request)

        flaky = DroidHub(API_KEY, base_url=BASE_URL, http_client=httpx.AsyncClient(transport=Flaky()))
        check("a read that hits a 503 is retried", (await flaky.org.get())["id"] == org["id"] and calls["n"] == 2)
        calls["n"] = 0
        write = await rejects(flaky.room.create(name="never", hls="off"))
        check("a write isn't", isinstance(write, DroidHubError) and write.status == 503 and calls["n"] == 1)
        calls["n"] = 0

        def always_503(_request: httpx.Request) -> httpx.Response:
            calls["n"] += 1
            return httpx.Response(503, text="")

        once = DroidHub(
            API_KEY,
            base_url=BASE_URL,
            max_retries=0,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(always_503)),
        )
        no_retry = await rejects(once.org.get())
        check(
            "max_retries=0 turns it off",
            isinstance(no_retry, DroidHubError) and no_retry.status == 503 and calls["n"] == 1,
        )
    except Exception as error:  # noqa: BLE001
        import traceback

        check("run completed", False, "".join(traceback.format_exception(error))[-900:])
    finally:
        for conn in opened:
            try:
                await conn.disconnect()
            except Exception:  # noqa: BLE001
                pass
        for undo in reversed(cleanup):
            try:
                await undo()
            except Exception:  # noqa: BLE001
                pass
    await asyncio.sleep(0.3)


asyncio.run(main())
sys.exit(1 if summary() else 0)
