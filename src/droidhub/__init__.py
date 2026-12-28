"""
droidhub: connect any app to a DroidHub room. Send video and audio in and get
them out, send and receive real-time data, call methods across the room, and
manage rooms, keys and orgs. What the video and data mean is up to your app.

Joining rooms needs LiveKit's Python SDK: ``pip install "droidhub[rtc]"``.
Managing rooms, keys and your organisation needs only ``pip install droidhub``.
"""

from . import types
from ._client import NOT_GIVEN, DroidHub, RoomHandle, Rooms
from ._connection import (
    AudioFormat,
    AudioFrame,
    ConnectionState,
    DataMessage,
    Failsafe,
    FailsafeReason,
    FailsafeState,
    FrameSource,
    LocalAudio,
    LocalVideo,
    Participant,
    RemoteAudio,
    RemoteVideo,
    RoomConnection,
    RpcContext,
    RpcHandler,
    VideoFrame,
)
from ._errors import DroidHubError
from ._livekit import LiveKitConnection

__version__ = "0.8.0"

__all__ = [
    "NOT_GIVEN",
    "AudioFormat",
    "AudioFrame",
    "ConnectionState",
    "DataMessage",
    "DroidHub",
    "DroidHubError",
    "Failsafe",
    "FailsafeReason",
    "FailsafeState",
    "FrameSource",
    "LiveKitConnection",
    "LocalAudio",
    "LocalVideo",
    "Participant",
    "RemoteAudio",
    "RemoteVideo",
    "RoomConnection",
    "RoomHandle",
    "Rooms",
    "RpcContext",
    "RpcHandler",
    "VideoFrame",
    "__version__",
    "types",
]
