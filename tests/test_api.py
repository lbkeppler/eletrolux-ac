# tests/test_api.py
import asyncio
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from custom_components.electrolux_ac.api import (
    ElectroluxApiClient,
    ElectroluxApiError,
    ElectroluxAuthError,
    ElectroluxCommandError,
    Tokens,
)

FIXTURES = Path(__file__).parent / "fixtures"
BASE = "https://api.developer.electrolux.one"


def _load(name):
    return json.loads((FIXTURES / name).read_text())


def _ctx_returning(payload):
    """A minimal async-context-manager mimicking aiohttp's response for a 200
    JSON body — enough for _request's success branch (status + text())."""
    body = json.dumps(payload)

    class _Resp:
        status = 200

        async def text(self):
            return body

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    return _Resp()


@pytest.fixture
async def session(aioclient_mock):
    # Bind the session to aioclient_mock so requests are intercepted by the
    # mock rather than opening real sockets (which PHACC's socket guard blocks).
    s = aioclient_mock.create_session(asyncio.get_running_loop())
    yield s
    await s.close()


async def test_get_appliances(aioclient_mock, session):
    aioclient_mock.get(f"{BASE}/api/v1/appliances", json=_load("appliances.json"))
    client = ElectroluxApiClient(session, "key", "acc", "ref")
    result = await client.async_get_appliances()
    assert result[0]["applianceId"].startswith("999011524")
    # both auth headers were sent
    sent = aioclient_mock.mock_calls[0][3]
    assert sent["x-api-key"] == "key"
    assert sent["Authorization"] == "Bearer acc"


async def test_401_triggers_refresh_and_retry(aioclient_mock, session):
    """The real _request path: first GET 401s → refresh → retry returns data."""
    from pytest_homeassistant_custom_component.test_util.aiohttp import (
        AiohttpClientMockResponse,
    )

    captured = {}

    def on_update(tokens: Tokens):
        captured["tokens"] = tokens

    aioclient_mock.post(
        f"{BASE}/api/v1/token/refresh",
        json={"accessToken": "acc2", "refreshToken": "ref2", "expiresIn": 43200, "tokenType": "Bearer"},
    )

    calls = {"n": 0}

    async def seq(method, url, data):
        calls["n"] += 1
        if calls["n"] == 1:
            return AiohttpClientMockResponse("GET", url, status=401)
        return AiohttpClientMockResponse(
            "GET", url, status=200, json=_load("appliances.json")
        )

    aioclient_mock.get(f"{BASE}/api/v1/appliances", side_effect=seq)

    client = ElectroluxApiClient(session, "key", "acc", "ref", token_updated_cb=on_update)
    result = await client.async_get_appliances()
    assert result[0]["applianceId"].startswith("999011524")
    assert client.tokens == Tokens("acc2", "ref2")
    assert captured["tokens"] == Tokens("acc2", "ref2")


async def test_refresh_failure_raises_auth_error(aioclient_mock, session):
    aioclient_mock.post(f"{BASE}/api/v1/token/refresh", status=401)
    client = ElectroluxApiClient(session, "key", "acc", "ref")
    with pytest.raises(ElectroluxAuthError):
        await client._async_refresh(force=True)


async def test_send_command_406_raises_command_error(aioclient_mock, session):
    appliance = "999011524_00:94700001-443E070ABC12"
    aioclient_mock.put(
        f"{BASE}/api/v1/appliances/{appliance}/command",
        status=406,
        json={"error": "developers_0006", "message": "Command validation failed", "detail": "Appliance disconnected"},
    )
    client = ElectroluxApiClient(session, "key", "acc", "ref")
    with pytest.raises(ElectroluxCommandError) as exc:
        await client.async_send_command(appliance, {"mode": "COOL"})
    assert exc.value.detail == "Appliance disconnected"


async def test_send_command_202_is_success(aioclient_mock, session):
    appliance = "999011524_00:94700001-443E070ABC12"
    aioclient_mock.put(
        f"{BASE}/api/v1/appliances/{appliance}/command",
        status=202,
        json={"message": "Appliance already in desired state"},
    )
    client = ElectroluxApiClient(session, "key", "acc", "ref")
    await client.async_send_command(appliance, {"mode": "COOL"})  # no raise


# --- G4: /info retry on intermittent "Endpoint request timed out" -----------

TIMEOUT_BODY = {"message": "Endpoint request timed out"}


def _client_no_session():
    """A client we can drive by monkeypatching async_get_info directly."""
    return ElectroluxApiClient(MagicMock(), "key", "acc", "ref")


async def test_get_info_retry_returns_after_transient_timeout_body(monkeypatch):
    """Two timeout-shaped bodies, then a real /info → retry returns the real info."""
    real = _load("info.json")
    responses = [dict(TIMEOUT_BODY), dict(TIMEOUT_BODY), real]
    calls = {"n": 0}

    async def fake_get_info(appliance_id):
        i = calls["n"]
        calls["n"] += 1
        return responses[i]

    client = _client_no_session()
    monkeypatch.setattr(client, "async_get_info", fake_get_info)

    sleeps: list[float] = []

    async def fake_sleep(delay, *a, **k):
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    result = await client.async_get_info_with_retry("app1")
    assert "capabilities" in result
    assert result is real
    assert calls["n"] == 3
    # backoff after the 1st and 2nd failures: 2s then 4s (capped exp backoff)
    assert sleeps == [2, 4]


async def test_get_info_retry_raises_after_all_attempts_timeout_bodies(monkeypatch):
    """Timeout body on every attempt → ElectroluxApiError, no infinite loop."""
    calls = {"n": 0}

    async def always_timeout(appliance_id):
        calls["n"] += 1
        return dict(TIMEOUT_BODY)

    client = _client_no_session()
    monkeypatch.setattr(client, "async_get_info", always_timeout)

    sleeps: list[float] = []

    async def fake_sleep(delay, *a, **k):
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    with pytest.raises(ElectroluxApiError):
        await client.async_get_info_with_retry("app1")
    # default attempts=5 → 5 calls, 4 backoff sleeps (2,4,8,16, capped at 30)
    assert calls["n"] == 5
    assert sleeps == [2, 4, 8, 16]


async def test_get_info_retry_recovers_from_504_gateway(monkeypatch):
    """A 502/503/504 gateway error is retryable (this is what the real API does
    at boot) — retry twice then succeed. Regression for the 'no AC found' bug."""
    real = _load("info.json")
    calls = {"n": 0}

    async def flaky(appliance_id):
        calls["n"] += 1
        if calls["n"] < 3:
            raise ElectroluxApiError(f"API error 504 for /info", status=504)
        return real

    client = _client_no_session()
    monkeypatch.setattr(client, "async_get_info", flaky)

    sleeps: list[float] = []

    async def fake_sleep(delay, *a, **k):
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    result = await client.async_get_info_with_retry("app1")
    assert result is real
    assert calls["n"] == 3
    assert sleeps == [2, 4]


async def test_get_info_retry_does_not_retry_real_4xx(monkeypatch):
    """A genuine 4xx (e.g. 403) is NOT retried — propagates immediately."""
    calls = {"n": 0}

    async def forbidden(appliance_id):
        calls["n"] += 1
        raise ElectroluxApiError("API error 403 for /info", status=403)

    client = _client_no_session()
    monkeypatch.setattr(client, "async_get_info", forbidden)
    with pytest.raises(ElectroluxApiError):
        await client.async_get_info_with_retry("app1")
    assert calls["n"] == 1  # no retry


async def test_get_info_retry_recovers_from_connection_timeout(monkeypatch):
    """An aiohttp/ElectroluxApiError 'timed out' is retryable too, then succeeds."""
    real = _load("info.json")
    calls = {"n": 0}

    async def flaky(appliance_id):
        calls["n"] += 1
        if calls["n"] < 3:
            raise ElectroluxApiError("Connection error: Endpoint request timed out")
        return real

    client = _client_no_session()
    monkeypatch.setattr(client, "async_get_info", flaky)

    sleeps: list[float] = []

    async def fake_sleep(delay, *a, **k):
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    result = await client.async_get_info_with_retry("app1")
    assert result is real
    assert calls["n"] == 3
    assert sleeps == [2, 4]


async def test_request_wraps_real_total_timeout_as_retryable():
    """A real aiohttp ClientTimeout(total=...) raises asyncio.TimeoutError, which
    is NOT a ClientError. _request must wrap it as an ElectroluxApiError whose
    message says 'timed out' so async_get_info_with_retry treats it as retryable.
    This drives the REAL _request path (not a hand-mocked error)."""

    class _TimingOutSession:
        def request(self, *args, **kwargs):
            raise asyncio.TimeoutError()

    client = ElectroluxApiClient(_TimingOutSession(), "key", "acc", "ref")
    with pytest.raises(ElectroluxApiError) as exc:
        await client.async_get_info("app1")
    # The message must be recognized as a timeout by the retry classifier.
    assert "timed out" in str(exc.value).lower()
    # And it must NOT be an auth error (would wrongly trigger reauth).
    assert not isinstance(exc.value, ElectroluxAuthError)


async def test_get_info_retry_recovers_from_real_total_timeout(monkeypatch):
    """End-to-end: the real _request raises asyncio.TimeoutError twice, then the
    request succeeds — the retry loop must recover, proving the total-timeout
    shape actually flows through the retry machinery."""
    real = _load("info.json")
    calls = {"n": 0}

    class _FlakySession:
        def request(self, *args, **kwargs):
            calls["n"] += 1
            if calls["n"] < 3:
                raise asyncio.TimeoutError()
            return _ctx_returning(real)

    client = ElectroluxApiClient(_FlakySession(), "key", "acc", "ref")

    sleeps: list[float] = []

    async def fake_sleep(delay, *a, **k):
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    result = await client.async_get_info_with_retry("app1")
    assert result == real
    assert calls["n"] == 3
    assert sleeps == [2, 4]


async def test_get_info_retry_does_not_retry_auth_error(monkeypatch):
    """A real auth failure must propagate immediately, NOT be retried."""
    calls = {"n": 0}

    async def auth_fail(appliance_id):
        calls["n"] += 1
        raise ElectroluxAuthError("Unauthorized (401)", status=401)

    client = _client_no_session()
    monkeypatch.setattr(client, "async_get_info", auth_fail)

    sleeps: list[float] = []

    async def fake_sleep(delay, *a, **k):
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    with pytest.raises(ElectroluxAuthError):
        await client.async_get_info_with_retry("app1")
    assert calls["n"] == 1
    assert sleeps == []  # never backed off → never retried


async def test_get_info_retry_does_not_retry_non_timeout_api_error(monkeypatch):
    """A real 4xx ElectroluxApiError (e.g. 400) must propagate immediately."""
    calls = {"n": 0}

    async def server_error(appliance_id):
        calls["n"] += 1
        raise ElectroluxApiError("API error 400 for /info", status=400)

    client = _client_no_session()
    monkeypatch.setattr(client, "async_get_info", server_error)

    with pytest.raises(ElectroluxApiError):
        await client.async_get_info_with_retry("app1")
    assert calls["n"] == 1


# --- v0.1.2: resilience against the API's sporadic 5xx + SSE fixes ----------

import time  # noqa: E402

import jwt as pyjwt  # noqa: E402

from custom_components.electrolux_ac.api import ElectroluxStreamClosed  # noqa: E402


def _jwt(exp_in: float) -> str:
    return pyjwt.encode({"sub": "u1", "exp": int(time.time() + exp_in)}, "s" * 32, algorithm="HS256")


@pytest.fixture
def no_sleep(monkeypatch):
    sleeps: list[float] = []

    async def fake_sleep(delay, *a, **k):
        sleeps.append(delay)

    monkeypatch.setattr("custom_components.electrolux_ac.api.asyncio.sleep", fake_sleep)
    return sleeps


def _seq(*statuses, json_ok=None):
    """side_effect returning the given statuses in order (last one repeats)."""
    from pytest_homeassistant_custom_component.test_util.aiohttp import (
        AiohttpClientMockResponse,
    )

    calls = {"n": 0}

    async def seq(method, url, data):
        status = statuses[min(calls["n"], len(statuses) - 1)]
        calls["n"] += 1
        if status in (200, 202):
            return AiohttpClientMockResponse(method, url, status=status, json=json_ok)
        return AiohttpClientMockResponse(method, url, status=status, text="boom")

    return seq, calls


async def test_state_500_is_retried_then_succeeds(aioclient_mock, session, no_sleep):
    aid = "app1"
    seq, calls = _seq(500, 200, json_ok={"properties": {"reported": {}}})
    aioclient_mock.get(f"{BASE}/api/v1/appliances/{aid}/state", side_effect=seq)
    client = ElectroluxApiClient(session, "key", "acc", "ref")
    assert await client.async_get_state(aid) == {"properties": {"reported": {}}}
    assert calls["n"] == 2
    assert no_sleep == [1]


async def test_command_504_is_retried(aioclient_mock, session, no_sleep):
    aid = "app1"
    seq, calls = _seq(504, 202, json_ok={"message": "ok"})
    aioclient_mock.put(f"{BASE}/api/v1/appliances/{aid}/command", side_effect=seq)
    client = ElectroluxApiClient(session, "key", "acc", "ref")
    await client.async_send_command(aid, {"targetTemperatureC": 22})
    assert calls["n"] == 2
    assert no_sleep == [1]


async def test_command_gives_up_after_two_attempts(aioclient_mock, session, no_sleep):
    aid = "app1"
    seq, calls = _seq(504)
    aioclient_mock.put(f"{BASE}/api/v1/appliances/{aid}/command", side_effect=seq)
    client = ElectroluxApiClient(session, "key", "acc", "ref")
    with pytest.raises(ElectroluxApiError):
        await client.async_send_command(aid, {"targetTemperatureC": 22})
    assert calls["n"] == 2


async def test_persistent_500_raises_with_body_hint(aioclient_mock, session, no_sleep):
    aid = "app1"
    seq, calls = _seq(500)
    aioclient_mock.get(f"{BASE}/api/v1/appliances/{aid}/state", side_effect=seq)
    client = ElectroluxApiClient(session, "key", "acc", "ref")
    with pytest.raises(ElectroluxApiError) as exc:
        await client.async_get_state(aid)
    assert calls["n"] == 3
    assert exc.value.status == 500
    assert "boom" in str(exc.value)  # the API's answer is visible in the log


async def test_400_is_not_retried(aioclient_mock, session, no_sleep):
    aid = "app1"
    seq, calls = _seq(400)
    aioclient_mock.get(f"{BASE}/api/v1/appliances/{aid}/state", side_effect=seq)
    client = ElectroluxApiClient(session, "key", "acc", "ref")
    with pytest.raises(ElectroluxApiError):
        await client.async_get_state(aid)
    assert calls["n"] == 1


async def test_refresh_5xx_is_transient_not_auth(aioclient_mock, session):
    aioclient_mock.post(f"{BASE}/api/v1/token/refresh", status=500, text="oops")
    client = ElectroluxApiClient(session, "key", "acc", "ref")
    with pytest.raises(ElectroluxApiError) as exc:
        await client._async_refresh(force=True)
    assert not isinstance(exc.value, ElectroluxAuthError)
    assert client.tokens == Tokens("acc", "ref")  # untouched, retry later


async def test_refresh_keeps_refresh_token_when_not_rotated(aioclient_mock, session):
    aioclient_mock.post(f"{BASE}/api/v1/token/refresh", json={"accessToken": "acc2"})
    client = ElectroluxApiClient(session, "key", "acc", "ref")
    await client._async_refresh(force=True)
    assert client.tokens == Tokens("acc2", "ref")


async def test_expiring_token_is_refreshed_before_request(aioclient_mock, session):
    fresh = _jwt(43200)
    aioclient_mock.post(
        f"{BASE}/api/v1/token/refresh", json={"accessToken": fresh, "refreshToken": "ref2"}
    )
    aioclient_mock.get(f"{BASE}/api/v1/appliances", json=[])
    client = ElectroluxApiClient(session, "key", _jwt(30), "ref")
    await client.async_get_appliances()
    assert client.tokens == Tokens(fresh, "ref2")
    # refresh first, then the GET with the new token
    assert aioclient_mock.mock_calls[1][3]["Authorization"] == f"Bearer {fresh}"


async def test_valid_token_is_not_refreshed(aioclient_mock, session):
    aioclient_mock.get(f"{BASE}/api/v1/appliances", json=[])
    token = _jwt(3600)
    client = ElectroluxApiClient(session, "key", token, "ref")
    await client.async_get_appliances()
    assert aioclient_mock.call_count == 1


class _StreamResp:
    """Minimal aiohttp-like SSE response: iterates the given byte lines."""

    def __init__(self, status, lines, text=""):
        self.status = status
        self._lines = lines
        self._text = text
        self.headers = {}

    @property
    def content(self):
        lines = self._lines

        class _C:
            def __aiter__(self):
                self._it = iter(lines)
                return self

            async def __anext__(self):
                try:
                    return next(self._it)
                except StopIteration:
                    raise StopAsyncIteration

        return _C()

    async def text(self):
        return self._text

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _SseSession:
    def __init__(self, resp):
        self.resp = resp
        self.get_headers = None

    def request(self, method, url, **kw):  # livestream config
        return _ctx_returning({"url": "https://stream.example/events", "appliances": []})

    def get(self, url, headers=None, **kw):
        self.get_headers = headers
        return self.resp


async def test_sse_requests_event_stream_and_parses_events():
    resp = _StreamResp(200, [b": keepalive\n", b"data: {\"applianceId\": \"a\",\n",
                             b"data: \"property\": \"mode\", \"value\": \"COOL\"}\n", b"\n"])
    sess = _SseSession(resp)
    client = ElectroluxApiClient(sess, "key", "acc", "ref")
    events = []
    with pytest.raises(ElectroluxStreamClosed):
        async for ev in client.async_iter_events():
            events.append(ev)
    assert events == [{"applianceId": "a", "property": "mode", "value": "COOL"}]
    assert sess.get_headers["Accept"] == "text/event-stream"
    assert sess.get_headers["x-api-key"] == "key"


async def test_sse_non_200_reports_status_and_body():
    sess = _SseSession(_StreamResp(429, [], text="Too many connections"))
    client = ElectroluxApiClient(sess, "key", "acc", "ref")
    with pytest.raises(ElectroluxApiError) as exc:
        async for _ in client.async_iter_events():
            pass
    assert exc.value.status == 429
    assert "Too many connections" in str(exc.value)


async def test_send_command_reports_whether_it_was_forwarded(aioclient_mock, session):
    aid = "app1"
    aioclient_mock.put(f"{BASE}/api/v1/appliances/{aid}/command", status=202,
                       json={"message": "Appliance already in desired state"})
    client = ElectroluxApiClient(session, "key", "acc", "ref")
    assert await client.async_send_command(aid, {"targetTemperatureC": 21}) is False
    aioclient_mock.clear_requests()
    aioclient_mock.put(f"{BASE}/api/v1/appliances/{aid}/command", status=200, text="")
    assert await client.async_send_command(aid, {"targetTemperatureC": 22}) is True
