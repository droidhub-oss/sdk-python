"""
LiveKit (WebRTC) from Python, through LiveKit's Python SDK (the ``livekit``
package, installed by ``pip install "droidhub[rtc]"``). Its native library
loads when the first connection is made, so an app that only manages rooms
never needs it.
"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import contextmanager
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Dict,
    Iterator,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    TypeVar,
    Union,
    overload,
)

from ._connection import (
    AudioFormat,
    AudioFrame,
    ConnectionState,
    FrameSource,
    Off,
    Participant,
    RpcHandler,
    VideoFrame,
    on_or_decorate,
    register_transport,
)
from ._core import ConnectionCore, MediaPermission, data_message, participant_from, require_capability
from ._errors import DroidHubError
from ._failsafe import DeviceFailsafe
from ._hub import logger
from ._media import AudioPlan, VideoPlan, _round, audio_plan, video_plan

if TYPE_CHECKING:
    from .types import Capability, ConnectionGrant, EstopState, GrantMedia

_F = TypeVar("_F", bound=Callable[..., Any])
_H = TypeVar("_H", bound=RpcHandler)
_T = TypeVar("_T")

__all__ = ["LiveKitConnection", "audio_publish_options", "connect_livekit", "video_publish_options"]


def _load_livekit() -> Any:
    try:
        from livekit import rtc
    except ImportError as err:
        missing = getattr(err, "name", None) in ("livekit", "livekit.rtc") or "livekit" in str(err)
        raise DroidHubError(
            "missing_dependency",
            'Joining a room needs LiveKit\'s Python SDK: pip install "droidhub[rtc]"'
            if missing
            else f"LiveKit's Python SDK didn't load on this platform: {err}",
        ) from err
    except Exception as err:  # the native library failed to load
        raise DroidHubError("missing_dependency", f"LiveKit's Python SDK didn't load on this platform: {err}") from err
    _quiet_livekit()
    return rtc


class _QuietWebRTC(logging.Filter):
    """
    LiveKit forwards libwebrtc's own notes (codec tables, encoder setup, a
    few hundred lines per join) as warnings on the "livekit" logger. Keep its
    errors and everything LiveKit itself says; drop the rest.
    """

    def filter(self, record: logging.LogRecord) -> bool:
        args = record.args
        target = args[0] if isinstance(args, tuple) and args else None
        return not (target == "libwebrtc" and record.levelno < logging.ERROR)


_QUIET = _QuietWebRTC()


def _quiet_livekit() -> None:
    """DROIDHUB_RTC_LOG_LEVEL ("debug", "info"...) sets the "livekit" logger's level and keeps every line."""
    lk_logger = logging.getLogger("livekit")
    level = os.environ.get("DROIDHUB_RTC_LOG_LEVEL")
    if level:
        lk_logger.removeFilter(_QUIET)
        lk_logger.setLevel(level.upper())
        if level.lower() == "debug":
            os.environ.setdefault("LIVEKIT_RTC_DEBUG", "1")
    elif _QUIET not in lk_logger.filters:
        lk_logger.addFilter(_QUIET)


async def _adapter(grant: ConnectionGrant) -> LiveKitConnection:
    return await connect_livekit(_load_livekit(), grant)


register_transport("livekit", _adapter)


async def connect_livekit(rtc: Any, grant: ConnectionGrant) -> LiveKitConnection:
    """Join a room with this ``livekit.rtc`` module (the tests hand in a stand-in)."""
    room: Any = None
    try:
        room = rtc.Room()
        # Listen before joining: tracks already in the room are subscribed as the
        # join completes, and their events would be missed otherwise.
        connection = LiveKitConnection(rtc, room, grant)
        # The connection subscribes to each kind it may receive (_subscriptions()),
        # and follows its capabilities when they change.
        await room.connect(
            grant["transport"]["url"],
            grant["transport"]["token"],
            rtc.RoomOptions(auto_subscribe=False, dynacast=False),
        )
        connection._joined()
    except Exception as err:
        if room is not None:
            await _leave(room)  # it may have joined before something failed
        raise DroidHubError("connect_failed", f"Couldn't join the room: {_reason_of(err)}") from err
    return connection


async def _leave(room: Any) -> None:
    """Leave a room. There's nothing an app can do about a failure here, so it's logged, not raised."""
    try:
        await room.disconnect()
    except Exception:
        logger.warning("[droidhub] leaving the room failed", exc_info=True)


def _reason_of(err: BaseException) -> str:
    """What an exception says; its name when it says nothing (LiveKit's assertions)."""
    return str(err) or type(err).__name__


# ------------------------------------------------------------ media handles

# WebRTC aborts the whole process on a frame with a side shorter than this.
_MIN_SIDE = 4


def _check_size(width: float, height: float) -> None:
    if width < _MIN_SIDE or height < _MIN_SIDE:
        raise DroidHubError(
            "invalid_request", f"Video frames are at least {_MIN_SIDE}x{_MIN_SIDE} pixels, not {width}x{height}."
        )


class _LocalVideo:
    def __init__(self, rtc: Any, conn: LiveKitConnection, name: str, source: Any, publication: Any) -> None:
        self._rtc = rtc
        self._conn = conn
        self._source = source
        self._publication = publication
        self.name = name

    def push_frame(self, frame: VideoFrame) -> None:
        """Send one frame (RGBA). Frames go out as fast as you push them."""
        try:
            _check_size(frame.width, frame.height)
            data = (
                frame.data
                if isinstance(frame.data, (bytes, bytearray, memoryview))
                else memoryview(frame.data).cast("B")
            )
            self._source.capture_frame(
                self._rtc.VideoFrame(frame.width, frame.height, self._rtc.VideoBufferType.RGBA, data)
            )
        except DroidHubError:
            raise
        except Exception as err:
            raise DroidHubError("invalid_request", _reason_of(err)) from err

    async def stop(self) -> None:
        """Unpublish. Does nothing once it's stopped or the connection has ended."""
        await self._conn._unpublish(self._publication, "video")


class _LocalAudio:
    def __init__(self, rtc: Any, conn: LiveKitConnection, fmt: AudioFormat, source: Any, publication: Any) -> None:
        self._rtc = rtc
        self._conn = conn
        self._format = fmt
        self._source = source
        self._publication = publication
        self._muted = False
        self._stopped = False

    @property
    def muted(self) -> bool:
        return self._muted

    async def push_frame(self, frame: AudioFrame) -> None:
        """Send one frame, in the format given at publish. Returns once it's queued:
        await it to pace a file or a generator at real time."""
        rate, channels = self._format.sample_rate, self._format.channels
        if frame.sample_rate != rate or frame.channels != channels:
            raise DroidHubError(
                "invalid_request",
                f"This audio was published as {rate} Hz, {channels} channel(s); push frames in that format.",
            )
        if self._muted or self._stopped:
            return
        try:
            view = memoryview(frame.samples)
            data = view.cast("B") if view.format != "B" else view
            per_channel = (data.nbytes // 2) // channels
            await self._source.capture_frame(self._rtc.AudioFrame(data, rate, channels, per_channel))
        except Exception as err:
            raise DroidHubError("invalid_request", _reason_of(err)) from err

    async def mute(self) -> None:
        """Stop sending sound without unpublishing. Frames pushed meanwhile are dropped."""
        self._muted = True
        if self._stopped:
            return
        try:
            self._source.clear_queue()
        except Exception:
            pass  # up to a second of queued sound plays out; everything after it is dropped

    async def unmute(self) -> None:
        self._muted = False

    async def stop(self) -> None:
        """Unpublish. Does nothing once it's stopped or the connection has ended."""
        self._stopped = True
        try:
            await self._conn._unpublish(self._publication, "sound")
        finally:
            try:
                await self._source.aclose()
            except Exception:
                pass


class _RemoteVideo:
    def __init__(self, rtc: Any, conn: LiveKitConnection, track: Any, sender: str, name: str) -> None:
        self._rtc = rtc
        self._conn = conn
        self._track = track
        self.from_ = sender
        """Identity of the connection publishing it."""
        self.name = name

    def __repr__(self) -> str:
        return f"RemoteVideo(from_={self.from_!r}, name={self.name!r})"

    async def frames(self) -> AsyncIterator[VideoFrame]:
        """
        The frames as they arrive, in RGBA. Stopping the loop early closes the
        native stream. The loop doesn't end when the sender stops publishing:
        no more frames come. ``conn.video.on("ended", ...)`` says so.
        """
        rtc = self._rtc
        with self._conn._livekit_errors("invalid_request", "Couldn't read this video"):
            stream = rtc.VideoStream(self._track, format=rtc.VideoBufferType.RGBA)
        try:
            async for event in stream:
                frame = event.frame
                if frame.type != rtc.VideoBufferType.RGBA:
                    with self._conn._livekit_errors("invalid_request", "Couldn't read this video"):
                        frame = frame.convert(rtc.VideoBufferType.RGBA)
                yield VideoFrame(width=frame.width, height=frame.height, data=frame.data, format="rgba")
        finally:
            try:
                await stream.aclose()
            except Exception:
                pass

    def attach(self, element: Any = None) -> Any:
        raise DroidHubError("unsupported", "attach() plays video in a browser; in Python, read frames().")


class _RemoteAudio:
    def __init__(self, rtc: Any, conn: LiveKitConnection, track: Any, sender: str) -> None:
        self._rtc = rtc
        self._conn = conn
        self._track = track
        self.from_ = sender
        """Identity of the connection publishing it."""

    def __repr__(self) -> str:
        return f"RemoteAudio(from_={self.from_!r})"

    async def frames(self, sample_rate: int = 48000, channels: int = 1) -> AsyncIterator[AudioFrame]:
        """The sound as it arrives, as 16-bit PCM. Default: 48000 Hz, mono. Stopping the
        loop early closes the native stream."""
        with self._conn._livekit_errors("invalid_request", "Couldn't read this sound"):
            stream = self._rtc.AudioStream(self._track, sample_rate=sample_rate, num_channels=channels)
        try:
            async for event in stream:
                frame = event.frame
                yield AudioFrame(sample_rate=frame.sample_rate, channels=frame.num_channels, samples=frame.data)
        finally:
            try:
                await stream.aclose()
            except Exception:
                pass

    def attach(self, element: Any = None) -> Any:
        raise DroidHubError("unsupported", "attach() plays sound in a browser; in Python, read frames().")


# --------------------------------------------------------------- namespaces


class _Video:
    def __init__(self, conn: LiveKitConnection) -> None:
        self._conn = conn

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
    ) -> _LocalVideo:
        """
        Publish this connection's video: say how big its frames are
        (``FrameSource(width, height)``), then ``push_frame()`` each one.
        Needs video.publish. Publishes the way the room's settings say
        (``conn.media``); the options override them for this publish.
        """
        return await self._conn._publish_video(
            source,
            resolution=resolution,
            framerate=framerate,
            max_bitrate_kbps=max_bitrate_kbps,
            codec=codec,
            simulcast=simulcast,
            priority=priority,
        )

    def streams(self) -> List[_RemoteVideo]:
        """Video received so far that's still being published. Needs video.receive."""
        return list(self._conn._remote.values())

    @overload
    def on(self, event: str, handler: None = None) -> Callable[[_F], _F]: ...
    @overload
    def on(self, event: str, handler: Callable[..., Any]) -> Off: ...
    def on(self, event: str, handler: Optional[Callable[..., Any]] = None) -> Any:
        """``"stream"``: someone's video arrived; ``"ended"``: it stopped."""
        return on_or_decorate(lambda fn: self._conn._core.videos.on(event, fn), handler)


class _Audio:
    def __init__(self, conn: LiveKitConnection) -> None:
        self._conn = conn

    async def publish(
        self,
        source: Union[AudioFormat, Mapping[str, int], Any],
        *,
        quality: Optional[str] = None,
        dtx: Optional[bool] = None,
        echo_cancellation: Optional[bool] = None,
        noise_suppression: Optional[bool] = None,
        auto_gain_control: Optional[bool] = None,
    ) -> _LocalAudio:
        """
        Publish this connection's sound: say its format
        (``AudioFormat(sample_rate, channels)``), then ``await push_frame()``.
        Needs audio.publish. Publishes the way the room's settings say; the
        options override them. Capture processing (echo cancellation and the
        rest) belongs to browsers: Python sends the sound it's given.
        """
        return await self._conn._publish_audio(
            source,
            quality=quality,
            dtx=dtx,
            echo_cancellation=echo_cancellation,
            noise_suppression=noise_suppression,
            auto_gain_control=auto_gain_control,
        )

    def streams(self) -> List[_RemoteAudio]:
        """Sound received so far that's still being published. Needs audio.receive."""
        return list(self._conn._sounds.values())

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
        return on_or_decorate(lambda fn: self._conn._core.audios.on(event, fn), handler)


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
        Send on a topic. Needs data.publish, and fails while the room is
        e-stopped. Reliable messages (the default) arrive in order and are
        retried; lossy ones (``reliable=False``) are faster and may drop, which
        suits a stream of positions. ``to``: only these identities receive it.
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
    Request and response over the room's data channel: call a method on
    another connection and await its answer. Both sides need data.publish.
    Payloads are JSON.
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


def _permission_of(participant: Any) -> Optional[MediaPermission]:
    """The media server's current permission for a participant, when LiveKit has it."""
    permission = getattr(participant, "permissions", None)
    if permission is None:
        return None
    try:
        if permission.ByteSize() == 0:  # not sent yet
            return None
    except AttributeError:
        pass
    sources = [int(s) for s in getattr(permission, "can_publish_sources", [])]
    return MediaPermission(
        can_publish=bool(permission.can_publish),
        can_subscribe=bool(permission.can_subscribe),
        # TrackSource: 1 camera, 2 microphone (protocol numbering).
        sources="all"
        if not sources
        else ["camera" if s == 1 else "microphone" if s == 2 else "other" for s in sources],
    )


class LiveKitConnection:
    """A live connection to a room."""

    def __init__(self, rtc: Any, room: Any, grant: ConnectionGrant) -> None:
        self._rtc = rtc
        self._room = room
        self._grant = grant
        self._remote: Dict[str, _RemoteVideo] = {}
        self._sounds: Dict[str, _RemoteAudio] = {}

        async def send_data(topic: str, data: bytes, to: Optional[List[str]], reliable: bool) -> None:
            with self._livekit_errors("send_failed", "Couldn't send"):
                # A list, not None: LiveKit before 1.4.0 can't take None. Empty means everyone.
                await self._local.publish_data(data, reliable=reliable, topic=topic, destination_identities=to or [])

        core = self._core = ConnectionCore(dict(grant), send_data)

        def own(participant: Any) -> bool:
            return getattr(participant, "identity", None) == core.identity

        def on_metadata(participant: Any, _old: Any = None, new: Optional[str] = None) -> None:
            metadata = new if new is not None else getattr(participant, "metadata", None)
            if own(participant):
                core.own_grant(metadata, _permission_of(participant))
            else:
                core.events.emit(
                    "participant.updated", participant_from(participant.identity, participant.name, metadata)
                )

        def on_permissions(participant: Any, _permissions: Any = None) -> None:
            # A new grant's metadata and permissions can arrive in either order:
            # a capability counts once both allow it.
            if own(participant):
                core.own_grant(participant.metadata, _permission_of(participant))

        def on_data(packet: Any) -> None:
            # A newcomer's first messages can arrive before the room announces it
            # (about 2 s), and LiveKit then can't say who sent them: from_ is None.
            participant = getattr(packet, "participant", None)
            core.receive(data_message(packet.topic or "", participant.identity if participant else None, packet.data))

        def on_published(publication: Any, _participant: Any = None) -> None:
            if self._wants(publication.kind):
                publication.set_subscribed(True)

        def on_subscribed(track: Any, publication: Any, participant: Any) -> None:
            if track.kind == rtc.TrackKind.KIND_VIDEO:
                self._add_video(track, publication, participant)
            elif track.kind == rtc.TrackKind.KIND_AUDIO:
                self._add_audio(track, publication, participant)

        def on_unsubscribed(_track: Any, publication: Any, participant: Any) -> None:
            key = publication.sid or participant.identity
            video = self._remote.pop(key, None)
            if video is not None:
                core.videos.emit("ended", video)
            sound = self._sounds.pop(key, None)
            if sound is not None:
                core.audios.emit("ended", sound)

        room.on("participant_connected", lambda p: core.events.emit("participant.joined", self._to_participant(p)))
        room.on("participant_disconnected", lambda p: core.events.emit("participant.left", self._to_participant(p)))
        room.on("participant_metadata_changed", on_metadata)
        room.on("participant_permissions_changed", on_permissions)
        room.on("room_metadata_changed", lambda _old=None, new=None: core.room_metadata(new))
        room.on("reconnecting", lambda *_: core.link("reconnecting"))
        room.on("reconnected", lambda *_: core.link("connected"))
        room.on("disconnected", lambda reason=None, *_: core.link("disconnected", self._reason(reason)))
        room.on("data_received", on_data)
        room.on("track_published", on_published)
        room.on("track_subscribed", on_subscribed)
        room.on("track_unsubscribed", on_unsubscribed)
        core.events.on("capabilities", lambda _can: self._subscriptions())

        self.video = _Video(self)
        self.audio = _Audio(self)
        self.data = _Data(core)
        self.rpc = _RpcApi(core)

    def __repr__(self) -> str:
        return f"LiveKitConnection(room_id={self.room_id!r}, identity={self.identity!r}, state={self.state!r})"

    async def __aenter__(self) -> LiveKitConnection:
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
    def estop(self) -> Optional[EstopState]:
        """The room's e-stop while it's latched: nobody can send data until it's cleared."""
        return self._core.estop  # type: ignore[return-value]

    @property
    def media(self) -> Optional[GrantMedia]:
        """How the room asks connections to publish, from its settings. publish() applies it;
        per-call options override it. None with servers that don't send it."""
        return self._core.media  # type: ignore[return-value]

    def participants(self) -> List[Participant]:
        """Everyone else in the room right now."""
        return [self._to_participant(p) for p in self._room.remote_participants.values()]

    def failsafe(self, *, topics: Optional[Sequence[str]] = None, timeout_ms: Optional[float] = None) -> DeviceFailsafe:
        """
        For devices: say when to stop moving. Data on ``topics`` is input; the
        failsafe stops after ``timeout_ms`` (default 500) without any, when its
        sender leaves, on the e-stop and when the link drops. Messages still
        reach your handlers: check ``state == "active"`` to ignore input while
        stopped.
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
        ``estop`` (the e-stop, or None when cleared); ``reconnecting``,
        ``reconnected``; ``disconnected`` (a reason). Returns the function that
        unsubscribes; ``@conn.on("event")`` decorates.
        """
        return on_or_decorate(lambda fn: self._core.events.on(event, fn), handler)

    async def disconnect(self) -> None:
        await _leave(self._room)
        self._core.link("disconnected", "client")

    # ----------------------------------------------------------- internals

    def _local_or_none(self) -> Any:
        try:
            return self._room.local_participant
        except Exception:  # LiveKit raises before a join
            return None

    @property
    def _local(self) -> Any:
        local = self._local_or_none()
        if local is None or self._core.state == "disconnected":
            raise DroidHubError("not_connected", "This connection has ended.")
        return local

    @contextmanager
    def _livekit_errors(self, code: str, what: str) -> Iterator[None]:
        """
        LiveKit's errors as the SDK's own, with the original as ``__cause__``:
        ``not_connected`` once the connection has ended, ``invalid_request`` for
        an argument LiveKit can't take, else ``code``.
        """
        try:
            yield
        except DroidHubError:
            raise
        except Exception as err:
            if self._core.state == "disconnected":
                raise DroidHubError("not_connected", "This connection has ended.") from err
            if isinstance(err, (TypeError, ValueError)):
                code = "invalid_request"
            raise DroidHubError(code, f"{what}: {_reason_of(err)}") from err

    async def _answered(self, request: Awaitable[_T]) -> _T:
        """
        LiveKit's answer to a publish or an unpublish. LiveKit stops listening
        when the connection ends, and the request would then wait forever: it
        fails with ``not_connected`` instead.
        """
        ended: asyncio.Future[Any] = asyncio.get_running_loop().create_future()

        def on_ended(_reason: Any = None) -> None:
            if not ended.done():
                ended.set_result(None)

        off = self._core.events.on("disconnected", on_ended)
        answer = asyncio.ensure_future(request)
        waiting: List[asyncio.Future[Any]] = [answer, ended]
        try:
            await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
            if not answer.done():
                raise DroidHubError("not_connected", "This connection has ended.")
            return answer.result()
        finally:
            off()
            answer.cancel()

    async def _unpublish(self, publication: Any, what: str) -> None:
        """Take a track off the air; nothing to do when it already is, or when the connection has ended."""
        if self._core.state == "disconnected":
            return
        local = self._local
        # Read the id now: a full reconnect publishes the track again under a new one.
        sid = getattr(publication, "sid", None)
        if not sid or sid not in local.track_publications:
            return
        try:
            with self._livekit_errors("publish_failed", f"Couldn't stop the {what}"):
                await self._answered(local.unpublish_track(sid))
        except DroidHubError as err:
            if err.code != "not_connected":
                raise

    def _reason(self, reason: Any) -> str:
        if reason is None:
            return ""
        try:
            return str(self._rtc.DisconnectReason.Name(reason))
        except Exception:
            return str(reason)

    def _to_participant(self, p: Any) -> Participant:
        return participant_from(p.identity, getattr(p, "name", None), getattr(p, "metadata", None))

    def _wants(self, kind: Any) -> bool:
        """Whether this connection takes a track of this kind."""
        if kind == self._rtc.TrackKind.KIND_VIDEO:
            return "video.receive" in self._core.can
        if kind == self._rtc.TrackKind.KIND_AUDIO:
            return "audio.receive" in self._core.can
        return False

    def _subscriptions(self) -> None:
        """Subscribe to every track of a kind this connection may receive, and only those."""
        for participant in list(self._room.remote_participants.values()):
            for publication in list(participant.track_publications.values()):
                wanted = self._wants(publication.kind)
                if wanted != (publication.track is not None):
                    publication.set_subscribed(wanted)

    def _joined(self) -> None:
        """The join finished: take in the room's state, subscribe, and pick up anything already subscribed."""
        self._core.room_metadata(getattr(self._room, "metadata", None), True)
        local = self._local_or_none()
        if local is not None:
            self._core.own_grant(getattr(local, "metadata", None), _permission_of(local))
        self._subscriptions()
        for participant in list(self._room.remote_participants.values()):
            for publication in list(participant.track_publications.values()):
                track = publication.track
                if track is not None and track.kind == self._rtc.TrackKind.KIND_VIDEO:
                    self._add_video(track, publication, participant)
                elif track is not None and track.kind == self._rtc.TrackKind.KIND_AUDIO:
                    self._add_audio(track, publication, participant)

    def _add_video(self, track: Any, publication: Any, participant: Any) -> None:
        key = publication.sid or participant.identity
        if key in self._remote:
            return
        owner = self._to_participant(participant)
        video = _RemoteVideo(self._rtc, self, track, owner.identity, owner.video or publication.name or "main")
        self._remote[key] = video
        self._core.videos.emit("stream", video)

    def _add_audio(self, track: Any, publication: Any, participant: Any) -> None:
        key = publication.sid or participant.identity
        if key in self._sounds:
            return
        sound = _RemoteAudio(self._rtc, self, track, participant.identity)
        self._sounds[key] = sound
        self._core.audios.emit("stream", sound)

    async def _publish_video(self, source: Any, **options: Any) -> _LocalVideo:
        require_capability(self._core.can, "video.publish")
        width, height = _size(source)
        plan = video_plan((self._core.media or {}).get("video"), **options)
        rtc, local = self._rtc, self._local
        name = self._grant.get("video") or "main"
        with self._livekit_errors("publish_failed", "Couldn't publish the video"):
            video_source = rtc.VideoSource(width, height)
            track = rtc.LocalVideoTrack.create_video_track(name, video_source)
            publication = await self._answered(local.publish_track(track, video_publish_options(rtc, plan)))
        return _LocalVideo(rtc, self, name, video_source, publication)

    async def _publish_audio(self, source: Any, **options: Any) -> _LocalAudio:
        require_capability(self._core.can, "audio.publish")
        fmt = _format(source)
        plan = audio_plan((self._core.media or {}).get("audio"), **options)
        rtc, local = self._rtc, self._local
        with self._livekit_errors("publish_failed", "Couldn't publish the sound"):
            audio_source = rtc.AudioSource(fmt.sample_rate, fmt.channels)
            track = rtc.LocalAudioTrack.create_audio_track("audio", audio_source)
            publication = await self._answered(local.publish_track(track, audio_publish_options(rtc, plan)))
        return _LocalAudio(rtc, self, fmt, audio_source, publication)


def _field(source: Any, *names: str) -> Any:
    for name in names:
        if isinstance(source, Mapping) and name in source:
            return source[name]
        if not isinstance(source, Mapping) and hasattr(source, name):
            return getattr(source, name)
    return None


def _size(source: Any) -> Tuple[int, int]:
    width, height = _field(source, "width"), _field(source, "height")
    if isinstance(source, str) or not isinstance(width, int) or not isinstance(height, int):
        raise DroidHubError(
            "invalid_request",
            "In Python, publish frames: video.publish(FrameSource(width, height)), then push_frame() for each frame.",
        )
    _check_size(width, height)
    return width, height


def _format(source: Any) -> AudioFormat:
    rate, channels = _field(source, "sample_rate", "sampleRate"), _field(source, "channels")
    if isinstance(source, str) or not isinstance(rate, int) or not isinstance(channels, int):
        raise DroidHubError(
            "invalid_request",
            "In Python, publish raw sound: audio.publish(AudioFormat(sample_rate, channels)), then push_frame() for each frame.",
        )
    if rate <= 0 or channels <= 0:
        raise DroidHubError("invalid_request", "Sound needs a sample_rate and channels above 0.")
    return AudioFormat(sample_rate=rate, channels=channels)


# --------------------------------------------- the room's settings, applied

# LiveKit's DegradationPreference: what to keep when bandwidth drops.
_DEGRADATION = {
    "balanced": 0,  # DEGRADATION_PREFERENCE_BALANCED
    "framerate": 1,  # DEGRADATION_PREFERENCE_MAINTAIN_FRAMERATE
    "resolution": 2,  # DEGRADATION_PREFERENCE_MAINTAIN_RESOLUTION
}

# The frame rate the encoder caps at when only a bitrate is known.
_DEFAULT_MAX_FRAMERATE = 30


def video_publish_options(rtc: Any, plan: VideoPlan) -> Any:
    """
    Publish options for video. LiveKit encodes at the size frames are pushed
    at, so the plan's width and height don't apply here; the encoder caps at
    its bitrate and framerate.
    """
    codecs = {
        "h264": rtc.VideoCodec.H264,
        "vp8": rtc.VideoCodec.VP8,
        "vp9": rtc.VideoCodec.VP9,
        "av1": rtc.VideoCodec.AV1,
    }
    options: Dict[str, Any] = {"source": rtc.TrackSource.SOURCE_CAMERA}
    if plan.max_bitrate_kbps is not None:
        options["video_encoding"] = {
            "max_bitrate": _round(plan.max_bitrate_kbps * 1000),
            "max_framerate": plan.framerate if plan.framerate is not None else _DEFAULT_MAX_FRAMERATE,
        }
    if plan.codec:
        options["video_codec"] = codecs[plan.codec]
    if plan.simulcast is not None:
        options["simulcast"] = plan.simulcast
    if plan.priority:
        options["degradation_preference"] = _DEGRADATION[plan.priority]
    return rtc.TrackPublishOptions(**options)


def audio_publish_options(rtc: Any, plan: AudioPlan) -> Any:
    """Publish options for audio. Capture processing (echo cancellation and the rest) is the browser's:
    Python sends what it's given."""
    options: Dict[str, Any] = {"source": rtc.TrackSource.SOURCE_MICROPHONE}
    if plan.max_bitrate_kbps is not None:
        options["audio_encoding"] = {"max_bitrate": _round(plan.max_bitrate_kbps * 1000)}
    if plan.dtx is not None:
        options["dtx"] = plan.dtx
    return rtc.TrackPublishOptions(**options)
