from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Any, Callable, Dict, Generic, Set, TypeVar

logger = logging.getLogger("droidhub")

T = TypeVar("T")

_tasks: Set["asyncio.Future[Any]"] = set()


def call_handler(handler: Callable[..., Any], *args: Any) -> None:
    """
    Run one handler. A handler may be a plain function or a coroutine function:
    a coroutine is scheduled on the running loop. Failures are logged, never
    raised into the SDK.
    """
    try:
        result = handler(*args)
    except Exception:
        logger.exception("[droidhub] handler failed")
        return
    if inspect.isawaitable(result):
        try:
            task = asyncio.ensure_future(result)
        except RuntimeError:
            logger.error("[droidhub] an async handler needs a running event loop")
            return
        _tasks.add(task)
        task.add_done_callback(_finished)


def _finished(task: "asyncio.Future[Any]") -> None:
    _tasks.discard(task)
    if not task.cancelled() and task.exception() is not None:
        logger.error("[droidhub] handler failed", exc_info=task.exception())


class Hub(Generic[T]):
    """A tiny event hub: handlers per key, unsubscribe by calling what ``on`` returns."""

    def __init__(self) -> None:
        self._handlers: Dict[str, Dict[int, Callable[..., Any]]] = {}
        self._next = 0

    def on(self, key: str, handler: Callable[..., Any]) -> Callable[[], None]:
        handlers = self._handlers.setdefault(key, {})
        token = self._next
        self._next += 1
        handlers[token] = handler

        def off() -> None:
            handlers.pop(token, None)

        return off

    def emit(self, key: str, *args: Any) -> None:
        for handler in list(self._handlers.get(key, {}).values()):
            call_handler(handler, *args)
