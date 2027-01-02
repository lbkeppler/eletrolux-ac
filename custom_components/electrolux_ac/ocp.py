"""Client for the Electrolux ONE app backend ("OCP").

Since v0.3.0 this is the integration's only backend. The public Developer API
kept failing (sporadic 500/502/504, a flaky ``/info``, an SSE channel that
dropped right after connecting, single-use refresh tokens) and could not even
move the vane on some appliances (e.g. the YI09F, which only takes
``flapPosition`` as *text*). The ONE app talks to this backend with the
user's own account, and everything here is what the app does:

* ``GET  /appliance/api/v2/appliances`` — every appliance *with* its reported
  state (one call per poll for all appliances);
* ``GET  /appliance/api/v2/appliances/{id}/capabilities``;
* ``POST /appliance/api/v2/appliances/info`` — brand/model/device type;
* ``PUT  /appliance/api/v2/appliances/{id}/command``;
* a WebSocket (``webSocketRegionalBaseUrl``) that pushes property changes.

Login, as the app does it (same flow as the MIT ``pyelectroluxocp`` library):

1. ``client_credentials`` token with the app's public client id/secret;
2. identity providers for the account's country -> Gigya domain/API key and
   the regional OCP base URLs (HTTP and WebSocket);
3. Gigya ``socialize.getIDs`` -> ``accounts.login`` -> ``accounts.getJWT``
   (signed with the session secret);
4. exchange the Gigya id token for an OCP access/refresh token pair.

The account password is kept, so a dead refresh token just means a new login:
the user is only asked again if the password itself is rejected.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import random
import time
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import quote, urlparse

import aiohttp
from aiohttp import ClientError, ClientTimeout

_LOGGER = logging.getLogger(__name__)

OCP_BASE_URL = "https://api.ocp.electrolux.one"
# Public identifiers embedded in the Electrolux ONE Android app.
_API_KEY = "2AMqwEV5MqVhTKrRCyYfVF8gmKrd2rAmp7cUsfky"
_CLIENT_ID = "ElxOneApp"
_CLIENT_SECRET = (
    "8UKrsKD7jH9zvTV7rz5HeCLkit67Mmj68FvRVTlYygwJYy4dW6KF2cVLPKeWzUQUd6KJMtTifFf4"
    "NkDnjI7ZLdfnwcPtTSNtYvbP7OzEkmQD9IjhMOf5e1zeAQYtt2yN"
)
_BRAND = "electrolux"
_GIGYA_SDK = "Android_6.2.1"
_TOKEN_PATH = "/one-account-authorization/api/v1/token"
_PROVIDERS_PATH = "/one-account-user/api/v1/identity-providers"
_APPLIANCES_PATH = "/appliance/api/v2/appliances"
_INFO_PATH = "/appliance/api/v2/appliances/info"
_GRANT_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"

# Gigya: wrong e-mail or password.
_GIGYA_INVALID_LOGIN = 403042
TOKEN_REFRESH_MARGIN = 120
_TIMEOUT = ClientTimeout(total=30)
# Attempts per REST call (1 + retries on transient 5xx/429/timeouts).
REQUEST_ATTEMPTS = 3
COMMAND_ATTEMPTS = 2
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
# No message for this long -> the socket is half-open: reconnect.
WS_IDLE_TIMEOUT = 15 * 60


class OcpError(Exception):
    """Generic failure talking to the app backend."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class OcpAuthError(OcpError):
    """The account e-mail/password were rejected."""


class OcpCommandError(OcpError):
    """The backend refused a command (HTTP 400/406, e.g. a bad value)."""


class OcpStreamClosed(OcpError):
    """The WebSocket was closed by the server."""


def _enc(value: str) -> str:
    """Percent-encode like Gigya's SDK (space as %20, ``~`` kept)."""
    return quote(value, safe="~")


def gigya_signature(secret: str, method: str, url: str, params: dict[str, str]) -> str:
    """OAuth1-style HMAC-SHA1 signature Gigya expects on ``accounts.getJWT``."""
    parsed = urlparse(url)
    normalized = f"https://{(parsed.hostname or '').lower()}{parsed.path}"
    query = "&".join(f"{k}={_enc(params[k])}" for k in sorted(params))
    base = f"{method.upper()}&{_enc(normalized)}&{_enc(query)}"
    digest = hmac.new(base64.b64decode(secret), base.encode(), hashlib.sha1).digest()
    return base64.b64encode(digest).decode()


def _jwt_claims(token: str) -> dict[str, Any]:
    payload = token.split(".")[1]
    payload += "=" * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(payload))


def _nonce() -> str:
    return f"{int(time.time() * 1000)}_{random.randrange(10**9, 10**10)}"


class ElectroluxOcpClient:
    """Minimal async client: log in with the account and send commands."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        username: str,
        password: str,
        country: str,
    ) -> None:
        self._session = session
        self._username = username
        self._password = password
        self._country = country.upper()
        self._base_url = OCP_BASE_URL
        self._ws_url: str | None = None
        self._access_token: str | None = None
        self._token_type = "Bearer"
        self._refresh_token: str | None = None
        self._expires_at = 0.0
        self._lock = asyncio.Lock()

    # ----- HTTP helpers -------------------------------------------------

    async def _json(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str] | None = None,
        json_body: Any = None,
        form: dict[str, str] | None = None,
        params: dict[str, str] | None = None,
    ) -> tuple[int, Any]:
        try:
            async with self._session.request(
                method,
                url,
                headers=headers,
                json=json_body,
                data=form,
                params=params,
                timeout=_TIMEOUT,
            ) as resp:
                text = await resp.text()
                try:
                    body = json.loads(text) if text else None
                except ValueError:
                    body = text
                return resp.status, body
        except TimeoutError as err:
            raise OcpError(f"Timeout calling {urlparse(url).path}") from err
        except ClientError as err:
            raise OcpError(f"Connection error: {err}") from err

    def _api_headers(self, auth: str | None = None) -> dict[str, str]:
        headers = {
            "x-api-key": _API_KEY,
            "Accept": "application/json",
            "User-Agent": "electrolux_ac-homeassistant",
        }
        if auth:
            headers["Authorization"] = auth
        return headers

    async def _gigya(self, url: str, form: dict[str, str]) -> dict[str, Any]:
        status, body = await self._json("POST", url, form=form)
        if not isinstance(body, dict):
            raise OcpError(f"Unexpected Gigya response ({status})", status)
        code = body.get("errorCode", 0)
        if code == _GIGYA_INVALID_LOGIN:
            raise OcpAuthError("Invalid e-mail or password", status)
        if code or status >= 400:
            raise OcpError(
                f"Gigya error {code}: {body.get('errorMessage') or body.get('statusReason')}",
                status,
            )
        return body

    # ----- authentication -----------------------------------------------

    def _store_token(self, body: Any, status: int) -> None:
        if status in (400, 401, 403):
            raise OcpAuthError(f"Token request rejected ({status})", status)
        if status >= 300 or not isinstance(body, dict) or "accessToken" not in body:
            raise OcpError(f"Token request failed ({status})", status)
        self._access_token = body["accessToken"]
        self._token_type = body.get("tokenType") or "Bearer"
        self._refresh_token = body.get("refreshToken") or self._refresh_token
        self._expires_at = time.monotonic() + int(body.get("expiresIn", 3600))

    async def async_login(self) -> None:
        """Full login with e-mail and password."""
        # 1. app client token on the global endpoint
        status, body = await self._json(
            "POST",
            OCP_BASE_URL + _TOKEN_PATH,
            headers=self._api_headers(),
            json_body={
                "grantType": "client_credentials",
                "clientId": _CLIENT_ID,
                "clientSecret": _CLIENT_SECRET,
                "scope": "",
            },
        )
        if status >= 300 or not isinstance(body, dict):
            raise OcpError(f"Client token failed ({status})", status)
        client_auth = f"{body.get('tokenType', 'Bearer')} {body['accessToken']}"

        # 2. identity providers for the country
        status, providers = await self._json(
            "GET",
            OCP_BASE_URL + _PROVIDERS_PATH,
            headers=self._api_headers(client_auth),
            params={"brand": _BRAND, "countryCode": self._country},
        )
        if status >= 300 or not isinstance(providers, list) or not providers:
            raise OcpError(f"Identity providers failed ({status})", status)
        provider = providers[0]
        domain = provider["domain"]
        gigya_key = provider["apiKey"]
        self._base_url = provider.get("httpRegionalBaseUrl") or OCP_BASE_URL
        self._ws_url = provider.get("webSocketRegionalBaseUrl")

        # 3. Gigya login
        common = {
            "apiKey": gigya_key,
            "format": "json",
            "httpStatusCodes": "true",
            "sdk": _GIGYA_SDK,
            "targetEnv": "mobile",
        }
        ids = await self._gigya(
            f"https://socialize.{domain}/socialize.getIDs",
            {**common, "nonce": _nonce()},
        )
        gmid, ucid = ids.get("gmid", ""), ids.get("ucid", "")
        session = await self._gigya(
            f"https://accounts.{domain}/accounts.login",
            {
                **common,
                "gmid": gmid,
                "ucid": ucid,
                "loginID": self._username,
                "password": self._password,
                "nonce": _nonce(),
            },
        )
        info = session.get("sessionInfo") or {}
        jwt_url = f"https://accounts.{domain}/accounts.getJWT"
        jwt_params = {
            **common,
            "fields": "country",
            "gmid": gmid,
            "ucid": ucid,
            "nonce": _nonce(),
            "oauth_token": info.get("sessionToken", ""),
            "timestamp": str(int(time.time())),
        }
        jwt_params["sig"] = gigya_signature(
            info.get("sessionSecret", ""), "POST", jwt_url, jwt_params
        )
        id_token = (await self._gigya(jwt_url, jwt_params)).get("id_token")
        if not id_token:
            raise OcpError("Gigya returned no id_token")

        # 4. exchange for an OCP user token
        country = _jwt_claims(id_token).get("country") or self._country
        status, body = await self._json(
            "POST",
            self._base_url + _TOKEN_PATH,
            headers={**self._api_headers(), "Origin-Country-Code": country},
            json_body={
                "grantType": _GRANT_EXCHANGE,
                "clientId": _CLIENT_ID,
                "idToken": id_token,
                "scope": "",
            },
        )
        self._store_token(body, status)
        _LOGGER.debug("Logged in to the Electrolux app API (%s)", self._base_url)

    async def _async_refresh(self) -> None:
        status, body = await self._json(
            "POST",
            self._base_url + _TOKEN_PATH,
            headers=self._api_headers(),
            json_body={
                "grantType": "refresh_token",
                "clientId": _CLIENT_ID,
                "refreshToken": self._refresh_token,
                "scope": "",
            },
        )
        self._store_token(body, status)

    async def _async_ensure_token(self, *, force: bool = False) -> str:
        async with self._lock:
            expiring = time.monotonic() > self._expires_at - TOKEN_REFRESH_MARGIN
            if force or self._access_token is None or expiring:
                if self._refresh_token and not force:
                    try:
                        await self._async_refresh()
                    except OcpError:
                        await self.async_login()
                else:
                    await self.async_login()
            return f"{self._token_type} {self._access_token}"

    @property
    def account_id(self) -> str | None:
        """The account's ``sub`` claim (stable per Electrolux account)."""
        if not self._access_token:
            return None
        try:
            return str(_jwt_claims(self._access_token)["sub"])
        except (IndexError, KeyError, ValueError):
            return None

    async def _request_once(self, method: str, path: str, json_body: Any) -> Any:
        auth = await self._async_ensure_token()
        url = self._base_url + path
        status, body = await self._json(
            method, url, headers=self._api_headers(auth), json_body=json_body
        )
        if status == 401:
            auth = await self._async_ensure_token(force=True)
            status, body = await self._json(
                method, url, headers=self._api_headers(auth), json_body=json_body
            )
        if status >= 300:
            hint = json.dumps(body)[:200] if body is not None else ""
            message = f"{method} {path} failed ({status}) {hint}".strip()
            if status in (400, 406) and method == "PUT":
                raise OcpCommandError(message, status)
            raise OcpError(message, status)
        return body

    async def _request(
        self,
        method: str,
        path: str,
        json_body: Any = None,
        *,
        attempts: int = REQUEST_ATTEMPTS,
    ) -> Any:
        """One API call, retrying transient 5xx/429/timeouts with backoff."""
        for attempt in range(attempts):
            try:
                return await self._request_once(method, path, json_body)
            except (OcpAuthError, OcpCommandError):
                raise
            except OcpError as err:
                if not _is_retryable(err) or attempt == attempts - 1:
                    raise
                delay = min(2**attempt, 8)
                _LOGGER.debug(
                    "%s %s failed (%s); retry %d/%d in %ss",
                    method, path, err, attempt + 1, attempts - 1, delay,
                )
                await asyncio.sleep(delay)
        raise OcpError(f"{method} {path} failed")  # pragma: no cover

    # ----- API ----------------------------------------------------------

    async def async_get_appliances(self) -> list[dict[str, Any]]:
        """Every appliance of the account, each with ``properties.reported``."""
        return await self._request("GET", _APPLIANCES_PATH)

    async def async_get_state(self, appliance_id: str) -> dict[str, Any]:
        return await self._request("GET", f"{_APPLIANCES_PATH}/{quote(appliance_id, safe='')}")

    async def async_get_capabilities(self, appliance_id: str) -> dict[str, Any]:
        return await self._request(
            "GET", f"{_APPLIANCES_PATH}/{quote(appliance_id, safe='')}/capabilities"
        )

    async def async_get_info(self, appliance_ids: list[str]) -> dict[str, dict[str, Any]]:
        """Brand/model/device type per appliance id.

        The answer is a list *without* the appliance id, in request order;
        the ``pnc`` (the id's prefix) is used to match when it is present.
        """
        items = await self._request("POST", _INFO_PATH, {"applianceIds": appliance_ids})
        result: dict[str, dict[str, Any]] = {}
        if not isinstance(items, list):
            return result
        for index, item in enumerate(items):
            if not isinstance(item, dict):
                continue
            pnc = str(item.get("pnc") or "")
            aid = next(
                (a for a in appliance_ids if pnc and a.split("_")[0] == pnc), None
            )
            if aid is None and index < len(appliance_ids):
                aid = appliance_ids[index]
            if aid is not None:
                result[aid] = item
        return result

    async def async_send_command(self, appliance_id: str, command: dict[str, Any]) -> None:
        """Send one command (property writes are absolute, so a retry is safe)."""
        _LOGGER.debug("OCP command to %s: %s", appliance_id, command)
        await self._request(
            "PUT",
            f"{_APPLIANCES_PATH}/{quote(appliance_id, safe='')}/command",
            command,
            attempts=COMMAND_ATTEMPTS,
        )

    async def async_iter_events(
        self, appliance_ids: list[str]
    ) -> AsyncIterator[dict[str, Any]]:
        """Yield ``{"applianceId", "property", "value"}`` pushed over the WebSocket.

        The server sends
        ``{"Payload": {"Appliances": [{"ApplianceId": ..., "Metrics":
        [{"Name": "ambientTemperatureC", "Value": 22.0, ...}]}]}}``.
        Raises OcpStreamClosed when the server closes the socket.
        """
        auth = await self._async_ensure_token()
        if not self._ws_url:
            raise OcpError("No WebSocket URL for this account's region")
        headers = {
            **self._api_headers(auth),
            "appliances": json.dumps([{"applianceId": a} for a in appliance_ids]),
            "version": "2",
        }
        headers.pop("Accept", None)
        try:
            async with self._session.ws_connect(
                self._ws_url, headers=headers, heartbeat=30, timeout=aiohttp.ClientWSTimeout(ws_close=10)
            ) as ws:
                while True:
                    try:
                        msg = await ws.receive(timeout=WS_IDLE_TIMEOUT)
                    except TimeoutError as err:
                        raise OcpError("WebSocket idle for too long") from err
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        for event in parse_ws_message(msg.data):
                            yield event
                    elif msg.type in (
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSING,
                        aiohttp.WSMsgType.CLOSED,
                    ):
                        raise OcpStreamClosed("WebSocket closed by server")
                    elif msg.type == aiohttp.WSMsgType.ERROR:
                        raise OcpError(f"WebSocket error: {ws.exception()}")
        except aiohttp.WSServerHandshakeError as err:
            if err.status == 401:
                # Token died between ensure and connect: force a fresh one.
                await self._async_ensure_token(force=True)
            raise OcpError(f"WebSocket connect failed ({err.status})", err.status) from err
        except ClientError as err:
            raise OcpError(f"WebSocket connection error: {err}") from err


def parse_ws_message(text: str) -> list[dict[str, Any]]:
    """Turn one WebSocket message into ``{"applianceId", "property", "value"}``."""
    try:
        data = json.loads(text)
    except ValueError:
        _LOGGER.debug("Bad WebSocket payload: %s", text[:200])
        return []
    payload = data.get("Payload") if isinstance(data, dict) else None
    appliances = payload.get("Appliances") if isinstance(payload, dict) else None
    events: list[dict[str, Any]] = []
    for appliance in appliances or []:
        aid = appliance.get("ApplianceId")
        for metric in appliance.get("Metrics") or []:
            name = metric.get("Name")
            if aid and name:
                events.append(
                    {"applianceId": aid, "property": name, "value": metric.get("Value")}
                )
    return events


def _is_retryable(err: OcpError) -> bool:
    if isinstance(err, (OcpAuthError, OcpCommandError)):
        return False
    if err.status in _RETRYABLE_STATUSES:
        return True
    message = str(err)
    return message.startswith(("Timeout", "Connection error"))
