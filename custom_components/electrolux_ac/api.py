"""Electrolux Group Developer API client."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import aiohttp
import jwt
from aiohttp import ClientError, ClientTimeout

_LOGGER = logging.getLogger(__name__)

BASE_URL = "https://api.developer.electrolux.one"
_APPLIANCES = f"{BASE_URL}/api/v1/appliances"
_INFO = f"{BASE_URL}/api/v1/appliances/{{id}}/info"
_STATE = f"{BASE_URL}/api/v1/appliances/{{id}}/state"
_COMMAND = f"{BASE_URL}/api/v1/appliances/{{id}}/command"
_LIVESTREAM = f"{BASE_URL}/api/v1/configurations/livestream"
_REFRESH = f"{BASE_URL}/api/v1/token/refresh"

# Attempts per REST call (1 + retries on transient 5xx/429/timeouts).
REQUEST_ATTEMPTS = 3
COMMAND_ATTEMPTS = 2
# Refresh the access token this many seconds before it expires.
TOKEN_REFRESH_MARGIN = 120


@dataclass(frozen=True)
class Tokens:
    """A JWT access/refresh pair."""

    access_token: str
    refresh_token: str


class ElectroluxApiError(Exception):
    """Generic API failure."""

    def __init__(
        self,
        message: str,
        status: int | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


class ElectroluxAuthError(ElectroluxApiError):
    """Credentials are invalid or the refresh failed."""


class ElectroluxStreamClosed(ElectroluxApiError):
    """The SSE livestream was closed by the server (clean EOF)."""


class ElectroluxCommandError(ElectroluxApiError):
    """A command was rejected (HTTP 406)."""

    def __init__(self, message: str, detail: str | None = None) -> None:
        super().__init__(message, status=406)
        self.detail = detail


class ElectroluxApiClient:
    """Thin async client over the Electrolux Developer API."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        api_key: str,
        access_token: str,
        refresh_token: str,
        token_updated_cb: Callable[[Tokens], None] | None = None,
    ) -> None:
        self._session = session
        self._api_key = api_key
        self._access_token = access_token
        self._refresh_token = refresh_token
        self._token_updated_cb = token_updated_cb
        self._refresh_lock = asyncio.Lock()

    @property
    def tokens(self) -> Tokens:
        return Tokens(self._access_token, self._refresh_token)

    def _headers(self, accept: str = "application/json") -> dict[str, str]:
        return {
            "x-api-key": self._api_key,
            "Authorization": f"Bearer {self._access_token}",
            "Accept": accept,
        }

    def _token_expiring(self) -> bool:
        """True if the access token expires within TOKEN_REFRESH_MARGIN seconds.

        Refreshing proactively (like the official SDK) avoids a guaranteed 401
        round-trip every 12 h and, more importantly, avoids opening the SSE
        stream with a token that dies minutes later. A token we cannot decode
        is treated as "not expiring": the 401 path still covers it.
        """
        try:
            exp = jwt.decode(
                self._access_token,
                options={"verify_signature": False, "verify_exp": False},
            ).get("exp")
        except jwt.PyJWTError:
            return False
        return isinstance(exp, (int, float)) and exp - time.time() < TOKEN_REFRESH_MARGIN

    async def _async_ensure_token(self) -> None:
        if self._token_expiring():
            await self._async_refresh()

    async def _request(
        self,
        method: str,
        url: str,
        *,
        json_body: dict[str, Any] | None = None,
        allow_retry: bool = True,
        attempts: int = REQUEST_ATTEMPTS,
    ) -> Any:
        """Send one API call, retrying transient gateway/5xx/429 failures.

        The Developer API answers sporadic 500/502/503/504 (and 429 under
        load) that succeed on a second try. Commands are absolute property
        writes (``{"targetTemperatureC": 22}``), so repeating one is safe.
        """
        last_error: ElectroluxApiError | None = None
        for attempt in range(attempts):
            try:
                return await self._request_once(
                    method, url, json_body=json_body, allow_retry=allow_retry
                )
            except (ElectroluxAuthError, ElectroluxCommandError):
                raise
            except ElectroluxApiError as err:
                if not _is_retryable(err) or attempt == attempts - 1:
                    raise
                last_error = err
                delay = err.retry_after or min(2 ** attempt, 8)
                _LOGGER.debug(
                    "%s %s failed (%s); retry %d/%d in %ss",
                    method, url, err, attempt + 1, attempts - 1, delay,
                )
                await asyncio.sleep(delay)
        raise last_error or ElectroluxApiError(f"{method} {url} failed")  # pragma: no cover

    async def _request_once(
        self,
        method: str,
        url: str,
        *,
        json_body: dict[str, Any] | None = None,
        allow_retry: bool = True,
    ) -> Any:
        if allow_retry:
            await self._async_ensure_token()
        try:
            async with self._session.request(
                method, url, headers=self._headers(), json=json_body,
                timeout=ClientTimeout(total=30),
            ) as resp:
                if resp.status == 401 and allow_retry:
                    await self._async_refresh(force=True)
                    return await self._request_once(
                        method, url, json_body=json_body, allow_retry=False
                    )
                if resp.status in (200, 202, 204):
                    if resp.status == 204:
                        return None
                    # Do not read resp.content_length — the test mock lacks it
                    # and real aiohttp reports None for chunked/unset bodies.
                    text = await resp.text()
                    return json.loads(text) if text else None
                if resp.status == 406:
                    body = await _safe_json(resp)
                    raise ElectroluxCommandError(
                        "Command validation failed",
                        detail=(body or {}).get("detail"),
                    )
                if resp.status == 401:
                    # 401 that survived the retry above → credentials are dead.
                    raise ElectroluxAuthError(
                        "Unauthorized (401)", status=401
                    )
                # 403 is a per-resource forbidden, NOT an auth failure — let it
                # become UpdateFailed in the coordinator, not a reauth flow.
                raise ElectroluxApiError(
                    f"API error {resp.status} for {method} {_short(url)}"
                    f"{await _body_hint(resp)}",
                    status=resp.status,
                    retry_after=_retry_after(resp),
                )
        except TimeoutError as err:
            # A ClientTimeout(total=...) raises asyncio.TimeoutError (aliased to
            # the builtin TimeoutError in 3.11+), which is NOT a ClientError.
            # Wrap it with a "timed out" message so it is recognized as
            # retryable — the real API times out intermittently at the gateway.
            raise ElectroluxApiError(f"Request timed out for {url}") from err
        except ClientError as err:
            raise ElectroluxApiError(f"Connection error: {err}") from err

    async def _async_refresh(self, *, force: bool = False) -> None:
        """Rotate the token pair.

        Only a 400/401/403 from the refresh endpoint means the refresh token
        is dead (→ reauth). A 5xx, timeout or network error is transient and
        must NOT open a reauth flow — it surfaces as a plain ElectroluxApiError
        so the caller retries later with the same (still valid) refresh token.
        """
        # Double-checked locking: if two concurrent requests both 401, only the
        # first refreshes; the second sees the token already rotated and returns,
        # then retries with the fresh token (headers are re-read on retry).
        snapshot = self._access_token
        async with self._refresh_lock:
            if self._access_token != snapshot:
                return
            if not force and not self._token_expiring():
                return
            try:
                async with self._session.post(
                    _REFRESH,
                    headers={"x-api-key": self._api_key, "Accept": "application/json"},
                    json={"refreshToken": self._refresh_token},
                    timeout=ClientTimeout(total=30),
                ) as resp:
                    if resp.status in _AUTH_DEAD_STATUSES:
                        raise ElectroluxAuthError(
                            f"Token refresh rejected ({resp.status})"
                            f"{await _body_hint(resp)}",
                            status=resp.status,
                        )
                    if resp.status != 200:
                        raise ElectroluxApiError(
                            f"Token refresh failed ({resp.status})"
                            f"{await _body_hint(resp)}",
                            status=resp.status,
                            retry_after=_retry_after(resp),
                        )
                    data = await resp.json()
            except TimeoutError as err:
                raise ElectroluxApiError("Token refresh timed out") from err
            except ClientError as err:
                raise ElectroluxApiError(f"Token refresh error: {err}") from err

            self._access_token = data["accessToken"]
            # Refresh tokens are normally rotated (single use); keep the old
            # one if the server ever omits it, as the official SDK does.
            self._refresh_token = data.get("refreshToken") or self._refresh_token
            if self._token_updated_cb is not None:
                self._token_updated_cb(Tokens(self._access_token, self._refresh_token))

    async def async_get_appliances(self) -> list[dict[str, Any]]:
        return await self._request("GET", _APPLIANCES)

    async def async_get_info(
        self, appliance_id: str, *, attempts: int = 1
    ) -> dict[str, Any]:
        # Single attempt by default: async_get_info_with_retry owns the retry
        # policy for /info (it also handles the 200 "timed out" body).
        return await self._request(
            "GET", _INFO.format(id=appliance_id), attempts=attempts
        )

    async def async_get_info_with_retry(
        self, appliance_id: str, *, attempts: int = 5
    ) -> dict[str, Any]:
        """Fetch /info, retrying the API's intermittent gateway failures.

        The real ``GET /{id}/info`` endpoint is flaky: it sporadically returns
        an HTTP 502/503/504 gateway error, OR a 200 body of
        ``{"message": "Endpoint request timed out"}`` (no ``capabilities`` key),
        OR a real connection timeout. All three are transient and retryable;
        real auth/4xx errors are NOT (they propagate immediately).

        Retries up to ``attempts`` times with exponential backoff capped at 30s
        (2s, 4s, 8s, 16s...). A real /info always carries ``capabilities``.
        Raises ``ElectroluxApiError`` after exhaustion so the caller can fall
        back to its last-good cache. ``asyncio.sleep`` is used so tests patch it.
        """
        last_error: ElectroluxApiError | None = None
        for attempt in range(attempts):
            try:
                info = await self.async_get_info(appliance_id)
            except ElectroluxApiError as err:
                # Retry gateway/timeout failures; propagate auth and real 4xx.
                if isinstance(err, ElectroluxAuthError) or not _is_retryable(err):
                    raise
                last_error = err
                _LOGGER.debug(
                    "GET /info attempt %d/%d for %s failed (%s); retrying",
                    attempt + 1, attempts, appliance_id, err,
                )
            else:
                if not _is_timeout_body(info):
                    return info
                last_error = ElectroluxApiError(
                    f"/info for {appliance_id} timed out (body)"
                )

            if attempt < attempts - 1:
                await asyncio.sleep(min(2 ** (attempt + 1), 30))

        raise ElectroluxApiError(
            f"/info for {appliance_id} failed after {attempts} attempts"
        ) from last_error

    async def async_get_state(self, appliance_id: str) -> dict[str, Any]:
        return await self._request("GET", _STATE.format(id=appliance_id))

    async def async_send_command(
        self, appliance_id: str, command: dict[str, Any]
    ) -> bool:
        """Send a command; return False if the cloud skipped it as a no-op.

        The API answers ``202 {"message": "Appliance already in desired
        state"}`` when the requested values equal the state *it has cached*,
        and then does NOT forward anything to the appliance. When that cache is
        stale (appliance stopped reporting) the command is silently dropped, so
        the caller needs to know.
        """
        # Two attempts only: a gateway 504 arrives after ~30 s, and a user
        # waiting on a thermostat tap should not wait 90 s for the third.
        result = await self._request(
            "PUT", _COMMAND.format(id=appliance_id), json_body=command,
            attempts=COMMAND_ATTEMPTS,
        )
        return not _is_already_in_state(result)

    async def async_get_livestream_config(self) -> dict[str, Any]:
        return await self._request("GET", _LIVESTREAM)

    async def async_iter_events(self) -> AsyncIterator[dict[str, Any]]:
        """Yield livestream events until the server closes the stream.

        Raises ElectroluxStreamClosed on a clean EOF so the caller can tell a
        server-side close from a network error, and ElectroluxAuthError when
        the credentials are dead (the caller must stop reconnecting).
        """
        await self._async_ensure_token()
        config = await self.async_get_livestream_config()
        url = config["url"]
        async with self._session.get(
            url,
            # The stream is text/event-stream; asking for application/json
            # (our REST default) makes the gateway close it straight away.
            headers={**self._headers("text/event-stream"), "Cache-Control": "no-cache"},
            # sock_read=120 is the keepalive guard: a half-open/stalled stream
            # raises ServerTimeoutError after 120s so the coordinator reconnects.
            timeout=ClientTimeout(total=None, sock_connect=10, sock_read=120),
        ) as resp:
            if resp.status == 401:
                await self._async_refresh(force=True)
                raise ElectroluxApiError("SSE auth expired; reconnect", status=401)
            if resp.status != 200:
                raise ElectroluxApiError(
                    f"SSE connect failed ({resp.status}){await _body_hint(resp)}",
                    status=resp.status,
                    retry_after=_retry_after(resp),
                )
            data_buf: list[str] = []
            async for raw in resp.content:
                line = raw.decode(errors="replace").strip()
                if line.startswith("data:"):
                    data_buf.append(line[len("data:"):].strip())
                elif line == "":
                    if not data_buf:
                        continue
                    payload = "".join(data_buf)
                    data_buf = []
                    try:
                        yield json.loads(payload)
                    except json.JSONDecodeError:
                        _LOGGER.debug("Bad SSE payload: %s", payload)
                # ":" comments / "event:" / "id:" lines are keepalives — ignore.
        raise ElectroluxStreamClosed("SSE stream closed by server")


# The Developer API returns sporadic 500s that succeed on retry, plus the
# usual gateway errors and 429 rate limiting — all transient.
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
# Refresh-endpoint answers that mean the refresh token itself is dead.
_AUTH_DEAD_STATUSES = frozenset({400, 401, 403})


def _is_timeout_message(message: str) -> bool:
    """True if a message looks like the API's gateway-timeout text."""
    return "timed out" in message.lower()


def _is_retryable(err: "ElectroluxApiError") -> bool:
    """True if an API error is transient and worth retrying.

    5xx/429 statuses, timeouts and connection errors are transient. A real
    4xx (bad request/forbidden), auth or command-validation error is NOT.
    """
    if isinstance(err, (ElectroluxAuthError, ElectroluxCommandError)):
        return False
    if err.status in _RETRYABLE_STATUSES:
        return True
    message = str(err)
    return _is_timeout_message(message) or message.startswith("Connection error")


def _is_already_in_state(result: Any) -> bool:
    """True for the API's 'Appliance already in desired state' no-op answer."""
    if not isinstance(result, dict):
        return False
    return "already in desired state" in str(result.get("message", "")).lower()


def _short(url: str) -> str:
    """URL path without the host, for compact log lines."""
    return url.removeprefix(BASE_URL)


def _retry_after(resp: Any) -> float | None:
    """Seconds from a numeric Retry-After header, capped at 60."""
    try:
        value = float(resp.headers.get("Retry-After"))
    except (AttributeError, TypeError, ValueError):
        return None
    return max(0.0, min(value, 60.0))


async def _body_hint(resp: Any) -> str:
    """A short ': <body>' suffix so 5xx log lines say what the API answered."""
    try:
        text = (await resp.text()).strip()
    except Exception:  # noqa: BLE001 — diagnostics only
        return ""
    return f": {text[:200]}" if text else ""


def _is_timeout_body(info: Any) -> bool:
    """True if an /info response is the timeout placeholder rather than real data.

    The timeout shape is a dict with NO ``capabilities`` key whose ``message``
    mentions "timed out" (case-insensitive). A real /info always carries
    ``capabilities``.
    """
    if not isinstance(info, dict):
        return False
    if "capabilities" in info:
        return False
    message = info.get("message")
    return isinstance(message, str) and _is_timeout_message(message)


async def _safe_json(resp: aiohttp.ClientResponse) -> dict[str, Any] | None:
    try:
        return await resp.json()
    except (ClientError, ValueError):
        return None
