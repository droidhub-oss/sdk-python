"""
The state of one connection, whatever carries it: capabilities, who's in the
room, the pause, the link, events, data routing and RPC. The data link feeds
it, and so does the media session about video and audio.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import secrets
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set, Tuple, Union

from typing_extensions import Literal, Protocol

from ._connection import (
    ConnectionState,
    DataMessage,
    DisconnectReason,
    Participant,
    Refusal,
    RpcContext,
    RpcHandler,
)
from ._errors import DroidHubError
from ._failsafe import DeviceFailsafe
from ._hub import Hub

if TYPE_CHECKING:
    from ._link import Snapshot
    from .types import PauseState

__all__ = [
    "RPC_TOPIC",
    "ConnectionCore",
    "granted_can",
    "media_end_reason",
    "require_capability",
    "video_name_from",
]


def _parse_json(text: Optional[str]) -> Optional[Dict[str, Any]]:
    if not text:
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def granted_can(metadata: Optional[str]) -> Optional[List[str]]:
    """The capabilities in a participant's metadata on the media server; None when it doesn't say."""
    can = (_parse_json(metadata) or {}).get("can")
    return [c for c in can if isinstance(c, str)] if isinstance(can, list) else None


def video_name_from(metadata: Optional[str]) -> Optional[str]:
    """The name a participant's video goes by, from its metadata on the media server."""
    camera = (_parse_json(metadata) or {}).get("camera")
    return camera if isinstance(camera, str) else None


def media_end_reason(reason: Any) -> DisconnectReason:
    """Why the connection ended, from LiveKit's DisconnectReason."""
    ends: Dict[int, DisconnectReason] = {
        1: "client",
        2: "superseded",
        3: "server_shutdown",
        4: "removed",
        5: "room_closed",  # the room was deleted
        10: "room_closed",  # or closed
    }
    return ends.get(reason if isinstance(reason, int) else 0, "network")


def require_capability(can: Sequence[str], needed: str) -> None:
    if needed not in can:
        raise DroidHubError("insufficient_capability", f"This connection can't {needed}.", 403)


# ---------------------------------------------------------------------- RPC

RPC_TOPIC = "dh.rpc"

# Topics starting with dh. are the platform's own (RPC, v1 heartbeats). "*" handlers and
# failsafes never see them, and apps can't send on them: a dh.* message must never count
# as a command.
RESERVED_TOPIC_PREFIX = "dh."


def is_reserved_topic(topic: str) -> bool:
    return isinstance(topic, str) and topic.startswith(RESERVED_TOPIC_PREFIX)


DEFAULT_RPC_TIMEOUT_MS = 10_000.0

# DATA-3: what one message may carry, on every DroidHub SDK and the API.
MAX_TOPIC_LENGTH = 128
MAX_PAYLOAD_BYTES = 15 * 1024


@dataclass
class _Pending:
    to: str
    future: "asyncio.Future[Any]"
    timer: asyncio.TimerHandle


class Rpc:
    """
    Request/response on top of data messages, so it works over any transport:
    a call goes to one identity on RPC_TOPIC and waits for the answer with the
    same id.
    """

    def __init__(self, me: str, send: Callable[[str, Dict[str, Any]], Awaitable[None]]) -> None:
        self._self = me
        self._send = send
        self._handlers: Dict[str, RpcHandler] = {}
        self._pending: Dict[str, _Pending] = {}
        self._answers: Set["asyncio.Task[None]"] = set()

    def handle(self, method: str, handler: RpcHandler) -> Callable[[], None]:
        self._handlers[method] = handler

        def off() -> None:
            if self._handlers.get(method) is handler:
                del self._handlers[method]

        return off

    async def call(self, identity: str, method: str, payload: Any = None, timeout_ms: Optional[float] = None) -> Any:
        call_id = secrets.token_hex(12)
        timeout = DEFAULT_RPC_TIMEOUT_MS if timeout_ms is None else timeout_ms
        loop = asyncio.get_running_loop()
        future: "asyncio.Future[Any]" = loop.create_future()

        def expire() -> None:
            self._pending.pop(call_id, None)
            if not future.done():
                future.set_exception(
                    DroidHubError("rpc_timeout", f"{identity} didn't answer {method} within {_ms(timeout)} ms.")
                )

        timer = loop.call_later(timeout / 1000, expire)
        self._pending[call_id] = _Pending(identity, future, timer)
        envelope = {"rpc": 1, "kind": "req", "id": call_id, "method": method, "from": self._self, "payload": payload}
        try:
            await self._send(identity, envelope)
        except BaseException:
            timer.cancel()
            self._pending.pop(call_id, None)
            raise
        return await future

    def receive(self, message: DataMessage) -> None:
        try:
            envelope = message.json()
        except ValueError:
            return
        if not isinstance(envelope, dict) or envelope.get("rpc") != 1 or not isinstance(envelope.get("id"), str):
            return

        if envelope.get("kind") == "res":
            call = self._pending.get(envelope["id"])
            # Only the connection that was called can answer. The relay says who sent it.
            if call is None or message.from_ is None or message.from_ != call.to:
                return
            del self._pending[envelope["id"]]
            call.timer.cancel()
            if call.future.done():
                return
            if envelope.get("ok"):
                call.future.set_result(envelope.get("payload"))
            else:
                raw = envelope.get("error")
                error: Dict[str, Any] = raw if isinstance(raw, dict) else {}
                call.future.set_exception(
                    DroidHubError(error.get("code") or "rpc_error", error.get("message") or "The call failed.")
                )
            return
        if envelope.get("kind") == "req":
            # The caller is who the relay says sent it, never what the request claims. A server has no
            # connection to answer.
            if not message.from_:
                return
            task = asyncio.ensure_future(self._answer(envelope, message.from_))
            self._answers.add(task)
            task.add_done_callback(self._answers.discard)

    async def _answer(self, request: Dict[str, Any], sender: Any) -> None:
        if not isinstance(sender, str) or not sender:
            return
        method = request.get("method")
        handler = self._handlers.get(method) if isinstance(method, str) else None
        if handler is None:
            response: Dict[str, Any] = {
                "rpc": 1,
                "kind": "res",
                "id": request["id"],
                "ok": False,
                "error": {"code": "rpc_unknown_method", "message": f"{self._self} doesn't handle {method}."},
            }
        else:
            try:
                result = handler(request.get("payload"), RpcContext(from_=sender))
                if inspect.isawaitable(result):
                    result = await result
                response = {"rpc": 1, "kind": "res", "id": request["id"], "ok": True, "payload": result}
                json.dumps(response)  # fail here, as the handler's error, if the result isn't JSON
            except Exception as err:
                code = err.code if isinstance(err, DroidHubError) else "rpc_error"
                text = err.message if isinstance(err, DroidHubError) else str(err)
                response = {
                    "rpc": 1,
                    "kind": "res",
                    "id": request["id"],
                    "ok": False,
                    "error": {"code": code, "message": text},
                }
        # Without data.publish (or while the room is paused) there's no way to answer: the caller times out.
        try:
            try:
                await self._send(sender, response)
            except DroidHubError as err:
                if err.code != "payload_too_large":
                    raise
                # Say so instead of leaving the caller to its timeout.
                error = {"code": err.code, "message": f"The answer to {method} is too large. {err.message}"}
                await self._send(sender, {"rpc": 1, "kind": "res", "id": request["id"], "ok": False, "error": error})
        except Exception:
            pass

    def close(self) -> None:
        for call in self._pending.values():
            call.timer.cancel()
            if not call.future.done():
                call.future.set_exception(
                    DroidHubError("not_connected", "The connection ended before the answer came.")
                )
        self._pending.clear()


def _ms(value: float) -> str:
    return str(int(value)) if float(value).is_integer() else str(value)


# ---------------------------------------------------------------- connection


# Messages and comings and goings kept for an app that is still waiting for connect() to return.
MAX_WAITING = 1000

Payload = Union[bytes, bytearray, memoryview, str]


class DataSender(Protocol):
    """The data link, as the core sends through it."""

    @property
    def up(self) -> bool: ...

    async def send(self, topic: str, payload: Union[bytes, str], to: Optional[List[str]], reliable: bool) -> None: ...


class ConnectionCore:
    link: DataSender
    """Set before anything is sent or received."""

    def __init__(self, grant: Dict[str, Any]) -> None:
        self.room_id: str = grant["room"]["id"]
        self.identity: str = grant["identity"]
        self.media: Optional[Dict[str, Any]] = grant.get("media") or None
        self.can: Tuple[str, ...] = tuple(grant.get("can") or ())
        self.paused: Optional[PauseState] = None
        self.state: ConnectionState = "connected"

        self.events: Hub[Any] = Hub()
        self.messages: Hub[DataMessage] = Hub()
        self.videos: Hub[Any] = Hub()
        self.audios: Hub[Any] = Hub()
        self.rpc = Rpc(
            self.identity,
            lambda to, envelope: self._send_allowed(
                RPC_TOPIC, json.dumps(envelope, separators=(",", ":")), to=[to], reliable=True
            ),
        )
        self.on_end: Optional[Callable[[], Awaitable[None]]] = None
        """Called once when the connection ends, to let go of what carries it."""
        self.released: Optional[asyncio.Future[None]] = None
        """Done when that is."""

        self._input_watchers: Dict[int, Callable[[DataMessage], None]] = {}
        self._next_watcher = 0
        self._roster: Optional[Dict[str, Participant]] = None
        """Everyone else in the room; None until it's joined."""
        # What the platform grants, and which of it the media server already allows.
        self._granted: Tuple[str, ...] = self.can
        self._allowed: Callable[[str], bool] = lambda _capability: True
        # What's down right now.
        self._down: Set[Literal["data", "media"]] = set()
        # What happened before connect() returned, in order; None once it has.
        self._waiting: Optional[List[Callable[[], None]]] = []

    # ---------------------------------------------------------- sending

    async def send(
        self,
        topic: str,
        payload: Payload,
        *,
        to: Optional[Sequence[str]] = None,
        reliable: Optional[bool] = None,
    ) -> None:
        """Send on a topic, if this connection may right now."""
        if is_reserved_topic(topic):
            raise DroidHubError("invalid_request", f"Topics starting with {RESERVED_TOPIC_PREFIX} are reserved.")
        await self._send_allowed(topic, payload, to=to, reliable=reliable)

    async def _send_allowed(
        self,
        topic: str,
        payload: Payload,
        *,
        to: Optional[Sequence[str]] = None,
        reliable: Optional[bool] = None,
    ) -> None:
        """The checks every send makes, reserved topics included (RPC's own)."""
        if self.state == "disconnected":
            raise DroidHubError("not_connected", "This connection has ended.")
        if not self.link.up:
            raise DroidHubError("not_connected", "The link to the room is down. It's being restored.")
        require_capability(self.can, "data.publish")
        if self.paused:
            raise DroidHubError("room_paused", "The room is paused: nobody can send data until it's resumed.", 409)
        if not isinstance(topic, str) or not 1 <= len(topic) <= MAX_TOPIC_LENGTH:
            raise DroidHubError("invalid_request", f"A topic is 1 to {MAX_TOPIC_LENGTH} characters.")
        if to is not None and (isinstance(to, str) or not all(isinstance(identity, str) for identity in to)):
            raise DroidHubError("invalid_request", "to must be a list of identities.")
        text_or_bytes, size = _checked(payload)
        if size > MAX_PAYLOAD_BYTES:
            raise DroidHubError("payload_too_large", f"A message is at most 15 KiB; this one is {size} bytes.", 413)
        await self.link.send(
            topic, text_or_bytes, list(to) if to is not None else None, True if reliable is None else reliable
        )

    # -------------------------------------------------------- receiving

    def receive(self, message: DataMessage) -> None:
        if self._waiting is not None:
            if len(self._waiting) < MAX_WAITING:
                self._waiting.append(lambda: self.receive(message))
            return
        if message.topic == RPC_TOPIC:
            self.rpc.receive(message)
            return
        # Only a handler for that exact topic sees a reserved one: never "*", never a failsafe.
        if is_reserved_topic(message.topic):
            self.messages.emit(message.topic, message)
            return
        for watch in list(self._input_watchers.values()):
            watch(message)
        self.messages.emit(message.topic, message)
        self.messages.emit("*", message)

    def start(self) -> None:
        """connect() has returned and the app had its chance to listen: hand over what came in meanwhile."""
        waiting, self._waiting = self._waiting or [], None
        for tell in waiting:
            tell()

    def watch_input(self, handler: Callable[[DataMessage], None]) -> Callable[[], None]:
        """Sees every data message (RPC aside) before the app's handlers do."""
        token = self._next_watcher
        self._next_watcher += 1
        self._input_watchers[token] = handler
        return lambda: self._input_watchers.pop(token, None) and None

    def refused(self, topic: str, error: DroidHubError) -> None:
        self.events.emit("refused", Refusal(topic, error))

    def failsafe(self, *, topics: Optional[Sequence[str]] = None, timeout_ms: Optional[float] = None) -> DeviceFailsafe:
        """A failsafe on this connection's link, pause and input."""
        return DeviceFailsafe(self, topics=topics, timeout_ms=timeout_ms)

    # --------------------------------------------------------- the room

    def participants(self) -> List[Participant]:
        return list((self._roster or {}).values())

    def joined(self, room: Snapshot) -> None:
        """The room as it is on joining, or on coming back: whatever changed meanwhile is announced."""
        now = {p.identity: p for p in room.participants}
        had = now if self._roster is None else dict(self._roster)
        self._roster = now
        for identity, p in had.items():
            if identity not in now:
                self._tell("participant.left", p)
        for identity, p in now.items():
            if identity not in had:
                self._tell("participant.joined", p)
            elif had[identity] != p:
                self._tell("participant.updated", p)
        self.set_paused(room.paused)
        self.set_granted(room.can)

    def participant(self, change: Literal["joined", "left", "updated"], participant: Participant) -> None:
        roster = self._roster = self._roster or {}
        if change == "left":
            roster.pop(participant.identity, None)
        else:
            roster[participant.identity] = participant
        self._tell(f"participant.{change}", participant)

    def _tell(self, event: str, participant: Participant) -> None:
        """In order with the messages: a failsafe must see a command before it sees its sender leave."""
        if self._waiting is not None:
            self._waiting.append(lambda: self.events.emit(event, participant))
        else:
            self.events.emit(event, participant)

    def set_paused(self, paused: Optional[PauseState]) -> None:
        if paused == self.paused:
            return
        self.paused = paused
        self.events.emit("paused", paused)

    # ----------------------------------------------------- capabilities

    def set_granted(self, can: Sequence[str]) -> None:
        """What the platform lets this connection do changed."""
        self._granted = tuple(can)
        self._settle_can()

    def media_allows(self, allowed: Callable[[str], bool]) -> None:
        """
        What the media server allows changed. A capability counts once both
        agree, so "capabilities" never announces something publish() would
        still be refused; taking one away counts at once.
        """
        self._allowed = allowed
        self._settle_can()

    def _settle_can(self) -> None:
        can = tuple(c for c in self._granted if c == "data.publish" or self._allowed(c))
        if len(can) == len(self.can) and all(c in self.can for c in can):
            return
        self.can = can
        self.events.emit("capabilities", can)

    # --------------------------------------------------------- the link

    def link_state(self, which: Literal["data", "media"], state: Literal["connected", "reconnecting"]) -> None:
        """One of the two links went down or came back: the connection is up while both are."""
        if self.state == "disconnected":
            return
        if state == "connected":
            self._down.discard(which)
        else:
            self._down.add(which)
        now: ConnectionState = "reconnecting" if self._down else "connected"
        if now == self.state:
            return
        self.state = now
        self.events.emit("reconnected" if now == "connected" else "reconnecting")

    def end(self, reason: DisconnectReason) -> None:
        """The connection is over, both links with it."""
        if self.state == "disconnected":
            return
        self.state = "disconnected"
        if self.on_end is not None:
            self.released = asyncio.ensure_future(self.on_end())
        self.rpc.close()
        self.events.emit("disconnected", reason)


def _checked(payload: Payload) -> Tuple[Union[bytes, str], int]:
    """A payload as it's sent, and its size in bytes."""
    if isinstance(payload, str):
        try:
            return payload, len(payload.encode("utf-8"))
        except UnicodeEncodeError as err:
            raise DroidHubError("invalid_request", f"This text isn't valid Unicode: {err}") from err
    if isinstance(payload, (bytes, bytearray, memoryview)):
        data = bytes(payload)
        return data, len(data)
    raise DroidHubError("invalid_request", "Send a str or bytes.")
