"""
droidhub: connect any app to a DroidHub room. Send video and audio in and get
them out, send and receive real-time data, call methods across the room, and
manage rooms, keys and orgs. What the video and data mean is up to your app.

``pip install droidhub`` manages rooms, keys and your organisation, and joins
rooms for data. Video and audio need LiveKit's Python SDK as well:
``pip install "droidhub[rtc]"``.
"""

from . import types
from ._client import NOT_GIVEN, DroidHub, RoomHandle, Rooms
from ._connection import (
    AudioFormat,
    AudioFrame,
    ConnectionState,
    DataMessage,
    DisconnectReason,
    Failsafe,
    FailsafeReason,
    FailsafeState,
    FrameSource,
    LocalAudio,
    LocalVideo,
    Participant,
    Refusal,
    RemoteAudio,
    RemoteVideo,
    RpcContext,
    RpcHandler,
    VideoFrame,
)
from ._errors import DroidHubError
from ._room import RoomConnection

__version__ = "0.10.0"

__all__ = [
    "NOT_GIVEN",
    "AudioFormat",
    "AudioFrame",
    "ConnectionState",
    "DataMessage",
    "DisconnectReason",
    "DroidHub",
    "DroidHubError",
    "Failsafe",
    "FailsafeReason",
    "FailsafeState",
    "FrameSource",
    "LocalAudio",
    "LocalVideo",
    "Participant",
    "Refusal",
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
