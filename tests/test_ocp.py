"""Tests for the Electrolux app-backend (OCP) client."""
import asyncio
import base64
import json

import pytest

from custom_components.electrolux_ac.ocp import (
    ElectroluxOcpClient,
    OcpAuthError,
    OcpError,
    gigya_signature,
)

GLOBAL = "https://api.ocp.electrolux.one"
REGIONAL = "https://api.us.ocp.electrolux.one"
GIGYA = "us1.gigya.com"
AID = "910280687_00:34246183-443E07337361"
AID_Q = "910280687_00%3A34246183-443E07337361"


def _id_token(country="BR"):
    payload = base64.urlsafe_b64encode(json.dumps({"country": country}).encode()).decode()
    return f"h.{payload.rstrip('=')}.s"


@pytest.fixture
async def session(aioclient_mock):
    s = aioclient_mock.create_session(asyncio.get_running_loop())
    yield s
    await s.close()


def _mock_login(aioclient_mock, *, login_error=0):
    aioclient_mock.post(
        f"{GLOBAL}/one-account-authorization/api/v1/token",
        json={"accessToken": "client", "tokenType": "Bearer", "expiresIn": 3600},
    )
    aioclient_mock.get(
        f"{GLOBAL}/one-account-user/api/v1/identity-providers?brand=electrolux&countryCode=BR",
        json=[{
            "domain": GIGYA,
            "apiKey": "3_gigya",
            "brand": "electrolux",
            "httpRegionalBaseUrl": REGIONAL,
            "webSocketRegionalBaseUrl": "wss://ws.us.ocp.electrolux.one",
            "dataCenter": "US",
        }],
    )
    aioclient_mock.post(
        f"https://socialize.{GIGYA}/socialize.getIDs",
        json={"errorCode": 0, "gmid": "gm", "ucid": "uc"},
    )
    if login_error:
        aioclient_mock.post(
            f"https://accounts.{GIGYA}/accounts.login",
            status=403,
            json={"errorCode": login_error, "errorMessage": "Invalid LoginID"},
        )
    else:
        aioclient_mock.post(
            f"https://accounts.{GIGYA}/accounts.login",
            json={
                "errorCode": 0,
                "sessionInfo": {
                    "sessionToken": "st",
                    "sessionSecret": base64.b64encode(b"secret").decode(),
                },
            },
        )
    aioclient_mock.post(
        f"https://accounts.{GIGYA}/accounts.getJWT",
        json={"errorCode": 0, "id_token": _id_token()},
    )
    aioclient_mock.post(
        f"{REGIONAL}/one-account-authorization/api/v1/token",
        json={
            "accessToken": "user",
            "refreshToken": "refresh",
            "tokenType": "Bearer",
            "expiresIn": 43200,
        },
    )


def _calls(aioclient_mock, needle):
    return [c for c in aioclient_mock.mock_calls if needle in str(c[1])]


async def test_login_and_command_use_the_regional_backend(aioclient_mock, session):
    _mock_login(aioclient_mock)
    aioclient_mock.put(f"{REGIONAL}/appliance/api/v2/appliances/{AID_Q}/command", json={})
    client = ElectroluxOcpClient(session, "me@example.com", "pw", "br")

    await client.async_send_command(AID, {"flapPosition": "4"})

    exchange = _calls(aioclient_mock, f"{REGIONAL}/one-account-authorization")[0]
    assert exchange[2]["grantType"] == "urn:ietf:params:oauth:grant-type:token-exchange"
    assert exchange[2]["idToken"] == _id_token()
    assert exchange[3]["Origin-Country-Code"] == "BR"
    command = _calls(aioclient_mock, "/command")[0]
    assert command[0] == "PUT"
    # The position goes as text, exactly like the app.
    assert command[2] == {"flapPosition": "4"}
    assert command[3]["Authorization"] == "Bearer user"
    assert command[3]["x-api-key"]


async def test_jwt_request_is_signed(aioclient_mock, session):
    _mock_login(aioclient_mock)
    client = ElectroluxOcpClient(session, "me@example.com", "pw", "BR")
    await client.async_login()
    jwt_call = _calls(aioclient_mock, "accounts.getJWT")[0]
    form = dict(jwt_call[2])
    sig = form.pop("sig")
    assert form["oauth_token"] == "st"
    assert sig == gigya_signature(
        base64.b64encode(b"secret").decode(),
        "POST",
        f"https://accounts.{GIGYA}/accounts.getJWT",
        form,
    )


async def test_wrong_password_raises_auth_error(aioclient_mock, session):
    _mock_login(aioclient_mock, login_error=403042)
    client = ElectroluxOcpClient(session, "me@example.com", "bad", "BR")
    with pytest.raises(OcpAuthError):
        await client.async_login()


async def test_token_is_reused(aioclient_mock, session):
    _mock_login(aioclient_mock)
    aioclient_mock.put(f"{REGIONAL}/appliance/api/v2/appliances/{AID_Q}/command", json={})
    client = ElectroluxOcpClient(session, "me@example.com", "pw", "BR")
    await client.async_send_command(AID, {"flapOscillate": "OFF"})
    await client.async_send_command(AID, {"flapPosition": "2"})
    assert len(_calls(aioclient_mock, "accounts.login")) == 1
    assert len(_calls(aioclient_mock, "/command")) == 2


async def test_command_error_raises(aioclient_mock, session):
    _mock_login(aioclient_mock)
    aioclient_mock.put(
        f"{REGIONAL}/appliance/api/v2/appliances/{AID_Q}/command",
        status=406,
        json={"error": "COMMAND_VALIDATION_ERROR"},
    )
    client = ElectroluxOcpClient(session, "me@example.com", "pw", "BR")
    with pytest.raises(OcpError) as err:
        await client.async_send_command(AID, {"flapPosition": "9"})
    assert err.value.status == 406
    assert not isinstance(err.value, OcpAuthError)


# ----- v0.3.0: the app backend is the only backend ----------------------------

from unittest.mock import patch

from aiohttp import web

from custom_components.electrolux_ac.ocp import (
    OcpCommandError,
    OcpStreamClosed,
    parse_ws_message,
)


def _no_sleep():
    async def _sleep(*_a, **_k):
        return None

    return patch("custom_components.electrolux_ac.ocp.asyncio.sleep", _sleep)


async def test_invalid_command_is_a_command_error(aioclient_mock, session):
    _mock_login(aioclient_mock)
    aioclient_mock.put(
        f"{REGIONAL}/appliance/api/v2/appliances/{AID_Q}/command",
        status=400,
        json={"error": "ocp_000300", "message": "Error while encoding command"},
    )
    client = ElectroluxOcpClient(session, "me@example.com", "pw", "BR")
    with pytest.raises(OcpCommandError):
        await client.async_send_command(AID, {"doesNotExist": "X"})
    # not retried
    assert len(_calls(aioclient_mock, "/command")) == 1


async def test_5xx_is_retried(aioclient_mock, session):
    _mock_login(aioclient_mock)
    aioclient_mock.get(f"{REGIONAL}/appliance/api/v2/appliances", status=502, text="bad gateway")
    client = ElectroluxOcpClient(session, "me@example.com", "pw", "BR")
    with _no_sleep(), pytest.raises(OcpError) as err:
        await client.async_get_appliances()
    assert err.value.status == 502
    assert len(_calls(aioclient_mock, "/appliance/api/v2/appliances")) == 3


async def test_capabilities_and_info(aioclient_mock, session):
    _mock_login(aioclient_mock)
    aioclient_mock.get(
        f"{REGIONAL}/appliance/api/v2/appliances/{AID_Q}/capabilities",
        json={"mode": {"access": "readwrite"}},
    )
    aioclient_mock.post(
        f"{REGIONAL}/appliance/api/v2/appliances/info",
        json=[{"pnc": "999", "model": "OTHER"}, {"pnc": "910280687", "model": "YI09F"}],
    )
    client = ElectroluxOcpClient(session, "me@example.com", "pw", "BR")
    assert await client.async_get_capabilities(AID) == {"mode": {"access": "readwrite"}}
    info = await client.async_get_info([AID, "999_00:1"])
    # matched by pnc, not by position
    assert info[AID]["model"] == "YI09F"
    assert info["999_00:1"]["model"] == "OTHER"
    assert _calls(aioclient_mock, "/info")[0][2] == {"applianceIds": [AID, "999_00:1"]}
    assert client.account_id is None  # the mocked token is not a JWT


def test_parse_ws_message():
    msg = json.dumps({
        "ConnectionId": "x",
        "Api": "STREAM",
        "Version": "2.0",
        "Payload": {"Appliances": [{
            "ApplianceId": AID,
            "Metrics": [
                {"Name": "ambientTemperatureC", "Value": 22.0, "Timestamp": "t"},
                {"Name": "mode", "Value": "COOL", "Timestamp": "t"},
            ],
        }]},
    })
    assert parse_ws_message(msg) == [
        {"applianceId": AID, "property": "ambientTemperatureC", "value": 22.0},
        {"applianceId": AID, "property": "mode", "value": "COOL"},
    ]
    assert parse_ws_message("not json") == []
    assert parse_ws_message(json.dumps({"Payload": None})) == []


async def test_websocket_stream(aioclient_mock, session, socket_enabled):
    """Real WebSocket round trip against a local server."""
    import aiohttp

    seen_headers = {}

    async def handler(request):
        seen_headers.update(request.headers)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_str(json.dumps({"Payload": {"Appliances": [{
            "ApplianceId": AID, "Metrics": [{"Name": "mode", "Value": "DRY"}],
        }]}}))
        await ws.close()
        return ws

    app = web.Application()
    app.router.add_get("/", handler)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    try:
        async with aiohttp.ClientSession() as real:
            client = ElectroluxOcpClient(real, "me@example.com", "pw", "BR")
            client._access_token = "user"
            client._expires_at = 1e18
            client._ws_url = f"ws://127.0.0.1:{port}/"
            events = []
            with pytest.raises(OcpStreamClosed):
                async for event in client.async_iter_events([AID]):
                    events.append(event)
    finally:
        await runner.cleanup()
    assert events == [{"applianceId": AID, "property": "mode", "value": "DRY"}]
    assert seen_headers["Authorization"] == "Bearer user"
    assert json.loads(seen_headers["appliances"]) == [{"applianceId": AID}]
    assert seen_headers["version"] == "2"
