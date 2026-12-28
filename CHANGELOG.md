# Changelog

The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and versions follow [semantic versioning](https://semver.org/). Before 1.0.0, a
minor version can change the API. Versions match the JavaScript SDK
(`@droidhub/sdk`) whose features they carry.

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
