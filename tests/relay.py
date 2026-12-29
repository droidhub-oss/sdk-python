"""
A stand-in for the relay: a real WebSocket server on this machine that
accepts every hello unless told otherwise, and records what clients send.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, AsyncIterator, Callable, Dict, List, Optional

import pytest_asyncio
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import ConnectionClosed

from droidhub import RoomConnection
from droidhub._livekit import join_media
from droidhub._room import join_room


class Client:
    """One connection to the relay, from its side."""

    def __init__(self, ws: ServerConnection, n: int) -> None:
        self.ws = ws
        self.n = n
        self.hello: Dict[str, Any] = {}
        self.received: List[Dict[str, Any]] = []
        self.closed = False

    @property
    def messages(self) -> List[Dict[str, Any]]:
        return [f for f in self.received if f["t"] == "data"]

    async def push(self, *frames: Dict[str, Any]) -> None:
        """Send frames, and give the client a moment to take them."""
        for frame in frames:
            await self.ws.send(json.dumps(frame))
        await asyncio.sleep(0.02)

    def drop(self) -> None:
        """The connection is gone, as a network failure."""
        self.ws.transport.abort()

    async def got(self, count: int) -> List[Dict[str, Any]]:
        """Its data messages, once there are this many."""
        await until(f"{count} messages", lambda: len(self.messages) >= count)
        return self.messages


class FakeRelay:
    def __init__(self) -> None:
        self.url = ""
        self.all: List[Client] = []
        self.can: List[str] = ["data.publish"]
        self.answer: Callable[[Client], List[Dict[str, Any]]] = lambda client: [self.ready(client)]

    @property
    def last(self) -> Client:
        return self.all[-1]

    def ready(self, client: Client, **extra: Any) -> Dict[str, Any]:
        return {
            "t": "ready",
            "room": "room_1",
            "identity": "cam",
            "can": self.can,
            "paused": None,
            "participants": [],
            "ticket": f"ticket_{client.n}",
            **extra,
        }

    async def handle(self, ws: ServerConnection) -> None:
        client = Client(ws, len(self.all) + 1)
        self.all.append(client)
        try:
            async for text in ws:
                frame = json.loads(text)
                client.received.append(frame)
                if frame["t"] == "hello":
                    client.hello = frame
                    for answer in self.answer(client):
                        await ws.send(json.dumps(answer))
        except ConnectionClosed:
            pass
        client.closed = True

    async def join(self, rtc: Any, grant: Dict[str, Any]) -> RoomConnection:
        """Join with this grant, through this relay and this stand-in for LiveKit (None: the real one)."""
        self.can = grant["can"]
        grant = {**grant, "data": {"kind": "websocket", "url": self.url, "token": "grant-token"}}
        return await join_room(grant, rtc and (lambda g, core: join_media(rtc, g, core)))  # type: ignore[arg-type]


@pytest_asyncio.fixture
async def relay() -> AsyncIterator[FakeRelay]:
    fake = FakeRelay()
    server = await serve(fake.handle, "127.0.0.1", 0)
    port = next(iter(server.sockets)).getsockname()[1]
    fake.url = f"ws://127.0.0.1:{port}/v1/connect?room=room_1"
    yield fake
    server.close()
    await server.wait_closed()


async def until(what: str, ready: Callable[[], Any], seconds: float = 4) -> None:
    deadline = asyncio.get_running_loop().time() + seconds
    while not ready():
        assert asyncio.get_running_loop().time() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.005)


def participant(identity: str, name: Optional[str] = None, can: Any = ("data.publish",), video: Any = None) -> Any:
    return {"identity": identity, "name": name, "can": list(can), "video": video}
