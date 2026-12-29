"""
The data link against a stand-in for the relay: joining, coming back after a
drop, what ends a connection, and data on a slow link. A port of sdk-js
test/link.test.mjs.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any, Dict, List

import pytest
from relay import FakeRelay, participant, relay, until  # noqa: F401  (relay is a fixture)

from droidhub import DroidHubError, RoomConnection, _link
from droidhub._link import encode_payload
from droidhub._room import join_room


def grant_for(url: str, **over: Any) -> Any:
    return {
        "data": {"kind": "websocket", "url": url, "token": "grant-token"},
        "transport": None,
        "room": {"id": "room_1"},
        "identity": "cam",
        "can": ["data.publish"],
        "video": None,
        "expiresAt": "2026-12-29T00:00:00Z",
        **over,
    }


async def refused(awaitable: Any) -> DroidHubError:
    with pytest.raises(DroidHubError) as caught:
        await awaitable
    return caught.value


def record(conn: RoomConnection) -> List[str]:
    seen: List[str] = []
    for event in ("reconnecting", "reconnected", "disconnected", "paused", "participant.joined", "participant.left"):

        def on(*args: Any, event: str = event) -> None:
            value = args[0] if args else None
            text = value.get("reason") if isinstance(value, dict) else getattr(value, "identity", value)
            seen.append(f"{event}:{text}" if args else event)

        conn.on(event, on)
    return seen


# ------------------------------------------------------------------ joining


async def test_joining(relay: FakeRelay) -> None:  # noqa: F811
    relay.answer = lambda c: [
        relay.ready(c, participants=[participant("pilot", "Pilot")]),
        {"t": "data", "topic": "hi", "from": "pilot", "text": "early"},
        {"t": "data", "topic": "bin", "from": None, "b64": "AAEC"},
        {"t": "left", "participant": participant("pilot", "Pilot")},
    ]
    conn = await asyncio.wait_for(join_room(grant_for(relay.url)), 5)
    got: List[Any] = []
    failsafe = conn.failsafe(topics=["hi"], timeout_ms=0)
    conn.on("participant.joined", got.append)
    conn.data.on("*", lambda m: got.append((m.topic, m.from_, m.bytes)))
    hello = relay.last.hello
    assert hello["v"] == 2 and hello["token"] == "grant-token" and "ticket" not in hello
    assert hello["sdk"].startswith("python/0.")
    await until("the early messages", lambda: len(got) == 2)
    assert got == [("hi", "pilot", b"early"), ("bin", None, b"\0\1\2")], (
        "messages from before connect() returned reach a handler added right after"
    )
    assert failsafe.reason == "sender_left" and conn.participants() == [], (
        "in order with who left since: a command isn't replayed after its sender went"
    )

    await conn.data.send("drive", '{"l":1}', reliable=False, to=["pilot"])
    await conn.data.send("blob", b"\0\1\2")
    assert await relay.last.got(2) == [
        {"t": "data", "topic": "drive", "text": '{"l":1}', "to": ["pilot"], "reliable": False},
        {"t": "data", "topic": "blob", "b64": "AAEC", "reliable": True},
    ]
    assert (await refused(conn.data.send("t", "x", to="pilot"))).code == "invalid_request", "not one letter each"
    assert (await refused(conn.data.send("t", "\ud800"))).code == "invalid_request"

    refusals: List[Any] = []
    conn.on("refused", refusals.append)
    await relay.last.push({"t": "refused", "topic": "drive", "code": "rate_limited", "message": "Too fast."})
    assert refusals[0].topic == "drive" and refusals[0].error.code == "rate_limited"

    no_video = await refused(conn.video.publish({"width": 10, "height": 10}))
    assert no_video.code == "insufficient_capability" and conn.video.streams() == [] and conn.audio.streams() == []

    seen = record(conn)
    client = relay.last
    await conn.disconnect()
    assert seen == ["disconnected:client"] and client.received[-1] == {"t": "leave"}, "disconnect() says goodbye"
    await asyncio.sleep(0.4)
    assert len(relay.all) == 1 and client.closed, "and doesn't come back"
    await conn.disconnect()


async def test_refusals_to_join(relay: FakeRelay) -> None:  # noqa: F811
    error: Dict[str, Any] = {"t": "error", "code": "room_full", "message": "This room is full.", "retry": 30}
    relay.answer = lambda _c: [error]
    full = await refused(join_room(grant_for(relay.url)))
    assert full.code == "room_full" and full.retry_after == 30
    error = {"t": "error", "code": "grant_rejected", "message": "Used.", "retry": 1}
    assert (await refused(join_room(grant_for(relay.url)))).code == "connect_failed"

    relay.all.clear()
    restarting = {"t": "error", "code": "shutting_down", "message": "Restarting.", "retry": 1}
    relay.answer = lambda c: [restarting] if c.n == 1 else [relay.ready(c)]
    conn = await join_room(grant_for(relay.url))
    assert len(relay.all) == 2 and relay.last.hello["token"] == "grant-token", "asked again, with the same grant"
    await conn.disconnect()

    none = await refused(join_room(grant_for(relay.url, data=None)))
    assert none.code == "unsupported_transport" and "data service" in none.message
    other = await refused(join_room(grant_for(relay.url, data={"kind": "webtransport", "url": "", "token": ""})))
    assert other.code == "unsupported_transport" and "Update" in other.message
    bad = await refused(join_room(grant_for("https://not-a-websocket")))
    assert bad.code == "connect_failed"


async def test_nobody_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_link, "JOIN_S", 0.3)
    monkeypatch.setattr(_link, "RETRY_S", 0.05)
    err = await refused(join_room(grant_for("ws://127.0.0.1:9/")))
    assert err.code == "connect_failed" and "Connect call failed" in err.message, "with the reason it gave last"


async def test_both_halves_or_neither(relay: FakeRelay) -> None:  # noqa: F811
    transport = {"kind": "test", "url": "", "token": ""}
    left: List[int] = []

    class Session:
        async def disconnect(self) -> None:
            left.append(1)

    async def broken(*_: Any) -> Any:
        await asyncio.sleep(0.05)
        raise DroidHubError("connect_failed", "no media")

    async def slow(*_: Any) -> Any:
        await asyncio.sleep(0.05)
        return Session()

    err = await refused(join_room(grant_for(relay.url, transport=transport), broken))
    await until("the data link to go", lambda: relay.last.closed)
    assert err.message == "no media" and relay.last.received[-1] == {"t": "leave"}

    # The app gives up while it's joining: neither half is left behind.
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(join_room(grant_for(relay.url, transport=transport), slow), 0.02)
    await until("the media to be left", lambda: left == [1])
    await until("the data link to go", lambda: relay.last.closed)

    relay.answer = lambda _c: [{"t": "error", "code": "room_full", "message": "Full.", "retry": 30}]
    assert (await refused(join_room(grant_for(relay.url, transport=transport), slow))).code == "room_full"
    await until("media still joining to be left once it has", lambda: left == [1, 1])


# -------------------------------------------------------------- coming back


async def test_coming_back(relay: FakeRelay) -> None:  # noqa: F811
    conn = await join_room(grant_for(relay.url))
    seen = record(conn)
    failsafe = conn.failsafe(timeout_ms=0)
    await asyncio.sleep(0.02)
    await relay.last.push({"t": "data", "topic": "drive", "from": "pilot", "text": "{}"})
    assert failsafe.state == "active"

    held = {"at": "2026-12-29T10:00:00Z", "reason": "held"}
    relay.answer = lambda c: [relay.ready(c, paused=held, participants=[participant("pilot")])]
    relay.last.drop()
    await until("reconnecting", lambda: conn.state == "reconnecting")
    assert failsafe.reason == "reconnecting"
    assert (await refused(conn.data.send("t", "x"))).code == "not_connected"
    await until("the return", lambda: conn.state == "connected")
    assert relay.last.hello["ticket"] == "ticket_1" and "token" not in relay.last.hello
    assert seen == ["reconnecting", "participant.joined:pilot", "paused:held", "reconnected"]
    assert conn.paused == held and (await refused(conn.data.send("t", "x"))).code == "room_paused"

    # A relay that lost the room: the same, without a new connection.
    await relay.last.push({"t": "link", "state": "reconnecting"})
    assert conn.state == "reconnecting" and (await refused(conn.data.send("t", "x"))).code == "not_connected"
    await relay.last.push({"t": "link", "state": "connected"})
    assert conn.state == "connected" and len(relay.all) == 2

    # A relay shutting down: it moves to another with the newest ticket.
    relay.answer = lambda c: [relay.ready(c)]
    await relay.last.push({"t": "error", "code": "shutting_down", "message": "Restarting.", "retry": 1})
    await until("the other copy", lambda: len(relay.all) == 3 and conn.state == "connected")
    assert relay.last.hello["ticket"] == "ticket_2" and conn.paused is None and conn.participants() == []
    await conn.disconnect()


@pytest.mark.parametrize(
    "code, reason",
    [
        ("superseded", "superseded"),
        ("removed", "removed"),
        ("revoked", "removed"),
        ("room_closed", "room_closed"),
        ("grant_rejected", "network"),
    ],
)
async def test_what_ends_it(relay: FakeRelay, code: str, reason: str) -> None:  # noqa: F811
    conn = await join_room(grant_for(relay.url))
    seen = record(conn)
    await relay.last.push({"t": "error", "code": code, "message": code, "retry": 1})
    await asyncio.sleep(0.3)
    assert seen == [f"disconnected:{reason}"] and len(relay.all) == 1
    assert (await refused(conn.data.send("t", "x"))).code == "not_connected"


async def test_silence_and_giving_up(relay: FakeRelay, monkeypatch: pytest.MonkeyPatch) -> None:  # noqa: F811
    monkeypatch.setattr(_link, "SILENCE_S", 0.3)
    monkeypatch.setattr(_link, "RETURN_S", 0.8)
    monkeypatch.setattr(_link, "RETRY_S", 0.05)
    conn = await join_room(grant_for(relay.url))
    seen = record(conn)
    for _ in range(6):
        await asyncio.sleep(0.1)
        await relay.last.push({"t": "hb"})
    assert seen == [], "a relay that's there says so"
    relay.answer = lambda _c: []
    await until("the silence to be noticed", lambda: seen)
    assert seen == ["reconnecting"]
    await until("the end", lambda: conn.state == "disconnected")
    assert seen == ["reconnecting", "disconnected:network"] and len(relay.all) > 2


async def test_nonsense_from_the_relay(relay: FakeRelay, caplog: pytest.LogCaptureFixture) -> None:  # noqa: F811
    conn = await join_room(grant_for(relay.url))
    await relay.last.push({"t": "something-new", "x": 1}, {"t": "data"})
    await until("a new link", lambda: len(relay.all) == 2 and conn.state == "connected")
    assert "the data link failed" in caplog.text
    await conn.disconnect()


# --------------------------------------------------------------- slow links


async def test_a_link_that_is_behind(relay: FakeRelay) -> None:  # noqa: F811
    conn = await join_room(grant_for(relay.url))
    link: Any = conn._core.link
    real = link._waiting
    link._waiting = lambda: 20_000
    for i in range(1, 6):
        await conn.data.send("stick", str(i), reliable=False)
    await conn.data.send("stick", "to-one", reliable=False, to=["a"])
    await asyncio.sleep(0.05)
    assert relay.last.messages == [], "lossy messages wait"
    link._waiting = real
    assert [m["text"] for m in await relay.last.got(2)] == ["5", "to-one"], "only the newest of each goes"

    link._waiting = lambda: 20_000
    await conn.data.send("stick", "6", reliable=False)
    await conn.data.send("stop", "now")
    assert [m["text"] for m in await relay.last.got(4)][2:] == ["6", "now"], (
        "a reliable message goes at once, after what was sent before it"
    )
    await conn.disconnect()


async def test_a_receiver_that_stops_reading(relay: FakeRelay) -> None:  # noqa: F811
    """The same over a socket that really is full."""
    conn = await join_room(grant_for(relay.url))
    transport = relay.last.ws.transport
    transport.pause_reading()  # type: ignore[attr-defined]
    for i in range(2000):
        await asyncio.wait_for(conn.data.send("stick", f"{i:05}".ljust(15_000), reliable=False), 1)
    transport.resume_reading()  # type: ignore[attr-defined]
    await until("the newest", lambda: relay.last.messages and relay.last.messages[-1]["text"].startswith("01999"))
    numbers = [int(m["text"][:5]) for m in relay.last.messages]
    assert numbers == sorted(set(numbers)) and len(numbers) < 1000, f"{len(numbers)} of 2000 went"
    await conn.disconnect()


def test_encoding() -> None:
    assert encode_payload('{"a":1}') == {"text": '{"a":1}'}, "text stays text"
    control = "\x01" * 15360
    assert len(encode_payload(control)["b64"]) == 20480, "unless its escapes would make it longer than base64"
    assert encode_payload(bytes(3)) == {"b64": "AAAA"}
    assert len(json.dumps(encode_payload('"' * 15360))) < 64 * 1024
