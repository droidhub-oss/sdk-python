from __future__ import annotations

import asyncio
import math
from typing import Any, Callable, List, Optional, Sequence, TypeVar, overload

from typing_extensions import Protocol

from ._connection import DataMessage, FailsafeReason, FailsafeState, Participant, on_or_decorate
from ._errors import DroidHubError
from ._hub import Hub

_F = TypeVar("_F", bound=Callable[..., Any])

DEFAULT_TIMEOUT_MS = 500.0


class FailsafeSource(Protocol):
    """What a failsafe watches: the connection's link, the room's pause, its events and its incoming data."""

    @property
    def state(self) -> str: ...

    @property
    def paused(self) -> Any: ...

    @property
    def events(self) -> Hub[Any]: ...

    def watch_input(self, handler: Callable[[DataMessage], None]) -> Callable[[], None]:
        """Sees every data message (RPC aside) before the app's handlers do."""

        ...


def _loop() -> asyncio.AbstractEventLoop:
    try:
        return asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.get_event_loop_policy().get_event_loop()


class DeviceFailsafe:
    """
    Says when a device should stop moving. Input (data on the watched topics)
    makes it active; it stops once per stop, for the first of: no input for
    timeout_ms, the sender leaving, the room being paused, the link dropping.
    Input that arrives while connected and not paused makes it active again.
    """

    def __init__(
        self,
        source: FailsafeSource,
        *,
        topics: Optional[Sequence[str]] = None,
        timeout_ms: Optional[float] = None,
    ) -> None:
        timeout = DEFAULT_TIMEOUT_MS if timeout_ms is None else timeout_ms
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout)
            or timeout < 0
        ):
            raise DroidHubError("invalid_request", "failsafe timeout_ms must be a number of milliseconds, 0 or more.")
        if topics is not None and (isinstance(topics, str) or not all(isinstance(t, str) for t in topics)):
            raise DroidHubError("invalid_request", "failsafe topics must be a list of topic names.")

        self.state: FailsafeState = "idle"
        self.reason: Optional[FailsafeReason] = None
        self._source = source
        self._hub: Hub[Any] = Hub()
        self._timeout_ms = float(timeout)
        self._topics = set(topics) if topics is not None and "*" not in topics else None
        self._loop = _loop()
        self._timer: Optional[asyncio.TimerHandle] = None
        self._sender: Optional[str] = None
        """Who sent the input that's keeping it active; None when a server sent it."""
        self._closed = False

        def on_input(message: DataMessage) -> None:
            if self._topics is None or message.topic in self._topics:
                self._input(message.from_)

        def on_paused(paused: Any) -> None:
            if paused:
                self._stop("paused")

        def on_disconnected(_reason: Any = None) -> None:
            self._stop("disconnected")
            self.close()

        def on_left(participant: Participant) -> None:
            if self._sender is not None and participant.identity == self._sender:
                self._stop("sender_left")

        events = source.events
        self._offs: List[Callable[[], None]] = [
            source.watch_input(on_input),
            events.on("paused", on_paused),
            events.on("reconnecting", lambda *_: self._stop("reconnecting")),
            events.on("disconnected", on_disconnected),
            events.on("participant.left", on_left),
        ]

        # Already unsafe: start stopped, and say so once the caller has had a chance to listen.
        initial: Optional[FailsafeReason] = (
            "disconnected"
            if source.state == "disconnected"
            else "reconnecting"
            if source.state == "reconnecting"
            else "paused"
            if source.paused
            else None
        )
        if initial:
            self.state = "stopped"
            self.reason = initial

            def announce() -> None:
                if not self._closed and self.state == "stopped" and self.reason == initial:
                    self._hub.emit("stop", initial)

            self._loop.call_soon(announce)
            if initial == "disconnected":
                self.close()

    @overload
    def on(self, event: str, handler: None = None) -> Callable[[_F], _F]: ...
    @overload
    def on(self, event: str, handler: Callable[..., Any]) -> Callable[[], None]: ...
    def on(self, event: str, handler: Optional[Callable[..., Any]] = None) -> Any:
        """``on("stop", handler(reason))`` or ``on("resume", handler())``; returns the function that unsubscribes."""

        ...
        if event not in ("stop", "resume"):
            raise DroidHubError("invalid_request", 'A failsafe has two events: "stop" and "resume".')
        return on_or_decorate(lambda fn: self._hub.on(event, fn), handler)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._clear_timer()
        for off in self._offs:
            off()

    def _clear_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None

    def _input(self, sender: Optional[str]) -> None:
        if self._closed:
            return
        # Nothing moves while the link is down or the room is paused, whatever arrives.
        if self._source.state != "connected" or self._source.paused:
            return
        self._sender = sender
        self._clear_timer()
        if self._timeout_ms > 0:
            self._timer = self._loop.call_later(self._timeout_ms / 1000, self._stop, "timeout")
        if self.state == "active":
            return
        resumed = self.state == "stopped"
        self.state = "active"
        self.reason = None
        if resumed:
            self._hub.emit("resume")

    def _stop(self, reason: FailsafeReason) -> None:
        if self._closed or self.state == "stopped":
            return
        # Silence and a sender leaving only matter once input has started; the pause and the link always do.
        if reason in ("timeout", "sender_left") and self.state != "active":
            return
        self._clear_timer()
        self._sender = None
        self.state = "stopped"
        self.reason = reason
        self._hub.emit("stop", reason)
