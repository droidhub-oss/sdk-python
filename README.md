# droidhub

Connect any Python app to a DroidHub room. Send video and audio into it and
receive them out of it, send and receive real-time data, call methods across
the room, and manage rooms, keys and your organisation. What the video and the
data mean is up to your app: a remote desktop sends its screen and takes
pointer data, a robot sends its cameras and takes drive commands, a sensor rig
sends telemetry.

This is the Python twin of [`@droidhub/sdk`](https://github.com/droidhub-oss/sdk-js)
0.8.0: the same API, call for call, in Python's naming. It's `asyncio`
throughout and runs on Python 3.9 and later. The transport underneath is WebRTC
(LiveKit) today; nothing about it leaks into your code.

```sh
pip install droidhub           # servers: rooms, keys, your organisation, webhooks
pip install "droidhub[rtc]"    # apps that join rooms: devices, bots, recorders
```

The `rtc` extra adds LiveKit's Python SDK, a native WebRTC library with wheels
for Linux, macOS and Windows. A server that only manages rooms and mints keys
doesn't need it. Joining a room without it fails with `missing_dependency`.

## Keys

Every client takes one key, and its permissions decide what works.

- **API key** (`dh_api_…`): belongs to your organisation and acts for it
  within its scopes. Create one in the dashboard or with `dh.org.keys.create`.
  Keep it on your server. Tick **Server key** (or pass `server=True`) and it
  has no rate limit.
- **Stream key** (`dh_sk_…`): bound to one room, optionally to one identity,
  optionally with an expiry. It says what a connection may do:
  `video.publish`, `video.receive`, `audio.publish`, `audio.receive`,
  `data.publish`. Everyone in a room receives its data. Mint stream keys on
  your server and hand them to the apps that connect. Revoke one and whoever
  holds it is disconnected and can't connect again.

## A remote desktop in three parts

Your server makes the room and mints a key for each side:

```python
import os
from droidhub import DroidHub

dh = DroidHub(os.environ["DROIDHUB_API_KEY"])

room = await dh.room.create(name="Support session 42")
host = await dh.room(room["id"]).keys.create(identity="host-laptop", can=["video.publish"], expires_in="1h")
viewer = await dh.room(room["id"]).keys.create(identity="agent-7", can=["video.receive", "data.publish"], expires_in="1h")
# Send host["streamKey"] to the host app and viewer["streamKey"] to the viewer.
```

The host (a Python app) publishes its screen and moves its mouse:

```python
from droidhub import DroidHub, FrameSource, VideoFrame

conn = await DroidHub(host_stream_key).room(room_id).connect()

screen = await conn.video.publish(FrameSource(1280, 720))

async def stream_screen():
    while True:
        screen.push_frame(VideoFrame(1280, 720, capture_screen_as_rgba()))
        await asyncio.sleep(1 / 30)

@conn.data.on("pointer")
def on_pointer(message):
    p = message.json()
    move_mouse(p["x"], p["y"], p["buttons"])
```

The viewer can be a browser on `@droidhub/sdk`, or Python:

```python
conn = await DroidHub(viewer_stream_key).room(room_id).connect()

@conn.video.on("stream")
async def on_screen(video):
    async for frame in video.frames():  # RGBA, frame.width × frame.height
        show(frame.data)

await conn.data.send("pointer", json.dumps({"x": 0.5, "y": 0.25, "buttons": 1}), reliable=False)
```

When the session ends, `await dh.keys.revoke(host["key"]["id"])` disconnects
the host at once.

Results are the API's own JSON, as typed dicts with its camelCase keys
(`room["hlsPlaybackUrl"]`): see `droidhub.types`. Arguments are keyword
arguments in snake_case (`expires_in="1h"`).

## Sound

Talking needs `audio.publish`; listening needs `audio.receive`. Sound is 16-bit
PCM in and out, for speech synthesis, transcription or recording:

```python
from droidhub import AudioFormat, AudioFrame

speaker = await conn.audio.publish(AudioFormat(sample_rate=48000, channels=1))
async for samples in synthesize(text):  # array("h"), a numpy int16 array, or raw bytes
    await speaker.push_frame(AudioFrame(48000, 1, samples))  # paced in real time

@conn.audio.on("stream")
async def on_sound(sound):
    async for frame in sound.frames():  # 48 kHz mono by default
        transcribe(frame.samples)  # a memoryview of int16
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
# Every room in the organisation
await dh.org.settings.update({"video": {"resolution": "1080p", "codec": "h264"}})

# One room. None goes back to inheriting.
await dh.room(room_id).settings.update({"audio": {"quality": "music"}, "video": {"codec": None}})

# A new room, set up at once
await dh.room.create(name="Studio", settings={"video": {"framerate": 60, "priority": "framerate"}})
```

`get()` and `update()` return `{"settings", "overrides"}`: the effective
settings, and what that layer set itself. Changes apply to connections made
after them.

A connection receives its room's settings as `conn.media`, and `publish()`
applies them. Pass options to override them for one publish:

```python
conn = await dh.room(room_id).connect(identity="kiosk", can=["video.publish"])
conn.media["video"]  # {"resolution": "1080p", "width": 1920, "height": 1080, "framerate": 30, "maxBitrateKbps": 3000, ...}

await conn.video.publish(FrameSource(1280, 720), framerate=15, priority="resolution")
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
`audioBitrateKbps`, `segmentSeconds`) and the room itself:
`room.maxConnections` turns connections away with `room_full`, and
`room.emptyTimeoutSeconds` is how long an empty room stays open. The
organisation's `newRooms.hls` is what new rooms record when `room.create`
doesn't say.

## One driver at a time

Your server decides who may send commands, and changes it while everyone stays
connected. Mint viewers' keys without `data.publish`; give it to whoever's turn
it is and take it from the last driver:

```python
room = dh.room(room_id)

async def hand_over(previous: str | None, to: str) -> None:
    if previous:
        await room.participants.update(previous, can=["video.receive"])
    await room.participants.update(to, can=["video.receive", "data.publish"])
    await room.data.send("turn", json.dumps({"driver": to}))

# Stop everything, whoever is driving.
await room.estop("Operator pressed stop")
```

Each connection hears about it:

```python
conn.on("capabilities", lambda can: set_controls_enabled("data.publish" in can))
conn.on("estop", lambda estop: show_banner(f"Stopped: {estop['reason']}" if estop else None))
```

## Stop when commands stop

A device that moves should stop when its commands stop coming.
`conn.failsafe()` says when: after `timeout_ms` without input (500 ms by
default), when the connection sending the input leaves, when the room is
e-stopped, and when the device's own link drops.

```python
failsafe = conn.failsafe(topics=["drive"], timeout_ms=500)
failsafe.on("stop", lambda reason: motors.stop())  # "timeout", "sender_left", "estop", "reconnecting", "disconnected"
failsafe.on("resume", lambda: print("Driving again"))

@conn.data.on("drive")
def drive(message):
    if failsafe.state == "active":
        motors.set(message.json())
```

- The timer starts with the first input. Drivers keep a device moving by
  sending at least every `timeout_ms`, repeating the last command when nothing
  changed: lossy messages (`reliable=False`) at 10 to 20 Hz suit it.
- `stop` fires once per stop. Input that arrives with the link up and no
  e-stop makes the failsafe `"active"` again and fires `resume`; reconnecting
  or clearing the e-stop alone doesn't.
- Messages still reach your handlers while it's stopped. The `state` check
  above drops them.
- `timeout_ms=0` keeps every reason but the timer. `close()` stops watching; a
  disconnect closes it too.

## Request and response

`rpc` calls a method on another connection and waits for its answer, over the
room's data channel. Both sides need `data.publish`.

```python
# On the robot, the kiosk, the desktop host…
@conn.rpc.handle("battery")
async def battery(payload, ctx):
    return {"percent": await read_battery()}

# Anywhere else in the room
answer = await conn.rpc.call("robot-1", "battery")
```

A handler's raised `DroidHubError` reaches the caller with the same `code`
(any other exception arrives as `rpc_error`). A call nobody answers fails with
`rpc_timeout` (10 s by default; pass `timeout_ms=`). Calls between Python and
JavaScript connections work both ways: it's the same wire format.

## Events and webhooks

Everything that happens in your rooms is kept for 30 days, newest first:

```python
page = await dh.events.list(room_id=room_id, limit=20)

async for event in dh.events.iterate(type="stream.live"):
    print(event["createdAt"], event["data"]["name"])
```

Webhooks deliver the same events as they happen. Register an endpoint and
check each delivery:

```python
endpoint = await dh.org.webhooks.create(
    "https://example.com/droidhub",
    events=["stream.live", "stream.ended", "participant.joined", "participant.left"],
)
# Store endpoint["secret"]: it's returned once.

# In your web framework, with the raw body (Flask: request.get_data(), FastAPI: await request.body()):
event = DroidHub.verify_webhook(raw_body, headers.get("X-DroidHub-Signature"), secret)
if event["type"] == "participant.joined":
    print(event["data"]["identity"], event["data"]["kind"])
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
page = await dh.org.webhooks.deliveries(endpoint["id"])
failed = next((d for d in page["deliveries"] if not d["ok"]), None)
if failed:
    await dh.org.webhooks.redeliver(endpoint["id"], failed["id"])
```

## Examples

[`examples/`](examples) has small apps that run as they are:

- [device.py](examples/device.py): a device publishes a generated test
  pattern and moves a square in it when commands arrive, with a failsafe.
- [mint_keys.py](examples/mint_keys.py): a server makes a room and mints a
  stream key for a device and one for a viewer.
- [webhooks.py](examples/webhooks.py): verifying signed webhooks with the
  standard library's HTTP server.

## Reference

### `DroidHub(key, *, base_url=None, max_retries=2, http_client=None, timeout=60.0)`

`base_url` defaults to `https://platform.droidhub.cloud`. The client retries a
request the API rate-limited (after its `Retry-After`), and reads that hit a
network error or a 502, 503 or 504, up to `max_retries` times (0 turns it off).
A request with no answer after `timeout` seconds (default 60; 0 or `None` for
no limit) fails with `network_error`, and only reads are retried.
Each key gets 600 requests a minute, except server keys, which have no limit.
Stream keys always have it. Pass your own `httpx.AsyncClient` as `http_client`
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
| `dh.room(id).settings.get()` / `.update(patch)` | `rooms:read` / `rooms:write` | `{"settings", "overrides"}` |
| `dh.room(id).keys.create(can=, identity=, label=, expires_in=)` | `keys:write` | `{"key", "streamKey"}` |
| `dh.room(id).keys.list()` | `keys:read` | `list[StreamKey]` |
| `dh.room(id).connect(identity=, can=, video=, name=)` | `rooms:connect`, or a stream key for that room | `LiveKitConnection` |
| `dh.room(id).grant(...)` | same as `connect` | the grant, without joining |
| `dh.room(id).sessions()` | `rooms:read`, or a stream key for that room | `list[RoomSession]`, newest first |
| `dh.room(id).participants.list()` / `.get(identity)` | `rooms:read`, or a stream key for that room | `list[RoomParticipant]` / `RoomParticipant \| None` |
| `dh.room(id).participants.update(identity, can=)` | `rooms:write`, plus `rooms:connect` to add a capability | `RoomParticipant` |
| `dh.room(id).participants.remove(identity)` | `rooms:write` | |
| `dh.room(id).data.send(topic, payload, to=, reliable=)` | `rooms:connect` | `{"sent"}` |
| `dh.room(id).estop(reason=None)` / `.clear_estop()` | `rooms:write` or `controller:write` | `EstopState` / |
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
choose one (`identity_not_allowed`). While a room is e-stopped, connections
can't send data until the e-stop is cleared.

`participants.update` changes what a live connection may do without it
reconnecting: receiving, `audio.publish` (to mute someone) and `data.publish`
turn on or off at once. `video.publish` stays as the connection was granted
(`publish_fixed`), and only connections made through API v2 can change
(`not_updatable`). `remove` disconnects someone; revoke their key to keep them
out. `data.send` sends from your server without joining: receivers get
`from_` None, it's refused while the room is e-stopped (`estopped`), and
`sent` is False when the room isn't open.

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

`connect()` returns a `LiveKitConnection`. Use it as `async with await
room.connect(...) as conn:` to disconnect on the way out.

| Member | |
|---|---|
| `video.publish(FrameSource(width, height), **options)` | Then `push_frame(VideoFrame(width, height, rgba_bytes))`. Needs `video.publish`. The video goes out under the name given at `connect` (`video`, default `"main"`). |
| `audio.publish(AudioFormat(sample_rate, channels), **options)` | Then `await push_frame(AudioFrame(sample_rate, channels, samples))` with 16-bit PCM, interleaved. Needs `audio.publish`. Returns `mute()`, `unmute()`, `muted`, `stop()`. |
| `media` | The room's settings for publishing, or None from a server that doesn't send them. |
| `video.on("stream" \| "ended", handler)`, `video.streams()` | Other connections' video: `async for frame in video.frames()` gives RGBA frames. Needs `video.receive`. |
| `audio.on("stream" \| "ended", handler)`, `audio.streams()` | Other connections' sound: `async for frame in sound.frames(sample_rate=, channels=)`. Needs `audio.receive`. |
| `data.send(topic, payload, reliable=, to=)` | `payload` is str or bytes. Reliable messages arrive in order; lossy ones are faster and may drop. Needs `data.publish`; fails with `estopped` while the room is e-stopped. |
| `data.on(topic \| "*", handler)` | `message.topic`, `.from_`, `.bytes`, `.text()`, `.json()`. |
| `rpc.handle(method, handler)`, `rpc.call(identity, method, payload=None, timeout_ms=)` | Request and response with another connection. |
| `participants()`, `on("participant.joined" \| "participant.left" \| "participant.updated", handler)` | Who else is in the room, and what they may do. |
| `can`, `on("capabilities", handler)` | What this connection may do now; follows `participants.update`. |
| `estop`, `on("estop", handler)` | The room's e-stop while latched, None once cleared. |
| `state`, `on("reconnecting" \| "reconnected" \| "disconnected", handler)` | `"connected"`, `"reconnecting"` or `"disconnected"`. |
| `failsafe(topics=, timeout_ms=)` | For devices: `state` (`"idle"`, `"active"` or `"stopped"`), `reason`, `on("stop", handler)`, `on("resume", handler)`, `close()`. |
| `disconnect()` | |

Every `on(...)` returns a function that unsubscribes, and also works as a
decorator (`@conn.on("estop")`). Handlers can be plain functions or `async def`
functions; async ones run as tasks on the event loop. `rpc.handle` decorates
the same way.

A message sent in a newcomer's first moments (about 3 seconds, before the room
has announced it) can arrive with `from_` None. Everything is delivered; only
the sender can be unknown that early. Messages your server sends with
`dh.room(id).data.send` always arrive with `from_` None. Topics starting with
`dh.` are the SDK's own.

### Errors

Every failure is a `DroidHubError` with `status` (HTTP status, or 0 when there
was no answer), `code`, `message`, `request_id` (the API's `req_…` id: find
the request in the console's Logs, and quote it when you report a problem)
and, when the API asks you to wait, `retry_after` seconds.

| Code | Status | |
|---|---|---|
| `unauthorized` | 401 | The key isn't valid, was revoked or expired |
| `insufficient_scope` | 403 | The API key lacks a scope, or a stream key can't do this |
| `insufficient_capability` | 403 | The connection or stream key may not do this |
| `wrong_room` | 403 | A stream key for another room |
| `identity_fixed`, `identity_not_allowed` | 403 | A stream key's identity is set by the key |
| `invalid_request` | 400 | The message says which field |
| `not_found`, `not_connected` | 404 | |
| `rate_limited` | 429 | Retried for you; `retry_after` says how long |
| `room_full` | 409 | The room has all the connections `room.maxConnections` allows |
| `too_many_rooms`, `too_many_connections` | 409 | The organisation's limits on `connect()` |
| `too_many_video_streams` | 409 | A room takes up to 8 video streams |
| `too_many_hls_streams` | 409 | The organisation's HLS limit |
| `hls_capacity` | 503 | HLS is full for everyone; try again after `retry_after` |
| `estopped` | 409 | The room is e-stopped |
| `invalid_key` | 0 | The key, before any request |
| `missing_dependency` | 0 | Joining a room without the extra: `pip install "droidhub[rtc]"` |
| `connect_failed`, `network_error` | 0 | |
| `rpc_timeout`, `rpc_unknown_method` | 0 | An RPC call nobody answered, or nobody handles |

### Logging

The SDK logs to the `droidhub` logger (a handler that fails, never more).
LiveKit logs to `livekit`; the SDK drops libwebrtc's own notes below errors (a
few hundred lines per join). Set `DROIDHUB_RTC_LOG_LEVEL=debug` to see
everything.

## Coming from JavaScript

| `@droidhub/sdk` | `droidhub` |
|---|---|
| `new DroidHub({ key, baseUrl, fetch, maxRetries })` | `DroidHub(key, base_url=, http_client=, max_retries=)` |
| `dh.room.create({ name })` | `await dh.room.create(name=...)` |
| `room.clearEstop()` | `room.clear_estop()` |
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
latch and clear an e-stop. The key needs every scope.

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
