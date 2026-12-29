# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and versions follow [semantic versioning](https://semver.org/). Before 1.0.0, a
minor version can change the API. Versions match the JavaScript SDK
(`@droidhub/sdk`) whose features they carry.

## [Unreleased]

### Fixed

- Reserved topics: `"*"` handlers and failsafes no longer see any topic starting with `dh.` (only `dh.rpc` was left out). A v1 robot's `dh.hb` heartbeat, or a server message on a `dh.` topic, could keep a `"*"` failsafe from stopping. A handler for that exact topic still gets it.
- Sending on a `dh.` topic is refused with `invalid_request`, as the API now refuses it.
- RPC takes the caller from the media server only. A request whose sender isn't known yet (a connection's first moments in the room) is no longer answered as whatever identity it claims in its own `from`, so `ctx.from_` can't be spoofed; its caller times out. An answer whose sender isn't known no longer resolves a call.

- A room whose safety state has a version this SDK doesn't know (`droidhub.v` in its metadata) now counts as e-stopped, with a reason saying to update the SDK. It used to count as clear. A room with no version reads as before.
- `timeout` is one limit for the whole request, answer included, and holds for an `http_client` you pass too. It used to be httpx's limit for each phase, on the SDK's own client only. 0 now means no limit, like `None`; a negative `timeout` is refused with `invalid_request`.

### Added

- Every API request sends `DroidHub-SDK: python/<version>`, so the API knows which SDK called.
- Error codes the API sends, listed in `droidhub.errors`: `usage_limit_reached` and `spend_cap_reached` (402), `card_required` (402), `recording_in_progress` (409), `safety_unavailable` (503).

## [0.8.0] - 2026-12-28

### Added

- First release: the Python twin of `@droidhub/sdk` and `@droidhub/sdk-node`
  0.8.0, with the same API in Python's naming. `asyncio` throughout, Python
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

[0.8.0]: https://github.com/droidhub-oss/sdk-python/releases/tag/v0.8.0
