import hashlib
import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
import pytest_asyncio
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.api.auth import router as auth_router
from app.api.v1.admin import router as admin_router
from app.core.database import get_db
from app.core.security import verify_admin_key

def _make_route(**overrides):
    defaults = {
        "id": 1,
        "name": "svc",
        "is_active": True,
        "jwt_secret": "secret",
        "upstreams": [],
        "ip_whitelist": [],
        "ip_blacklist": [],
        "require_jwt": False,
        "is_ai_service": False,
        "strip_prefix": None,
        "path_prefix": None,
        "request_headers_remove": [],
        "request_headers_add": {},
        "max_retries": 0,
        "retry_interval": 0.0,
        "fallback_url": None,
        "cache_ttl": 60,
        "created_at": None,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)

def _hash(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()

@pytest.fixture
def fake_redis():
    return AsyncMock()

@pytest_asyncio.fixture
async def client(fake_redis):
    app = FastAPI()
    app.include_router(auth_router)
    app.include_router(admin_router)
    app.state.redis = fake_redis

    async def _override_db():
        yield AsyncMock()

    async def _override_admin():
        return True

    app.dependency_overrides[get_db] = _override_db
    app.dependency_overrides[verify_admin_key] = _override_admin

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac

@pytest.mark.asyncio
async def test_register_success(client, fake_redis):
    route = _make_route()
    fake_redis.exists.return_value = False
    with patch("app.api.auth.get_service_by_name", new_callable=AsyncMock, return_value=route):
        resp = await client.post("/auth/register", json={"username": "max", "password": "password", "service": "svc"})
    assert resp.status_code == 201
    assert "access_token" in resp.json()
    fake_redis.set.assert_awaited_once()

@pytest.mark.asyncio
async def test_register_service_not_found(client):
    with patch("app.api.auth.get_service_by_name", new_callable=AsyncMock, return_value=None):
        resp = await client.post("/auth/register", json={"username": "max", "password": "password", "service": "svc"})
    assert resp.status_code == 404

@pytest.mark.asyncio
async def test_register_no_jwt_secret(client):
    route = _make_route(jwt_secret=None)
    with (
        patch("app.api.auth.get_service_by_name", new_callable=AsyncMock, return_value=route),
        patch("app.api.auth.settings", SimpleNamespace(jwt_secret=None)),
    ):
        resp = await client.post("/auth/register", json={"username": "max", "password": "password", "service": "svc"})
    assert resp.status_code == 500

@pytest.mark.asyncio
async def test_register_user_exists(client, fake_redis):
    route = _make_route()
    fake_redis.exists.return_value = True
    with patch("app.api.auth.get_service_by_name", new_callable=AsyncMock, return_value=route):
        resp = await client.post("/auth/register", json={"username": "max", "password": "password", "service": "svc"})
    assert resp.status_code == 409

@pytest.mark.asyncio
async def test_login_success(client, fake_redis):
    route = _make_route()
    fake_redis.get.return_value = json.dumps({"username": "max", "password_hash": _hash("password"), "service": "svc"}).encode("utf-8")
    with patch("app.api.auth.get_service_by_name", new_callable=AsyncMock, return_value=route):
        resp = await client.post("/auth/login", json={"username": "max", "password": "password", "service": "svc"})
    assert resp.status_code == 200
    assert "access_token" in resp.json()

@pytest.mark.asyncio
async def test_login_service_not_found(client):
    with patch("app.api.auth.get_service_by_name", new_callable=AsyncMock, return_value=None):
        resp = await client.post("/auth/login", json={"username": "max", "password": "password", "service": "svc"})
    assert resp.status_code == 404

@pytest.mark.asyncio
async def test_login_invalid_credentials(client, fake_redis):
    route = _make_route()
    fake_redis.get.return_value = None
    with patch("app.api.auth.get_service_by_name", new_callable=AsyncMock, return_value=route):
        resp = await client.post("/auth/login", json={"username": "max", "password": "password", "service": "svc"})
    assert resp.status_code == 401

    fake_redis.get.return_value = json.dumps({"username": "max", "password_hash": _hash("otherpass"), "service": "svc"})
    with patch("app.api.auth.get_service_by_name", new_callable=AsyncMock, return_value=route):
        resp2 = await client.post("/auth/login", json={"username": "max", "password": "password", "service": "svc"})
    assert resp2.status_code == 401

@pytest.mark.asyncio
async def test_login_no_jwt_secret(client, fake_redis):
    route = _make_route(jwt_secret=None)
    fake_redis.get.return_value = json.dumps({"username": "max", "password_hash": _hash("password"), "service": "svc"})
    with (
        patch("app.api.auth.get_service_by_name", new_callable=AsyncMock, return_value=route),
        patch("app.api.auth.settings", SimpleNamespace(jwt_secret=None)),
    ):
        resp = await client.post("/auth/login", json={"username": "max", "password": "password", "service": "svc"})
    assert resp.status_code == 500

@pytest.mark.asyncio
async def test_admin_register_service(client):
    route = _make_route()
    payload = {"name": "svc", "upstreams": [{"url": "http://upstream-1", "weight": 1, "is_active": True}]}
    with (
        patch("app.api.v1.admin.get_service_by_name", new_callable=AsyncMock, return_value=None),
        patch("app.api.v1.admin.create_service_route", new_callable=AsyncMock, return_value=route),
    ):
        resp = await client.post("/admin/services", json=payload)
    assert resp.status_code == 201

    with patch("app.api.v1.admin.get_service_by_name", new_callable=AsyncMock, return_value=route):
        resp_dup = await client.post("/admin/services", json=payload)
    assert resp_dup.status_code == 400

@pytest.mark.asyncio
async def test_admin_generate_api_key(client):
    api_key = SimpleNamespace(
        id=1,
        client_id="c1",
        tier="pro",
        rate_limit=100,
        is_active=True,
        created_at=datetime.now(timezone.utc),
    )
    with patch("app.api.v1.admin.create_api_key", new_callable=AsyncMock, return_value=(api_key, "gp_secretkey12345")):
        resp = await client.post("/admin/keys", json={"client_id": "c1", "tier": "pro", "rate_limit": 100})
    assert resp.status_code == 201
    assert resp.json()["key_prefix"] == "gp_secretk"
    assert resp.json()["raw_key"] == "gp_secretkey12345"

@pytest.mark.asyncio
async def test_admin_list_patch_delete_services(client):
    route = _make_route()
    with patch("app.api.v1.admin.get_all_services", new_callable=AsyncMock, return_value=[route]):
        resp = await client.get("/admin/services")
    assert resp.status_code == 200
    assert len(resp.json()) == 1

    with patch("app.api.v1.admin.get_service_by_id", new_callable=AsyncMock, return_value=None):
        resp_404 = await client.patch("/admin/services/99", json={"is_active": False})
    assert resp_404.status_code == 404

    with (
        patch("app.api.v1.admin.get_service_by_id", new_callable=AsyncMock, return_value=route),
        patch("app.api.v1.admin.update_service_route", new_callable=AsyncMock, return_value=route),
    ):
        resp_patch = await client.patch("/admin/services/1", json={"is_active": False})
    assert resp_patch.status_code == 200

    with patch("app.api.v1.admin.get_service_by_id", new_callable=AsyncMock, return_value=None):
        resp_del_404 = await client.delete("/admin/services/99")
    assert resp_del_404.status_code == 404

    with (
        patch("app.api.v1.admin.get_service_by_id", new_callable=AsyncMock, return_value=route),
        patch("app.api.v1.admin.delete_service_route", new_callable=AsyncMock) as mock_del,
    ):
        resp_del = await client.delete("/admin/services/1")
    assert resp_del.status_code == 204
    mock_del.assert_awaited_once()

@pytest.mark.asyncio
async def test_admin_read_client_ai_usage(client):
    usage = {"openai": {"total_tokens": 50}, "anthropic": {"total_tokens": 20}}
    with patch("app.api.v1.admin.get_client_ai_usage", new_callable=AsyncMock, return_value=usage):
        resp_all = await client.get("/admin/ai-usage/c1")
    assert resp_all.status_code == 200
    assert resp_all.json()["usage"] == usage

    with patch("app.api.v1.admin.get_client_ai_usage", new_callable=AsyncMock, return_value=usage):
        resp_one = await client.get("/admin/ai-usage/c1?service=openai")
    assert resp_one.status_code == 200
    assert resp_one.json()["usage"] == {"openai": {"total_tokens": 50}}