import base64
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.proxy import router as proxy_router
from app.core.database import get_db
from app.core.security import verify_api_key
from app.policies.rate_limiter import rate_limiter


def _make_route(**overrides):
    defaults = {
        "name": "test-svc",
        "is_active": True,
        "ip_whitelist": [],
        "ip_blacklist": [],
        "require_jwt": False,
        "jwt_secret": None,
        "is_ai_service": False,
        "upstreams": [SimpleNamespace(url="http://upstream-1", weight=1, is_active=True)],
        "strip_prefix": None,
        "path_prefix": None,
        "request_headers_remove": None,
        "request_headers_add": None,
        "max_retries": 0,
        "retry_interval": 0.0,
        "fallback_url": None,
        "cache_ttl": 60,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def _make_upstream_response(
    status_code: int = 200,
    body: bytes = b'{"ok": true}',
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    hdrs = {"content-type": "application/json"}
    if headers:
        hdrs.update(headers)
    req = httpx.Request("GET", "http://upstream-1/items")
    return httpx.Response(status_code=status_code, content=body, headers=hdrs, request=req)


@pytest.fixture
def fake_redis():
    return AsyncMock()


@pytest.fixture
def fake_http_client():
    client = AsyncMock(spec=httpx.AsyncClient)
    client.build_request = MagicMock(
        side_effect=lambda method, url, headers=None, params=None, content=None: httpx.Request(
            method, url, headers=headers, params=params, content=content
        )
    )
    return client


@pytest_asyncio.fixture
async def client(fake_redis, fake_http_client):
    app = FastAPI()
    app.include_router(proxy_router)
    app.state.redis = fake_redis
    app.state.http_client = fake_http_client

    async def _override_db():
        yield AsyncMock()

    async def _override_api_key():
        return "test-client"

    async def _override_rate_limiter():
        return None

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[verify_api_key] = _override_api_key
    app.dependency_overrides[rate_limiter] = _override_rate_limiter

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


@pytest.mark.asyncio
async def test_proxy_service_not_found(client):
    with patch("app.api.proxy.get_service_by_name", new_callable=AsyncMock, return_value=None):
        resp = await client.get("/proxy/unknown/items")

    assert resp.status_code == 404
    assert resp.json()["error"] == "Service Not Found"


@pytest.mark.asyncio
async def test_proxy_get_cache_hit(client):
    route = _make_route()
    cached = {"body": b'{"cached": true}', "headers": {"content-type": "application/json"}}

    with (
        patch("app.api.proxy.get_service_by_name", new_callable=AsyncMock, return_value=route),
        patch("app.api.proxy.get_cached_response", new_callable=AsyncMock, return_value=cached),
    ):
        resp = await client.get("/proxy/test-svc/items")

    assert resp.status_code == 200
    assert resp.headers["X-Cache"] == "HIT"
    assert resp.json() == {"cached": True}


@pytest.mark.asyncio
async def test_proxy_get_cache_miss_and_store(client):
    route = _make_route()
    upstream_resp = _make_upstream_response(200, b'{"fresh": true}')

    with (
        patch("app.api.proxy.get_service_by_name", new_callable=AsyncMock, return_value=route),
        patch("app.api.proxy.get_cached_response", new_callable=AsyncMock, return_value=None),
        patch("app.api.proxy.can_execute", new_callable=AsyncMock, return_value=True),
        patch("app.api.proxy.select_upstream", new_callable=AsyncMock, return_value="http://upstream-1"),
        patch(
            "app.api.proxy.execute_with_retry",
            new_callable=AsyncMock,
            return_value=(upstream_resp, None, 0),
        ),
        patch("app.api.proxy.record_success", new_callable=AsyncMock) as mock_success,
        patch("app.api.proxy.set_cached_response", new_callable=AsyncMock) as mock_set_cache,
    ):
        resp = await client.get("/proxy/test-svc/items")

    assert resp.status_code == 200
    assert resp.headers["X-Cache"] == "MISS"
    assert resp.json() == {"fresh": True}
    mock_success.assert_awaited_once()
    mock_set_cache.assert_awaited_once()


@pytest.mark.asyncio
async def test_proxy_circuit_breaker_open(client):
    route = _make_route()

    with (
        patch("app.api.proxy.get_service_by_name", new_callable=AsyncMock, return_value=route),
        patch("app.api.proxy.get_cached_response", new_callable=AsyncMock, return_value=None),
        patch("app.api.proxy.can_execute", new_callable=AsyncMock, return_value=False),
    ):
        resp = await client.get("/proxy/test-svc/items")

    assert resp.status_code == 503
    assert resp.json()["error"] == "Service Unavailable"


@pytest.mark.asyncio
async def test_proxy_idempotency_in_progress_and_hit(client):
    route = _make_route()

    with (
        patch("app.api.proxy.get_service_by_name", new_callable=AsyncMock, return_value=route),
        patch("app.api.proxy.check_idempotency", new_callable=AsyncMock, return_value="IN_PROGRESS"),
    ):
        resp = await client.post(
            "/proxy/test-svc/orders",
            headers={"X-Idempotency-Key": "key-1"},
            json={"item": "book"},
        )
    assert resp.status_code == 409

    cached_item = {
        "body": base64.b64encode(b'{"order_id": 42}').decode(),
        "headers": {"content-type": "application/json"},
        "status_code": 201,
    }
    with (
        patch("app.api.proxy.get_service_by_name", new_callable=AsyncMock, return_value=route),
        patch("app.api.proxy.check_idempotency", new_callable=AsyncMock, return_value=cached_item),
    ):
        resp_hit = await client.post(
            "/proxy/test-svc/orders",
            headers={"X-Idempotency-Key": "key-1"},
            json={"item": "book"},
        )
    assert resp_hit.status_code == 201
    assert resp_hit.headers["X-Idempotency-Hit"] == "true"
    assert resp_hit.json() == {"order_id": 42}


@pytest.mark.asyncio
async def test_proxy_fallback_on_primary_500(client, fake_http_client):
    route = _make_route(fallback_url="http://fallback-svc")
    primary_resp = _make_upstream_response(500, b'{"error": "boom"}')
    fallback_resp = _make_upstream_response(200, b'{"from": "fallback"}')
    fake_http_client.send = AsyncMock(return_value=fallback_resp)

    with (
        patch("app.api.proxy.get_service_by_name", new_callable=AsyncMock, return_value=route),
        patch("app.api.proxy.get_cached_response", new_callable=AsyncMock, return_value=None),
        patch("app.api.proxy.can_execute", new_callable=AsyncMock, return_value=True),
        patch("app.api.proxy.select_upstream", new_callable=AsyncMock, return_value="http://upstream-1"),
        patch(
            "app.api.proxy.execute_with_retry",
            new_callable=AsyncMock,
            return_value=(primary_resp, None, 1),
        ),
        patch("app.api.proxy.record_failure", new_callable=AsyncMock) as mock_failure,
        patch("app.api.proxy.set_cached_response", new_callable=AsyncMock),
    ):
        resp = await client.get("/proxy/test-svc/items")

    assert resp.status_code == 200
    assert resp.headers["X-Fallback"] == "true"
    assert resp.headers["X-Upstream-Service"] == "http://fallback-svc"
    assert resp.json() == {"from": "fallback"}
    mock_failure.assert_awaited_once()


@pytest.mark.asyncio
async def test_proxy_ai_post_non_streaming_records_usage(client):
    route = _make_route(is_ai_service=True)
    ai_body = b'{"choices": [{"message": {"content": "hi"}}], "usage": {"total_tokens": 12}}'
    upstream_resp = _make_upstream_response(200, ai_body)

    with (
        patch("app.api.proxy.get_service_by_name", new_callable=AsyncMock, return_value=route),
        patch("app.api.proxy.is_streaming_request", return_value=False),
        patch("app.api.proxy.get_cached_response", new_callable=AsyncMock, return_value=None),
        patch("app.api.proxy.can_execute", new_callable=AsyncMock, return_value=True),
        patch("app.api.proxy.select_upstream", new_callable=AsyncMock, return_value="http://upstream-1"),
        patch(
            "app.api.proxy.execute_with_retry",
            new_callable=AsyncMock,
            return_value=(upstream_resp, None, 0),
        ),
        patch("app.api.proxy.record_success", new_callable=AsyncMock),
        patch("app.api.proxy.extract_usage_from_json", return_value={"total_tokens": 12}),
        patch("app.api.proxy.record_token_usage", new_callable=AsyncMock) as mock_usage,
        patch("app.api.proxy.set_cached_response", new_callable=AsyncMock) as mock_cache,
    ):
        resp = await client.post("/proxy/test-svc/chat/completions", json={"prompt": "hi"})

    assert resp.status_code == 200
    assert resp.headers["X-Cache"] == "MISS"
    mock_usage.assert_awaited_once()
    mock_cache.assert_awaited_once()