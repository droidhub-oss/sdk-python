from __future__ import annotations

import asyncio
import base64
import json
import random
import re
from typing import Any, Optional, Union
from urllib.parse import quote

import httpx

from ._errors import DroidHubError

# The longest Retry-After the SDK waits out by itself; longer ones are raised.
MAX_RETRY_WAIT_S = 30.0

# ERR-6: a request that gets no answer for a minute fails.
DEFAULT_TIMEOUT_S = 60.0


def sdk_header() -> str:
    """VER-2: which SDK and version is calling, for the API and the data service."""
    from . import __version__  # here, not at the top: the package imports this module first

    return f"python/{__version__}"


def check_timeout(timeout: Optional[float]) -> Optional[float]:
    """The per-request time limit in seconds, or None for none (``timeout`` None or 0)."""
    if timeout is None:
        return None
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not timeout >= 0:
        raise DroidHubError("invalid_request", "timeout must be a number of seconds, 0 or more (0 or None: no limit).")
    return float(timeout) if timeout > 0 else None


class Http:
    """One client's way to the v2 API: its key, base URL, HTTP client and retry budget."""

    def __init__(
        self,
        key: str,
        base_url: str,
        max_retries: int,
        http_client: Optional[httpx.AsyncClient] = None,
        timeout: Optional[float] = DEFAULT_TIMEOUT_S,
    ) -> None:
        self.key = key
        self.base_url = base_url
        self.max_retries = max_retries
        self.timeout = check_timeout(timeout)
        self.sdk = sdk_header()
        self._given = http_client
        self._owned: Optional[httpx.AsyncClient] = None
        self._owned_loop: Optional[asyncio.AbstractEventLoop] = None

    def _client(self) -> httpx.AsyncClient:
        if self._given is not None:
            return self._given
        loop = asyncio.get_running_loop()
        # An httpx client is tied to the event loop it first ran on: a new loop
        # (another asyncio.run()) gets a new client.
        if self._owned is None or self._owned_loop is not loop or self._owned.is_closed:
            self._owned = httpx.AsyncClient(timeout=self.timeout)
            self._owned_loop = loop
        return self._owned

    async def aclose(self) -> None:
        owned, self._owned = self._owned, None
        if owned is not None and not owned.is_closed:
            try:
                await owned.aclose()
            except RuntimeError:
                # Made on a loop that has since closed: nothing left to release.
                pass

    async def request(self, method: str, path: str, body: Any = None) -> Any:
        """
        One call to the v2 API: JSON in, JSON out, errors as DroidHubError.
        Retries what's safe to retry (see ``_retryable``) up to ``max_retries`` times.
        """
        attempt = 0
        while True:
            try:
                return await self._attempt(method, path, body)
            except DroidHubError as err:
                if attempt >= self.max_retries or not _retryable(method, err):
                    raise
                wait = _delay_for(attempt, err)
                if wait > MAX_RETRY_WAIT_S:
                    raise
                await asyncio.sleep(wait)
                attempt += 1

    async def _attempt(self, method: str, path: str, body: Any) -> Any:
        headers = {"Authorization": f"Bearer {self.key}", "DroidHub-SDK": self.sdk}
        content: Optional[bytes] = None
        if body is not None:
            headers["Content-Type"] = "application/json"
            content = json.dumps(body, separators=(",", ":")).encode()
        # One limit for the whole attempt, answer included: httpx's own timeouts
        # count each phase separately, and a client passed in may have none.
        # A request that took too long may have landed or not, so it fails like
        # no answer at all (network_error), and only reads repeat it.
        try:
            res = await asyncio.wait_for(
                self._client().request(method, f"{self.base_url}/api/v2{path}", headers=headers, content=content),
                self.timeout,
            )
        except asyncio.TimeoutError as err:
            raise DroidHubError("network_error", f"{method} {path} got no answer within {self.timeout:g} s.") from err
        except httpx.HTTPError as err:
            raise DroidHubError("network_error", f"{method} {path} failed: {err!r}") from err

        text = res.text
        data: Any = None
        try:
            data = json.loads(text) if text else None
        except ValueError:
            pass  # not JSON
        if res.is_success:
            return data

        error = data.get("error") if isinstance(data, dict) else None
        if not isinstance(error, dict):
            error = {}
        raise DroidHubError(
            error.get("code") or "http_error",
            error.get("message") or f"{method} {path} answered {res.status_code}",
            res.status_code,
            _retry_after(res.headers.get("retry-after")),
            error.get("requestId") or res.headers.get("x-request-id") or None,
        )


def _retry_after(header: Optional[str]) -> Optional[float]:
    try:
        value = float(header) if header is not None else 0.0
    except ValueError:
        return None
    return value if value > 0 else None


def _retryable(method: str, error: DroidHubError) -> bool:
    """
    Whether a failed attempt is worth repeating. A 429 was refused before
    anything happened, so any request may repeat it. A network error or a 502,
    503 or 504 may have landed or not, so only reads repeat those.
    """
    if error.status == 429:
        return True
    if method != "GET":
        return False
    return error.status in (0, 502, 503, 504)


def _delay_for(attempt: int, error: DroidHubError) -> float:
    """Exponential backoff with jitter, or the server's Retry-After, in seconds."""
    if error.retry_after is not None:
        return error.retry_after
    return min(0.25 * 2**attempt, 4.0) * (0.5 + random.random() / 2)


_DURATION = re.compile(r"^(\d+)\s*([smhd]?)$")
_UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}


def to_seconds(value: Union[int, float, str], field: str = "expires_in") -> Union[int, float]:
    """90, "90", "30s", "15m", "1h" or "7d" as seconds."""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    match = _DURATION.match(str(value).strip())
    if not match:
        raise DroidHubError("invalid_request", f'{field}: can\'t read "{value}"; use seconds or 30s, 15m, 1h, 7d')
    return int(match.group(1)) * _UNITS[match.group(2)]


def to_base64(data: bytes) -> str:
    return base64.b64encode(bytes(data)).decode("ascii")


def seg(value: str) -> str:
    """A path segment, escaped the way encodeURIComponent escapes it."""
    return quote(str(value), safe="!~*'()")


def query(params: dict[str, Any]) -> str:
    """A query string from the values that aren't None, or ""."""
    from urllib.parse import urlencode

    pairs = [(name, _query_value(value)) for name, value in params.items() if value is not None]
    text = urlencode(pairs)
    return f"?{text}" if text else ""


def _query_value(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)
