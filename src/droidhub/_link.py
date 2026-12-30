"""
A connection's data link: the WebSocket that carries messages, who's in the
room, permissions and the pause (droidhub-oss/data-relay, PROTOCOL.md). It
comes back by itself after a drop, for up to a minute.
"""

from __future__ import annotations

import asyncio
import base64
import functools
import json
import random
import socket
import ssl
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Dict, List, Optional, Tuple, Union

import httpx
from typing_extensions import Literal, Protocol
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import ConnectionClosed, InvalidURI, WebSocketException

from ._connection import DataMessage, DisconnectReason, Participant
from ._errors import DroidHubError
from ._http import sdk_header
from ._hub import logger

if TYPE_CHECKING:
    from .types import Capability, PauseState

__all__ = ["DataLink", "LinkEvents", "Snapshot", "encode_payload"]

# Nothing from the relay for this long means the link is dead; it speaks every 3 s.
SILENCE_S = 8.0
# How long a dropped connection can come back as itself.
RETURN_S = 60.0
# How long the first join may take, tries included.
JOIN_S = 15.0
RETRY_S = 0.25
MAX_RETRY_S = 5.0
# With more than this waiting to go out, only the newest lossy message per topic is kept.
MAX_LOSSY = 16 * 1024
HOLD_CHECK_S = 0.01
# How long leaving waits for the relay to hear it.
CLOSE_S = 1.0

# The relay lets go of a connection with these, and expects it back.
COMES_BACK = {"shutting_down", "unavailable", "too_slow"}
# Refusals to join that say more than "couldn't join".
PASSED_ON = {"room_full", "too_many_rooms", "too_many_connections", "unsupported_version"}
# Why it ended for good; anything else (a ticket that ran out) is the network.
ENDS: Dict[str, DisconnectReason] = {
    "superseded": "superseded",
    "removed": "removed",
    "revoked": "removed",
    "room_closed": "room_closed",
}

LINK_DOWN = "The link to the room is down. It's being restored."


@dataclass
class Snapshot:
    """The room as it is at one moment."""

    can: List[Capability]
    paused: Optional[PauseState]
    participants: List[Participant]


class LinkEvents(Protocol):
    """What a link tells its connection."""

    def joined(self, room: Snapshot) -> None:
        """It joined, or came back: the room as it is now."""

    def receive(self, message: DataMessage) -> None: ...
    def participant(self, change: Literal["joined", "left", "updated"], participant: Participant) -> None: ...
    def set_granted(self, can: List[Capability]) -> None: ...
    def set_paused(self, paused: Optional[PauseState]) -> None: ...
    def refused(self, topic: str, error: DroidHubError) -> None: ...
    def link_state(self, which: Literal["data", "media"], state: Literal["connected", "reconnecting"]) -> None: ...
    def end(self, reason: DisconnectReason) -> None: ...


def encode_payload(payload: Union[bytes, str]) -> Dict[str, str]:
    """A payload as a frame carries it: text as text, unless its JSON escapes would make it longer than base64."""
    data = payload.encode("utf-8") if isinstance(payload, str) else payload
    if isinstance(payload, str):
        as_base64 = (len(data) + 2) // 3 * 4
        if len(json.dumps(payload, ensure_ascii=False).encode("utf-8")) <= max(as_base64, 64):
            return {"text": payload}
    return {"b64": base64.b64encode(data).decode("ascii")}


def _participant(raw: Dict[str, Any]) -> Participant:
    return Participant(identity=raw["identity"], name=raw.get("name"), can=list(raw["can"]), video=raw.get("video"))


class _Ended(Exception):
    """The relay ended the connection for good."""

    def __init__(self, reason: DisconnectReason, join_error: DroidHubError) -> None:
        super().__init__(reason)
        self.reason: DisconnectReason = reason
        self.join_error = join_error
        """What connect() fails with, when it was still joining."""


class DataLink:
    def __init__(self, url: str, token: str, on: LinkEvents) -> None:
        self._url = url
        self._token = token
        self._on = on
        self._ws: Optional[ClientConnection] = None
        self._ticket: Optional[str] = None
        self._phase: Literal["joining", "connected", "reconnecting", "ended"] = "joining"
        self._room_lost = False
        """The relay is reachable but has lost the room for a moment."""
        self._joined: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._running: Optional[asyncio.Task[None]] = None
        self._turn = asyncio.Lock()
        """Messages go out in the order they were sent."""
        self._held: Dict[Tuple[str, Tuple[str, ...]], str] = {}
        self._holder: Optional[asyncio.Task[None]] = None

    async def open(self) -> None:
        """Join. Fails with why the relay said no."""
        self._running = asyncio.ensure_future(self._run())
        await self._joined

    @property
    def up(self) -> bool:
        """Whether a message can go out right now."""
        return self._phase == "connected" and not self._room_lost

    # ---------------------------------------------------------- sending

    async def send(self, topic: str, payload: Union[bytes, str], to: Optional[List[str]], reliable: bool) -> None:
        """Send one. The caller has checked that it may."""
        frame: Dict[str, Any] = {"t": "data", "topic": topic, **encode_payload(payload), "reliable": reliable}
        if to is not None:
            frame["to"] = to
        text = json.dumps(frame, ensure_ascii=False, separators=(",", ":"))
        if not reliable and self._waiting() > MAX_LOSSY:
            # The link is behind: what's newest is all that will matter once it catches up.
            key = (topic, tuple(to or ()))
            self._held.pop(key, None)
            self._held[key] = text
            if self._holder is None:
                self._holder = asyncio.ensure_future(self._hold())
            return
        async with self._turn:
            await self._release()  # what was sent before this goes first
            await self._write(text)

    async def _write(self, text: str) -> None:
        ws = self._ws
        try:
            if ws is None:
                raise DroidHubError("not_connected", LINK_DOWN)
            await ws.send(text)
        except ConnectionClosed as err:
            raise DroidHubError("not_connected", LINK_DOWN) from err

    def _waiting(self) -> int:
        """Bytes that haven't left yet. Under TLS there's a second buffer, below the one asyncio shows."""
        if self._ws is None:
            return 0
        transport: Any = self._ws.transport
        below = getattr(getattr(transport, "_ssl_protocol", None), "_transport", None)
        return max(int(t.get_write_buffer_size()) for t in (transport, below) if t is not None)

    async def _release(self) -> None:
        while self._held:
            await self._write(self._held.pop(next(iter(self._held))))

    async def _hold(self) -> None:
        """Send what's held once the link has caught up."""
        try:
            while self._held:
                await asyncio.sleep(HOLD_CHECK_S)
                if self._waiting() <= MAX_LOSSY:
                    async with self._turn:
                        await self._release()
        except DroidHubError:
            pass  # the link dropped, and what was held with it
        finally:
            self._holder = None

    # -------------------------------------------------------- the link

    async def close(self) -> None:
        """Leave for good. Returns once the goodbye is out, so a process may exit right after."""
        if self._phase == "ended":
            return
        self._phase = "ended"
        ws = self._ws
        if ws is not None:
            try:
                await asyncio.wait_for(self._goodbye(ws), CLOSE_S)
            except (asyncio.TimeoutError, DroidHubError):
                ws.transport.abort()
        if self._running is not None:
            self._running.cancel()
        self._fail_join(DroidHubError("connect_failed", "The connection was closed while joining."))

    async def _goodbye(self, ws: ClientConnection) -> None:
        async with self._turn:
            await self._release()
            await self._write('{"t":"leave"}')
        await ws.close()

    def _fail_join(self, error: DroidHubError) -> None:
        if not self._joined.done():
            self._joined.set_exception(error)
            self._joined.exception()  # nobody may be waiting any more

    async def _run(self) -> None:
        """Keep the link up until it ends."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + JOIN_S  # when to stop trying: to join at first, to come back after a drop
        tries = 0
        why = "the data connection didn't open"
        while True:
            try:
                await self._session()
            except _Ended as ended:
                return self._end(ended.reason, ended.join_error)
            except (OSError, asyncio.TimeoutError, WebSocketException) as err:
                why = str(err) or type(err).__name__
            except Exception as err:  # a bug, or a frame that makes no sense: a new link is the best there is
                logger.exception("[droidhub] the data link failed")
                why = str(err)
            if self._phase == "ended":
                return
            if self._phase == "connected":
                self._phase = "reconnecting"
                deadline = loop.time() + RETURN_S
                tries = 0
                self._on.link_state("data", "reconnecting")
            if loop.time() >= deadline:
                return self._end("network", DroidHubError("connect_failed", f"Couldn't join the room: {why}"))
            await asyncio.sleep(min(RETRY_S * 2**tries, MAX_RETRY_S) * (0.5 + random.random() / 2))
            tries += 1

    async def _session(self) -> None:
        """One WebSocket, until it's gone. Raises _Ended when that's for good."""
        try:
            ws = await connect(
                self._url,
                ssl=_trusted() if self._url.startswith("wss:") else None,
                compression=None,
                max_size=None,
                ping_interval=None,  # the relay sends the pings
                open_timeout=SILENCE_S,
                close_timeout=CLOSE_S,
            )
        except InvalidURI as err:
            raise _Ended("network", DroidHubError("connect_failed", f"Couldn't join the room: {err}")) from err
        _keep_little_unsent(ws)
        self._ws = ws
        heard = asyncio.get_running_loop().time()

        async def watch() -> None:
            while asyncio.get_running_loop().time() - heard <= SILENCE_S:
                await asyncio.sleep(min(1.0, SILENCE_S / 4))
            ws.transport.abort()

        watching = asyncio.ensure_future(watch())
        try:
            credential = {"ticket": self._ticket} if self._ticket else {"token": self._token}
            await ws.send(json.dumps({"t": "hello", "v": 2, "sdk": sdk_header(), **credential}))
            async for text in ws:
                heard = asyncio.get_running_loop().time()
                if self._phase == "ended":
                    continue  # close() has the last word; what still comes in is nobody's
                if isinstance(text, str) and not self._receive(json.loads(text)):
                    return
        finally:
            watching.cancel()
            self._ws = None
            self._held.clear()
            if self._phase != "ended":
                ws.transport.abort()

    def _receive(self, f: Dict[str, Any]) -> bool:
        """Take one frame. False when the relay let go of the connection and expects it back."""
        kind = f.get("t")
        if kind == "data":
            data = f["text"].encode("utf-8") if isinstance(f.get("text"), str) else base64.b64decode(f.get("b64", ""))
            self._on.receive(DataMessage(topic=str(f["topic"]), from_=f.get("from"), bytes=data))
        elif kind == "ready":
            self._ready(f)
        elif kind in ("joined", "left", "updated"):
            self._on.participant(kind, _participant(f["participant"]))
        elif kind == "can":
            self._on.set_granted(f["can"])
        elif kind == "paused":
            self._on.set_paused(f.get("paused"))
        elif kind == "link":
            self._room_lost = f.get("state") != "connected"
            self._on.link_state("data", "reconnecting" if self._room_lost else "connected")
        elif kind == "refused":
            self._on.refused(str(f.get("topic")), DroidHubError(str(f.get("code")), str(f.get("message"))))
        elif kind == "error":
            code = str(f.get("code"))
            # Still joining, the relay may take the same grant in a moment: a refusal here doesn't use it up.
            if code in COMES_BACK:
                return False
            refusal = DroidHubError(
                code if code in PASSED_ON else "connect_failed", str(f.get("message")), retry_after=f.get("retry")
            )
            raise _Ended(ENDS.get(code, "network"), refusal)
        return True

    def _ready(self, f: Dict[str, Any]) -> None:
        self._ticket = f["ticket"]
        self._room_lost = False
        back = self._phase == "reconnecting"
        self._phase = "connected"
        self._on.joined(
            Snapshot(can=f["can"], paused=f.get("paused"), participants=[_participant(p) for p in f["participants"]])
        )
        if back:
            self._on.link_state("data", "connected")
        if not self._joined.done():
            self._joined.set_result(None)

    def _end(self, reason: DisconnectReason, join_error: DroidHubError) -> None:
        if self._phase == "ended":
            return
        self._phase = "ended"
        if self._joined.done():
            self._on.end(reason)
        else:
            self._fail_join(join_error)


@functools.lru_cache(maxsize=1)
def _trusted() -> ssl.SSLContext:
    """The certificates the API calls trust: Python's own list is empty in some installs (python.org's on macOS)."""
    return httpx.create_ssl_context()


def _keep_little_unsent(ws: ClientConnection) -> None:
    """
    Have the system hold only a little of what the network hasn't taken. It
    would otherwise buffer seconds of commands before the SDK could tell that
    the link is behind.
    """
    option = getattr(socket, "TCP_NOTSENT_LOWAT", None)
    tcp = ws.transport.get_extra_info("socket")
    if option is None or tcp is None:
        return
    try:
        tcp.setsockopt(socket.IPPROTO_TCP, option, MAX_LOSSY)
    except OSError:
        pass
