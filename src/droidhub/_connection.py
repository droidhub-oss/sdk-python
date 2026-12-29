"""What a live connection to a room hands your app."""

from __future__ import annotations

import json as _json
from dataclasses import dataclass, field
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    List,
    Optional,
    Union,
)

from typing_extensions import Literal, Protocol

from ._errors import DroidHubError

if TYPE_CHECKING:
    from .types import Capability

ConnectionState = Literal["connected", "reconnecting", "disconnected"]
"""The connection's link to the room."""

DisconnectReason = Literal["client", "superseded", "removed", "room_closed", "server_shutdown", "network"]
"""Why a connection ended: this side left (``client``), the same identity
connected again elsewhere (``superseded``), the API removed it or its key was
revoked (``removed``), the room is gone (``room_closed``), or the link was lost
for good (``network``, ``server_shutdown``)."""

FailsafeReason = Literal["timeout", "sender_left", "paused", "reconnecting", "disconnected"]
"""Why a device should stop: no input for ``timeout_ms``, the connection that was
sending it left, the room being paused, or this connection's link dropping or ending."""

FailsafeState = Literal["idle", "active", "stopped"]
""""idle" until the first input, "active" while input arrives, "stopped" from a stop until input comes back."""

Off = Callable[[], None]
"""Call it to stop listening."""


@dataclass
class Participant:
    """Someone else in the room."""

    identity: str
    name: Optional[str] = None
    can: List["Capability"] = field(default_factory=list)
    """What their connection may do, when the platform knows."""
    video: Optional[str] = None
    """The name their video is published under, if they publish video."""


@dataclass
class DataMessage:
    """A data message received in a room."""

    topic: str
    from_: Optional[str]
    """Sender's identity (``from`` is a Python keyword). None when a server sent it
    through the API (``room.data.send``)."""
    bytes: bytes

    def text(self) -> str:
        return self.bytes.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return _json.loads(self.bytes.decode("utf-8"))


@dataclass
class Refusal:
    """A message you sent that wasn't carried."""

    topic: str
    error: DroidHubError
    """Its ``code`` is ``rate_limited``, or what ``send()`` would say, when that
    changed while the message was on its way."""


@dataclass
class VideoFrame:
    """One video frame: tightly packed RGBA bytes, 4 per pixel."""

    width: int
    height: int
    data: Union[bytes, bytearray, memoryview]
    format: Literal["rgba"] = "rgba"


@dataclass
class FrameSource:
    """Publish raw frames: say how big they are, then push them."""

    width: int
    height: int


@dataclass
class AudioFrame:
    """One chunk of sound: 16-bit PCM, interleaved when there are several channels."""

    sample_rate: int
    channels: int
    samples: Any
    """channels × samples-per-channel signed 16-bit values: a memoryview of format "h",
    an array.array("h"), a numpy int16 array, or the raw little-endian bytes."""


@dataclass
class AudioFormat:
    """Publish raw sound: say its format, then push frames in it."""

    sample_rate: int
    channels: int


@dataclass
class RpcContext:
    """Who's calling an RPC method."""

    from_: str


RpcHandler = Callable[[Any, RpcContext], Union[Any, Awaitable[Any]]]
"""Answers one RPC method. Return a JSON-serialisable value (or await to one);
raise to fail the call. A DroidHubError's code reaches the caller."""


class LocalVideo(Protocol):
    """The video this connection publishes."""

    @property
    def name(self) -> str: ...

    def push_frame(self, frame: VideoFrame) -> None:
        """Send one frame. Frames go out as fast as you push them."""

        ...

    async def stop(self) -> None: ...


class RemoteVideo(Protocol):
    """Someone else's video, received in this room."""

    @property
    def from_(self) -> str:
        """Identity of the connection publishing it."""
        ...

    @property
    def name(self) -> str: ...

    def frames(self) -> AsyncIterator[VideoFrame]:
        """The frames as they arrive, in RGBA."""

        ...

    def attach(self, element: Any = None) -> Any:
        """Browser only: raises ``unsupported``. Read ``frames()``."""
        ...


class LocalAudio(Protocol):
    """The sound this connection publishes."""

    async def push_frame(self, frame: AudioFrame) -> None:
        """Send one frame, in the format given at publish. Returns once it's
        queued: await it to pace a file or a generator at real time."""

    async def mute(self) -> None:
        """Stop sending sound without unpublishing. Frames pushed meanwhile are dropped."""

    async def unmute(self) -> None: ...

    @property
    def muted(self) -> bool: ...

    async def stop(self) -> None: ...


class RemoteAudio(Protocol):
    """Someone else's sound, received in this room."""

    @property
    def from_(self) -> str: ...

    def frames(self, sample_rate: int = 48000, channels: int = 1) -> AsyncIterator[AudioFrame]:
        """The sound as it arrives, as 16-bit PCM. Default: 48000 Hz, mono."""

        ...

    def attach(self, element: Any = None) -> Any:
        """Browser only: raises ``unsupported``. Read ``frames()``."""
        ...


class Failsafe(Protocol):
    """Tells a device when to stop moving, and when input is back."""

    @property
    def state(self) -> FailsafeState: ...

    @property
    def reason(self) -> Optional[FailsafeReason]:
        """Why it stopped, while it's stopped."""
        ...

    def on(self, event: Literal["stop", "resume"], handler: Optional[Callable[..., Any]] = None) -> Any:
        """
        ``"stop"`` (handler gets the reason): stop the actuators. Fires once per
        stop: on silence or the sender leaving while active, and on the room being
        paused or the link dropping at any time. If the room is already paused
        when the failsafe is made, it fires right away. ``"resume"``: input
        arrived again after a stop, with the link up and the room not paused.
        """
        ...

    def close(self) -> None:
        """Stop watching. A disconnect closes it too."""
        ...


def on_or_decorate(subscribe: Callable[[Callable[..., Any]], Off], handler: Optional[Callable[..., Any]]) -> Any:
    """``on(event, handler)`` returns the function that unsubscribes; ``@on(event)`` decorates."""
    if handler is not None:
        return subscribe(handler)

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        subscribe(fn)
        return fn

    return decorator
