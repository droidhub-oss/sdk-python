# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and versions follow [semantic versioning](https://semver.org/). Before 1.0.0, a
minor version can change the API. Versions match the JavaScript SDK
(`@droidhub/sdk`) whose features they carry.

## [Unreleased]

## [0.10.0] - Unreleased

Data now goes over DroidHub's own WebSocket instead of WebRTC. **Versions
before this one can't send data once the server moves**: they are refused with
`sdk_outdated`.

### Changed

- Messages, RPC, who's in the room, permissions and pausing travel over a
  WebSocket. WebRTC carries video and audio only, and a connection without
  either opens none.
- `pip install droidhub` alone joins rooms for data. The `rtc` extra is needed
  for video and audio.
- The room's e-stop is now a pause: `room.pause()` and `room.resume()` replace
  `estop()` and `clear_estop()`; `conn.paused` and `on("paused")` replace
  `conn.estop` and `on("estop")`; `room["paused"]` replaces `room["estop"]`;
  the type is `PauseState`; the error is `room_paused`; the failsafe's reason
  is `"paused"`. Stopping a machine in an emergency belongs on the machine.
- A dropped data link comes back by itself for up to a minute. While it's down
  `send()` fails with `not_connected` at once, instead of waiting.
- `reliable=False` keeps only the newest message on each topic while a link is
  behind, instead of dropping messages at random.
- Every message names its sender from the first one: a newcomer's no longer
  arrive with `from_` None, and its RPC calls are answered straight away.
- Messages that arrive before `connect()` returns reach handlers added right
  after it.
- `"disconnected"` gives one of `client`, `superseded`, `removed`,
  `room_closed`, `server_shutdown` or `network`, no longer LiveKit's own name.
- `connect()` returns a `RoomConnection`, which was `LiveKitConnection`.
- A grant's `transport` is None for a connection with no video or audio, and
  its `data` says where its data goes.
- `data.send(to="bob")` fails with `invalid_request`; it was read as a list of
  letters.
- `websockets` is a new dependency.

### Added

- `on("refused")`: a message you sent wasn't carried, and why.
- `media` on `RoomParticipant`: whether a connection has video and audio, or
  joined for data alone.
- Error codes `room_paused`, `media_fixed`, `pause_unconfirmed`, `unavailable`
  and `sdk_outdated`; events `stream.paused` and `stream.resumed`.

### Removed

- The `send_failed` error: LiveKit no longer carries messages.

## [0.9.1] - 2026-12-29

### Changed

- A data message carries up to 15 KiB, and its topic is 1 to 128 characters,
  as on every DroidHub SDK. `conn.data.send` and RPC refuse more before sending
  anything, with `payload_too_large` (413) or `invalid_request`. 0.9.0 let
  through a payload up to about 64 KB, a longer topic and an empty one: split
  larger messages.
- When LiveKit refuses something, the SDK raises a `DroidHubError`, as it
  always said it did, and never LiveKit's own exception: `send_failed` for a
  message or an RPC call, `publish_failed` for `publish()` and `stop()`,
  `not_connected` once the connection has ended, `invalid_request` for an
  argument LiveKit can't take. LiveKit's exception is the error's `__cause__`.
  Code that catches `PublishDataError`, `PublishTrackError` or
  `UnpublishTrackError` from `livekit` should catch `DroidHubError`.

### Fixed

- `stop()` works after the media server connection was rebuilt (a full
  reconnect). It failed before, and the video or sound stayed on the air.
- `publish()` and `stop()` no longer wait forever when the connection has
  ended, or ends while they wait: `publish()` fails with `not_connected`, and
  `stop()` returns, since nothing is on the air.
- `stop()` can be called twice, and `mute()` after `stop()` does nothing.
- An RPC answer that's too large fails the call with `payload_too_large`. The
  caller waited for its timeout before.
- `video.publish` and `push_frame` refuse a frame with a side under 4 pixels
  (`invalid_request`). WebRTC aborted the whole process on one. Sound formats
  with a rate or channel count of 0 are refused too.
- Reading `frames()` after the connection ended fails with `not_connected`, not
  a bare `AssertionError`.
- `data.send` without `to` works with LiveKit's Python SDK before 1.4.0. It
  always failed there.
- `disconnect()` always ends the connection. If leaving the room fails, that's
  logged.

### Added

- `hls.keep` in the settings types: keep recordings after a day.
- `member_limit_reached` in the documented error codes, and every code in the
  README's table.
- The README's examples are whole programs.

## [0.9.0] - 2026-12-29

The first release on PyPI.

### Added

- First release: the Python twin of `@droidhub/sdk` and `@droidhub/sdk-node`
  0.9.0, with the same API in Python's naming. `asyncio` throughout, Python
  3.9 and later, typed (`py.typed`; results are typed dicts in
  `droidhub.types`).
- Rooms, room settings, stream keys, participants, server-side data, the
  e-stop, sessions, grants; the event log; the organisation's settings, API
  keys (create, roll, server keys), usage, audit log, members, invitations and
  webhooks with deliveries and redelivery; `DroidHub.verify_webhook`.
- Joining rooms with `pip install "droidhub[rtc]"` (LiveKit's Python SDK):
  raw RGBA video and 16-bit PCM audio in and out with the room's media
  settings applied, data on topics, RPC (interoperates with JavaScript
  connections), `failsafe()`, capability, e-stop, participant and link events.
- New capabilities count once the media server allows them too, as in the
  browser transport, so publishing from a `"capabilities"` handler never races
  the grant.
- libwebrtc's own notes are dropped from the `livekit` logger below errors;
  `DROIDHUB_RTC_LOG_LEVEL=debug` brings them back.
- Reserved topics: `"*"` handlers and failsafes never see a topic starting with
  `dh.`, and apps can't send on one (`invalid_request`).
- RPC takes the caller from the media server only, so `ctx.from_` can't be
  spoofed by a request's own `from`.
- A room whose safety state has a version this SDK doesn't know counts as
  e-stopped.
- `timeout` (default 60 s) is one limit for the whole request and holds for an
  `http_client` you pass too; 0 means no limit.
- Every API request sends `DroidHub-SDK: python/<version>`.

[0.9.1]: https://github.com/droidhub-oss/sdk-python/releases/tag/v0.9.1
[0.9.0]: https://github.com/droidhub-oss/sdk-python/releases/tag/v0.9.0
