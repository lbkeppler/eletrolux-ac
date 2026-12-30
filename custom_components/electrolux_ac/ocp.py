"""Client for the Electrolux ONE app backend ("OCP").

Why this exists: the public Developer API cannot move the vane on some
appliances (e.g. the YI09F). ``flapPosition`` is declared ``type: number`` but
the appliance only takes the value as a *string*, so every write fails there
(500 for an int, 406 "Type mismatch" for a string). The ONE app talks to a
different backend with the user's own account and sends
``{"flapOscillate": "OFF"}`` then ``{"flapPosition": "4"}``. This client does
the same, and the integration uses it only for what the Developer API cannot do
(plus as a fallback when the Developer API fails with a 5xx).

Login, as the app does it (same flow as the MIT ``pyelectroluxocp`` library):

1. ``client_credentials`` token with the app's public client id/secret;
2. identity providers for the account's country -> Gigya domain/API key and
   the regional OCP base URL;
3. Gigya ``socialize.getIDs`` -> ``accounts.login`` -> ``accounts.getJWT``
   (signed with the session secret);
4. exchange the Gigya id token for an OCP access/refresh token pair.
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
_GRANT_EXCHANGE = "urn:ietf:params:oauth:grant-type:token-exchange"

# Gigya: wrong e-mail or password.
_GIGYA_INVALID_LOGIN = 403042
TOKEN_REFRESH_MARGIN = 120
_TIMEOUT = ClientTimeout(total=30)


class OcpError(Exception):
    """Generic failure talking to the app backend."""

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class OcpAuthError(OcpError):
    """The account e-mail/password were rejected."""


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

    async def _request(self, method: str, path: str, json_body: Any = None) -> Any:
        auth = await self._async_ensure_token()
        url = self._base_url + path
        headers = self._api_headers(auth)
        status, body = await self._json(method, url, headers=headers, json_body=json_body)
        if status == 401:
            auth = await self._async_ensure_token(force=True)
            headers = self._api_headers(auth)
            status, body = await self._json(
                method, url, headers=headers, json_body=json_body
            )
        if status >= 300:
            hint = json.dumps(body)[:200] if body is not None else ""
            raise OcpError(f"{method} {path} failed ({status}) {hint}".strip(), status)
        return body

    # ----- API ----------------------------------------------------------

    async def async_get_appliances(self) -> list[dict[str, Any]]:
        return await self._request("GET", _APPLIANCES_PATH)

    async def async_get_state(self, appliance_id: str) -> dict[str, Any]:
        return await self._request("GET", f"{_APPLIANCES_PATH}/{quote(appliance_id, safe='')}")

    async def async_send_command(self, appliance_id: str, command: dict[str, Any]) -> None:
        _LOGGER.debug("OCP command to %s: %s", appliance_id, command)
        await self._request(
            "PUT", f"{_APPLIANCES_PATH}/{quote(appliance_id, safe='')}/command", command
        )
