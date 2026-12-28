"""What a live connection to a room hands your app, and the transport registry."""

from __future__ import annotations

import json as _json
from dataclasses import dataclass, field
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Dict,
    List,
    Optional,
    Sequence,
    Tuple,
    Union,
)

from typing_extensions import Literal, Protocol

if TYPE_CHECKING:
    from .types import Capability, ConnectionGrant, EstopState, GrantMedia

ConnectionState = Literal["connected", "reconnecting", "disconnected"]
"""The connection's link to the room."""

FailsafeReason = Literal["timeout", "sender_left", "estop", "reconnecting", "disconnected"]
"""Why a device should stop: no input for ``timeout_ms``, the connection that was
sending it left, the room's e-stop, or this connection's link dropping or ending."""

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
    through the API (``room.data.send``), or when it can't be told: for what a
    newcomer sends in its first moments, before the room has announced it."""
    bytes: bytes

    def text(self) -> str:
        return self.bytes.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return _json.loads(self.bytes.decode("utf-8"))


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
        stop: on silence or the sender leaving while active, and on the e-stop or
        the link dropping at any time. If the room is already e-stopped when the
        failsafe is made, it fires right away. ``"resume"``: input arrived again
        after a stop, with the link up and no e-stop.
        """
        ...

    def close(self) -> None:
        """Stop watching. A disconnect closes it too."""
        ...


class RoomConnection(Protocol):
    """A live connection to a room. ``LiveKitConnection`` is the implementation."""

    @property
    def room_id(self) -> str: ...

    @property
    def identity(self) -> str: ...

    @property
    def can(self) -> Tuple["Capability", ...]: ...

    @property
    def state(self) -> ConnectionState: ...

    @property
    def estop(self) -> Optional["EstopState"]: ...

    @property
    def media(self) -> Optional["GrantMedia"]: ...

    def participants(self) -> List[Participant]: ...

    def failsafe(self, *, topics: Optional[Sequence[str]] = None, timeout_ms: Optional[float] = None) -> Failsafe: ...

    def on(self, event: str, handler: Optional[Callable[..., Any]] = None) -> Any: ...

    async def disconnect(self) -> None: ...


TransportAdapter = Callable[["ConnectionGrant"], Awaitable[Any]]
"""Turns a grant into a live connection. One per transport kind (LiveKit today)."""

_adapters: Dict[str, TransportAdapter] = {}


def register_transport(kind: str, adapter: TransportAdapter) -> None:
    _adapters[kind] = adapter


def transport_for(kind: str) -> Optional[TransportAdapter]:
    return _adapters.get(kind)


def on_or_decorate(subscribe: Callable[[Callable[..., Any]], Off], handler: Optional[Callable[..., Any]]) -> Any:
    """``on(event, handler)`` returns the function that unsubscribes; ``@on(event)`` decorates."""

    ...
    if handler is not None:
        return subscribe(handler)

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        subscribe(fn)
        return fn

    return decorator
