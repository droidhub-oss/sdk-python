"""
Joining a room: a data link for messages, who's there and permissions, and a
media session for video and audio, when the grant has any. Neither knows about
the other, so what carries the media can change on its own.
"""

from __future__ import annotations

import asyncio
from typing import (
    TYPE_CHECKING,
    Any,
    Awaitable,
    Callable,
    Dict,
    List,
    Mapping,
    NoReturn,
    Optional,
    Sequence,
    Set,
    Tuple,
    TypeVar,
    Union,
    overload,
)

from typing_extensions import Protocol

from ._connection import (
    AudioFormat,
    ConnectionState,
    FrameSource,
    LocalAudio,
    LocalVideo,
    Off,
    Participant,
    RemoteAudio,
    RemoteVideo,
    RpcHandler,
    on_or_decorate,
)
from ._core import ConnectionCore, require_capability
from ._errors import DroidHubError
from ._failsafe import DeviceFailsafe
from ._link import DataLink
from ._livekit import join_livekit

if TYPE_CHECKING:
    from .types import Capability, ConnectionGrant, GrantMedia, PauseState

_F = TypeVar("_F", bound=Callable[..., Any])
_H = TypeVar("_H", bound=RpcHandler)

__all__ = ["MediaAdapter", "MediaSession", "RoomConnection", "join_room"]


class MediaSession(Protocol):
    """Video and audio in one room, over one kind of transport."""

    async def publish_video(self, source: Any, **options: Any) -> LocalVideo: ...
    async def publish_audio(self, source: Any, **options: Any) -> LocalAudio: ...
    def videos(self) -> List[RemoteVideo]: ...
    def sounds(self) -> List[RemoteAudio]: ...
    async def disconnect(self) -> None: ...


MediaAdapter = Callable[["ConnectionGrant", ConnectionCore], Awaitable[MediaSession]]
"""Joins a room's media, and tells the core about it. One per transport kind (LiveKit today)."""

_adapters: Dict[str, MediaAdapter] = {"livekit": join_livekit}


class _NoMedia:
    """What a connection that joined for data alone has in place of media."""

    def __init__(self, core: ConnectionCore) -> None:
        self._core = core

    async def publish_video(self, source: Any, **options: Any) -> LocalVideo:
        self._refuse("video.publish")

    async def publish_audio(self, source: Any, **options: Any) -> LocalAudio:
        self._refuse("audio.publish")

    def _refuse(self, capability: Capability) -> NoReturn:
        require_capability(self._core.can, capability)
        raise DroidHubError(
            "media_fixed", "This connection joined for data alone. Connect again to add video or audio.", 409
        )

    def videos(self) -> List[RemoteVideo]:
        return []

    def sounds(self) -> List[RemoteAudio]:
        return []

    async def disconnect(self) -> None:
        pass


async def _join_media(grant: ConnectionGrant, core: ConnectionCore, media: Optional[MediaAdapter]) -> MediaSession:
    transport = grant["transport"]
    if transport is None:
        return _NoMedia(core)
    adapter = media or _adapters.get(transport["kind"])
    if adapter is None:
        raise DroidHubError(
            "unsupported_transport",
            f'This version of droidhub can\'t carry video and audio over "{transport["kind"]}". Update it.',
        )
    return await adapter(grant, core)


_leaving: Set[asyncio.Future[None]] = set()
"""Joins that failed, letting go of the half that worked."""


async def join_room(grant: ConnectionGrant, media: Optional[MediaAdapter] = None) -> RoomConnection:
    """Join the room a grant is for. Both parts are up when it returns, or neither is."""
    data = grant.get("data")
    if data is None:
        raise DroidHubError(
            "unsupported_transport", "This DroidHub server has no data service, which this version of droidhub needs."
        )
    if data["kind"] != "websocket":
        raise DroidHubError(
            "unsupported_transport", f'This version of droidhub can\'t carry data over "{data["kind"]}". Update it.'
        )
    core = ConnectionCore(dict(grant))
    core.link = link = DataLink(data["url"], data["token"], core)
    joining = asyncio.ensure_future(_join_media(grant, core, media))

    async def leave_media() -> None:
        # One still joining is left as soon as it has joined.
        await (await joining).disconnect()

    async def leave() -> None:
        await asyncio.gather(link.close(), leave_media(), return_exceptions=True)

    core.on_end = leave
    try:
        # Shielded: LiveKit has no way to give up a join halfway.
        session, _ = await asyncio.gather(asyncio.shield(joining), link.open())
    except BaseException:
        left = asyncio.ensure_future(leave())
        _leaving.add(left)
        left.add_done_callback(_leaving.discard)
        raise
    if core.state == "disconnected":
        raise DroidHubError("connect_failed", "The connection was closed while joining.")
    # A moment later, so handlers added right after `await connect()` miss nothing.
    asyncio.get_running_loop().call_later(0.01, core.start)
    return RoomConnection(core, session)


# --------------------------------------------------------------- namespaces


class _Video:
    def __init__(self, core: ConnectionCore, session: MediaSession) -> None:
        self._core = core
        self._session = session

    async def publish(
        self,
        source: Union[FrameSource, Mapping[str, int], Any],
        *,
        resolution: Optional[str] = None,
        framerate: Optional[float] = None,
        max_bitrate_kbps: Optional[float] = None,
        codec: Optional[str] = None,
        simulcast: Optional[bool] = None,
        priority: Optional[str] = None,
    ) -> LocalVideo:
        """
        Publish this connection's video: say how big its frames are
        (``FrameSource(width, height)``), then ``push_frame()`` each one.
        Needs video.publish. Publishes the way the room's settings say
        (``conn.media``); the options override them for this publish.
        """
        return await self._session.publish_video(
            source,
            resolution=resolution,
            framerate=framerate,
            max_bitrate_kbps=max_bitrate_kbps,
            codec=codec,
            simulcast=simulcast,
            priority=priority,
        )

    def streams(self) -> List[RemoteVideo]:
        """Video received so far that's still being published. Needs video.receive."""
        return self._session.videos()

    @overload
    def on(self, event: str, handler: None = None) -> Callable[[_F], _F]: ...
    @overload
    def on(self, event: str, handler: Callable[..., Any]) -> Off: ...
    def on(self, event: str, handler: Optional[Callable[..., Any]] = None) -> Any:
        """``"stream"``: someone's video arrived; ``"ended"``: it stopped."""
        return on_or_decorate(lambda fn: self._core.videos.on(event, fn), handler)


class _Audio:
    def __init__(self, core: ConnectionCore, session: MediaSession) -> None:
        self._core = core
        self._session = session

    async def publish(
        self,
        source: Union[AudioFormat, Mapping[str, int], Any],
        *,
        quality: Optional[str] = None,
        dtx: Optional[bool] = None,
        echo_cancellation: Optional[bool] = None,
        noise_suppression: Optional[bool] = None,
        auto_gain_control: Optional[bool] = None,
    ) -> LocalAudio:
        """
        Publish this connection's sound: say its format
        (``AudioFormat(sample_rate, channels)``), then ``await push_frame()``.
        Needs audio.publish. Publishes the way the room's settings say; the
        options override them. Capture processing (echo cancellation and the
        rest) belongs to browsers: Python sends the sound it's given.
        """
        return await self._session.publish_audio(
            source,
            quality=quality,
            dtx=dtx,
            echo_cancellation=echo_cancellation,
            noise_suppression=noise_suppression,
            auto_gain_control=auto_gain_control,
        )

    def streams(self) -> List[RemoteAudio]:
        """Sound received so far that's still being published. Needs audio.receive."""
        return self._session.sounds()

    @property
    def blocked(self) -> bool:
        """Browsers only: always False in Python."""
        return False

    async def unblock(self) -> None:
        """Browsers only: nothing to do in Python."""

    @overload
    def on(self, event: str, handler: None = None) -> Callable[[_F], _F]: ...
    @overload
    def on(self, event: str, handler: Callable[..., Any]) -> Off: ...
    def on(self, event: str, handler: Optional[Callable[..., Any]] = None) -> Any:
        """``"stream"`` / ``"ended"`` with a RemoteAudio; ``"blocked"`` never fires in Python."""
        return on_or_decorate(lambda fn: self._core.audios.on(event, fn), handler)


class _Data:
    def __init__(self, core: ConnectionCore) -> None:
        self._core = core

    async def send(
        self,
        topic: str,
        payload: Union[bytes, bytearray, memoryview, str],
        *,
        to: Optional[Sequence[str]] = None,
        reliable: Optional[bool] = None,
    ) -> None:
        """
        Send on a topic. Needs data.publish. Fails with ``room_paused`` while
        the room is paused, and ``not_connected`` while the link is down. Every
        message arrives, in order, unless ``reliable=False``: that's for what
        the next message replaces (a stream of positions), so while a link is
        slow only the newest on each topic is kept. ``to``: only these
        identities receive it.
        """
        await self._core.send(topic, payload, to=to, reliable=reliable)

    @overload
    def on(self, topic: str, handler: None = None) -> Callable[[_F], _F]: ...
    @overload
    def on(self, topic: str, handler: Callable[..., Any]) -> Off: ...
    def on(self, topic: str, handler: Optional[Callable[..., Any]] = None) -> Any:
        """Receive one topic, or every topic with "*"."""
        return on_or_decorate(lambda fn: self._core.messages.on(topic, fn), handler)


class _RpcApi:
    """
    Request and response over the room's data link: call a method on another
    connection and await its answer. Both sides need data.publish. Payloads
    are JSON.
    """

    def __init__(self, core: ConnectionCore) -> None:
        self._core = core

    async def call(self, identity: str, method: str, payload: Any = None, *, timeout_ms: Optional[float] = None) -> Any:
        """Call ``method`` on the connection named ``identity``. Raises rpc_timeout if it
        doesn't answer within ``timeout_ms`` (default 10000)."""
        return await self._core.rpc.call(identity, method, payload, timeout_ms)

    @overload
    def handle(self, method: str, handler: None = None) -> Callable[[_H], _H]: ...
    @overload
    def handle(self, method: str, handler: RpcHandler) -> Off: ...
    def handle(self, method: str, handler: Optional[RpcHandler] = None) -> Any:
        """Answer ``method`` for anyone who calls it. One handler per method; a new one replaces
        the old. Returns the function that removes it; ``@conn.rpc.handle("method")`` decorates."""
        if handler is not None:
            return self._core.rpc.handle(method, handler)

        def decorator(fn: RpcHandler) -> RpcHandler:
            self._core.rpc.handle(method, fn)
            return fn

        return decorator


# --------------------------------------------------------------- connection


class RoomConnection:
    """A live connection to a room."""

    def __init__(self, core: ConnectionCore, session: MediaSession) -> None:
        self._core = core
        self.video = _Video(core, session)
        self.audio = _Audio(core, session)
        self.data = _Data(core)
        self.rpc = _RpcApi(core)

    def __repr__(self) -> str:
        return f"RoomConnection(room_id={self.room_id!r}, identity={self.identity!r}, state={self.state!r})"

    async def __aenter__(self) -> RoomConnection:
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.disconnect()

    @property
    def room_id(self) -> str:
        return self._core.room_id

    @property
    def identity(self) -> str:
        return self._core.identity

    @property
    def can(self) -> Tuple[Capability, ...]:
        """What this connection may do now. It follows changes your server makes with
        ``room.participants.update()``; the "capabilities" event says when."""
        return self._core.can  # type: ignore[return-value]

    @property
    def state(self) -> ConnectionState:
        return self._core.state

    @property
    def paused(self) -> Optional[PauseState]:
        """Set while the room is paused: nobody can send data until it's resumed."""
        return self._core.paused

    @property
    def media(self) -> Optional[GrantMedia]:
        """How the room asks connections to publish, from its settings. publish() applies it;
        per-call options override it. None with servers that don't send it."""
        return self._core.media  # type: ignore[return-value]

    def participants(self) -> List[Participant]:
        """Everyone else in the room right now."""
        return self._core.participants()

    def failsafe(self, *, topics: Optional[Sequence[str]] = None, timeout_ms: Optional[float] = None) -> DeviceFailsafe:
        """
        For devices: say when to stop moving. Data on ``topics`` is input; the
        failsafe stops after ``timeout_ms`` (default 500) without any, when its
        sender leaves, when the room is paused and when the link drops.
        Messages still reach your handlers: check ``state == "active"`` to
        ignore input while stopped.
        """
        return self._core.failsafe(topics=topics, timeout_ms=timeout_ms)

    @overload
    def on(self, event: str, handler: None = None) -> Callable[[_F], _F]: ...
    @overload
    def on(self, event: str, handler: Callable[..., Any]) -> Off: ...
    def on(self, event: str, handler: Optional[Callable[..., Any]] = None) -> Any:
        """
        ``participant.joined``, ``participant.left``, ``participant.updated``
        (a Participant); ``capabilities`` (this connection's new ``can``);
        ``paused`` (since when and why, or None when the room is resumed);
        ``refused`` (a Refusal: a message you sent wasn't carried);
        ``reconnecting``, ``reconnected``; ``disconnected`` (a
        DisconnectReason). Returns the function that unsubscribes;
        ``@conn.on("event")`` decorates.
        """
        return on_or_decorate(lambda fn: self._core.events.on(event, fn), handler)

    async def disconnect(self) -> None:
        self._core.end("client")
        if self._core.released is not None:
            await asyncio.shield(self._core.released)
