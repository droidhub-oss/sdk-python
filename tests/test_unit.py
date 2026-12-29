"""
Unit tests that need no server: the REST calls against a stubbed transport,
and the LiveKit transport against a stand-in for LiveKit, to see what it
publishes with. A port of sdk-js test/unit.test.mjs, plus RPC and retries.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from typing import Any, Callable, Dict, List, Optional
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

import droidhub
from droidhub import DroidHub, DroidHubError, Participant
from droidhub._core import ConnectionCore, data_message, estop_from
from droidhub._livekit import audio_publish_options, connect_livekit, video_publish_options
from droidhub._media import AudioPlan, VideoPlan

# ----------------------------------------------------------------- helpers


class Recorded:
    def __init__(self, request: httpx.Request) -> None:
        self.method = request.method
        self.url = urlsplit(str(request.url))
        self.path = self.url.path
        self.params = {k: v[0] for k, v in parse_qs(self.url.query).items()}
        self.auth = request.headers.get("authorization")
        self.sdk = request.headers.get("droidhub-sdk")
        self.body = json.loads(request.content) if request.content else None


def stubbed(answer: Callable[[Recorded], httpx.Response], **options: Any) -> tuple[DroidHub, List[Recorded]]:
    """A client whose transport records each request and answers with ``answer(request)``."""
    requests: List[Recorded] = []

    def handler(request: httpx.Request) -> httpx.Response:
        recorded = Recorded(request)
        requests.append(recorded)
        return answer(recorded)

    key = options.pop("key", "dh_api_test")
    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return DroidHub(key, base_url="https://dh.test", http_client=client, **options), requests


def ok(body: Any) -> Callable[[Recorded], httpx.Response]:
    return lambda _r: httpx.Response(200, json=body)


async def rejects(awaitable: Any) -> Optional[BaseException]:
    try:
        await awaitable
    except BaseException as err:  # noqa: BLE001
        return err
    return None


# ----------------------------------------------------------------- settings


async def test_settings() -> None:
    view = {"settings": {"video": {"codec": "h264"}}, "overrides": {"video": {"codec": "h264"}}}
    dh, requests = stubbed(ok(view))
    got = await dh.org.settings.get()
    assert requests[0].method == "GET" and requests[0].path == "/api/v2/org/settings"
    assert got["overrides"]["video"]["codec"] == "h264"

    await dh.org.settings.update({"video": {"codec": "vp9", "framerate": None}, "newRooms": {"hls": "main"}})
    assert requests[1].method == "PATCH"
    assert requests[1].body == {"video": {"codec": "vp9", "framerate": None}, "newRooms": {"hls": "main"}}, (
        "org.settings.update sends the patch, nulls included"
    )

    await dh.room("room/1").settings.get()
    assert requests[2].path == "/api/v2/rooms/room%2F1/settings", "room(id) escapes its id"
    await dh.room("room_1").settings.update({"room": {"maxConnections": 4}})
    assert requests[3].method == "PATCH" and requests[3].body["room"]["maxConnections"] == 4


async def test_keep_recordings() -> None:
    view = {"settings": {"hls": {"resolution": "720p", "keep": True}}, "overrides": {"hls": {"keep": True}}}
    dh, requests = stubbed(ok(view))
    got = await dh.room("room_1").settings.update({"hls": {"keep": True}})
    assert requests[0].body == {"hls": {"keep": True}} and got["settings"]["hls"]["keep"] is True
    assert "keep" in droidhub.types.HlsSettings.__annotations__

    refusal = {"error": {"code": "card_required", "message": "Keeping recordings needs a card on file."}}
    dh, _ = stubbed(lambda _r: httpx.Response(402, json=refusal))
    err = await rejects(dh.org.settings.update({"hls": {"keep": True}}))
    assert isinstance(err, DroidHubError) and err.code == "card_required" and err.status == 402


async def test_room_create() -> None:
    dh, requests = stubbed(lambda _r: httpx.Response(201, json={"room": {"id": "room_1", "name": "Lab"}}))
    room = await dh.room.create(name="Lab", settings={"video": {"resolution": "1080p"}})
    assert room["id"] == "room_1" and requests[0].body["settings"]["video"]["resolution"] == "1080p"
    await dh.room.create(name="Plain")
    assert "settings" not in requests[1].body and "hls" not in requests[1].body


async def test_room_full() -> None:
    dh, _ = stubbed(
        lambda _r: httpx.Response(409, json={"error": {"code": "room_full", "message": "This room is full."}})
    )
    full = await rejects(dh.room("room_1").grant(identity="late"))
    assert isinstance(full, DroidHubError) and full.code == "room_full" and full.status == 409


async def test_every_rest_route() -> None:
    """Each method calls the route and method the JS SDK calls, and unwraps the same field."""
    answers: Dict[str, Any] = {
        "room": {"id": "r"},
        "rooms": [],
        "estop": {"at": "t", "reason": "x"},
        "sessions": [],
        "keys": [],
        "key": {"id": "k"},
        "participants": [],
        "participant": {"identity": "p"},
        "org": {"id": "o"},
        "members": [],
        "member": {"userId": "u"},
        "invitations": [],
        "endpoints": [],
        "endpoint": {"id": "wh"},
        "delivery": {"id": "dl"},
        "sent": True,
        "bytes": 5,
    }
    dh, requests = stubbed(ok(answers))
    room = dh.room("room_1")
    calls = [
        (room.get(), "GET", "/rooms/room_1", None),
        (room.update(name="New"), "PATCH", "/rooms/room_1", {"name": "New"}),
        (room.delete(), "DELETE", "/rooms/room_1", None),
        (room.estop("drill"), "POST", "/rooms/room_1/estop", {"reason": "drill"}),
        (room.estop(), "POST", "/rooms/room_1/estop", None),
        (room.clear_estop(), "DELETE", "/rooms/room_1/estop", None),
        (room.sessions(), "GET", "/rooms/room_1/sessions", None),
        (
            room.keys.create(can=["video.publish"], identity="cam", label="Cam", expires_in="2h"),
            "POST",
            "/rooms/room_1/keys",
            {"can": ["video.publish"], "identity": "cam", "label": "Cam", "expiresIn": 7200},
        ),
        (room.keys.list(), "GET", "/rooms/room_1/keys", None),
        (room.participants.list(), "GET", "/rooms/room_1/participants", None),
        (room.participants.get("a b"), "GET", "/rooms/room_1/participants/a%20b", None),
        (
            room.participants.update("pilot", can=["data.publish"]),
            "PATCH",
            "/rooms/room_1/participants/pilot",
            {"can": ["data.publish"]},
        ),
        (room.participants.remove("pilot"), "DELETE", "/rooms/room_1/participants/pilot", None),
        (
            room.data.send("t", "hello", to=["a"], reliable=False),
            "POST",
            "/rooms/room_1/data",
            {"topic": "t", "text": "hello", "to": ["a"], "reliable": False},
        ),
        (room.data.send("t", b"\x00\x01"), "POST", "/rooms/room_1/data", {"topic": "t", "base64": "AAE="}),
        (
            room.grant(identity="me", can=["data.publish"], video="front", name="Me"),
            "POST",
            "/rooms/room_1/connect",
            {"identity": "me", "can": ["data.publish"], "video": "front", "name": "Me"},
        ),
        (room.grant(), "POST", "/rooms/room_1/connect", {}),
        (dh.room.list(), "GET", "/rooms", None),
        (dh.keys.get("sk_1"), "GET", "/keys/sk_1", None),
        (dh.keys.revoke("sk_1"), "DELETE", "/keys/sk_1", None),
        (dh.org.get(), "GET", "/org", None),
        (dh.org.update(slug="lab"), "PATCH", "/org", {"slug": "lab"}),
        (dh.org.keys.list(), "GET", "/org/keys", None),
        (dh.org.keys.get("ak_1"), "GET", "/org/keys/ak_1", None),
        (
            dh.org.keys.create(name="CI", permissions={"rooms": ["read"]}, expires_in="30d", server=True),
            "POST",
            "/org/keys",
            {"name": "CI", "permissions": {"rooms": ["read"]}, "expiresIn": 2592000, "server": True},
        ),
        (dh.org.keys.update("ak_1", server=False), "PATCH", "/org/keys/ak_1", {"server": False}),
        (dh.org.keys.roll("ak_1"), "POST", "/org/keys/ak_1/roll", {}),
        (dh.org.keys.roll("ak_1", expire_old_in="7d"), "POST", "/org/keys/ak_1/roll", {"expireOldIn": 604800}),
        (dh.org.keys.roll("ak_1", expire_old_in=0), "POST", "/org/keys/ak_1/roll", {"expireOldIn": 0}),
        (dh.org.keys.delete("ak_1"), "DELETE", "/org/keys/ak_1", None),
        (dh.org.usage(from_="2026-12-01", to="2026-12-02"), "GET", "/org/usage?from=2026-12-01&to=2026-12-02", None),
        (
            dh.org.audit.list(category="keys", actor="platform", q="ci", limit=5),
            "GET",
            "/org/audit?category=keys&actor=platform&q=ci&limit=5",
            None,
        ),
        (dh.org.members.list(), "GET", "/org/members", None),
        (dh.org.members.update("u_1", role="admin"), "PATCH", "/org/members/u_1", {"role": "admin"}),
        (dh.org.members.remove("u_1"), "DELETE", "/org/members/u_1", None),
        (dh.org.invitations.list(), "GET", "/org/invitations", None),
        (
            dh.org.invitations.create(email="a@example.com", role="member"),
            "POST",
            "/org/invitations",
            {"email": "a@example.com", "role": "member"},
        ),
        (dh.org.invitations.cancel("inv_1"), "DELETE", "/org/invitations/inv_1", None),
        (dh.org.webhooks.list(), "GET", "/org/webhooks", None),
        (dh.org.webhooks.update("wh_1", enabled=False), "PATCH", "/org/webhooks/wh_1", {"enabled": False}),
        (dh.org.webhooks.test("wh_1"), "POST", "/org/webhooks/wh_1/test", None),
        (dh.org.webhooks.delete("wh_1"), "DELETE", "/org/webhooks/wh_1", None),
        (dh.whoami(), "GET", "/key", None),
    ]
    for i, (call, method, path, body) in enumerate(calls):
        await call
        r = requests[i]
        full = r.path + (f"?{r.url.query}" if r.url.query else "")
        assert (r.method, full, r.body) == (method, f"/api/v2{path}", body), f"call {i}: {path}"
        assert r.auth == "Bearer dh_api_test"


async def test_unwrapping() -> None:
    dh, _ = stubbed(ok({"room": {"id": "r"}, "rooms": [{"id": "r"}], "sent": False}))
    assert (await dh.room("r").get()) == {"id": "r"}
    assert (await dh.room.list()) == [{"id": "r"}]
    assert (await dh.room("r").data.send("t", "x")) == {"sent": False}, "no bytes key when the API sends none"
    dh, _ = stubbed(lambda _r: httpx.Response(404, json={"error": {"code": "not_connected", "message": "nobody"}}))
    assert (await dh.room("r").participants.get("ghost")) is None, "participants.get: None when nobody is connected"
    dh, _ = stubbed(lambda _r: httpx.Response(404, json={"error": {"code": "not_found", "message": "no room"}}))
    err = await rejects(dh.room("r").participants.get("ghost"))
    assert isinstance(err, DroidHubError) and err.code == "not_found", "other errors still raise"


# ------------------------------------------------------------------- events


async def test_events() -> None:
    def event(n: int) -> Dict[str, Any]:
        return {
            "id": f"evt_{n}",
            "type": "stream.live",
            "roomId": "room_1",
            "data": {"streamId": "room_1", "name": "Lab"},
            "createdAt": "2026-12-01T00:00:00Z",
        }

    pages = {"": ([event(1), event(2)], "c1"), "c1": ([event(3), event(4)], "c2"), "c2": ([event(5)], None)}

    def answer(r: Recorded) -> httpx.Response:
        events, next_cursor = pages[r.params.get("before", "")]
        return httpx.Response(200, json={"events": events, "next": next_cursor})

    dh, requests = stubbed(answer)
    page = await dh.events.list(room_id="room_1", type="stream.live", limit=2)
    q = requests[0].params
    assert requests[0].path == "/api/v2/events" and q == {"roomId": "room_1", "type": "stream.live", "limit": "2"}
    assert len(page["events"]) == 2 and page["next"] == "c1"

    requests.clear()
    ids = [e["id"] async for e in dh.events.iterate(room_id="room_1", page_size=2)]
    assert ids == ["evt_1", "evt_2", "evt_3", "evt_4", "evt_5"], "events.iterate walks every page"
    assert [r.params.get("before") for r in requests] == [None, "c1", "c2"]
    assert all(r.params.get("limit") == "2" and r.params.get("roomId") == "room_1" for r in requests)

    requests.clear()
    async for e in dh.events.iterate():
        if e["id"] == "evt_2":
            break
    assert len(requests) == 1, "stopping early fetches no more pages"

    plain, bare = stubbed(ok({"events": [], "next": None}))
    await plain.events.list()
    assert bare[0].url.query == "", "no filters, no query string"


async def test_unmoving_cursor() -> None:
    calls = 0

    def answer(_r: Recorded) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json={"events": [], "next": "same"})

    dh, _ = stubbed(answer)
    seen = [e async for e in dh.events.iterate(before="same")]
    assert calls == 1 and seen == [], "a cursor that doesn't move ends the iteration"


async def test_audit_iterate() -> None:
    pages = {"": ([{"id": "a1"}], "c1"), "c1": ([{"id": "a2"}], None)}
    dh, requests = stubbed(
        lambda r: httpx.Response(
            200, json={"entries": pages[r.params.get("before", "")][0], "next": pages[r.params.get("before", "")][1]}
        )
    )
    ids = [e["id"] async for e in dh.org.audit.iterate(category="keys", page_size=1)]
    assert ids == ["a1", "a2"] and all(r.params["category"] == "keys" and r.params["limit"] == "1" for r in requests)


# ----------------------------------------------------------------- webhooks


async def test_webhooks() -> None:
    endpoint = {
        "id": "wh_1",
        "url": "https://example.com/hook",
        "enabled": True,
        "events": None,
        "createdAt": "2026-12-01T00:00:00Z",
    }
    delivery = {
        "id": "dl_1",
        "eventId": "evt_1",
        "eventType": "stream.live",
        "attempt": 1,
        "ok": False,
        "responseStatus": 500,
        "error": None,
        "durationMs": 120,
        "createdAt": "2026-12-01T00:00:00Z",
    }

    def answer(r: Recorded) -> httpx.Response:
        if r.path.endswith("/redeliver"):
            return httpx.Response(
                200, json={"delivery": {**delivery, "id": "dl_2", "attempt": 2, "ok": True, "responseStatus": 200}}
            )
        if r.path.endswith("/deliveries/dl_1"):
            return httpx.Response(200, json={"delivery": {**delivery, "endpointId": "wh_1", "body": "{}"}})
        if r.path.endswith("/deliveries"):
            return httpx.Response(200, json={"deliveries": [delivery], "next": None})
        return httpx.Response(200, json={"endpoint": {**endpoint, **(r.body or {}), "secret": "whsec_x"}})

    dh, requests = stubbed(answer)
    made = await dh.org.webhooks.create(endpoint["url"], events=["participant.joined", "stream.live"])
    assert requests[0].body["events"] == ["participant.joined", "stream.live"] and made["secret"] == "whsec_x"
    await dh.org.webhooks.create(endpoint["url"])
    assert requests[1].body == {"url": endpoint["url"]}, "and still takes a URL alone"
    await dh.org.webhooks.create({"url": endpoint["url"], "events": ["stream.live"]})
    assert requests[2].body == {"url": endpoint["url"], "events": ["stream.live"]}, "or a dict, as JS takes"
    await dh.org.webhooks.update("wh_1", events=None)
    assert requests[3].method == "PATCH" and requests[3].body == {"events": None}, (
        "update can reset events to the default"
    )

    page = await dh.org.webhooks.deliveries("wh_1", before="c1", limit=10)
    assert requests[4].path == "/api/v2/org/webhooks/wh_1/deliveries" and requests[4].params == {
        "before": "c1",
        "limit": "10",
    }
    assert page["deliveries"][0]["id"] == "dl_1" and page["next"] is None
    one = await dh.org.webhooks.delivery("wh_1", "dl_1")
    assert one["id"] == "dl_1" and one["body"] == "{}" and requests[5].method == "GET"
    again = await dh.org.webhooks.redeliver("wh_1", "dl_1")
    assert requests[6].method == "POST" and requests[6].path == "/api/v2/org/webhooks/wh_1/deliveries/dl_1/redeliver"
    assert again["attempt"] == 2 and again["ok"]


def test_verify_webhook() -> None:
    secret = "whsec_test"
    body = json.dumps(
        {
            "id": "evt_1",
            "type": "participant.joined",
            "createdAt": "2026-12-01T00:00:00Z",
            "data": {"streamId": "room_1", "identity": "a", "name": None, "kind": "peer"},
        }
    )
    signature = hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()
    event = DroidHub.verify_webhook(body.encode(), [signature], secret)
    assert event["type"] == "participant.joined" and event["data"]["kind"] == "peer"
    assert DroidHub.verify_webhook(body, signature.upper(), secret)["id"] == "evt_1", "str body, any-case hex"

    with pytest.raises(DroidHubError) as parsed:
        DroidHub.verify_webhook(json.loads(body), signature, secret)  # type: ignore[arg-type]
    assert parsed.value.code == "invalid_request", "says so when handed parsed JSON"
    with pytest.raises(DroidHubError) as tampered:
        DroidHub.verify_webhook(body.replace("evt_1", "evt_2"), signature, secret)
    assert tampered.value.code == "invalid_signature" and tampered.value.status == 401
    with pytest.raises(DroidHubError) as missing:
        DroidHub.verify_webhook(body, None, secret)
    assert missing.value.code == "invalid_signature"
    with pytest.raises(DroidHubError) as no_secret:
        DroidHub.verify_webhook(body, signature, "")
    assert no_secret.value.code == "invalid_request"


# --------------------------------------------------------------------- keys


async def test_keys() -> None:
    with pytest.raises(DroidHubError) as empty:
        DroidHub(None)
    assert empty.value.code == "invalid_key" and "No key" in empty.value.message
    with pytest.raises(DroidHubError) as bad:
        DroidHub("nope")
    assert bad.value.code == "invalid_key"
    dh, requests = stubbed(ok({"kind": "api"}), key=" dh_api_test\n")
    await dh.whoami()
    assert requests[0].auth == "Bearer dh_api_test", "a key read with stray whitespace still works"
    assert DroidHub("dh_sk_test"), "a stream key is fine"


async def test_bad_duration() -> None:
    dh, requests = stubbed(ok({}))
    err = await rejects(dh.room("r").keys.create(can=[], expires_in="soon"))
    assert isinstance(err, DroidHubError) and err.code == "invalid_request" and not requests


# ------------------------------------------------------------------ retries


async def test_retries() -> None:
    attempts: List[str] = []

    def answer(r: Recorded) -> httpx.Response:
        attempts.append(r.method)
        if len(attempts) == 1:
            return httpx.Response(
                429,
                headers={"retry-after": "0.01"},
                json={"error": {"code": "rate_limited", "message": "slow down", "requestId": "req_1"}},
            )
        return httpx.Response(200, json={"room": {"id": "r"}})

    dh, _ = stubbed(answer)
    assert (await dh.room.create(name="x"))["id"] == "r" and attempts == ["POST", "POST"], (
        "a 429 is retried, even a POST"
    )

    attempts.clear()
    dh, _ = stubbed(
        lambda r: (attempts.append(r.method), httpx.Response(503, json={"error": {"code": "x", "message": "down"}}))[1]
    )
    err = await rejects(dh.room.create(name="x"))
    assert isinstance(err, DroidHubError) and err.status == 503 and attempts == ["POST"], "a 503 POST isn't retried"

    attempts.clear()
    dh, _ = stubbed(
        lambda r: (attempts.append(r.method), httpx.Response(503, text="Service Unavailable"))[1], max_retries=1
    )
    err = await rejects(dh.room.list())
    assert isinstance(err, DroidHubError) and err.code == "http_error" and attempts == ["GET", "GET"], (
        "a 503 GET is, max_retries times"
    )

    attempts.clear()
    dh, _ = stubbed(
        lambda r: (
            attempts.append(r.method),
            httpx.Response(
                429, headers={"retry-after": "120"}, json={"error": {"code": "rate_limited", "message": "x"}}
            ),
        )[1]
    )
    err = await rejects(dh.room.list())
    assert isinstance(err, DroidHubError) and err.retry_after == 120 and attempts == ["GET"], (
        "a long Retry-After is raised, not waited"
    )

    def refuse(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    dh = DroidHub(
        "dh_api_x",
        base_url="https://dh.test",
        max_retries=0,
        http_client=httpx.AsyncClient(transport=httpx.MockTransport(refuse)),
    )
    err = await rejects(dh.room.list())
    assert isinstance(err, DroidHubError) and err.code == "network_error" and err.status == 0

    dh, _ = stubbed(
        lambda _r: httpx.Response(
            500, headers={"x-request-id": "req_9"}, json={"error": {"code": "internal_error", "message": "boom"}}
        )
    )
    err = await rejects(dh.room("r").delete())
    assert isinstance(err, DroidHubError) and err.request_id == "req_9", "request_id falls back to X-Request-Id"


async def test_sdk_header() -> None:
    dh, requests = stubbed(lambda r: httpx.Response(200 if r.method == "GET" else 201, json={"rooms": [], "room": {}}))
    await dh.room.list()
    await dh.room.create(name="Lab")
    assert [r.sdk for r in requests] == [f"python/{droidhub.__version__}"] * 2, (
        "VER-2: every request names the SDK in DroidHub-SDK"
    )


async def test_timeouts() -> None:
    attempts: List[str] = []

    async def hang(request: httpx.Request) -> httpx.Response:
        attempts.append(request.method)
        await asyncio.sleep(10)
        return httpx.Response(200, json={})

    def client(**options: Any) -> DroidHub:
        transport = httpx.MockTransport(hang)
        return DroidHub(
            "dh_api_x", base_url="https://dh.test", http_client=httpx.AsyncClient(transport=transport), **options
        )

    loop = asyncio.get_running_loop()
    started = loop.time()
    err = await rejects(client(timeout=0.05, max_retries=0).room.list())
    assert isinstance(err, DroidHubError) and err.code == "network_error" and err.status == 0, (
        "ERR-6: a request with no answer within timeout fails with network_error, status 0"
    )
    assert loop.time() - started < 1, "ERR-6: and doesn't wait for the answer"
    assert attempts == ["GET"], "the limit holds for a client passed in"

    attempts.clear()
    await rejects(client(timeout=0.02).room.list())
    assert attempts == ["GET"] * 3, "ERR-6: a read that timed out is retried"
    attempts.clear()
    err = await rejects(client(timeout=0.02).room.create(name="Lab"))
    assert isinstance(err, DroidHubError) and err.code == "network_error" and attempts == ["POST"], (
        "ERR-6: a write that timed out isn't"
    )

    async def late(_request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(0.05)
        return httpx.Response(200, json={"rooms": []})

    for none in (0, None):
        dh = DroidHub(
            "dh_api_x",
            base_url="https://dh.test",
            timeout=none,
            http_client=httpx.AsyncClient(transport=httpx.MockTransport(late)),
        )
        assert dh._http.timeout is None and await dh.room.list() == [], f"ERR-6: timeout={none} sets no limit"
    assert DroidHub("dh_api_x")._http.timeout == 60.0, "ERR-6: the default is 60 s"
    for bad in (-1, "60", True, float("nan")):
        err = None
        try:
            DroidHub("dh_api_x", timeout=bad)  # type: ignore[arg-type]
        except DroidHubError as e:
            err = e
        assert err is not None and err.code == "invalid_request", f"timeout={bad!r} is refused"


async def test_owned_client_lifecycle() -> None:
    async with DroidHub("dh_api_x", base_url="http://127.0.0.1:9") as dh:
        err = await rejects(dh.room.list())
        assert isinstance(err, DroidHubError) and err.code == "network_error"
    await dh.aclose()  # twice is fine


# --------------------------------------------------- the transport, faked

MEDIA = {
    "video": {
        "resolution": "720p",
        "width": 1280,
        "height": 720,
        "framerate": 30,
        "maxBitrateKbps": 1700,
        "codec": "h264",
        "simulcast": False,
        "priority": "framerate",
    },
    "audio": {
        "quality": "music",
        "maxBitrateKbps": 48,
        "dtx": False,
        "echoCancellation": False,
        "noiseSuppression": True,
        "autoGainControl": True,
    },
}


def grant_with(media: Optional[Dict[str, Any]], **over: Any) -> Dict[str, Any]:
    grant: Dict[str, Any] = {
        "transport": {"kind": "livekit", "url": "wss://media.test", "token": "token"},
        "room": {"id": "room_1"},
        "identity": "cam",
        "can": ["video.publish", "audio.publish"],
        "video": "main",
        "expiresAt": "2026-12-01T00:00:00Z",
    }
    if media:
        grant["media"] = media
    grant.update(over)
    return grant


class LiveKitError(Exception):
    """Built like LiveKit's PublishTrackError, UnpublishTrackError and PublishDataError."""

    def __init__(self, message: str) -> None:
        self.message = message


class FakePublication:
    def __init__(self, sid: str, kind: int, name: str = "main", track: Any = None) -> None:
        self.sid = sid
        self.kind = kind
        self.name = name
        self.track = track
        self.subscribed: List[bool] = []

    def set_subscribed(self, value: bool) -> None:
        self.subscribed.append(value)


class FakeParticipant:
    def __init__(self, identity: str, metadata: str = "", name: str = "", permissions: Any = None) -> None:
        self.identity = identity
        self.metadata = metadata
        self.name = name
        self.permissions = permissions
        self.track_publications: Dict[str, FakePublication] = {}


class FakeLocal(FakeParticipant):
    def __init__(self, published: List[Dict[str, Any]], sent: List[Dict[str, Any]]) -> None:
        super().__init__("cam")
        self._published = published
        self._sent = sent

        self.fails: Dict[str, Any] = {}
        """What a call raises instead of working ("publish_track"...), or a future it waits on first."""

    async def _fail(self, call: str) -> None:
        failure = self.fails.get(call)
        if isinstance(failure, asyncio.Future):
            await failure
        elif failure is not None:
            raise failure

    async def publish_track(self, track: Any, options: Any) -> Any:
        await self._fail("publish_track")
        self._published.append({"track": track, "options": options})
        publication = FakePublication(f"TR_{len(self._published)}", 0)
        self.track_publications[publication.sid] = publication
        return publication

    async def unpublish_track(self, sid: str) -> None:
        await self._fail("unpublish_track")
        if sid not in self.track_publications:
            raise LiveKitError("track not found")
        del self.track_publications[sid]
        self._published.append({"unpublished": sid})

    async def publish_data(self, data: bytes, **kw: Any) -> None:
        await self._fail("publish_data")
        self._sent.append({"data": data, **kw})


class FakeRtc:
    """livekit.rtc, as far as joining and publishing go."""

    class TrackKind:
        KIND_UNKNOWN, KIND_AUDIO, KIND_VIDEO = 0, 1, 2

    class TrackSource:
        SOURCE_CAMERA, SOURCE_MICROPHONE = 1, 2

    class VideoCodec:
        VP8, H264, AV1, VP9 = 0, 1, 2, 3

    class VideoBufferType:
        RGBA = 3

    class TrackPublishOptions(dict):  # type: ignore[type-arg]
        def __init__(self, **kw: Any) -> None:
            super().__init__(kw)

    class RoomOptions:
        def __init__(self, **kw: Any) -> None:
            self.kw = kw

    def __init__(self) -> None:
        self.published: List[Dict[str, Any]] = []
        self.sent: List[Dict[str, Any]] = []
        self.sources: List[Dict[str, Any]] = []
        self.frames: List[Any] = []
        self.audio_sources: List[Any] = []
        self.already_there: Dict[str, FakeParticipant] = {}
        self.connect_failure: Optional[Exception] = None
        self.stream_failure: Optional[Exception] = None
        rtc = self

        class Room:
            last: Any = None

            def __init__(self) -> None:
                Room.last = self
                rtc.room = self
                self.remote_participants: Dict[str, FakeParticipant] = dict(rtc.already_there)
                self.metadata = ""
                self.left = 0
                self.disconnect_failure: Optional[Exception] = None
                self.local_participant = FakeLocal(rtc.published, rtc.sent)
                self.handlers: Dict[str, List[Callable[..., Any]]] = {}
                self.connected_with: Any = None

            def on(self, event: str, handler: Callable[..., Any]) -> None:
                self.handlers.setdefault(event, []).append(handler)

            def fire(self, event: str, *args: Any) -> None:
                for handler in self.handlers.get(event, []):
                    handler(*args)

            async def connect(self, url: str, token: str, options: Any) -> None:
                if rtc.connect_failure:
                    raise rtc.connect_failure
                self.connected_with = (url, token, options.kw)

            async def disconnect(self) -> None:
                self.left += 1
                if self.disconnect_failure:
                    raise self.disconnect_failure
                self.fire("disconnected", 1)

            def disconnected_by(self, local: FakeLocal, call: str, error: Exception) -> None:
                """The room ends during this call, which then fails."""

                async def fail(*_: Any, **__: Any) -> None:
                    self.fire("disconnected", 4)
                    raise error

                setattr(local, call, fail)

        class VideoSource:
            def __init__(self, width: int, height: int) -> None:
                rtc.sources.append({"width": width, "height": height})

            def capture_frame(self, frame: Any) -> None:
                rtc.frames.append(frame)

        class AudioSource:
            def __init__(self, sample_rate: int, channels: int) -> None:
                rtc.sources.append({"sample_rate": sample_rate, "channels": channels})
                rtc.audio_sources.append(self)
                self.cleared = 0
                self.closed = False

            async def capture_frame(self, frame: Any) -> None:
                rtc.frames.append(frame)

            def clear_queue(self) -> None:
                assert not self.closed
                self.cleared += 1

            async def aclose(self) -> None:
                self.closed = True

        class LocalVideoTrack:
            @staticmethod
            def create_video_track(name: str, source: Any) -> Any:
                return {"kind": "video", "name": name}

        class LocalAudioTrack:
            @staticmethod
            def create_audio_track(name: str, source: Any) -> Any:
                return {"kind": "audio", "name": name}

        class VideoFrame:
            def __init__(self, width: int, height: int, type: int, data: Any) -> None:
                self.args = (width, height, type, bytes(data))

        class AudioFrame:
            def __init__(self, data: Any, sample_rate: int, channels: int, per_channel: int) -> None:
                self.args = (bytes(data), sample_rate, channels, per_channel)

        class VideoStream:
            def __init__(self, track: Any, **kw: Any) -> None:
                if rtc.stream_failure:
                    raise rtc.stream_failure

        class DisconnectReason:
            @staticmethod
            def Name(value: int) -> str:  # noqa: N802
                return {1: "CLIENT_INITIATED"}.get(value, str(value))

        self.Room = Room
        self.VideoSource = VideoSource
        self.AudioSource = AudioSource
        self.LocalVideoTrack = LocalVideoTrack
        self.LocalAudioTrack = LocalAudioTrack
        self.VideoFrame = VideoFrame
        self.AudioFrame = AudioFrame
        self.VideoStream = self.AudioStream = VideoStream
        self.DisconnectReason = DisconnectReason
        self.room: Any = None

    def last(self) -> Dict[str, Any]:
        return dict(self.published[-1]["options"])


async def test_publish_with_room_settings() -> None:
    rtc = FakeRtc()
    conn = await connect_livekit(rtc, grant_with(MEDIA))  # type: ignore[arg-type]
    assert rtc.room.connected_with == ("wss://media.test", "token", {"auto_subscribe": False, "dynacast": False})
    assert (
        conn.media is not None and conn.media["video"]["codec"] == "h264" and conn.media["audio"]["quality"] == "music"
    )

    await conn.video.publish({"width": 640, "height": 360})
    assert rtc.last() == {
        "source": 1,
        "video_encoding": {"max_bitrate": 1_700_000, "max_framerate": 30},
        "video_codec": 1,
        "simulcast": False,
        "degradation_preference": 1,
    }
    assert rtc.sources[-1] == {"width": 640, "height": 360}, "at the size the frames are pushed"

    await conn.video.publish(
        {"width": 640, "height": 360}, resolution="1080p", codec="vp9", priority="resolution", simulcast=True
    )
    assert rtc.last() == {
        "source": 1,
        "video_encoding": {"max_bitrate": 3_000_000, "max_framerate": 30},
        "video_codec": 3,
        "simulcast": True,
        "degradation_preference": 2,
    }

    await conn.video.publish({"width": 640, "height": 360}, max_bitrate_kbps=900, framerate=15)
    assert rtc.last()["video_encoding"] == {"max_bitrate": 900_000, "max_framerate": 15}, (
        "an explicit bitrate wins over the scaled one"
    )
    await conn.video.publish({"width": 640, "height": 360}, codec="auto")
    assert "video_codec" not in rtc.last(), 'codec "auto" leaves the codec to LiveKit'

    await conn.audio.publish({"sample_rate": 48000, "channels": 1})
    assert rtc.last() == {"source": 2, "audio_encoding": {"max_bitrate": 48_000}, "dtx": False}
    await conn.audio.publish({"sample_rate": 48000, "channels": 2}, quality="studio", dtx=True, echo_cancellation=True)
    assert rtc.last() == {"source": 2, "audio_encoding": {"max_bitrate": 128_000}, "dtx": True}

    count = len(rtc.published)
    bad = await rejects(conn.video.publish({"width": 10, "height": 10}, resolution="4k"))
    assert isinstance(bad, DroidHubError) and bad.code == "invalid_request" and len(rtc.published) == count
    zero = await rejects(conn.video.publish({"width": 10, "height": 10}, framerate=0))
    assert isinstance(zero, DroidHubError) and zero.code == "invalid_request"
    camera = await rejects(conn.video.publish("camera"))
    assert isinstance(camera, DroidHubError) and camera.code == "invalid_request", '"camera" is for browsers'
    microphone = await rejects(conn.audio.publish("microphone"))
    assert isinstance(microphone, DroidHubError) and microphone.code == "invalid_request"


async def test_room_bitrate_scales() -> None:
    explicit = {**MEDIA, "video": {**MEDIA["video"], "maxBitrateKbps": 1000}}
    rtc = FakeRtc()
    conn = await connect_livekit(rtc, grant_with(explicit))  # type: ignore[arg-type]
    await conn.video.publish({"width": 1280, "height": 720}, framerate=60)
    assert rtc.last()["video_encoding"] == {"max_bitrate": 1_500_000, "max_framerate": 60}, (
        "a room's own bitrate scales with a new framerate"
    )


async def test_older_server() -> None:
    rtc = FakeRtc()
    conn = await connect_livekit(rtc, grant_with(None))  # type: ignore[arg-type]
    assert conn.media is None
    await conn.video.publish({"width": 320, "height": 180})
    assert rtc.last() == {"source": 1}
    await conn.audio.publish({"sample_rate": 48000, "channels": 1})
    assert rtc.last() == {"source": 2}
    await conn.video.publish({"width": 320, "height": 180}, codec="h264")
    assert rtc.last() == {"source": 1, "video_codec": 1}
    await conn.video.publish({"width": 320, "height": 180}, framerate=15)
    assert rtc.last() == {"source": 1, "video_encoding": {"max_bitrate": 1_020_000, "max_framerate": 15}}, (
        "a framerate brings its bitrate"
    )


def test_real_livekit_encoding() -> None:
    """The real livekit.rtc: the options must survive its protobuf encoding."""
    rtc = pytest.importorskip("livekit.rtc")
    from google.protobuf.json_format import MessageToDict

    def encode(options: Any) -> Dict[str, Any]:
        return MessageToDict(type(options).FromString(options.SerializeToString()))

    video = encode(
        video_publish_options(
            rtc, VideoPlan(max_bitrate_kbps=1700, framerate=30, codec="h264", simulcast=False, priority="framerate")
        )
    )
    assert video == {
        "videoEncoding": {"maxBitrate": "1700000", "maxFramerate": 30.0},
        "videoCodec": "H264",
        "simulcast": False,
        "source": "SOURCE_CAMERA",
        "degradationPreference": "DEGRADATION_PREFERENCE_MAINTAIN_FRAMERATE",
    }, video
    audio = encode(audio_publish_options(rtc, AudioPlan(max_bitrate_kbps=48, dtx=False)))
    assert audio == {"audioEncoding": {"maxBitrate": "48000"}, "dtx": False, "source": "SOURCE_MICROPHONE"}, audio


async def test_frames_and_mute() -> None:
    rtc = FakeRtc()
    conn = await connect_livekit(rtc, grant_with(None))  # type: ignore[arg-type]
    from droidhub import AudioFormat, AudioFrame, FrameSource, VideoFrame

    video = await conn.video.publish(FrameSource(8, 4))
    video.push_frame(VideoFrame(8, 4, bytes(128)))
    assert rtc.frames[-1].args == (8, 4, 3, bytes(128))
    await video.stop()
    assert rtc.published[-1] == {"unpublished": "TR_1"}

    import array

    audio = await conn.audio.publish(AudioFormat(48000, 2))
    await audio.push_frame(AudioFrame(48000, 2, array.array("h", [1, -1, 2, -2])))
    assert rtc.frames[-1].args == (array.array("h", [1, -1, 2, -2]).tobytes(), 48000, 2, 2), "two samples per channel"
    wrong = await rejects(audio.push_frame(AudioFrame(16000, 2, array.array("h", [0, 0]))))
    assert isinstance(wrong, DroidHubError) and wrong.code == "invalid_request"
    await audio.mute()
    count = len(rtc.frames)
    await audio.push_frame(AudioFrame(48000, 2, array.array("h", [0, 0])))
    assert audio.muted and len(rtc.frames) == count, "muted frames are dropped"
    await audio.unmute()
    await audio.push_frame(AudioFrame(48000, 2, b"\x00\x00\x00\x00"))
    assert len(rtc.frames) == count + 1, "raw bytes work too"


def failed(err: Optional[BaseException], code: str, cause: Any = None) -> DroidHubError:
    """Checks an error is the SDK's own, with this code, and with LiveKit's original kept as its cause."""
    assert isinstance(err, DroidHubError), repr(err)
    assert err.code == code, repr(err)
    assert err.__cause__ is cause
    return err


EVERYTHING = ["video.publish", "audio.publish", "video.receive", "audio.receive", "data.publish"]


async def test_livekit_refusals_are_droidhub_errors() -> None:
    from droidhub import AudioFormat, FrameSource

    rtc = FakeRtc()
    conn = await connect_livekit(rtc, grant_with(None, can=EVERYTHING))  # type: ignore[arg-type]
    local = rtc.room.local_participant
    camera = await conn.video.publish(FrameSource(64, 64))
    mic = await conn.audio.publish(AudioFormat(48000, 1))

    refused = LiveKitError("engine is closed")
    local.fails = {"publish_track": refused, "unpublish_track": refused, "publish_data": refused}
    err = failed(await rejects(conn.data.send("t", "x")), "send_failed", refused)
    assert err.status == 0 and "engine is closed" in err.message
    failed(await rejects(conn.rpc.call("host", "battery")), "send_failed", refused)
    assert conn._core.rpc._pending == {}, "a call that wasn't sent isn't left waiting"
    failed(await rejects(conn.video.publish(FrameSource(64, 64))), "publish_failed", refused)
    failed(await rejects(conn.audio.publish(AudioFormat(48000, 1))), "publish_failed", refused)
    failed(await rejects(camera.stop()), "publish_failed", refused)
    failed(await rejects(mic.stop()), "publish_failed", refused)

    silent = AssertionError()
    local.fails = {"publish_data": silent}
    assert "AssertionError" in failed(await rejects(conn.data.send("t", "x")), "send_failed", silent).message
    bad_argument = TypeError("expected a str")
    local.fails = {"publish_data": bad_argument}
    failed(await rejects(conn.data.send("t", "x", to=[5])), "invalid_request", bad_argument)  # type: ignore[list-item]

    # The connection ended while LiveKit was failing: that's the reason to give.
    local.fails = {}
    rtc.room.disconnected_by(local, "publish_data", refused)
    failed(await rejects(conn.data.send("t", "x")), "not_connected", refused)


async def test_nothing_waits_on_an_ended_connection() -> None:
    from droidhub import AudioFormat, FrameSource

    rtc = FakeRtc()
    conn = await connect_livekit(rtc, grant_with(None, can=EVERYTHING))  # type: ignore[arg-type]
    local = rtc.room.local_participant
    camera = await conn.video.publish(FrameSource(64, 64))
    mic = await conn.audio.publish(AudioFormat(48000, 1))

    # LiveKit never answers a publish or an unpublish that was pending when the room ended.
    never = asyncio.get_running_loop().create_future()
    local.fails = {"publish_track": never, "unpublish_track": never}
    publishing = asyncio.ensure_future(rejects(conn.video.publish(FrameSource(64, 64))))
    stopping = asyncio.ensure_future(rejects(camera.stop()))
    await asyncio.sleep(0.01)
    assert not publishing.done() and not stopping.done()
    rtc.room.fire("disconnected", 4)
    failed(await asyncio.wait_for(publishing, 1), "not_connected")
    assert await asyncio.wait_for(stopping, 1) is None, "it's off the air: nothing failed"

    # Nor one made afterwards.
    failed(await asyncio.wait_for(rejects(conn.video.publish(FrameSource(64, 64))), 1), "not_connected")
    failed(await asyncio.wait_for(rejects(conn.audio.publish(AudioFormat(48000, 1))), 1), "not_connected")
    await asyncio.wait_for(camera.stop(), 1)
    await asyncio.wait_for(mic.stop(), 1)
    failed(await rejects(conn.rpc.call("host", "battery")), "not_connected")


async def test_stop() -> None:
    from droidhub import AudioFormat, AudioFrame, FrameSource

    rtc = FakeRtc()
    conn = await connect_livekit(rtc, grant_with(None))  # type: ignore[arg-type]
    local = rtc.room.local_participant
    camera = await conn.video.publish(FrameSource(64, 64))
    await camera.stop()
    await camera.stop()
    assert local.track_publications == {}, "stopping twice is fine"

    # A full reconnect publishes the track again under a new id.
    camera = await conn.video.publish(FrameSource(64, 64))
    ((_old, publication),) = local.track_publications.items()
    publication.sid = "TR_republished"
    local.track_publications = {"TR_republished": publication}
    await camera.stop()
    assert local.track_publications == {} and rtc.published[-1] == {"unpublished": "TR_republished"}

    mic = await conn.audio.publish(AudioFormat(48000, 1))
    await mic.stop()
    source = rtc.audio_sources[-1]
    assert source.closed
    await mic.mute()  # LiveKit fails an assertion on a closed source
    await mic.unmute()
    frames = len(rtc.frames)
    await mic.push_frame(AudioFrame(48000, 1, bytes(960)))
    await mic.stop()
    assert len(rtc.frames) == frames, "nothing goes out after stop()"

    # It couldn't be unpublished: it's silent all the same, and stop() can be tried again.
    mic = await conn.audio.publish(AudioFormat(48000, 1))
    local.fails = {"unpublish_track": LiveKitError("timed out")}
    err = await rejects(mic.stop())
    assert isinstance(err, DroidHubError) and err.code == "publish_failed" and rtc.audio_sources[-1].closed
    local.fails = {}
    await mic.stop()
    assert local.track_publications == {}


async def test_bad_frames_and_formats() -> None:
    from droidhub import AudioFormat, AudioFrame, FrameSource, VideoFrame

    rtc = FakeRtc()
    conn = await connect_livekit(rtc, grant_with(None, can=EVERYTHING))  # type: ignore[arg-type]
    # WebRTC aborts the process on these: they must never reach it.
    for width, height in ((0, 0), (-1, 5), (3, 64), (64, 3)):
        failed(await rejects(conn.video.publish(FrameSource(width, height))), "invalid_request")
    for rate, channels in ((0, 1), (48000, 0), (48000, -1)):
        failed(await rejects(conn.audio.publish(AudioFormat(rate, channels))), "invalid_request")
    assert rtc.sources == [] and rtc.published == []

    camera = await conn.video.publish(FrameSource(4, 4))
    for frame in (VideoFrame(0, 0, b""), VideoFrame(3, 4, bytes(48)), VideoFrame(4, 4, [0] * 64)):  # type: ignore[arg-type]
        with pytest.raises(DroidHubError) as caught:
            camera.push_frame(frame)
        assert caught.value.code == "invalid_request"
    assert rtc.frames == []
    mic = await conn.audio.publish(AudioFormat(48000, 1))
    err = await rejects(mic.push_frame(AudioFrame(48000, 1, [0] * 480)))
    assert isinstance(err, DroidHubError) and err.code == "invalid_request" and isinstance(err.__cause__, TypeError)


async def test_reading_failures() -> None:
    rtc = FakeRtc()
    conn = await connect_livekit(rtc, grant_with(None, can=EVERYTHING))  # type: ignore[arg-type]
    host = FakeParticipant("host")
    for kind, sid in ((FakeRtc.TrackKind.KIND_VIDEO, "TR_v"), (FakeRtc.TrackKind.KIND_AUDIO, "TR_a")):
        track = type("Track", (), {"kind": kind})()
        rtc.room.fire("track_subscribed", track, FakePublication(sid, kind), host)
    video, sound = conn.video.streams()[0], conn.audio.streams()[0]

    rtc.stream_failure = ValueError("Value out of range: -1")
    failed(await rejects(sound.frames(sample_rate=-1).__anext__()), "invalid_request", rtc.stream_failure)
    # What LiveKit does once the room is gone.
    await conn.disconnect()
    rtc.stream_failure = AssertionError()
    failed(await rejects(video.frames().__anext__()), "not_connected", rtc.stream_failure)
    failed(await rejects(sound.frames().__anext__()), "not_connected", rtc.stream_failure)


async def test_joining_and_leaving_failures(caplog: pytest.LogCaptureFixture) -> None:
    refused = LiveKitError("401 Unauthorized")
    rtc = FakeRtc()
    rtc.connect_failure = refused
    err = failed(await rejects(connect_livekit(rtc, grant_with(None))), "connect_failed", refused)  # type: ignore[arg-type]
    assert "401 Unauthorized" in err.message

    # Joined, then LiveKit failed: the room isn't left behind, connected.
    rtc = FakeRtc()
    broken = FakePublication("TR_v", FakeRtc.TrackKind.KIND_VIDEO)
    subscribing = AssertionError()

    def fail(_value: bool) -> None:
        raise subscribing

    broken.set_subscribed = fail  # type: ignore[method-assign]
    host = FakeParticipant("host")
    host.track_publications = {"v": broken}
    rtc.already_there = {"host": host}
    failed(await rejects(connect_livekit(rtc, grant_with(None, can=["video.receive"]))), "connect_failed", subscribing)  # type: ignore[arg-type]
    assert rtc.room.left == 1

    # disconnect() always ends the connection, so `async with` never hides the app's own error.
    rtc = FakeRtc()
    conn = await connect_livekit(rtc, grant_with(None))  # type: ignore[arg-type]
    rtc.room.disconnect_failure = RuntimeError("the native runtime cannot be used across fork()")
    with pytest.raises(KeyError):
        async with conn:
            raise KeyError("the app's")
    assert conn.state == "disconnected" and "leaving the room failed" in caplog.text


async def test_data_limits() -> None:
    rtc = FakeRtc()
    conn = await connect_livekit(rtc, grant_with(None, can=["data.publish"]))  # type: ignore[arg-type]
    await conn.data.send("t" * 128, b"x" * 15360)
    await conn.data.send("é" * 128, "é" * 7680)
    assert len(rtc.sent) == 2 and len(rtc.sent[1]["data"]) == 15360, "a topic counts characters, a payload bytes"

    for payload in (b"x" * 15361, "é" * 7681, bytearray(20000), memoryview(bytes(70000))):
        for reliable in (True, False):
            err = failed(await rejects(conn.data.send("t", payload, reliable=reliable)), "payload_too_large")
            assert err.status == 413
    for topic in ("", "t" * 129, None, 5):
        failed(await rejects(conn.data.send(topic, "x")), "invalid_request")  # type: ignore[arg-type]
    failed(await rejects(conn.rpc.call("host", "print", "x" * 15360)), "payload_too_large")
    assert len(rtc.sent) == 2, "refused before anything is sent"

    # An older reason to refuse still wins (DATA-5).
    rtc.room.fire("room_metadata_changed", "", json.dumps({"droidhub": {"estop": {"at": "t1", "reason": None}}}))
    failed(await rejects(conn.data.send("", b"x" * 15361)), "estopped")


async def test_rpc_answer_too_large() -> None:
    caller, device = linked_pair()
    device.rpc.handle("photo", lambda payload, ctx: "x" * payload)
    assert len(await caller.rpc.call("device", "photo", 15000)) == 15000
    err = await rejects(caller.rpc.call("device", "photo", 15360, timeout_ms=1000))
    assert isinstance(err, DroidHubError) and err.code == "payload_too_large", "not a silent rpc_timeout"
    assert "photo" in err.message

    def fail(_payload: Any, _ctx: Any) -> Any:
        raise DroidHubError("jammed", "x" * 20000)

    device.rpc.handle("fail", fail)
    err = await rejects(caller.rpc.call("device", "fail", timeout_ms=1000))
    assert isinstance(err, DroidHubError) and err.code == "payload_too_large"


async def test_capability_refusals_and_data() -> None:
    rtc = FakeRtc()
    conn = await connect_livekit(rtc, grant_with(None, can=["video.receive"]))  # type: ignore[arg-type]
    refused = await rejects(conn.video.publish({"width": 10, "height": 10}))
    assert isinstance(refused, DroidHubError) and refused.code == "insufficient_capability" and refused.status == 403
    no_data = await rejects(conn.data.send("t", "x"))
    assert isinstance(no_data, DroidHubError) and no_data.code == "insufficient_capability"

    rtc = FakeRtc()
    conn = await connect_livekit(rtc, grant_with(None, can=["data.publish"]))  # type: ignore[arg-type]
    await conn.data.send("pointer", '{"x":1}', to=["host"], reliable=False)
    assert rtc.sent[-1] == {
        "data": b'{"x":1}',
        "reliable": False,
        "topic": "pointer",
        "destination_identities": ["host"],
    }
    await conn.data.send("pointer", b"\x01")
    assert rtc.sent[-1]["reliable"] is True
    assert rtc.sent[-1]["destination_identities"] == [], "everyone; LiveKit before 1.4.0 can't take None"

    estops: List[Any] = []
    conn.on("estop", estops.append)
    rtc.room.fire("room_metadata_changed", "", json.dumps({"droidhub": {"estop": {"at": "t1", "reason": "drill"}}}))
    assert conn.estop == {"at": "t1", "reason": "drill"} and estops == [{"at": "t1", "reason": "drill"}]
    estopped = await rejects(conn.data.send("t", "x"))
    assert isinstance(estopped, DroidHubError) and estopped.code == "estopped" and estopped.status == 409
    rtc.room.fire("room_metadata_changed", "", "{}")
    assert conn.estop is None and estops[-1] is None

    got: List[Any] = []
    every: List[Any] = []
    off = conn.data.on("pointer", got.append)

    @conn.data.on("*")
    def star(message: Any) -> None:
        every.append(message)

    packet = type("Packet", (), {"data": b'{"x":2}', "topic": "pointer", "participant": FakeParticipant("viewer")})()
    rtc.room.fire("data_received", packet)
    assert got[0].from_ == "viewer" and got[0].json() == {"x": 2} and got[0].text() == '{"x":2}' and len(every) == 1
    off()
    server = type("Packet", (), {"data": b"hi", "topic": None, "participant": None})()
    rtc.room.fire("data_received", server)
    assert len(got) == 1 and every[-1].from_ is None and every[-1].topic == "", "a server's message has no sender"

    left: List[str] = []
    conn.on("disconnected", left.append)
    await conn.disconnect()
    assert conn.state == "disconnected" and left == ["CLIENT_INITIATED"]
    ended = await rejects(conn.data.send("t", "x"))
    assert isinstance(ended, DroidHubError) and ended.code == "not_connected"


async def test_capabilities_and_subscriptions() -> None:
    rtc = FakeRtc()
    remote = FakeParticipant("host", metadata=json.dumps({"can": ["video.publish"], "camera": "front"}), name="Host")
    pub_video = FakePublication("TR_v", FakeRtc.TrackKind.KIND_VIDEO, name="front")
    pub_audio = FakePublication("TR_a", FakeRtc.TrackKind.KIND_AUDIO)
    remote.track_publications = {"v": pub_video, "a": pub_audio}

    # Joined with video.receive only: subscribes to video, not audio.
    real_room = rtc.Room

    def room_with_host() -> Any:
        room = real_room()
        room.remote_participants = {"host": remote}
        return room

    rtc.Room = room_with_host  # type: ignore[method-assign]
    conn = await connect_livekit(rtc, grant_with(None, can=["video.receive"]))  # type: ignore[arg-type]
    assert pub_video.subscribed == [True] and pub_audio.subscribed == []
    assert conn.participants() == [Participant(identity="host", name="Host", can=["video.publish"], video="front")]

    streams: List[Any] = []
    conn.video.on("stream", streams.append)
    track = type("Track", (), {"kind": FakeRtc.TrackKind.KIND_VIDEO})()
    rtc.room.fire("track_subscribed", track, pub_video, remote)
    assert (
        len(streams) == 1
        and streams[0].from_ == "host"
        and streams[0].name == "front"
        and conn.video.streams() == streams
    )
    rtc.room.fire("track_subscribed", track, pub_video, remote)
    assert len(streams) == 1, "the same track isn't announced twice"
    ended: List[Any] = []
    conn.video.on("ended", ended.append)
    rtc.room.fire("track_unsubscribed", track, pub_video, remote)
    assert ended == streams and conn.video.streams() == []

    # The server adds audio.publish: metadata first, then the permission.
    changes: List[Any] = []
    conn.on("capabilities", changes.append)
    local = rtc.room.local_participant
    Perm = type("Perm", (), {"ByteSize": lambda self: 4})
    local.permissions = Perm()
    local.permissions.can_publish, local.permissions.can_subscribe, local.permissions.can_publish_sources = (
        False,
        True,
        [],
    )
    local.metadata = json.dumps({"can": ["video.receive", "audio.publish"]})
    rtc.room.fire("participant_metadata_changed", local, "", local.metadata)
    assert changes == [] and conn.can == ("video.receive",), "nothing counts before the media server allows it"
    local.permissions.can_publish, local.permissions.can_publish_sources = True, [2]
    rtc.room.fire("participant_permissions_changed", local, local.permissions)
    assert changes == [("video.receive", "audio.publish")] and conn.can == ("video.receive", "audio.publish")

    # audio.receive rides the one subscribe permission: it counts at once, and subscribes.
    local.metadata = json.dumps({"can": ["video.receive", "audio.publish", "audio.receive"]})
    rtc.room.fire("participant_metadata_changed", local, "", local.metadata)
    assert conn.can == ("video.receive", "audio.publish", "audio.receive") and len(changes) == 2
    assert pub_audio.subscribed == [True], "and it subscribes to the kind it can now receive"

    # Taking one away counts at once.
    local.metadata = json.dumps({"can": ["video.receive"]})
    rtc.room.fire("participant_metadata_changed", local, "", local.metadata)
    assert conn.can == ("video.receive",) and len(changes) == 3

    updated: List[Participant] = []
    conn.on("participant.updated", updated.append)
    rtc.room.fire("participant_metadata_changed", remote, "", json.dumps({"can": ["data.publish"]}))
    assert updated[0].identity == "host" and updated[0].can == ["data.publish"]

    joined: List[Participant] = []
    conn.on("participant.joined", joined.append)
    rtc.room.fire("participant_connected", FakeParticipant("guest_1"))
    assert joined[0].identity == "guest_1" and joined[0].name is None and joined[0].video is None


async def test_reconnect_events() -> None:
    rtc = FakeRtc()
    conn = await connect_livekit(rtc, grant_with(None))  # type: ignore[arg-type]
    seen: List[str] = []
    conn.on("reconnecting", lambda: seen.append("reconnecting"))
    conn.on("reconnected", lambda: seen.append("reconnected"))
    rtc.room.fire("reconnecting")
    assert conn.state == "reconnecting"
    rtc.room.fire("reconnected")
    assert conn.state == "connected" and seen == ["reconnecting", "reconnected"]


async def test_async_handlers() -> None:
    rtc = FakeRtc()
    conn = await connect_livekit(rtc, grant_with(None))  # type: ignore[arg-type]
    seen: List[str] = []

    async def handler(participant: Participant) -> None:
        await asyncio.sleep(0)
        seen.append(participant.identity)

    conn.on("participant.left", handler)
    rtc.room.fire("participant_disconnected", FakeParticipant("p"))
    await asyncio.sleep(0.01)
    assert seen == ["p"], "an async handler runs on the loop"


async def test_missing_livekit(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    real_import = builtins.__import__

    def no_livekit(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "livekit" or name.startswith("livekit."):
            raise ImportError("No module named 'livekit'", name="livekit")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_livekit)
    dh, _ = stubbed(ok(grant_with(None)))
    err = await rejects(dh.room("room_1").connect(identity="x"))
    assert isinstance(err, DroidHubError) and err.code == "missing_dependency" and "droidhub[rtc]" in err.message

    dh, _ = stubbed(ok({**grant_with(None), "transport": {"kind": "rapidvideo", "url": "x", "token": "y"}}))
    err = await rejects(dh.room("room_1").connect(identity="x"))
    assert isinstance(err, DroidHubError) and err.code == "unsupported_transport"


# ---------------------------------------------------------------------- RPC


def linked_pair() -> tuple[ConnectionCore, ConnectionCore]:
    """Two connections whose data reaches each other, as a room would carry it."""
    cores: Dict[str, ConnectionCore] = {}

    def sender(me: str) -> Any:
        async def send(topic: str, data: bytes, to: Optional[List[str]], reliable: bool) -> None:
            for identity, core in cores.items():
                if identity != me and (to is None or identity in to):
                    asyncio.get_running_loop().call_soon(core.receive, data_message(topic, me, data))

        return send

    for identity in ("caller", "device"):
        cores[identity] = ConnectionCore(grant_with(None, identity=identity, can=["data.publish"]), sender(identity))
    return cores["caller"], cores["device"]


async def test_rpc() -> None:
    caller, device = linked_pair()
    contexts: List[Any] = []

    async def move(payload: Any, ctx: Any) -> Any:
        contexts.append(ctx)
        return {"moved": payload["x"]}

    device.rpc.handle("move", move)
    assert await caller.rpc.call("device", "move", {"x": 3}) == {"moved": 3}
    assert contexts[0].from_ == "caller"

    def fail(_payload: Any, _ctx: Any) -> Any:
        raise DroidHubError("too_fast", "Slow down.")

    off = device.rpc.handle("fail", fail)
    err = await rejects(caller.rpc.call("device", "fail"))
    assert isinstance(err, DroidHubError) and err.code == "too_fast" and err.message == "Slow down."

    def crash(_payload: Any, _ctx: Any) -> Any:
        raise ValueError("nope")

    device.rpc.handle("crash", crash)
    err = await rejects(caller.rpc.call("device", "crash"))
    assert isinstance(err, DroidHubError) and err.code == "rpc_error" and err.message == "nope"

    off()
    err = await rejects(caller.rpc.call("device", "fail"))
    assert isinstance(err, DroidHubError) and err.code == "rpc_unknown_method"

    err = await rejects(caller.rpc.call("nobody", "move", timeout_ms=30))
    assert isinstance(err, DroidHubError) and err.code == "rpc_timeout" and "30 ms" in err.message

    seen: List[Any] = []
    device.messages.on("*", seen.append)
    await caller.rpc.call("device", "move", {"x": 1})
    assert seen == [], '"*" listeners never see RPC'

    pending = asyncio.ensure_future(caller.rpc.call("nobody", "move"))
    await asyncio.sleep(0.01)
    caller.link("disconnected", "client")
    err = await rejects(pending)
    assert isinstance(err, DroidHubError) and err.code == "not_connected", "a disconnect ends pending calls"


async def test_rpc_answer_only_from_callee() -> None:
    caller, _device = linked_pair()
    pending = asyncio.ensure_future(caller.rpc.call("absent", "move", timeout_ms=50))
    await asyncio.sleep(0.005)
    call_id = next(iter(caller.rpc._pending))
    forged = json.dumps({"rpc": 1, "kind": "res", "id": call_id, "ok": True, "payload": "forged"}).encode()
    caller.receive(data_message("dh.rpc", "intruder", forged))
    err = await rejects(pending)
    assert isinstance(err, DroidHubError) and err.code == "rpc_timeout", "only the connection called can answer"


async def test_rpc_sender_comes_from_the_media_server() -> None:
    sent: List[Any] = []

    async def send(topic: str, data: bytes, to: Any, reliable: bool) -> None:
        sent.append((topic, data, to))

    c = ConnectionCore(grant_with(None, can=["data.publish"]), send)
    called = []
    c.rpc.handle("battery", lambda payload, ctx: called.append(ctx.from_) or 1)
    claim = {"rpc": 1, "kind": "req", "id": "r1", "method": "battery", "from": "admin", "payload": None}
    c.receive(data_message("dh.rpc", None, json.dumps(claim).encode()))
    await asyncio.sleep(0.01)
    assert called == [] and sent == [], "a request whose sender isn't known goes unanswered, whatever it claims"

    pending = asyncio.ensure_future(c.rpc.call("rover", "battery", timeout_ms=50))
    await asyncio.sleep(0.005)
    call_id = next(iter(c.rpc._pending))
    forged = json.dumps({"rpc": 1, "kind": "res", "id": call_id, "ok": True, "payload": "forged"}).encode()
    c.receive(data_message("dh.rpc", None, forged))
    err = await rejects(pending)
    assert isinstance(err, DroidHubError) and err.code == "rpc_timeout", (
        "an answer whose sender isn't known doesn't count"
    )


# ----------------------------------------------------------------- failsafe

BYTES = b"{}"


def core() -> ConnectionCore:
    async def send(*_: Any) -> None:
        pass

    return ConnectionCore(grant_with(None, can=["data.publish"]), send)


def feed(c: ConnectionCore, topic: str = "drive", sender: Optional[str] = "pilot") -> None:
    c.receive(data_message(topic, sender, BYTES))


def estop(c: ConnectionCore, on: bool) -> None:
    c.room_metadata(
        json.dumps({"droidhub": {"estop": {"at": "2026-12-17T00:00:00Z", "reason": "test"}}}) if on else "{}"
    )


def watch(c: Any, **options: Any) -> tuple[Any, List[str]]:
    failsafe = c.failsafe(**options)
    seen: List[str] = []
    failsafe.on("stop", lambda reason: seen.append(f"stop:{reason}"))
    failsafe.on("resume", lambda: seen.append("resume"))
    return failsafe, seen


async def test_failsafe_timeout_and_resume() -> None:
    c = core()
    failsafe, seen = watch(c, timeout_ms=40)
    await asyncio.sleep(0.08)
    assert failsafe.state == "idle" and seen == [], "idle until the first input"
    feed(c)
    assert failsafe.state == "active" and failsafe.reason is None
    await asyncio.sleep(0.02)
    feed(c)
    await asyncio.sleep(0.025)
    assert failsafe.state == "active" and seen == [], "input inside the timeout keeps it active"
    await asyncio.sleep(0.06)
    assert seen == ["stop:timeout"] and failsafe.state == "stopped" and failsafe.reason == "timeout"
    estop(c, True)
    assert seen == ["stop:timeout"], "a second reason while stopped doesn't fire again"
    estop(c, False)
    feed(c)
    assert seen == ["stop:timeout", "resume"] and failsafe.state == "active" and failsafe.reason is None
    failsafe.close()
    await asyncio.sleep(0.08)
    assert len(seen) == 2, "close() stops watching"


async def test_failsafe_topics() -> None:
    c = core()
    failsafe, seen = watch(c, topics=["drive"], timeout_ms=40)
    feed(c, "telemetry")
    assert failsafe.state == "idle", "other topics aren't input"
    feed(c, "drive")
    await asyncio.sleep(0.02)
    feed(c, "telemetry")
    await asyncio.sleep(0.035)
    assert seen == ["stop:timeout"], "and don't keep it alive"


async def test_failsafe_rpc_not_input() -> None:
    c = core()
    failsafe, _ = watch(c, timeout_ms=0)
    c.receive(data_message("dh.rpc", "pilot", b'{"rpc":1,"kind":"res","id":"x","ok":true}'))
    assert failsafe.state == "idle", "RPC isn't input, even with every topic watched"
    feed(c, "dh.hb")
    feed(c, "dh.anything")
    assert failsafe.state == "idle", "no reserved dh.* topic is input (a v1 heartbeat mustn't count as a command)"
    feed(c, "anything")
    assert failsafe.state == "active"


async def test_reserved_topics() -> None:
    c = core()
    every: List[str] = []
    exact: List[str] = []
    c.messages.on("*", lambda m: every.append(m.topic))
    c.messages.on("dh.hb", lambda m: exact.append(m.topic))
    feed(c, "dh.hb")
    feed(c, "drive")
    assert every == ["drive"] and exact == ["dh.hb"], "* handlers don't see dh.*; a handler for that exact topic does"
    refused = await rejects(c.send("dh.mine", "x"))
    assert isinstance(refused, DroidHubError) and refused.code == "invalid_request", "apps can't send on dh.*"


async def test_failsafe_sender_left() -> None:
    c = core()
    failsafe, seen = watch(c, timeout_ms=0)
    state_in_handler: List[str] = []
    c.messages.on("drive", lambda _m: state_in_handler.append(failsafe.state))
    feed(c, "drive", "pilot")
    assert state_in_handler == ["active"], "it's active before the app's handler sees the input"
    await asyncio.sleep(0.03)
    assert failsafe.state == "active", "timeout_ms 0 turns the timer off"
    c.events.emit("participant.left", Participant(identity="viewer"))
    assert failsafe.state == "active", "someone else leaving changes nothing"
    c.events.emit("participant.left", Participant(identity="pilot"))
    assert seen == ["stop:sender_left"]


async def test_failsafe_server_input() -> None:
    c = core()
    failsafe, seen = watch(c, timeout_ms=0)
    feed(c, "drive", None)
    c.events.emit("participant.left", Participant(identity="pilot"))
    assert failsafe.state == "active" and seen == [], "input from a server has no sender to leave"


def test_estop_from_room_state() -> None:
    def meta(state: Any) -> str:
        return json.dumps({"droidhub": state})

    at = "2026-12-29T10:00:00Z"
    assert estop_from(None) is None and estop_from("not json") is None and estop_from('{"other":1}') is None
    assert estop_from(meta({"v": 1, "controller": None, "estop": None})) is None, "v1, clear"
    assert estop_from(meta({"v": 1, "estop": {"at": at, "reason": "test"}})) == {"at": at, "reason": "test"}
    assert estop_from(meta({"estop": {"at": at, "reason": None}})) == {"at": at, "reason": None}, (
        "ESTOP-4: no v (an older server) reads as usual"
    )
    assert estop_from(meta({"estop": None})) is None
    for v in (2, "1", None, 1.0, 1.5, True):
        got = estop_from(meta({"v": v, "estop": None}))
        assert got is not None and "update" in (got["reason"] or ""), f"ESTOP-4: v={v!r} fails safe, as e-stopped"


async def test_unknown_room_state_estops() -> None:
    c = core()
    seen: List[Any] = []
    c.events.on("estop", seen.append)
    c.room_metadata(json.dumps({"droidhub": {"v": 2, "estop": None}}))
    err = await rejects(c.send("drive", "{}"))
    assert c.estop is not None and len(seen) == 1, "ESTOP-4: a room state this SDK can't read e-stops the connection"
    assert isinstance(err, DroidHubError) and err.code == "estopped"
    c.room_metadata(json.dumps({"droidhub": {"v": 1, "estop": None}}))
    assert c.estop is None and seen[-1] is None, "and a readable one clears it"


async def test_failsafe_estop() -> None:
    c = core()
    failsafe, seen = watch(c)
    estop(c, True)
    assert seen == ["stop:estop"] and failsafe.reason == "estop", "the e-stop stops it even before any input"
    feed(c)
    assert failsafe.state == "stopped" and len(seen) == 1, "input while e-stopped doesn't resume it"
    estop(c, False)
    assert failsafe.state == "stopped", "clearing the e-stop waits for input"
    feed(c)
    assert seen == ["stop:estop", "resume"]
    failsafe.close()


async def test_failsafe_link() -> None:
    c = core()
    failsafe, seen = watch(c)
    feed(c)
    c.link("reconnecting")
    assert seen == ["stop:reconnecting"]
    feed(c)
    assert failsafe.state == "stopped", "input while reconnecting doesn't resume it"
    c.link("connected")
    assert failsafe.state == "stopped" and len(seen) == 1, "reconnecting waits for input"
    feed(c)
    assert seen == ["stop:reconnecting", "resume"]
    failsafe.close()


async def test_failsafe_disconnect() -> None:
    c = core()
    failsafe, seen = watch(c)
    feed(c)
    c.link("disconnected", "client")
    feed(c)
    assert seen == ["stop:disconnected"] and failsafe.state == "stopped" and failsafe.reason == "disconnected"


async def test_failsafe_starts_stopped() -> None:
    c = core()
    estop(c, True)
    failsafe, seen = watch(c)
    assert failsafe.state == "stopped" and failsafe.reason == "estop"
    await asyncio.sleep(0)
    assert seen == ["stop:estop"], "and says so to handlers added right after"
    failsafe.close()


async def test_failsafe_validation_and_many() -> None:
    c = core()
    with pytest.raises(DroidHubError) as bad:
        c.failsafe(timeout_ms=-1)
    assert bad.value.code == "invalid_request"
    with pytest.raises(DroidHubError):
        c.failsafe(topics="drive")  # type: ignore[arg-type]
    two = [c.failsafe(timeout_ms=0), c.failsafe(timeout_ms=0)]
    feed(c)
    assert all(f.state == "active" for f in two), "several on one connection each watch"
    for f in two:
        f.close()


async def test_failsafe_follows_the_room() -> None:
    rtc = FakeRtc()
    conn = await connect_livekit(rtc, grant_with(None, can=["data.publish"]))  # type: ignore[arg-type]
    failsafe, seen = watch(conn, timeout_ms=0)
    rtc.room.fire(
        "data_received",
        type("Packet", (), {"data": BYTES, "topic": "drive", "participant": FakeParticipant("pilot")})(),
    )
    rtc.room.fire("participant_disconnected", FakeParticipant("pilot"))
    assert seen == ["stop:sender_left"], "conn.failsafe follows the room"
    rtc.room.fire(
        "data_received",
        type("Packet", (), {"data": BYTES, "topic": "drive", "participant": FakeParticipant("pilot")})(),
    )
    rtc.room.fire("reconnecting")
    assert seen == ["stop:sender_left", "resume", "stop:reconnecting"]
    failsafe.close()
