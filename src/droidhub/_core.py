"""
What every transport's connection keeps the same way: its capabilities, the
room's e-stop, the link state, events, data routing and RPC.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import secrets
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Sequence, Set, Tuple, Union

from ._connection import (
    ConnectionState,
    DataMessage,
    Participant,
    RpcContext,
    RpcHandler,
)
from ._errors import DroidHubError
from ._failsafe import DeviceFailsafe
from ._hub import Hub

__all__ = [
    "RPC_TOPIC",
    "ConnectionCore",
    "MediaPermission",
    "data_message",
    "estop_from",
    "granted_can",
    "participant_from",
    "require_capability",
    "to_bytes",
]


def to_bytes(payload: Union[bytes, bytearray, memoryview, str]) -> bytes:
    if isinstance(payload, str):
        return payload.encode("utf-8")
    if isinstance(payload, (bytes, bytearray, memoryview)):
        return bytes(payload)
    raise DroidHubError("invalid_request", "Send a str or bytes.")


def data_message(topic: str, sender: Optional[str], data: bytes) -> DataMessage:
    return DataMessage(topic=topic, from_=sender, bytes=bytes(data))


def _parse_json(text: Optional[str]) -> Optional[Dict[str, Any]]:
    if not text:
        return None
    try:
        value = json.loads(text)
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


def granted_can(metadata: Optional[str]) -> Optional[List[str]]:
    """What the platform granted a connection, from its metadata; None when it doesn't say."""
    can = (_parse_json(metadata) or {}).get("can")
    return [c for c in can if isinstance(c, str)] if isinstance(can, list) else None


def participant_from(identity: str, name: Optional[str], metadata: Optional[str]) -> Participant:
    """What the platform put in a participant's metadata."""
    camera = (_parse_json(metadata) or {}).get("camera")
    return Participant(
        identity=identity,
        name=name or None,
        can=granted_can(metadata) or [],  # type: ignore[arg-type]
        video=camera if isinstance(camera, str) else None,
    )


ROOM_STATE_VERSION = 1
"""The version of the room's state (``droidhub.v`` in its metadata) this SDK reads."""


def estop_from(room_metadata: Optional[str]) -> Optional[Dict[str, Any]]:
    """
    The e-stop the platform keeps in the room's metadata. A room state whose
    version this SDK doesn't know can't say whether the room is e-stopped, so
    it counts as e-stopped (fail safe). No version at all (an older server)
    reads as usual.
    """
    state = (_parse_json(room_metadata) or {}).get("droidhub")
    if not isinstance(state, dict):
        return None
    if "v" in state:
        v = state["v"]
        # bool is an int in Python, and true isn't version 1.
        if type(v) is not int or v != ROOM_STATE_VERSION:
            return {
                "at": "",
                "reason": f"This SDK can't read the room's safety state (version {json.dumps(v)}): update it.",
            }
    estop = state.get("estop")
    if not isinstance(estop, dict) or not isinstance(estop.get("at"), str):
        return None
    reason = estop.get("reason")
    return {"at": estop["at"], "reason": reason if isinstance(reason, str) else None}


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
            # Only the connection that was called can answer, and only when the media server says it's them.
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
            # The caller is who the media server says sent it, never what the request claims: a request
            # whose sender isn't known yet (a newcomer's first moments) goes unanswered; its caller times out.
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
        # Without data.publish (or while e-stopped) there's no way to answer: the caller times out.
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


@dataclass
class MediaPermission:
    """What the media server lets this connection do right now, when the transport can say."""

    can_publish: bool
    sources: Union[List[str], str]
    """Sources it may publish ("camera", "microphone", "other"); "all" when the server doesn't narrow them."""
    can_subscribe: bool


def _permits(permission: MediaPermission, capability: str) -> bool:
    """Whether the media server already allows a capability. data.publish isn't checked: an e-stop withholds it."""

    def source(name: str) -> bool:
        return permission.can_publish and (permission.sources == "all" or name in permission.sources)

    if capability == "video.publish":
        return source("camera")
    if capability == "audio.publish":
        return source("microphone")
    if capability in ("video.receive", "audio.receive"):
        return permission.can_subscribe
    return True


SendData = Callable[[str, bytes, Optional[List[str]], bool], Awaitable[None]]


class ConnectionCore:
    """
    The transport feeds it what its media server reports and supplies
    ``send_data(topic, bytes, to, reliable)``.
    """

    def __init__(self, grant: Dict[str, Any], send_data: SendData) -> None:
        self.room_id: str = grant["room"]["id"]
        self.identity: str = grant["identity"]
        self.media: Optional[Dict[str, Any]] = grant.get("media") or None
        self.can: Tuple[str, ...] = tuple(grant.get("can") or ())
        self.estop: Optional[Dict[str, Any]] = None
        self.state: ConnectionState = "connected"

        self.events: Hub[Any] = Hub()
        self.messages: Hub[DataMessage] = Hub()
        self.videos: Hub[Any] = Hub()
        self.audios: Hub[Any] = Hub()
        self._send_data = send_data
        self.rpc = Rpc(
            self.identity,
            lambda to, envelope: self._send_allowed(
                RPC_TOPIC, json.dumps(envelope, separators=(",", ":")), to=[to], reliable=True
            ),
        )
        self._input_watchers: Dict[int, Callable[[DataMessage], None]] = {}
        self._next_watcher = 0

    async def send(
        self,
        topic: str,
        payload: Union[bytes, bytearray, memoryview, str],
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
        payload: Union[bytes, bytearray, memoryview, str],
        *,
        to: Optional[Sequence[str]] = None,
        reliable: Optional[bool] = None,
    ) -> None:
        """The checks every send makes, reserved topics included (RPC's own)."""
        if self.state == "disconnected":
            raise DroidHubError("not_connected", "This connection has ended.")
        require_capability(self.can, "data.publish")
        if self.estop:
            raise DroidHubError("estopped", "The room is e-stopped: nobody can send data until it's cleared.", 409)
        if not isinstance(topic, str) or not 1 <= len(topic) <= MAX_TOPIC_LENGTH:
            raise DroidHubError("invalid_request", f"A topic is 1 to {MAX_TOPIC_LENGTH} characters.")
        data = to_bytes(payload)
        if len(data) > MAX_PAYLOAD_BYTES:
            raise DroidHubError(
                "payload_too_large", f"A message is at most 15 KiB; this one is {len(data)} bytes.", 413
            )
        await self._send_data(topic, data, list(to) if to is not None else None, True if reliable is None else reliable)

    def receive(self, message: DataMessage) -> None:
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

    def watch_input(self, handler: Callable[[DataMessage], None]) -> Callable[[], None]:
        """Sees every data message (RPC aside) before the app's handlers do."""
        token = self._next_watcher
        self._next_watcher += 1
        self._input_watchers[token] = handler
        return lambda: self._input_watchers.pop(token, None) and None

    def failsafe(self, *, topics: Optional[Sequence[str]] = None, timeout_ms: Optional[float] = None) -> DeviceFailsafe:
        """A failsafe on this connection's link, e-stop and input."""
        return DeviceFailsafe(self, topics=topics, timeout_ms=timeout_ms)

    def own_grant(self, metadata: Optional[str], permission: Optional[MediaPermission] = None) -> None:
        """
        This connection's grant (from its metadata) or its media permission
        changed. A capability counts once the media server allows it too, so
        "capabilities" never announces something publish() would still be
        refused; taking one away counts at once.
        """
        granted = granted_can(metadata)
        if granted is None:
            return
        can = tuple(c for c in granted if _permits(permission, c)) if permission else tuple(granted)
        if len(can) == len(self.can) and all(c in self.can for c in can):
            return
        self.can = can
        self.events.emit("capabilities", can)

    def room_metadata(self, metadata: Optional[str], quiet: bool = False) -> None:
        estop = estop_from(metadata)
        old = self.estop
        if (estop or {}).get("at") == (old or {}).get("at") and (estop or {}).get("reason") == (old or {}).get(
            "reason"
        ):
            return
        self.estop = estop
        if not quiet:
            self.events.emit("estop", estop)

    def link(self, state: ConnectionState, detail: Optional[str] = None) -> None:
        if state == self.state:
            return
        self.state = state
        if state == "reconnecting":
            self.events.emit("reconnecting")
        elif state == "connected":
            self.events.emit("reconnected")
        else:
            self.rpc.close()
            self.events.emit("disconnected", detail or "")
