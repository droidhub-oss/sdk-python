# droidhub

Connect any Python app to a DroidHub room. Send video and audio into it and
receive them out of it, send and receive real-time data, call methods across
the room, and manage rooms, keys and your organisation. What the video and the
data mean is up to your app: a remote desktop sends its screen and takes
pointer data, a robot sends its cameras and takes drive commands, a sensor rig
sends telemetry.

This is the Python twin of [`@droidhub/sdk`](https://github.com/droidhub-oss/sdk-js)
0.10.0: the same API, call for call, in Python's naming. It's `asyncio`
throughout and runs on Python 3.9 and later. Data goes over a WebSocket; video
and audio go over WebRTC (LiveKit) today, and nothing about either leaks into
your code.

The Python examples below are whole programs: paste one into a file and run it.
They read their keys and ids from environment variables.

```sh
pip install droidhub           # servers, and apps that join rooms for data
pip install "droidhub[rtc]"    # apps with video or audio: cameras, bots, recorders
```

The `rtc` extra adds LiveKit's Python SDK, a native WebRTC library with wheels
for Linux, macOS and Windows. Without it, joining a room with video or audio
fails with `missing_dependency`; joining for data alone
(`can=["data.publish"]`) works.

## Keys

Every client takes one key, and its permissions decide what works.

- **API key** (`dh_api_…`): belongs to your organisation and acts for it
  within its scopes. Create one in the dashboard or with `dh.org.keys.create`.
  Keep it on your server. Tick **No rate limit** when you create one in the
  dashboard (or pass `server=True`) and it has none.
- **Stream key** (`dh_sk_…`): bound to one room, optionally to one identity,
  optionally with an expiry. It says what a connection may do:
  `video.publish`, `video.receive`, `audio.publish`, `audio.receive`,
  `data.publish`. Everyone in a room receives its data. Mint stream keys on
  your server and hand them to the apps that connect. Revoke one and whoever
  holds it is disconnected and can't connect again.

## A remote desktop in three parts

Your server makes the room and mints a key for each side. This prints the
variables the other two read:

```python
import asyncio
import os

from droidhub import DroidHub


async def main():
    async with DroidHub(os.environ["DROIDHUB_API_KEY"]) as dh:
        room = await dh.room.create(name="Support session 42")
        keys = dh.room(room["id"]).keys
        host = await keys.create(identity="host-laptop", can=["video.publish"], expires_in="1h")
        viewer = await keys.create(identity="agent-7", can=["video.receive", "data.publish"], expires_in="1h")
    print(f"export ROOM_ID={room['id']}")
    print(f"export HOST_KEY={host['streamKey']}")
    print(f"export VIEWER_KEY={viewer['streamKey']}")


asyncio.run(main())
```

The host (a Python app) publishes its screen and moves its mouse:

```python
import asyncio
import os

from droidhub import DroidHub, FrameSource, VideoFrame

WIDTH, HEIGHT = 1280, 720


def capture_screen(shade):
    """Your screen goes here, as RGBA: 4 bytes per pixel."""
    return bytes([shade, 80, 160, 255]) * (WIDTH * HEIGHT)


async def main():
    dh = DroidHub(os.environ["HOST_KEY"])
    async with await dh.room(os.environ["ROOM_ID"]).connect() as conn:

        @conn.data.on("pointer")
        def on_pointer(message):
            pointer = message.json()
            print("Move the mouse to", pointer["x"], pointer["y"])

        screen = await conn.video.publish(FrameSource(WIDTH, HEIGHT))
        shade = 0
        while conn.state != "disconnected":
            screen.push_frame(VideoFrame(WIDTH, HEIGHT, capture_screen(shade)))
            shade = (shade + 1) % 256
            await asyncio.sleep(1 / 30)


asyncio.run(main())
```

The viewer can be a browser on `@droidhub/sdk`, or Python:

```python
import asyncio
import json
import os

from droidhub import DroidHub


async def show(video):
    async for frame in video.frames():  # RGBA, in frame.data
        print(f"{video.from_}: {frame.width}x{frame.height}")


async def main():
    dh = DroidHub(os.environ["VIEWER_KEY"])
    async with await dh.room(os.environ["ROOM_ID"]).connect() as conn:
        readers = {}

        @conn.video.on("stream")
        def started(video):
            readers[video] = asyncio.create_task(show(video))

        @conn.video.on("ended")
        def ended(video):
            readers.pop(video).cancel()

        while conn.state != "disconnected":
            await conn.data.send("pointer", json.dumps({"x": 0.5, "y": 0.25}), reliable=False)
            await asyncio.sleep(1)


asyncio.run(main())
```

`frames()` doesn't end when a camera stops: it goes quiet, and the loop keeps
waiting. Read each stream in its own task and cancel it on `"ended"`, as above.
A camera that comes back arrives as a new `"stream"`.

When the session ends, `await dh.keys.revoke(host["key"]["id"])` disconnects
the host at once.

Results are the API's own JSON, as typed dicts with its camelCase keys
(`room["hlsPlaybackUrl"]`): see `droidhub.types`. Arguments are keyword
arguments in snake_case (`expires_in="1h"`).

## Sound

Talking needs `audio.publish`; listening needs `audio.receive`. Sound is 16-bit
PCM in and out, for speech synthesis, transcription or recording:

```python
import asyncio
import math
import os
from array import array

from droidhub import AudioFormat, AudioFrame, DroidHub

RATE = 48000
# 20 ms of a 400 Hz tone. Speech goes here: array("h"), a numpy int16 array, or raw bytes.
TONE = array("h", (int(8000 * math.sin(math.tau * 400 * i / RATE)) for i in range(960)))


async def listen(sound):
    async for frame in sound.frames():  # 48 kHz mono by default
        print(sound.from_, "sent", len(frame.samples), "samples")  # a memoryview of int16


async def main():
    can = ["audio.publish", "audio.receive"]
    async with DroidHub(os.environ["DROIDHUB_API_KEY"]) as dh:
        async with await dh.room(os.environ["ROOM_ID"]).connect(identity="assistant", can=can) as conn:
            conn.audio.on("stream", listen)
            speaker = await conn.audio.publish(AudioFormat(sample_rate=RATE, channels=1))
            while conn.state != "disconnected":
                await speaker.push_frame(AudioFrame(RATE, 1, TONE))  # paced in real time


asyncio.run(main())
```

`mute()` drops frames until `unmute()`; `stop()` unpublishes. Your server mutes
someone by taking `audio.publish` away with `room.participants.update`.
Publishing is enforced per kind by the media server; receiving is one
permission per connection, so `video.receive` and `audio.receive` choose what a
connection takes rather than wall the two off. A connection that publishes
video and audio is one video stream, and HLS records its sound with it.

## Video and audio settings

Rooms publish the way their settings say: resolution, framerate, bitrate,
codec, simulcast and what to keep when bandwidth drops; audio quality and DTX.
A room inherits its organisation's settings, which inherit the platform
defaults (720p at 30 fps, speech-quality audio).

```python
import asyncio
import os

from droidhub import DroidHub


async def main():
    async with DroidHub(os.environ["DROIDHUB_API_KEY"]) as dh:
        # Every room in the organisation
        await dh.org.settings.update({"video": {"resolution": "1080p", "codec": "h264"}})

        # A new room, set up at once
        settings = {"video": {"framerate": 60, "priority": "framerate"}}
        room = await dh.room.create(name="Studio", settings=settings)

        # One room. None goes back to inheriting.
        patch = {"audio": {"quality": "music"}, "video": {"framerate": None}}
        result = await dh.room(room["id"]).settings.update(patch)
        print(result["settings"]["video"], result["overrides"])


asyncio.run(main())
```

`get()` and `update()` return `{"settings", "overrides"}`: the effective
settings, and what that layer set itself. Changes apply to connections made
after them.

A connection receives its room's settings as `conn.media`, and `publish()`
applies them. Pass options to override them for one publish:

```python
import asyncio
import os

from droidhub import DroidHub, FrameSource, VideoFrame


async def main():
    async with DroidHub(os.environ["DROIDHUB_API_KEY"]) as dh:
        room = dh.room(os.environ["ROOM_ID"])
        async with await room.connect(identity="kiosk", can=["video.publish"]) as conn:
            print(conn.media["video"])  # {"resolution": "1080p", "width": 1920, "framerate": 30, ...}
            screen = await conn.video.publish(FrameSource(1280, 720), framerate=15, priority="resolution")
            while conn.state != "disconnected":
                screen.push_frame(VideoFrame(1280, 720, bytes([40, 80, 160, 255]) * (1280 * 720)))
                await asyncio.sleep(1 / 15)


asyncio.run(main())
```

Frames go out at the size you push; `framerate` caps the encoder. Video
options: `resolution`, `framerate`, `max_bitrate_kbps`, `codec`, `simulcast`,
`priority`. Audio options: `quality`, `dtx` (`echo_cancellation`,
`noise_suppression` and `auto_gain_control` are browser capture settings and
don't apply: Python sends the sound it's given). Changing `resolution` or
`framerate` without `max_bitrate_kbps` scales the room's bitrate with them.
With a server that doesn't send settings, `conn.media` is None and publishing
uses LiveKit's defaults.

Settings also cover HLS (`hls.resolution`, `framerate`, `videoBitrateKbps`,
`audioBitrateKbps`, `segmentSeconds`, and `keep`, which keeps recordings after
a day and needs a card on file) and the room itself:
`room.maxConnections` turns connections away with `room_full`, and
`room.emptyTimeoutSeconds` is how long an empty room stays open. The
organisation's `newRooms.hls` is what new rooms record when `room.create`
doesn't say.

## One driver at a time

Your server decides who may send commands, and changes it while everyone stays
connected. Mint viewers' keys without `data.publish`; give it to whoever's turn
it is and take it from the last driver:

```python
import asyncio
import json
import os

from droidhub import DroidHub


async def hand_over(room, previous, to):
    if previous:
        await room.participants.update(previous, can=["video.receive"])
    await room.participants.update(to, can=["video.receive", "data.publish"])
    await room.data.send("turn", json.dumps({"driver": to}))


async def main():
    async with DroidHub(os.environ["DROIDHUB_API_KEY"]) as dh:
        room = dh.room(os.environ["ROOM_ID"])
        viewers = [p["identity"] for p in await room.participants.list() if "video.receive" in p["can"]]
        previous = None
        for identity in viewers:
            await hand_over(room, previous, identity)
            await asyncio.sleep(5)
            previous = identity

        # Nobody sends anything until it's resumed.
        await room.pause("Maintenance")
        input("Paused. Press Enter to resume.")
        await room.resume()


asyncio.run(main())
```

Each connection hears about it:

```python
import asyncio
import os

from droidhub import DroidHub


async def main():
    dh = DroidHub(os.environ["VIEWER_KEY"])
    async with await dh.room(os.environ["ROOM_ID"]).connect() as conn:
        conn.on("capabilities", lambda can: print("My turn" if "data.publish" in can else "Watching"))
        conn.on("paused", lambda paused: print(f"Paused: {paused['reason']}" if paused else "Running"))

        left = asyncio.Event()
        conn.on("disconnected", lambda reason: left.set())
        await left.wait()


asyncio.run(main())
```

Pausing holds back data, not video and audio, and every connection has it by
the time the call returns. It works over the network: it isn't an emergency
stop, which a machine needs on the machine itself.

## Stop when commands stop

A device that moves should stop when its commands stop coming.
`conn.failsafe()` says when: after `timeout_ms` without input (500 ms by
default), when the connection sending the input leaves, when the room is
paused, and when the device's own link drops.

```python
import asyncio
import os

from droidhub import DroidHub


async def main():
    dh = DroidHub(os.environ["HOST_KEY"])
    async with await dh.room(os.environ["ROOM_ID"]).connect() as conn:
        failsafe = conn.failsafe(topics=["drive"], timeout_ms=500)

        @failsafe.on("stop")
        def stop(reason):  # "timeout", "sender_left", "paused", "reconnecting", "disconnected"
            print("Stop the motors:", reason)

        failsafe.on("resume", lambda: print("Driving again"))

        @conn.data.on("drive")
        def drive(message):
            if failsafe.state == "active":
                print("Set the motors to", message.json())

        left = asyncio.Event()
        conn.on("disconnected", lambda reason: left.set())
        await left.wait()


asyncio.run(main())
```

- The timer starts with the first input. Drivers keep a device moving by
  sending at least every `timeout_ms`, repeating the last command when nothing
  changed: lossy messages (`reliable=False`) at 10 to 20 Hz suit it.
- `stop` fires once per stop. Input that arrives with the link up and the room
  not paused makes the failsafe `"active"` again and fires `resume`;
  reconnecting or resuming the room alone doesn't.
- Messages still reach your handlers while it's stopped. The `state` check
  above drops them.
- A driver whose network dies is only missed after some seconds, so keep the
  timer. `timeout_ms=0` keeps every reason but the timer.
- `close()` stops watching; a disconnect closes it too.

## Request and response

`rpc` calls a method on another connection and waits for its answer, over the
room's data link. Both sides need `data.publish`.

```python
import asyncio
import os

from droidhub import DroidHub


async def main():
    async with DroidHub(os.environ["DROIDHUB_API_KEY"]) as dh:
        room = dh.room(os.environ["ROOM_ID"])
        # The robot, the kiosk, the desktop host…
        async with await room.connect(identity="robot-1", can=["data.publish"]) as robot:

            @robot.rpc.handle("battery")
            async def battery(payload, ctx):
                return {"percent": 80}

            # …and anywhere else in the room
            async with await room.connect(identity="operator", can=["data.publish"]) as operator:
                answer = await operator.rpc.call("robot-1", "battery")
                print(answer["percent"])


asyncio.run(main())
```

A handler's raised `DroidHubError` reaches the caller with the same `code`
(any other exception arrives as `rpc_error`). A call nobody answers fails with
`rpc_timeout` (10 s by default; pass `timeout_ms=`).

Payloads and answers are JSON, up to 15 KiB each with their envelope; a larger
one fails with `payload_too_large`. Calls between Python and JavaScript
connections work both ways: it's the same wire format.

## Events and webhooks

Everything that happens in your rooms is kept for 30 days, newest first:

```python
import asyncio
import os

from droidhub import DroidHub


async def main():
    async with DroidHub(os.environ["DROIDHUB_API_KEY"]) as dh:
        page = await dh.events.list(room_id=os.environ["ROOM_ID"], limit=20)
        print(len(page["events"]), "recent events in the room")

        async for event in dh.events.iterate(type="stream.live"):
            print(event["createdAt"], event["data"]["name"])


asyncio.run(main())
```

Webhooks deliver the same events as they happen. Register an endpoint:

```python
import asyncio
import os

from droidhub import DroidHub


async def main():
    async with DroidHub(os.environ["DROIDHUB_API_KEY"]) as dh:
        endpoint = await dh.org.webhooks.create(
            "https://example.com/droidhub",
            events=["stream.live", "stream.ended", "participant.joined", "participant.left"],
        )
        print("Store this, it's returned once:", endpoint["secret"])


asyncio.run(main())
```

Then check each delivery, here with Flask (`pip install flask`). In FastAPI the
raw body is `await request.body()`.

```python
import os

from droidhub import DroidHub, DroidHubError
from flask import Flask, request

app = Flask(__name__)


@app.post("/droidhub")
def droidhub_webhook():
    try:
        event = DroidHub.verify_webhook(
            request.get_data(),
            request.headers.get("X-DroidHub-Signature"),
            os.environ["DROIDHUB_WEBHOOK_SECRET"],
        )
    except DroidHubError:
        return "", 400
    if event["type"] == "participant.joined":
        print(event["data"]["identity"], event["data"]["kind"])
    return "", 204
```

`verify_webhook` is a plain (not async) static method. Pass the raw body (str
or bytes), before any JSON parsing; it raises `invalid_signature` if the body
doesn't match. Leave `events` out (or None) for every type except
`participant.joined` and `participant.left`, which must be listed. Events name
rooms "streams", so `streamId` is the room's id; `droidhub.types` lists every
event and its data, and type checkers narrow `event` by `event["type"]`.

A delivery that fails to connect, times out, or gets a 429 or 5xx is tried
three times in all. Every attempt is logged for 30 days:

```python
import asyncio
import os

from droidhub import DroidHub


async def main():
    async with DroidHub(os.environ["DROIDHUB_API_KEY"]) as dh:
        for endpoint in await dh.org.webhooks.list():
            page = await dh.org.webhooks.deliveries(endpoint["id"])
            failed = next((d for d in page["deliveries"] if not d["ok"]), None)
            if failed:
                await dh.org.webhooks.redeliver(endpoint["id"], failed["id"])


asyncio.run(main())
```

## Examples

[`examples/`](https://github.com/droidhub-oss/sdk-python/tree/main/examples) has small apps that run as they are:

- [device.py](https://github.com/droidhub-oss/sdk-python/blob/main/examples/device.py): a device publishes a generated test
  pattern and moves a square in it when commands arrive, with a failsafe.
- [mint_keys.py](https://github.com/droidhub-oss/sdk-python/blob/main/examples/mint_keys.py): a server makes a room and mints a
  stream key for a device and one for a viewer.
- [webhooks.py](https://github.com/droidhub-oss/sdk-python/blob/main/examples/webhooks.py): verifying signed webhooks with the
  standard library's HTTP server.

## Reference

### `DroidHub(key, *, base_url=None, max_retries=2, http_client=None, timeout=60.0)`

`base_url` defaults to `https://platform.droidhub.cloud`. The client retries a
request the API rate-limited (after its `Retry-After`), and reads that hit a
network error or a 502, 503 or 504, up to `max_retries` times (0 turns it off).
A request with no answer after `timeout` seconds (default 60; 0 or `None` for
no limit) fails with `network_error`, and only reads are retried.
Each key gets 600 requests a minute, except API keys made with **No rate limit**
(`server=True`). Stream keys always have it. Pass your own `httpx.AsyncClient` as `http_client`
for proxies or custom transports; the SDK never closes one you pass, and
`timeout` applies to it too. Every request sends `DroidHub-SDK: python/<version>`.
Use `async with DroidHub(...) as dh:` or `await dh.aclose()` to release the
connections the client opened itself.

`await dh.whoami()` returns the key the client was made with and what it can
do: `{"kind": "api", "scopes", ...}` or `{"kind": "stream", "roomId",
"identity", "can", ...}`.

### Rooms

| Call | Needs | Returns |
|---|---|---|
| `dh.room.create(name=, hls=, settings=)` | `rooms:write` | `Room` |
| `dh.room.list()` | `rooms:read` | `list[Room]` |
| `dh.room(id).get()` | `rooms:read`, or a stream key for that room | `Room` |
| `dh.room(id).update(name=, hls=)` | `rooms:write` | `Room` |
| `dh.room(id).delete()` | `rooms:write` | |
| `dh.room(id).settings.get()` | `rooms:read`, or a stream key for that room | `{"settings", "overrides"}` |
| `dh.room(id).settings.update(patch)` | `rooms:write` | `{"settings", "overrides"}` |
| `dh.room(id).keys.create(can=, identity=, label=, expires_in=)` | `keys:write` | `{"key", "streamKey"}` |
| `dh.room(id).keys.list()` | `keys:read` | `list[StreamKey]` |
| `dh.room(id).connect(identity=, can=, video=, name=)` | `rooms:connect`, or a stream key for that room | `RoomConnection` |
| `dh.room(id).grant(...)` | same as `connect` | the grant, without joining |
| `dh.room(id).sessions()` | `rooms:read`, or a stream key for that room | `list[RoomSession]`, newest first |
| `dh.room(id).participants.list()` / `.get(identity)` | `rooms:read`, or a stream key for that room | `list[RoomParticipant]` / `RoomParticipant \| None` |
| `dh.room(id).participants.update(identity, can=)` | `rooms:write`, plus `rooms:connect` to add a capability | `RoomParticipant` |
| `dh.room(id).participants.remove(identity)` | `rooms:write` | |
| `dh.room(id).data.send(topic, payload, to=, reliable=)` | `rooms:connect` | `{"sent"}` |
| `dh.room(id).pause(reason=None)` / `.resume()` | `rooms:write` or `controller:write` | `PauseState` / |
| `dh.keys.get(key_id)` | `keys:read` | `StreamKey` |
| `dh.keys.revoke(key_id)` | `keys:write` | `{"key", "disconnected"}` |
| `dh.events.list(room_id=, type=, before=, limit=)` | `rooms:read` | `{"events", "next"}` |
| `dh.events.iterate(room_id=, type=, before=, page_size=)` | `rooms:read` | every `PlatformEvent`, page after page |

`hls` decides which video streams are recorded to HLS: `"off"`, `"main"` or
`"all"`. `expires_in` takes seconds or `"30m"`, `"1h"`, `"7d"`. Lists that
page take `before` (a page's `next`, or an ISO 8601 time) and `limit` (up to
200, default 50).

With an API key, `connect` needs an `identity`, and the connection receives
video and audio and sends data unless you pass `can`: add `"video.publish"` or
`"audio.publish"` to publish. `video` names the video stream (default
`"main"`). A stream key connects as its fixed identity (another one fails with
`identity_fixed`), or as a made-up guest identity when it has none; it can't
choose one (`identity_not_allowed`). While a room is paused, connections can't
send data until it's resumed. A connection that asks for data alone
(`can=["data.publish"]`) opens no WebRTC at all.

`participants.update` changes what a live connection may do without it
reconnecting: receiving, `audio.publish` (to mute someone) and `data.publish`
turn on or off at once (`can=[]` leaves it only listening to data).
`video.publish` stays as the connection was granted (`publish_fixed`), a
connection that joined for data alone can't be given video or audio
(`media_fixed`), and only connections made through API v2 can change
(`not_updatable`). `remove` disconnects someone; revoke their key to keep them
out. `data.send` sends from your server without joining: receivers get
`from_` None, it carries up to 15 KiB (`payload_too_large`), it's refused while
the room is paused (`room_paused`), and `sent` is False when the room isn't open.

### Your organisation

| Call | Needs |
|---|---|
| `dh.org.get()` / `.update(name=, slug=)` | `org:read` / `org:write` |
| `dh.org.settings.get()` / `.update(patch)` | `org:read` / `org:write` |
| `dh.org.keys.list()` / `.get(id)` / `.create(name=, permissions=, expires_in=, server=)` / `.update(id, server=)` / `.delete(id)` | `org:read` / `org:write` |
| `dh.org.keys.roll(id, expire_old_in=)`: a new key like it; the old one works for `0`, `"1h"`, `"24h"` (default) or `"7d"` | `org:write` |
| `dh.org.usage(from_=, to=)`: API requests per key per day | `org:read` |
| `dh.org.audit.list(category=, actor=, q=, before=, limit=)` / `.iterate(...)` | `audit:read` |
| `dh.org.members.list()` | `org:read` |
| `dh.org.members.update(user_id, role=)` / `.remove(user_id)` | every scope |
| `dh.org.invitations.list()` | `org:read` |
| `dh.org.invitations.create(email=, role=)` / `.cancel(id)` | every scope |
| `dh.org.webhooks.list()` / `.create(url, events=)` / `.update(id, enabled=, events=)` / `.test(id)` / `.delete(id)` | `webhooks:manage` |
| `dh.org.webhooks.deliveries(id, before=, limit=)` / `.delivery(id, delivery_id)` / `.redeliver(id, delivery_id)` | `webhooks:manage` |

A key can't create or delete a key holding a scope it doesn't hold itself, and
nothing a key creates outlives it. An API key's `expires_in` runs from a day to
a year. Managing members takes a key holding every scope; roles are `admin`
and `member`, and owners are managed in the dashboard. An invitation is
accepted at its `acceptUrl` within 48 hours; when `emailed` is False, send the
link yourself. `webhooks.update(id, events=None)` goes back to the default
events; leaving `events` out leaves them as they are.

### The connection

`connect()` returns a `RoomConnection`. Use it as `async with await
room.connect(...) as conn:` to disconnect on the way out.

| Member | |
|---|---|
| `video.publish(FrameSource(width, height), **options)` | Then `push_frame(VideoFrame(width, height, rgba_bytes))`. Needs `video.publish`. The video goes out under the name given at `connect` (`video`, default `"main"`). |
| `audio.publish(AudioFormat(sample_rate, channels), **options)` | Then `await push_frame(AudioFrame(sample_rate, channels, samples))` with 16-bit PCM, interleaved. Needs `audio.publish`. Returns `mute()`, `unmute()`, `muted`, `stop()`. Both kinds' `stop()` does nothing once stopped or disconnected. |
| `media` | The room's settings for publishing, or None from a server that doesn't send them. |
| `video.on("stream" \| "ended", handler)`, `video.streams()` | Other connections' video: `async for frame in video.frames()` gives RGBA frames. It goes quiet when the camera stops, without ending: `"ended"` says so. Needs `video.receive`. |
| `audio.on("stream" \| "ended", handler)`, `audio.streams()` | Other connections' sound: `async for frame in sound.frames(sample_rate=, channels=)`. Needs `audio.receive`. |
| `data.send(topic, payload, reliable=, to=)` | `payload` is str or bytes, up to 15 KiB; a topic is 1 to 128 characters. Every message arrives, in order. With `reliable=False`, a link that falls behind keeps only the newest message on each topic: for stick positions and telemetry. Needs `data.publish`; fails with `room_paused` while the room is paused and `not_connected` while the link is down. |
| `on("refused", handler)` | A message you sent wasn't carried: `refusal.topic`, `refusal.error`, usually `rate_limited` (over 1,000 messages or 4 MiB a second). |
| `data.on(topic \| "*", handler)` | `message.topic`, `.from_`, `.bytes`, `.text()`, `.json()`. |
| `rpc.handle(method, handler)`, `rpc.call(identity, method, payload=None, timeout_ms=)` | Request and response with another connection. |
| `participants()`, `on("participant.joined" \| "participant.left" \| "participant.updated", handler)` | Who else is in the room, and what they may do. |
| `can`, `on("capabilities", handler)` | What this connection may do now; follows `participants.update`. |
| `paused`, `on("paused", handler)` | Since when and why the room is paused, None when it isn't. |
| `state`, `on("reconnecting" \| "reconnected" \| "disconnected", handler)` | `"connected"`, `"reconnecting"` or `"disconnected"`. A dropped link comes back by itself for up to a minute. `"disconnected"` says why: `client`, `superseded` (the same identity connected elsewhere), `removed`, `room_closed`, `server_shutdown` or `network`. |
| `failsafe(topics=, timeout_ms=)` | For devices: `state` (`"idle"`, `"active"` or `"stopped"`), `reason`, `on("stop", handler)`, `on("resume", handler)`, `close()`. |
| `disconnect()` | |

Every `on(...)` returns a function that unsubscribes, and also works as a
decorator (`@conn.on("paused")`). Handlers can be plain functions or `async def`
functions; async ones run as tasks on the event loop. `rpc.handle` decorates
the same way.

Messages your server sends with `dh.room(id).data.send` arrive with `from_`
None; every other one names its sender. Topics starting with `dh.` are the
SDK's own.

### Errors

Every failure is a `DroidHubError` with `status` (HTTP status, or 0 when there
was no answer), `code`, `message`, `request_id` (the API's `req_…` id: find
the request in the console's Logs, and quote it when you report a problem)
and, when the API asks you to wait, `retry_after` seconds. When LiveKit is what
failed, its own exception is the error's `__cause__`.

The API may add codes: handle the ones you need and treat the rest as a failure.

| Code | Status | |
|---|---|---|
| `unauthorized` | 401 | The key isn't valid, was revoked or expired |
| `insufficient_scope` | 403 | The API key lacks a scope, or a stream key can't do this |
| `insufficient_capability` | 403 | The connection or stream key may not do this |
| `wrong_room` | 403 | A stream key for another room |
| `identity_fixed`, `identity_not_allowed` | 403 | A stream key's identity is set by the key |
| `owner_protected` | 403 | Owners are managed in the dashboard |
| `key_expiring` | 403 | The API key expires within a day, so it can't create API keys |
| `invalid_request` | 400 | The message says which field. Status 0 when the SDK refused it |
| `not_found` | 404 | |
| `not_connected` | 404 | Nobody with that identity is connected. Status 0: this connection has ended, or its link is down and being restored |
| `payload_too_large` | 413 | A data message over 15 KiB |
| `rate_limited` | 429 | Retried for you; `retry_after` says how long |
| `room_paused` | 409 | The room is paused |
| `pause_unconfirmed` | 503 | Pausing or resuming didn't reach every connection yet: call it again |
| `sdk_outdated` | 426 | This version of the SDK can't send data any more: update it |
| `room_full` | 409 | The room has all the connections `room.maxConnections` allows |
| `too_many_rooms`, `too_many_connections` | 409 | The organisation's limits on `connect()` |
| `too_many_video_streams` | 409 | A room takes up to 8 video streams |
| `too_many_hls_streams` | 409 | The organisation's HLS limit |
| `hls_capacity` | 503 | HLS is full for everyone; try again after `retry_after` |
| `usage_limit_reached`, `spend_cap_reached` | 402 | The organisation used this month's included minutes, or reached its spend cap |
| `card_required` | 402 | Keeping recordings (`hls.keep`) needs a card on file |
| `recording_in_progress` | 409 | The recording is still being written |
| `settings_unavailable` | 503 | Settings can't be changed right now |
| `unavailable` | 503 | The room's connections can't be reached right now |
| `publish_fixed` | 409 | `video.publish` can't change on a live connection |
| `media_fixed` | 409 | The connection joined for data alone: it can't be given video or audio |
| `not_updatable` | 409 | Only connections made through API v2 can be changed |
| `slug_taken` | 409 | Another organisation has that slug |
| `already_member`, `already_invited` | 409 | That person is in the organisation, or has an invitation waiting |
| `too_many_invitations`, `member_limit_reached` | 409 | The organisation's limits on waiting invitations, and on members |
| `no_owner` | 409 | The organisation has no owner or admin to act for |
| `already_rolled` | 409 | That key was rolled already; roll its replacement |
| `internal_error` | 500 | The API failed; quote `request_id` when you report it |
| `http_error` | the status | An answer that wasn't a DroidHub error, such as a proxy's |
| `invalid_signature` | 401 | A webhook that doesn't match its secret |
| `invalid_key` | 0 | The key isn't a DroidHub key |
| `network_error` | 0 | The request never got an answer |
| `missing_dependency` | 0 | Video or audio without the extra: `pip install "droidhub[rtc]"` |
| `unsupported`, `unsupported_transport` | 0 | Not in Python, or the server wants a newer SDK |
| `connect_failed` | 0 | The room couldn't be joined |
| `publish_failed` | 0 | The media connection refused it, as it does in the moments before `"disconnected"` fires |
| `rpc_timeout`, `rpc_unknown_method` | 0 | An RPC call nobody answered, or nobody handles |
| `rpc_error` | 0 | The other side's handler failed without a code |

### Logging

The SDK logs to the `droidhub` logger: a handler of yours that fails, or a room
it couldn't leave cleanly. The WebSocket library logs to `websockets`.
LiveKit logs to `livekit`; the SDK drops libwebrtc's own notes below errors (a
few hundred lines per join). Set `DROIDHUB_RTC_LOG_LEVEL=debug` to see
everything.

## Coming from JavaScript

| `@droidhub/sdk` | `droidhub` |
|---|---|
| `new DroidHub({ key, baseUrl, fetch, maxRetries })` | `DroidHub(key, base_url=, http_client=, max_retries=)` |
| `dh.room.create({ name })` | `await dh.room.create(name=...)` |
| `keys.create({ expiresIn: "1h" })` | `keys.create(expires_in="1h")` |
| `org.keys.roll(id, { expireOldIn })` | `org.keys.roll(id, expire_old_in=)` |
| `org.usage({ from, to })` | `org.usage(from_=, to=)` |
| `events.iterate({ roomId, pageSize })` | `events.iterate(room_id=, page_size=)` |
| `for await (const e of …)` | `async for e in …` |
| `await DroidHub.verifyWebhook(…)` | `DroidHub.verify_webhook(…)` (not async) |
| `conn.roomId` | `conn.room_id` |
| `message.from`, `video.from`, `ctx.from` | `message.from_`, `video.from_`, `ctx.from_` |
| `video.publish({ width, height })` | `video.publish(FrameSource(width, height))` |
| `pushFrame({ width, height, format: "rgba", data })` | `push_frame(VideoFrame(width, height, data))` |
| `audio.publish({ sampleRate, channels })` | `audio.publish(AudioFormat(sample_rate, channels))` |
| `pushFrame({ sampleRate, channels, samples })` | `await push_frame(AudioFrame(sample_rate, channels, samples))` |
| `{ maxBitrateKbps }`, `{ timeoutMs }` | `max_bitrate_kbps=`, `timeout_ms=` |
| `rpc.call(id, method, payload, { timeoutMs })` | `rpc.call(id, method, payload, timeout_ms=)` |
| `error.retryAfter`, `error.requestId` | `error.retry_after`, `error.request_id` |
| `@droidhub/sdk-node` | `pip install "droidhub[rtc]"` |

What the JavaScript SDK does only in browsers isn't here: capturing
`"camera"`, `"screen"` or `"microphone"`, `MediaStreamTrack`s, `attach()`
(raises `unsupported`), `audio.blocked` (always False) and the API-key-in-a-
browser guard. `connect()` in Python gates new capabilities on the media
server's permission, as the browser transport does, so publishing from a
`"capabilities"` handler never races the grant.

## Development

```sh
uv venv && uv pip install -e ".[rtc]" --group dev
pytest                     # unit tests, no server needed
ruff check && mypy && pyright
```

The live tests run against a real DroidHub, with an API key from a test
organisation: they create and delete rooms, stream keys, API keys, webhooks
and an invitation, change the organisation's settings and put them back, and
pause and resume a room. The key needs every scope.

```sh
export DROIDHUB_URL=https://platform.droidhub.cloud
export DROIDHUB_API_KEY=dh_api_…
python tests/live/remote_desktop_suite.py
python tests/live/platform_suite.py
```

## Releasing

1. Set `version` in `pyproject.toml` and `__version__` in
   `src/droidhub/__init__.py`.
2. Add a `## [X.Y.Z] - YYYY-MM-DD` section to `CHANGELOG.md`. Merge it to `main`.
3. Tag that commit and push the tag: `git tag vX.Y.Z && git push origin vX.Y.Z`.

The release workflow checks that the tag matches both versions and the
changelog, runs the tests, builds, and publishes to PyPI with trusted
publishing (no token stored), then creates the GitHub release with that
version's changelog section.

## License

MIT
