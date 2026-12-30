"""
What the API sends and takes, as typed dicts. Keys are the API's own
(camelCase), exactly as the JSON carries them: ``room["hlsPlaybackUrl"]``.
Every timestamp is an ISO 8601 string.
"""

from __future__ import annotations

from typing import Any, Dict, List, Optional, Union

from typing_extensions import Literal, NotRequired, TypedDict

Capability = Literal["video.publish", "video.receive", "audio.publish", "audio.receive", "data.publish"]
"""What a connection to a room may do. Everyone in a room receives its data.
Publishing is enforced per kind; receiving is one permission on the media
server, so video.receive and audio.receive choose what a connection takes
rather than wall video and audio off from each other."""

HlsMode = Literal["off", "main", "all"]
"""Which video streams HLS records: none, the main one, or all of them."""

Timestamp = str
"""Timestamps are ISO 8601 strings, as the API sends them."""


class PauseState(TypedDict):
    """Since when a room is paused, and why."""

    at: Timestamp
    reason: Optional[str]


class VideoStreamInfo(TypedDict):
    """A video stream published into a room, as the API reports it."""

    name: str
    status: Literal["live", "offline"]
    identity: str
    """Identity of the connection publishing it."""
    recording: bool
    """Whether HLS is recording it now."""
    hlsPlaybackUrl: Optional[str]
    connectedAt: Timestamp
    disconnectedAt: Optional[Timestamp]


class Room(TypedDict):
    id: str
    name: str
    status: Literal["offline", "live", "ended"]
    hls: HlsMode
    hlsPlaybackUrl: Optional[str]
    """The main video stream's HLS playlist."""
    videoStreams: List[VideoStreamInfo]
    paused: Optional[PauseState]
    """Set while the room is paused: nobody in it can send data until it's resumed."""
    createdAt: Timestamp
    updatedAt: Timestamp


class RoomSession(TypedDict):
    """One live period of a room: from the first video stream connecting to the room closing."""

    id: str
    startedAt: Timestamp
    endedAt: Optional[Timestamp]
    """None while it's live."""


class TrackLayer(TypedDict):
    quality: Literal["high", "medium", "low"]
    width: int
    height: int
    bitrateKbps: Optional[int]


class ParticipantTrack(TypedDict):
    """A track a connection publishes, as the media server sees it."""

    sid: str
    kind: Literal["video", "audio"]
    source: Literal["camera", "screen", "microphone", "screen_audio", "unknown"]
    muted: bool
    codec: Optional[str]
    """Lower-case codec name ("h264", "vp8", "opus"); None until negotiated."""
    width: Optional[int]
    """The largest size sent; None for audio."""
    height: Optional[int]
    layers: List[TrackLayer]
    """Simulcast layers, largest first; empty for audio and one-layer video."""


class RoomParticipant(TypedDict):
    """A connection to a room, as the API sees it."""

    identity: str
    name: Optional[str]
    can: List[Capability]
    """What it may do. For connections made outside API v2, what its permissions allow now."""
    video: Optional[str]
    """The name its video is published under, when it publishes video."""
    keyId: Optional[str]
    """The stream key it connected with; None for an API key or the dashboard."""
    media: bool
    """Whether it has video and audio. One that joined for data alone doesn't, and can't be given any."""
    tracks: NotRequired[List[ParticipantTrack]]
    """What it publishes now. Servers before 0.6 send none."""
    joinedAt: Timestamp


class StreamKey(TypedDict):
    id: str
    roomId: str
    start: str
    """The key's first characters, to tell keys apart."""
    label: Optional[str]
    identity: Optional[str]
    """Every connection made with the key gets this identity; None gives each one a made-up guest identity."""
    can: List[Capability]
    expiresAt: Optional[Timestamp]
    revokedAt: Optional[Timestamp]
    createdAt: Timestamp


class ApiKey(TypedDict):
    id: str
    name: Optional[str]
    start: Optional[str]
    permissions: Optional[Dict[str, List[str]]]
    """None for keys created before scopes existed: full access."""
    enabled: bool
    server: bool
    """A server key: no rate limit."""
    createdAt: Timestamp
    lastUsedAt: Optional[Timestamp]
    expiresAt: Optional[Timestamp]


class Org(TypedDict):
    id: str
    name: str
    slug: Optional[str]
    createdAt: Timestamp


MemberRole = Literal["owner", "admin", "member"]


class Member(TypedDict):
    userId: str
    name: str
    email: str
    role: MemberRole
    joinedAt: Timestamp


class Invitation(TypedDict):
    """An invitation to join the organisation that hasn't been accepted yet."""

    id: str
    email: str
    role: Literal["admin", "member"]
    status: str
    expiresAt: Timestamp
    createdAt: Timestamp


class ApiKeyWhoAmI(TypedDict):
    kind: Literal["api"]
    orgId: str
    keyId: str
    name: Optional[str]
    scopes: List[str]
    """Every scope it holds, counting the ones a v1 scope grants."""
    server: bool
    expiresAt: Optional[Timestamp]


class StreamKeyWhoAmI(TypedDict):
    kind: Literal["stream"]
    orgId: str
    roomId: str
    keyId: Optional[str]
    """None for a room's original v1 key."""
    identity: Optional[str]
    """The identity it connects as; None gives each connection a guest identity."""
    can: List[Capability]
    expiresAt: Optional[Timestamp]


WhoAmI = Union[ApiKeyWhoAmI, StreamKeyWhoAmI]
"""The key a client was made with, and what it can do."""


class WebhookTestResult(TypedDict):
    """How an endpoint answered a test event. ``status`` is None when it couldn't be reached."""

    ok: bool
    status: Optional[int]
    error: Optional[str]


class WebhookLastDelivery(TypedDict):
    ok: bool
    responseStatus: Optional[int]
    createdAt: Timestamp


class WebhookEndpoint(TypedDict):
    id: str
    url: str
    enabled: bool
    events: Optional[List[PlatformEventType]]
    """The event types it receives. None receives every type except the opt-in
    ones (``participant.joined``, ``participant.left``), which must be listed."""
    lastDelivery: NotRequired[Optional[WebhookLastDelivery]]
    """How its latest delivery went, None before the first. ``webhooks.list()`` reports it."""
    pausedReason: NotRequired[Optional[Literal["failing"]]]
    """"failing" when DroidHub paused it after 24 hours of failed deliveries; None otherwise."""
    failingSince: NotRequired[Optional[Timestamp]]
    failedEvents: NotRequired[int]
    createdAt: Timestamp


class WebhookEndpointWithSecret(WebhookEndpoint):
    secret: str
    """The signing secret (``whsec_…``), returned once."""


class WebhookDelivery(TypedDict):
    """One attempt to deliver an event to a webhook endpoint. Kept 30 days."""

    id: str
    eventId: str
    eventType: WebhookEventType
    attempt: int
    """1 for the first attempt; a redelivery counts up."""
    ok: bool
    responseStatus: Optional[int]
    error: Optional[str]
    durationMs: int
    createdAt: Timestamp


class WebhookDeliveryDetail(WebhookDelivery):
    """A delivery with the exact body that was sent."""

    endpointId: str
    body: str


# ------------------------------------------------------------ webhook events
#
# Events name rooms "streams" and video streams "cameras": ``streamId`` is the
# room's id.

WebhookEventType = Literal[
    "stream.live",
    "stream.hls_ready",
    "stream.ended",
    "stream.paused",
    "stream.resumed",
    "stream.estopped",
    "stream.estop_cleared",
    "camera.connected",
    "camera.disconnected",
    "camera.hls_ready",
    "camera.hls_refused",
    "controller.assigned",
    "controller.revoked",
    "participant.joined",
    "participant.left",
    "webhook.paused",
    "webhook.test",
]

PlatformEventType = Literal[
    "stream.live",
    "stream.hls_ready",
    "stream.ended",
    "stream.paused",
    "stream.resumed",
    "stream.estopped",
    "stream.estop_cleared",
    "camera.connected",
    "camera.disconnected",
    "camera.hls_ready",
    "camera.hls_refused",
    "controller.assigned",
    "controller.revoked",
    "participant.joined",
    "participant.left",
    "webhook.paused",
]
"""Every event type rooms emit: all of them but ``webhook.test``."""


class StreamLiveData(TypedDict):
    """The room went live: its first video stream connected."""

    streamId: str
    name: str


class StreamHlsReadyData(TypedDict):
    """The main video stream's HLS playlist is ready."""

    streamId: str
    hlsPlaybackUrl: str


class StreamEndedData(TypedDict):
    """The room closed. ``hlsPlaybackUrl`` is the recording, if HLS was on."""

    streamId: str
    hlsPlaybackUrl: Optional[str]


class StreamPausedData(TypedDict):
    """The room was paused: nobody in it can send data."""

    streamId: str
    reason: Optional[str]
    by: Literal["api", "dashboard"]


class StreamResumedData(TypedDict):
    streamId: str


class StreamEstoppedData(TypedDict):
    """From API v1's e-stop."""

    streamId: str
    reason: Optional[str]
    by: Literal["api", "dashboard"]


class StreamEstopClearedData(TypedDict):
    streamId: str


class CameraData(TypedDict):
    streamId: str
    camera: str
    identity: str


class CameraHlsReadyData(TypedDict):
    streamId: str
    camera: str
    hlsPlaybackUrl: str


class CameraHlsRefusedData(TypedDict):
    """A video stream wasn't recorded: the organisation records as many HLS
    streams as its plan allows, or HLS is at capacity. Send the room's ``hls``
    again to retry."""

    streamId: str
    camera: str
    reason: Literal["too_many_hls_streams", "hls_capacity"]


class ControllerAssignedData(TypedDict):
    """From API v1's controller assignment."""

    streamId: str
    identity: str
    assignedBy: Literal["api", "dashboard"]


class ControllerRevokedData(TypedDict):
    streamId: str
    identity: str
    reason: Literal["api", "dashboard", "disconnected", "timeout", "estop"]


class ParticipantEventData(TypedDict):
    """What ``participant.joined`` and ``participant.left`` carry."""

    streamId: str
    identity: str
    name: Optional[str]
    kind: Literal["camera", "peer"]
    """"camera" for a connection that publishes video, "peer" for any other."""
    can: NotRequired[List[Capability]]
    """What it may do, when it connected through API v2."""


class WebhookPausedData(TypedDict):
    """An endpoint was paused after every delivery to it failed for 24 hours (20 events or more)."""

    endpointId: str
    failingSince: Optional[Timestamp]
    failedEvents: int


class WebhookTestData(TypedDict):
    """Sent by ``dh.org.webhooks.test()``."""

    endpointId: str


# A signed event POSTed to a webhook endpoint: narrow it by ``event["type"]``.


class StreamLiveEvent(TypedDict):
    id: str
    type: Literal["stream.live"]
    createdAt: Timestamp
    data: StreamLiveData


class StreamHlsReadyEvent(TypedDict):
    id: str
    type: Literal["stream.hls_ready"]
    createdAt: Timestamp
    data: StreamHlsReadyData


class StreamEndedEvent(TypedDict):
    id: str
    type: Literal["stream.ended"]
    createdAt: Timestamp
    data: StreamEndedData


class StreamPausedEvent(TypedDict):
    id: str
    type: Literal["stream.paused"]
    createdAt: Timestamp
    data: StreamPausedData


class StreamResumedEvent(TypedDict):
    id: str
    type: Literal["stream.resumed"]
    createdAt: Timestamp
    data: StreamResumedData


class StreamEstoppedEvent(TypedDict):
    id: str
    type: Literal["stream.estopped"]
    createdAt: Timestamp
    data: StreamEstoppedData


class StreamEstopClearedEvent(TypedDict):
    id: str
    type: Literal["stream.estop_cleared"]
    createdAt: Timestamp
    data: StreamEstopClearedData


class CameraConnectedEvent(TypedDict):
    id: str
    type: Literal["camera.connected"]
    createdAt: Timestamp
    data: CameraData


class CameraDisconnectedEvent(TypedDict):
    id: str
    type: Literal["camera.disconnected"]
    createdAt: Timestamp
    data: CameraData


class CameraHlsReadyEvent(TypedDict):
    id: str
    type: Literal["camera.hls_ready"]
    createdAt: Timestamp
    data: CameraHlsReadyData


class CameraHlsRefusedEvent(TypedDict):
    id: str
    type: Literal["camera.hls_refused"]
    createdAt: Timestamp
    data: CameraHlsRefusedData


class ControllerAssignedEvent(TypedDict):
    id: str
    type: Literal["controller.assigned"]
    createdAt: Timestamp
    data: ControllerAssignedData


class ControllerRevokedEvent(TypedDict):
    id: str
    type: Literal["controller.revoked"]
    createdAt: Timestamp
    data: ControllerRevokedData


class ParticipantJoinedEvent(TypedDict):
    id: str
    type: Literal["participant.joined"]
    createdAt: Timestamp
    data: ParticipantEventData


class ParticipantLeftEvent(TypedDict):
    id: str
    type: Literal["participant.left"]
    createdAt: Timestamp
    data: ParticipantEventData


class WebhookPausedEvent(TypedDict):
    id: str
    type: Literal["webhook.paused"]
    createdAt: Timestamp
    data: WebhookPausedData


class WebhookTestEvent(TypedDict):
    id: str
    type: Literal["webhook.test"]
    createdAt: Timestamp
    data: WebhookTestData


DroidHubWebhookEvent = Union[
    StreamLiveEvent,
    StreamHlsReadyEvent,
    StreamEndedEvent,
    StreamPausedEvent,
    StreamResumedEvent,
    StreamEstoppedEvent,
    StreamEstopClearedEvent,
    CameraConnectedEvent,
    CameraDisconnectedEvent,
    CameraHlsReadyEvent,
    CameraHlsRefusedEvent,
    ControllerAssignedEvent,
    ControllerRevokedEvent,
    ParticipantJoinedEvent,
    ParticipantLeftEvent,
    WebhookPausedEvent,
    WebhookTestEvent,
]
"""Any event DroidHub sends: narrow it by ``event["type"]``."""


class PlatformEvent(TypedDict):
    """
    Something that happened in one of the organisation's rooms: the same
    events webhooks deliver, kept 30 days. ``data`` is the matching webhook
    event's data (``StreamLiveData`` for ``stream.live``, and so on).
    """

    id: str
    """``evt_…``, the id its webhook delivery carries."""
    type: PlatformEventType
    roomId: Optional[str]
    """None for events that aren't about one room."""
    data: Dict[str, Any]
    createdAt: Timestamp


class EventPage(TypedDict):
    """One page of events, newest first. Pass ``next`` as ``before`` for the next page; None on the last one."""

    events: List[PlatformEvent]
    next: Optional[str]


# ------------------------------------------------------------ connecting


class GrantMediaVideo(TypedDict):
    resolution: VideoResolution
    width: int
    height: int
    framerate: Framerate
    maxBitrateKbps: int
    codec: VideoCodec
    simulcast: bool
    priority: VideoPriority


class GrantMediaAudio(TypedDict):
    quality: AudioQuality
    maxBitrateKbps: int
    dtx: bool
    echoCancellation: bool
    noiseSuppression: bool
    autoGainControl: bool


class GrantMedia(TypedDict):
    """
    What a connection grant carries so the SDK publishes the way the room is
    set up: concrete numbers only, never "auto".
    """

    video: GrantMediaVideo
    audio: GrantMediaAudio


class GrantLink(TypedDict):
    """Where to connect, and with what."""

    kind: str
    url: str
    token: str


class GrantRoom(TypedDict):
    id: str


class ConnectionGrant(TypedDict):
    """What it takes to join a room: where to connect, and the credentials."""

    data: Optional[GrantLink]
    """The WebSocket for messages, RPC, who's there and permissions. None from a server
    that has none: this SDK can't join it."""
    transport: Optional[GrantLink]
    """What carries video and audio. None when ``can`` has neither."""
    room: GrantRoom
    identity: str
    can: List[Capability]
    video: Optional[str]
    """The name this connection's video is published under, when it may publish video."""
    expiresAt: Timestamp
    """Join before this (never later than the stream key's expiry); once joined, the connection lasts until it ends."""
    media: NotRequired[GrantMedia]
    """How to publish video and audio, from the room's settings. Servers before media settings send none."""


# ------------------------------------------------------------ media settings

VideoResolution = Literal["360p", "480p", "540p", "720p", "1080p", "1440p", "2160p"]
"""Publish resolution. Landscape sizes: 360p is 640×360, up to 2160p at 3840×2160."""
Framerate = Literal[15, 24, 30, 60]
VideoCodec = Literal["auto", "h264", "vp8", "vp9", "av1"]
""""auto" lets each publisher pick (browsers and LiveKit's SDKs send VP8 by default)."""
VideoPriority = Literal["balanced", "framerate", "resolution"]
"""What a publisher keeps when bandwidth drops: some of both, its framerate, or its resolution."""
AudioQuality = Literal["speech", "music", "music_stereo", "studio"]
"""Opus bitrate: speech 24 kbps, music 48, music_stereo 64, studio 128."""
HlsResolution = Literal["480p", "720p", "1080p"]
HlsSegmentSeconds = Literal[1, 2, 4, 6]
"""HLS runs about three segments behind live."""
HlsAudioKbps = Literal[64, 96, 128, 160]


class VideoSettings(TypedDict, total=False):
    resolution: VideoResolution
    """Default: "720p"."""
    framerate: Framerate
    """Default: 30."""
    maxBitrateKbps: Union[int, Literal["auto"]]
    """150 to 20000 kbps, or "auto" for the resolution and framerate's own. Default: "auto"."""
    codec: VideoCodec
    """Default: "auto"."""
    simulcast: bool
    """Publish several layers so each viewer gets what its link carries. Default: True."""
    priority: VideoPriority
    """Default: "balanced"."""


class AudioSettings(TypedDict, total=False):
    quality: AudioQuality
    """Default: "speech"."""
    dtx: bool
    """Send almost nothing during silence. Default: True."""
    echoCancellation: bool
    """Browser capture processing; the Python SDK sends what it's given. Default: True for all three."""
    noiseSuppression: bool
    autoGainControl: bool


class HlsSettings(TypedDict, total=False):
    resolution: HlsResolution
    """Default: "720p"."""
    framerate: Framerate
    """Default: 30."""
    videoBitrateKbps: Union[int, Literal["auto"]]
    """500 to 12000 kbps, or "auto". Default: "auto"."""
    audioBitrateKbps: HlsAudioKbps
    """Default: 128."""
    segmentSeconds: HlsSegmentSeconds
    """Default: 1."""
    keep: bool
    """Keep recordings until you delete them, billed as storage. When off, a recording is deleted a
    day after it's written. Turning it on needs a card on file (``card_required``). Default: False."""


class RoomBehaviour(TypedDict, total=False):
    maxConnections: Union[int, Literal["unlimited"]]
    """Connections one room takes at once (1 to 10000), or "unlimited". The plan's limits still apply."""
    emptyTimeoutSeconds: int
    """How long an empty room stays open before its session ends, 10 to 900. Default: 300."""


class NewRooms(TypedDict, total=False):
    hls: HlsMode
    """What new API v2 rooms record to HLS when ``room.create`` doesn't say. Default: "off"."""


class MediaSettings(TypedDict, total=False):
    """
    How connections publish, how HLS records, and how a room behaves. Rooms
    inherit their organisation's settings, which inherit the platform defaults.
    As a patch (``settings.update``), set fields, or set one to None to inherit
    it again; fields left out don't change.
    """

    video: VideoSettings
    audio: AudioSettings
    hls: HlsSettings
    room: RoomBehaviour


class OrgMediaSettings(MediaSettings, total=False):
    """An organisation's settings: a room's, plus what new rooms start with."""

    newRooms: NewRooms


RoomSettingsPatch = Dict[str, Dict[str, Any]]
"""A settings change, shaped like MediaSettings: ``{"video": {"codec": "h264", "framerate": None}}``."""
OrgSettingsPatch = Dict[str, Dict[str, Any]]
"""A settings change, shaped like OrgMediaSettings."""


class OrgSettings(TypedDict):
    settings: OrgMediaSettings
    """The organisation's effective settings."""
    overrides: OrgMediaSettings
    """What the organisation set itself; everything else is the platform default."""


class RoomSettings(TypedDict):
    settings: MediaSettings
    """The room's effective settings."""
    overrides: MediaSettings
    """What the room set itself; everything else is its organisation's."""


# ------------------------------------------------------------ usage, audit


class ApiUsageRow(TypedDict):
    date: str
    keyKind: Literal["api", "stream"]
    keyId: str
    """The API key or stream key id; ``room:<id>`` for a room's original (v1) key."""
    requests: int
    errors: int
    """Requests answered with a 4xx or 5xx."""


class ApiUsageTotal(TypedDict):
    requests: int
    errors: int


# "from" is a Python keyword, so ApiUsage uses TypedDict's functional form:
# usage["from"] and usage["to"] are the first and last day counted, as YYYY-MM-DD.
ApiUsage = TypedDict(
    "ApiUsage",
    {"from": str, "to": str, "usage": List[ApiUsageRow], "total": ApiUsageTotal},
)
"""API requests per key per UTC day, as ``dh.org.usage()`` returns them. ``usage`` has
one entry per key and day that had requests, oldest first."""

AuditCategory = Literal["keys", "webhooks", "rooms", "members", "settings"]
"""What an audit entry can be filtered by."""


class AuditActor(TypedDict):
    type: Literal["user", "api_key", "stream_key", "platform"]
    id: Optional[str]
    name: Optional[str]


class AuditTarget(TypedDict):
    type: str
    id: Optional[str]
    name: Optional[str]


class AuditEntry(TypedDict):
    """One administrative change: who changed what, and how. Kept a year."""

    id: str
    action: str
    """``<resource>.<verb>``: ``api_key.created``, ``member.role_changed``, ``room.settings_updated``..."""
    actor: AuditActor
    target: Optional[AuditTarget]
    data: Dict[str, Any]
    """What changed: ``changes`` holds ``{field, from, to}`` for updates. Never secrets."""
    createdAt: Timestamp


class AuditPage(TypedDict):
    entries: List[AuditEntry]
    next: Optional[str]


class WebhookDeliveryPage(TypedDict):
    deliveries: List[WebhookDelivery]
    next: Optional[str]


class CreatedStreamKey(TypedDict):
    key: StreamKey
    streamKey: str
    """The secret (``dh_sk_…``), returned once: hand it to the app that connects."""


class RevokedStreamKey(TypedDict):
    key: StreamKey
    disconnected: int


class CreatedApiKey(TypedDict):
    key: ApiKey
    apiKey: str
    """The secret (``dh_api_…``), returned once."""


class RolledKeyPrevious(TypedDict):
    id: str
    expiresAt: Optional[Timestamp]


class RolledApiKey(TypedDict):
    key: ApiKey
    apiKey: str
    previous: RolledKeyPrevious


class CreatedInvitation(TypedDict):
    invitation: Invitation
    acceptUrl: str
    emailed: bool
    """False when no email went out: send them ``acceptUrl`` yourself."""


class DataSendResult(TypedDict):
    sent: bool
    """False when the room isn't open (nobody connected lately)."""
    bytes: NotRequired[int]
