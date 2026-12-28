"""The checks every live test prints, and helpers. A port of sdk-js test/check.mjs and test/lib.mjs."""

from __future__ import annotations

import asyncio
import os
import sys
import time
from typing import Any, Awaitable, Callable, Optional

BASE_URL = os.environ.get("DROIDHUB_URL")
API_KEY = os.environ.get("DROIDHUB_API_KEY")
if not BASE_URL or not API_KEY:
    print("Set DROIDHUB_URL and DROIDHUB_API_KEY (a test organisation's key) to run the live tests.")
    sys.exit(2)

_passed = 0
_failed = 0


def check(name: str, ok: Any, detail: Any = "") -> None:
    global _passed, _failed
    if ok:
        _passed += 1
    else:
        _failed += 1
    print(f"{'PASS' if ok else 'FAIL'} {name}{f' ({detail})' if detail != '' else ''}", flush=True)


def summary() -> int:
    """Prints the totals and returns how many checks failed."""
    print(f"\n{_passed} passed, {_failed} failed", flush=True)
    return _failed


async def rejects(awaitable: Awaitable[Any]) -> Optional[BaseException]:
    """The exception an awaitable raises, or None if it returns."""
    try:
        await awaitable
    except Exception as err:  # noqa: BLE001
        return err
    return None


async def wait_for(what: str, fn: Callable[[], Any], timeout_ms: float = 8000, every_ms: float = 100) -> Any:
    until = time.monotonic() + timeout_ms / 1000
    while True:
        value = fn()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return value
        if time.monotonic() > until:
            raise TimeoutError(f"timed out waiting for {what}")
        await asyncio.sleep(every_ms / 1000)


async def race(awaitable: Awaitable[Any], timeout_ms: float) -> Any:
    """The awaitable's result, or None after timeout_ms."""
    try:
        return await asyncio.wait_for(asyncio.ensure_future(awaitable), timeout_ms / 1000)
    except asyncio.TimeoutError:
        return None


def first_event(subscribe: Callable[[Callable[[Any], None]], Any]) -> "asyncio.Future[Any]":
    """A future for the first value an event hands its handler."""
    future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
    subscribe(lambda value=None: future.done() or future.set_result(value))
    return future
