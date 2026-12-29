from __future__ import annotations

import hashlib
import hmac
import json
import re
from typing import (
    TYPE_CHECKING,
    Any,
    AsyncIterator,
    Awaitable,
    Callable,
    Dict,
    List,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    Union,
    cast,
)

import httpx

from ._connection import transport_for
from ._errors import DroidHubError
from ._http import Http, query, seg, to_base64, to_seconds

if TYPE_CHECKING:
    from ._livekit import LiveKitConnection
    from .types import (
        ApiKey,
        ApiUsage,
        AuditEntry,
        AuditPage,
        Capability,
        ConnectionGrant,
        CreatedApiKey,
        CreatedInvitation,
        CreatedStreamKey,
        DataSendResult,
        DroidHubWebhookEvent,
        EstopState,
        EventPage,
        HlsMode,
        Invitation,
        Member,
        Org,
        OrgSettings,
        PlatformEvent,
        RevokedStreamKey,
        RolledApiKey,
        Room,
        RoomParticipant,
        RoomSession,
        RoomSettings,
        StreamKey,
        WebhookDelivery,
        WebhookDeliveryDetail,
        WebhookDeliveryPage,
        WebhookEndpoint,
        WebhookEndpointWithSecret,
        WebhookTestResult,
        WhoAmI,
    )

__all__ = ["DroidHub", "NOT_GIVEN"]

DEFAULT_BASE_URL = "https://platform.droidhub.cloud"


class _NotGiven:
    """Marks an argument that wasn't passed, where None means something (null)."""

    def __bool__(self) -> bool:
        return False

    def __repr__(self) -> str:
        return "NOT_GIVEN"


NOT_GIVEN: Any = _NotGiven()


def _body(**fields: Any) -> Dict[str, Any]:
    """A JSON body from the fields that were given: None and NOT_GIVEN are left out."""
    return {name: value for name, value in fields.items() if value is not None and value is not NOT_GIVEN}


def _seconds(value: Optional[Union[int, float, str]], field: str) -> Optional[Union[int, float]]:
    return None if value is None else to_seconds(value, field)


async def _paginate(
    page: Callable[[Optional[str]], Awaitable[Tuple[List[Any], Optional[str]]]],
    before: Optional[str] = None,
) -> AsyncIterator[Any]:
    """Every item of a newest-first list, page after page, until a page has no ``next``."""
    while True:
        items, next_cursor = await page(before)
        for item in items:
            yield item
        # A cursor that doesn't move would loop forever.
        if not next_cursor or next_cursor == before:
            return
        before = next_cursor


# --------------------------------------------------------------------- rooms


class _RoomSettings:
    """The room's media settings: what it set itself, over its organisation's."""

    def __init__(self, http: Http, path: str) -> None:
        self._http = http
        self._path = path

    async def get(self) -> RoomSettings:
        return cast("RoomSettings", await self._http.request("GET", f"{self._path}/settings"))

    async def update(self, patch: Mapping[str, Mapping[str, Any]]) -> RoomSettings:
        """Set fields, or set one to None to inherit the organisation's again. Applies to connections made after it."""
        return cast("RoomSettings", await self._http.request("PATCH", f"{self._path}/settings", dict(patch)))


class _RoomKeys:
    def __init__(self, http: Http, path: str) -> None:
        self._http = http
        self._path = path

    async def create(
        self,
        *,
        can: Sequence[Capability],
        identity: Optional[str] = None,
        label: Optional[str] = None,
        expires_in: Optional[Union[int, float, str]] = None,
    ) -> CreatedStreamKey:
        """
        Mint a stream key for this room. ``streamKey`` is returned once; hand it
        to the app that connects. ``expires_in``: seconds, or "30m", "1h", "7d".
        Default: no expiry.
        """
        body = _body(can=list(can), identity=identity, label=label, expiresIn=_seconds(expires_in, "expires_in"))
        return cast("CreatedStreamKey", await self._http.request("POST", f"{self._path}/keys", body))

    async def list(self) -> List[StreamKey]:
        return cast("List[StreamKey]", (await self._http.request("GET", f"{self._path}/keys"))["keys"])


class _RoomParticipants:
    """Who's connected right now, and what they may do."""

    def __init__(self, http: Http, path: str) -> None:
        self._http = http
        self._path = path

    def _one(self, identity: str) -> str:
        return f"{self._path}/participants/{seg(identity)}"

    async def list(self) -> List[RoomParticipant]:
        return cast(
            "List[RoomParticipant]", (await self._http.request("GET", f"{self._path}/participants"))["participants"]
        )

    async def get(self, identity: str) -> Optional[RoomParticipant]:
        """One connection, or None when nobody with that identity is connected."""
        try:
            return cast("RoomParticipant", (await self._http.request("GET", self._one(identity)))["participant"])
        except DroidHubError as err:
            if err.code == "not_connected":
                return None
            raise

    async def update(self, identity: str, *, can: Sequence[Capability]) -> RoomParticipant:
        """
        Change what a live connection may do, without it reconnecting: turn its
        receiving, audio.publish (to mute it) and data.publish on or off.
        video.publish stays as it connected. Works on connections made through
        API v2.
        """
        result = await self._http.request("PATCH", self._one(identity), {"can": list(can)})
        return cast("RoomParticipant", result["participant"])

    async def remove(self, identity: str) -> None:
        """Disconnect someone. Their key still works: revoke it to keep them out."""
        await self._http.request("DELETE", self._one(identity))


class _RoomData:
    def __init__(self, http: Http, path: str) -> None:
        self._http = http
        self._path = path

    async def send(
        self,
        topic: str,
        payload: Union[bytes, bytearray, memoryview, str],
        *,
        to: Optional[Sequence[str]] = None,
        reliable: Optional[bool] = None,
    ) -> DataSendResult:
        """
        Send a data message into the room from your server, without
        connecting. Receivers get it with ``from_`` None. Needs rooms:connect.
        ``sent`` is False when the room isn't open (nobody connected lately).
        """
        content = {"text": payload} if isinstance(payload, str) else {"base64": to_base64(bytes(payload))}
        body = {"topic": topic, **content, **_body(to=list(to) if to is not None else None, reliable=reliable)}
        result = await self._http.request("POST", f"{self._path}/data", body)
        out: Dict[str, Any] = {"sent": result["sent"]}
        if result.get("bytes") is not None:
            out["bytes"] = result["bytes"]
        return cast("DataSendResult", out)


class RoomHandle:
    """One room, named by id. Nothing is fetched until you call a method."""

    def __init__(self, http: Http, room_id: str) -> None:
        self._http = http
        self.id = room_id
        self._path = f"/rooms/{seg(room_id)}"
        self.settings = _RoomSettings(http, self._path)
        self.keys = _RoomKeys(http, self._path)
        self.participants = _RoomParticipants(http, self._path)
        self.data = _RoomData(http, self._path)

    def __repr__(self) -> str:
        return f"RoomHandle({self.id!r})"

    async def get(self) -> Room:
        return cast("Room", (await self._http.request("GET", self._path))["room"])

    async def update(self, *, name: Optional[str] = None, hls: Optional[HlsMode] = None) -> Room:
        return cast("Room", (await self._http.request("PATCH", self._path, _body(name=name, hls=hls)))["room"])

    async def delete(self) -> None:
        await self._http.request("DELETE", self._path)

    async def estop(self, reason: Optional[str] = None) -> EstopState:
        """
        Latch the e-stop: nobody in the room can send data until it's cleared,
        including connections that join meanwhile. Calling it again keeps the
        first time and reason.
        """
        result = await self._http.request("POST", f"{self._path}/estop", None if reason is None else {"reason": reason})
        return cast("EstopState", result["estop"])

    async def clear_estop(self) -> None:
        """Clear the e-stop: every connection gets back the data permission it was granted."""
        await self._http.request("DELETE", f"{self._path}/estop")

    async def sessions(self) -> List[RoomSession]:
        """The room's live periods, newest first."""
        return cast("List[RoomSession]", (await self._http.request("GET", f"{self._path}/sessions"))["sessions"])

    async def grant(
        self,
        *,
        identity: Optional[str] = None,
        can: Optional[Sequence[Capability]] = None,
        video: Optional[str] = None,
        name: Optional[str] = None,
    ) -> ConnectionGrant:
        """The grant to join, without joining: for handing to another process or transport."""
        body = _body(identity=identity, can=list(can) if can is not None else None, video=video, name=name)
        return cast("ConnectionGrant", await self._http.request("POST", f"{self._path}/connect", body))

    async def connect(
        self,
        *,
        identity: Optional[str] = None,
        can: Optional[Sequence[Capability]] = None,
        video: Optional[str] = None,
        name: Optional[str] = None,
    ) -> LiveKitConnection:
        """
        Join the room. ``identity`` is required with an API key; a stream key
        connects as its fixed identity (a different one fails with
        ``identity_fixed``), or as a made-up guest identity when it has none
        (passing one fails with ``identity_not_allowed``). ``can`` defaults to
        ``["video.receive", "audio.receive", "data.publish"]`` with an API key
        and to everything a stream key allows. ``video`` names this connection's
        video ("main" by default); ``name`` is what others see.
        """
        granted = await self.grant(identity=identity, can=can, video=video, name=name)
        kind = granted["transport"]["kind"]
        adapter = transport_for(kind)
        if adapter is None:
            raise DroidHubError(
                "unsupported_transport",
                f'This version of droidhub can\'t connect over "{kind}". Update it: pip install -U "droidhub[rtc]"',
            )
        return cast("LiveKitConnection", await adapter(granted))


class Rooms:
    """``dh.room(id)`` names a room; ``dh.room.create()`` and ``dh.room.list()`` work on all of them."""

    def __init__(self, http: Http) -> None:
        self._http = http

    def __call__(self, room_id: str) -> RoomHandle:
        return RoomHandle(self._http, room_id)

    async def create(
        self,
        *,
        name: str,
        hls: Optional[HlsMode] = None,
        settings: Optional[Mapping[str, Mapping[str, Any]]] = None,
    ) -> Room:
        """
        Create a room. ``hls`` defaults to the organisation's ``newRooms.hls``
        ("off" unless changed); ``settings`` sets the room's own media settings.
        """
        body = _body(name=name, hls=hls, settings=dict(settings) if settings is not None else None)
        return cast("Room", (await self._http.request("POST", "/rooms", body))["room"])

    async def list(self) -> List[Room]:
        return cast("List[Room]", (await self._http.request("GET", "/rooms"))["rooms"])


# -------------------------------------------------------------------- events


class Events:
    """What happened in the organisation's rooms, kept 30 days, newest first. Needs rooms:read."""

    def __init__(self, http: Http) -> None:
        self._http = http

    async def list(
        self,
        *,
        room_id: Optional[str] = None,
        type: Optional[str] = None,
        before: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> EventPage:
        """One page. Pass its ``next`` as ``before`` for the next one. ``limit``: 1 to 200, default 50."""
        q = query({"roomId": room_id, "type": type, "before": before, "limit": limit})
        return cast("EventPage", await self._http.request("GET", f"/events{q}"))

    def iterate(
        self,
        *,
        room_id: Optional[str] = None,
        type: Optional[str] = None,
        before: Optional[str] = None,
        page_size: Optional[int] = None,
    ) -> AsyncIterator[PlatformEvent]:
        """Every event that matches, page after page: ``async for event in dh.events.iterate()``."""

        async def page(cursor: Optional[str]) -> Tuple[List[Any], Optional[str]]:
            result = await self.list(room_id=room_id, type=type, before=cursor, limit=page_size)
            return result["events"], result["next"]

        return _paginate(page, before)


# ----------------------------------------------------------------------- org


class _StreamKeys:
    def __init__(self, http: Http) -> None:
        self._http = http

    async def get(self, key_id: str) -> StreamKey:
        """One stream key, by id."""
        return cast("StreamKey", (await self._http.request("GET", f"/keys/{seg(key_id)}"))["key"])

    async def revoke(self, key_id: str) -> RevokedStreamKey:
        """Revoke a stream key: whoever is connected with it is disconnected, and it can't connect again."""
        return cast("RevokedStreamKey", await self._http.request("DELETE", f"/keys/{seg(key_id)}"))


class _OrgSettings:
    """Media settings every room inherits, and what new rooms record."""

    def __init__(self, http: Http) -> None:
        self._http = http

    async def get(self) -> OrgSettings:
        """Needs org:read."""
        return cast("OrgSettings", await self._http.request("GET", "/org/settings"))

    async def update(self, patch: Mapping[str, Mapping[str, Any]]) -> OrgSettings:
        """Set fields, or set one to None to go back to the platform default. Needs org:write."""
        return cast("OrgSettings", await self._http.request("PATCH", "/org/settings", dict(patch)))


class _OrgKeys:
    def __init__(self, http: Http) -> None:
        self._http = http

    async def list(self) -> List[ApiKey]:
        return cast("List[ApiKey]", (await self._http.request("GET", "/org/keys"))["keys"])

    async def get(self, key_id: str) -> ApiKey:
        return cast("ApiKey", (await self._http.request("GET", f"/org/keys/{seg(key_id)}"))["key"])

    async def create(
        self,
        *,
        name: str,
        permissions: Mapping[str, Sequence[str]],
        expires_in: Optional[Union[int, float, str]] = None,
        server: Optional[bool] = None,
    ) -> CreatedApiKey:
        """
        Create an API key holding no more than the calling key does. ``apiKey``
        is returned once. ``expires_in``: seconds, or "30d", "12h": from a day to
        a year (default: no expiry). ``server``: a key used only on your
        servers, with no rate limit (default: False).
        """
        body = _body(
            name=name,
            permissions={scope: list(actions) for scope, actions in permissions.items()},
            expiresIn=_seconds(expires_in, "expires_in"),
            server=server,
        )
        return cast("CreatedApiKey", await self._http.request("POST", "/org/keys", body))

    async def update(self, key_id: str, *, server: bool) -> ApiKey:
        """Make a key a server key (no rate limit) or not, from its next request."""
        return cast(
            "ApiKey", (await self._http.request("PATCH", f"/org/keys/{seg(key_id)}", {"server": server}))["key"]
        )

    async def roll(self, key_id: str, *, expire_old_in: Optional[Union[int, str]] = None) -> RolledApiKey:
        """
        Replace a key: a new one with the same name, access, server setting and
        lifetime. The old one keeps working for ``expire_old_in``: 0, "1h",
        "24h" (the default) or "7d". A key can roll itself. ``apiKey`` is
        returned once.
        """
        body = {} if expire_old_in is None else {"expireOldIn": to_seconds(expire_old_in, "expire_old_in")}
        return cast("RolledApiKey", await self._http.request("POST", f"/org/keys/{seg(key_id)}/roll", body))

    async def delete(self, key_id: str) -> None:
        await self._http.request("DELETE", f"/org/keys/{seg(key_id)}")


class _OrgAudit:
    """Who changed what in the organisation, newest first. Needs audit:read, or a key with every other scope."""

    def __init__(self, http: Http) -> None:
        self._http = http

    async def list(
        self,
        *,
        category: Optional[str] = None,
        actor: Optional[str] = None,
        q: Optional[str] = None,
        before: Optional[str] = None,
        limit: Optional[int] = None,
    ) -> AuditPage:
        """``category``: keys, webhooks, rooms, members or settings. ``actor``: ``user:<id>``,
        ``api_key:<id>`` or ``platform``. ``q``: words in a name, or a target's id."""
        qs = query({"category": category, "actor": actor, "q": q, "before": before, "limit": limit})
        return cast("AuditPage", await self._http.request("GET", f"/org/audit{qs}"))

    def iterate(
        self,
        *,
        category: Optional[str] = None,
        actor: Optional[str] = None,
        q: Optional[str] = None,
        before: Optional[str] = None,
        page_size: Optional[int] = None,
    ) -> AsyncIterator[AuditEntry]:
        """Every entry that matches, page after page: ``async for entry in dh.org.audit.iterate()``."""

        async def page(cursor: Optional[str]) -> Tuple[List[Any], Optional[str]]:
            result = await self.list(category=category, actor=actor, q=q, before=cursor, limit=page_size)
            return result["entries"], result["next"]

        return _paginate(page, before)


class _OrgMembers:
    """Managing members (not listing them) needs an API key with every scope."""

    def __init__(self, http: Http) -> None:
        self._http = http

    async def list(self) -> List[Member]:
        return cast("List[Member]", (await self._http.request("GET", "/org/members"))["members"])

    async def update(self, user_id: str, *, role: str) -> Member:
        """Make a member an admin or a plain member. Owners are managed in the dashboard."""
        return cast(
            "Member", (await self._http.request("PATCH", f"/org/members/{seg(user_id)}", {"role": role}))["member"]
        )

    async def remove(self, user_id: str) -> None:
        """Remove someone from the organisation. Owners are managed in the dashboard."""
        await self._http.request("DELETE", f"/org/members/{seg(user_id)}")


class _OrgInvitations:
    def __init__(self, http: Http) -> None:
        self._http = http

    async def list(self) -> List[Invitation]:
        """Invitations that can still be accepted."""
        return cast("List[Invitation]", (await self._http.request("GET", "/org/invitations"))["invitations"])

    async def create(self, *, email: str, role: Optional[str] = None) -> CreatedInvitation:
        """
        Invite someone by email. They accept at ``acceptUrl`` within 48 hours,
        signed in with that address. If ``emailed`` is False, send them the link.
        """
        return cast(
            "CreatedInvitation", await self._http.request("POST", "/org/invitations", _body(email=email, role=role))
        )

    async def cancel(self, invitation_id: str) -> None:
        await self._http.request("DELETE", f"/org/invitations/{seg(invitation_id)}")


class _OrgWebhooks:
    def __init__(self, http: Http) -> None:
        self._http = http

    @staticmethod
    def _hook(endpoint_id: str) -> str:
        return f"/org/webhooks/{seg(endpoint_id)}"

    async def list(self) -> List[WebhookEndpoint]:
        """Every endpoint, with how its latest delivery went."""
        return cast("List[WebhookEndpoint]", (await self._http.request("GET", "/org/webhooks"))["endpoints"])

    async def create(
        self,
        url: Union[str, Mapping[str, Any]],
        *,
        events: Optional[Sequence[str]] = NOT_GIVEN,
    ) -> WebhookEndpointWithSecret:
        """
        Register an endpoint (a URL alone takes the default events). Its signing
        ``secret`` is returned once. ``events``: the event types it receives;
        leave it out (or None) for every type except ``participant.joined`` and
        ``participant.left``, which must be listed.
        """
        if isinstance(url, Mapping):
            body: Dict[str, Any] = dict(url)
        else:
            body = {"url": url}
            if events is not NOT_GIVEN:
                body["events"] = list(events) if events is not None else None
        return cast("WebhookEndpointWithSecret", (await self._http.request("POST", "/org/webhooks", body))["endpoint"])

    async def update(
        self,
        endpoint_id: str,
        *,
        enabled: Optional[bool] = None,
        events: Optional[Sequence[str]] = NOT_GIVEN,
    ) -> WebhookEndpoint:
        """Pause (``enabled=False``) or resume deliveries, or change the events it receives
        (``events=None`` goes back to the default)."""
        body = _body(enabled=enabled)
        if events is not NOT_GIVEN:
            body["events"] = list(events) if events is not None else None
        return cast("WebhookEndpoint", (await self._http.request("PATCH", self._hook(endpoint_id), body))["endpoint"])

    async def test(self, endpoint_id: str) -> WebhookTestResult:
        """Send the endpoint a signed ``webhook.test`` event now and see how it answered."""
        return cast("WebhookTestResult", await self._http.request("POST", f"{self._hook(endpoint_id)}/test"))

    async def delete(self, endpoint_id: str) -> None:
        await self._http.request("DELETE", self._hook(endpoint_id))

    async def deliveries(
        self, endpoint_id: str, *, before: Optional[str] = None, limit: Optional[int] = None
    ) -> WebhookDeliveryPage:
        """Every attempt to deliver to the endpoint, kept 30 days, newest first."""
        q = query({"before": before, "limit": limit})
        return cast("WebhookDeliveryPage", await self._http.request("GET", f"{self._hook(endpoint_id)}/deliveries{q}"))

    async def delivery(self, endpoint_id: str, delivery_id: str) -> WebhookDeliveryDetail:
        """One attempt, with the body it sent."""
        result = await self._http.request("GET", f"{self._hook(endpoint_id)}/deliveries/{seg(delivery_id)}")
        return cast("WebhookDeliveryDetail", result["delivery"])

    async def redeliver(self, endpoint_id: str, delivery_id: str) -> WebhookDelivery:
        """Send the same body again now, as a new attempt, and return how it went."""
        result = await self._http.request("POST", f"{self._hook(endpoint_id)}/deliveries/{seg(delivery_id)}/redeliver")
        return cast("WebhookDelivery", result["delivery"])


class Organisation:
    def __init__(self, http: Http) -> None:
        self._http = http
        self.settings = _OrgSettings(http)
        self.keys = _OrgKeys(http)
        self.audit = _OrgAudit(http)
        self.members = _OrgMembers(http)
        self.invitations = _OrgInvitations(http)
        self.webhooks = _OrgWebhooks(http)

    async def get(self) -> Org:
        return cast("Org", (await self._http.request("GET", "/org"))["org"])

    async def update(self, *, name: Optional[str] = None, slug: Optional[str] = None) -> Org:
        """Rename the organisation or change its slug. Needs org:write."""
        return cast("Org", (await self._http.request("PATCH", "/org", _body(name=name, slug=slug)))["org"])

    async def usage(self, *, from_: Optional[str] = None, to: Optional[str] = None) -> ApiUsage:
        """API requests per key per UTC day, for metering. Dates are YYYY-MM-DD; default the last
        30 days. Needs org:read. (``from_``: ``from`` is a Python keyword.)"""
        return cast("ApiUsage", await self._http.request("GET", f"/org/usage{query({'from': from_, 'to': to})}"))


# -------------------------------------------------------------------- client

_KEY = re.compile(r"^dh_(api|sk)_")


class DroidHub:
    """
    The DroidHub client. Give it either kind of key: an API key acts for its
    organisation within its permissions; a stream key acts only inside the
    room it was minted for.

        dh = DroidHub(key=os.environ["DROIDHUB_API_KEY"])
        room = await dh.room.create(name="Support session")
        conn = await dh.room(room["id"]).connect(identity="host", can=["video.publish"])

    ``base_url`` defaults to https://platform.droidhub.cloud. ``max_retries``
    (default 2, 0 turns retries off) covers any request the API rate-limited
    (after its Retry-After), and reads that hit a network error or a 502, 503
    or 504. A request with no answer after ``timeout`` seconds (default 60;
    0 or None for no limit) fails with network_error, and only reads are
    retried; the limit holds for a client you pass too. Pass your own
    ``http_client`` (an ``httpx.AsyncClient``) for proxies or transports; the
    SDK never closes one you pass. Every request sends
    ``DroidHub-SDK: python/<version>``.

    Use it as ``async with DroidHub(key=...) as dh:``, or call ``await
    dh.aclose()`` when done, to release its HTTP connections.
    """

    def __init__(
        self,
        key: Optional[str] = None,
        *,
        base_url: Optional[str] = None,
        max_retries: int = 2,
        http_client: Optional[httpx.AsyncClient] = None,
        timeout: Optional[float] = 60.0,
    ) -> None:
        key = key.strip() if isinstance(key, str) else ""
        if not key:
            raise DroidHubError(
                "invalid_key",
                "No key given. Pass an API key (dh_api_…) or a stream key (dh_sk_…); check the environment variable it comes from.",
            )
        if not _KEY.match(key):
            raise DroidHubError(
                "invalid_key", "That isn't a DroidHub key. Pass an API key (dh_api_…) or a stream key (dh_sk_…)."
            )
        self._http = Http(
            key=key,
            base_url=(base_url or DEFAULT_BASE_URL).rstrip("/"),
            max_retries=max(0, int(max_retries)),
            http_client=http_client,
            timeout=timeout,
        )
        self.room = Rooms(self._http)
        self.events = Events(self._http)
        """The event log: what happened in the organisation's rooms. Needs rooms:read."""
        self.keys = _StreamKeys(self._http)
        self.org = Organisation(self._http)

    def __repr__(self) -> str:
        kind = "api" if self._http.key.startswith("dh_api_") else "stream"
        return f"DroidHub(key=<{kind} key>, base_url={self._http.base_url!r})"

    async def __aenter__(self) -> "DroidHub":
        return self

    async def __aexit__(self, *_: Any) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        """Release the HTTP connections this client opened. It works again afterwards."""
        await self._http.aclose()

    async def whoami(self) -> WhoAmI:
        """The key this client was made with, and what it can do. Any valid key can ask."""
        return cast("WhoAmI", await self._http.request("GET", "/key"))

    @staticmethod
    def verify_webhook(
        raw_body: Union[str, bytes, bytearray, memoryview],
        signature: Union[str, Sequence[str], None],
        secret: str,
    ) -> DroidHubWebhookEvent:
        """
        Check a webhook delivery and return its event. Pass the raw request
        body (a str or the bytes, before any JSON parsing), the
        X-DroidHub-Signature header and the endpoint's secret. Raises
        DroidHubError("invalid_signature") if it doesn't match. Narrow the
        event by ``event["type"]``.
        """
        if not isinstance(raw_body, (str, bytes, bytearray, memoryview)):
            raise DroidHubError(
                "invalid_request",
                "Pass the raw request body as a str or bytes, before any JSON parsing (in Flask, request.get_data(); "
                "in FastAPI, await request.body()).",
            )
        if not isinstance(secret, str) or not secret:
            raise DroidHubError("invalid_request", "Pass the endpoint's signing secret (whsec_…).")
        header = signature if isinstance(signature, str) else (signature[0] if signature else None)
        if not header:
            raise DroidHubError("invalid_signature", "Missing X-DroidHub-Signature.", 401)
        body = raw_body.encode("utf-8") if isinstance(raw_body, str) else bytes(raw_body)
        expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(expected.encode("ascii"), header.strip().lower().encode("utf-8", "replace")):
            raise DroidHubError("invalid_signature", "The signature doesn't match this secret.", 401)
        return cast("DroidHubWebhookEvent", json.loads(body.decode("utf-8")))
