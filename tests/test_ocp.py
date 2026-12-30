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
