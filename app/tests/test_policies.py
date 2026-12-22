import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from fastapi import HTTPException

from app.policies.circuit_breaker import can_execute, record_failure, record_success
from app.policies.ip_filter import enforce_ip_policy, get_client_ip
from app.policies.transformations import rewrite_path, transform_headers


def _make_request(headers: dict[str, str] | None = None, client_host: str | None = "127.0.0.1"):
    return SimpleNamespace(
        headers=headers or {},
        client=SimpleNamespace(host=client_host) if client_host else None,
    )

@pytest.mark.asyncio
async def test_cb_can_execute_closed_or_none():
    redis = AsyncMock()
    redis.get.return_value = None
    assert await can_execute(redis, "svc") is True

    redis.get.return_value = b"CLOSED"
    assert await can_execute(redis, "svc") is True

@pytest.mark.asyncio
async def test_cb_can_execute_open_before_recovery():
    redis = AsyncMock()
    redis.get.side_effect = [b"OPEN", str(time.time()).encode()]
    assert await can_execute(redis, "svc") is False

@pytest.mark.asyncio
async def test_cb_can_execute_open_after_recovery_acquires_lock():
    redis = AsyncMock()
    old_ts = str(time.time() - 9999)
    redis.get.side_effect = ["OPEN", old_ts.encode()]
    redis.set.return_value = True

    with patch("app.policies.circuit_breaker.settings") as mock_settings:
        mock_settings.cb_recovery_timeout = 30
        assert await can_execute(redis, "svc") is True

    redis.set.assert_any_await("cb:svc:state", "HALF_OPEN")

@pytest.mark.asyncio
async def test_cb_can_execute_open_after_recovery_lock_busy():
    redis = AsyncMock()
    old_ts = str(time.time() - 9999)
    redis.get.side_effect = ["OPEN", old_ts]
    redis.set.return_value = False

    with patch("app.policies.circuit_breaker.settings") as mock_settings:
        mock_settings.cb_recovery_timeout = 30
        assert await can_execute(redis, "svc") is False

@pytest.mark.asyncio
async def test_cb_can_execute_half_open_returns_false():
    redis = AsyncMock()
    redis.get.return_value = b"HALF_OPEN"
    assert await can_execute(redis, "svc") is False

@pytest.mark.asyncio
async def test_cb_record_success():
    redis = AsyncMock()
    await record_success(redis, "svc")
    redis.delete.assert_awaited_once_with("cb:svc:failures", "cb:svc:probe_lock")
    redis.set.assert_awaited_once_with("cb:svc:state", "CLOSED")

@pytest.mark.asyncio
async def test_cb_record_failure_opens_on_threshold():
    redis = AsyncMock()
    redis.get.return_value = b"CLOSED"
    redis.incr.return_value = 5

    with patch("app.policies.circuit_breaker.settings") as mock_settings:
        mock_settings.cb_failure_threshold = 5
        await record_failure(redis, "svc")

    redis.set.assert_any_await("cb:svc:state", "OPEN")
    redis.delete.assert_awaited_once_with("cb:svc:probe_lock")

@pytest.mark.asyncio
async def test_cb_record_failure_opens_from_half_open():
    redis = AsyncMock()
    redis.get.return_value = b"HALF_OPEN"
    redis.incr.return_value = 1

    with patch("app.policies.circuit_breaker.settings") as mock_settings:
        mock_settings.cb_failure_threshold = 5
        await record_failure(redis, "svc")

    redis.set.assert_any_await("cb:svc:state", "OPEN")

@pytest.mark.asyncio
async def test_cb_record_failure_below_threshold():
    redis = AsyncMock()
    redis.get.return_value = b"CLOSED"
    redis.incr.return_value = 2

    with patch("app.policies.circuit_breaker.settings") as mock_settings:
        mock_settings.cb_failure_threshold = 5
        await record_failure(redis, "svc")

    redis.set.assert_not_awaited()

def test_get_client_ip_variants():
    req_xff = _make_request({"X-Forwarded-For": "203.0.113.10, 10.0.0.1"})
    assert get_client_ip(req_xff) == "203.0.113.10"

    req_direct = _make_request({}, client_host="192.168.1.5")
    assert get_client_ip(req_direct) == "192.168.1.5"

    req_none = _make_request({}, client_host=None)
    assert get_client_ip(req_none) == "0.0.0.0"

def test_enforce_ip_policy_no_rules():
    enforce_ip_policy(_make_request(), None, None)
    enforce_ip_policy(_make_request(), [], [])

def test_enforce_ip_policy_invalid_ip():
    req = _make_request({"X-Forwarded-For": "not-an-ip"})
    with pytest.raises(HTTPException) as exc:
        enforce_ip_policy(req, ["10.0.0.0/8"], None)
    assert exc.value.status_code == 403

def test_enforce_ip_policy_blacklist():
    req = _make_request(client_host="10.0.0.5")
    with pytest.raises(HTTPException) as exc:
        enforce_ip_policy(req, None, ["invalid-cidr", "10.0.0.0/24"])
    assert exc.value.status_code == 403
    assert "blacklisted" in exc.value.detail

def test_enforce_ip_policy_whitelist():
    req_allowed = _make_request(client_host="192.168.1.10")
    enforce_ip_policy(req_allowed, ["192.168.1.0/24"], None)

    req_denied = _make_request(client_host="172.16.0.1")
    with pytest.raises(HTTPException) as exc:
        enforce_ip_policy(req_denied, ["192.168.1.0/24"], None)
    assert exc.value.status_code == 403
    assert "whitelisted" in exc.value.detail

def test_rewrite_path_variants():
    assert rewrite_path("", None, None) == ""
    assert rewrite_path("/api/v1/items", "/api/v1", None) == "items"
    assert rewrite_path("/api/v1", "/api/v1", None) == ""
    assert rewrite_path("users/1", None, "v2") == "v2/users/1"
    assert rewrite_path("", None, "v2") == "v2"
    assert rewrite_path("/old/orders", "/old", "/new") == "new/orders"

def test_transform_headers():
    headers = {"X-Remove-Me": "1", "Accept": "application/json"}
    result = transform_headers(
        headers=headers,
        headers_remove=["x-remove-me"],
        headers_add={"X-Custom": 123},
        jwt_payload={"sub": "user-42"},
    )
    assert "X-Remove-Me" not in result
    assert result["Accept"] == "application/json"
    assert result["X-Custom"] == "123"
    assert result["X-User-Id"] == "user-42"

import base64
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import jwt
import pytest
from fastapi import HTTPException

from app.core.config import UpstreamTarget
from app.policies.ai_profile import (
    build_post_cache_key,
    extract_usage_from_dict,
    extract_usage_from_json,
    get_client_ai_usage,
    is_streaming_request,
    record_token_usage,
    sse_token_meter_stream,
)
from app.policies.cache import (
    build_cache_key,
    get_cached_response,
    invalidate_service_cache,
    set_cached_response,
)
from app.policies.circuit_breaker import can_execute, record_failure, record_success
from app.policies.idempotency import (
    check_idempotency,
    release_idempotency,
    save_idempotency,
)
from app.policies.ip_filter import enforce_ip_policy, get_client_ip
from app.policies.jwt_auth import verify_service_jwt
from app.policies.load_balancer import select_upstream
from app.policies.rate_limiter import RedisRateLimiter
from app.policies.retry import execute_with_retry
from app.policies.transformations import rewrite_path, transform_headers

def _make_request(headers: dict[str, str] | None = None, client_host: str | None = "127.0.0.1"):
    return SimpleNamespace(
        headers=headers or {},
        client=SimpleNamespace(host=client_host) if client_host else None,
    )

async def _async_iter(items):
    for item in items:
        yield item

@pytest.mark.asyncio
async def test_cb_can_execute_closed_or_none():
    redis = AsyncMock()
    redis.get.return_value = None
    assert await can_execute(redis, "svc") is True

    redis.get.return_value = b"CLOSED"
    assert await can_execute(redis, "svc") is True

@pytest.mark.asyncio
async def test_cb_can_execute_open_before_recovery():
    redis = AsyncMock()
    redis.get.side_effect = [b"OPEN", str(time.time()).encode()]
    assert await can_execute(redis, "svc") is False

@pytest.mark.asyncio
async def test_cb_can_execute_open_after_recovery_acquires_lock():
    redis = AsyncMock()
    old_ts = str(time.time() - 9999)
    redis.get.side_effect = ["OPEN", old_ts.encode()]
    redis.set.return_value = True

    with patch("app.policies.circuit_breaker.settings") as mock_settings:
        mock_settings.cb_recovery_timeout = 30
        assert await can_execute(redis, "svc") is True

    redis.set.assert_any_await("cb:svc:state", "HALF_OPEN")

@pytest.mark.asyncio
async def test_cb_can_execute_open_after_recovery_lock_busy():
    redis = AsyncMock()
    old_ts = str(time.time() - 9999)
    redis.get.side_effect = ["OPEN", old_ts]
    redis.set.return_value = False

    with patch("app.policies.circuit_breaker.settings") as mock_settings:
        mock_settings.cb_recovery_timeout = 30
        assert await can_execute(redis, "svc") is False

@pytest.mark.asyncio
async def test_cb_can_execute_half_open_returns_false():
    redis = AsyncMock()
    redis.get.return_value = b"HALF_OPEN"
    assert await can_execute(redis, "svc") is False

@pytest.mark.asyncio
async def test_cb_record_success():
    redis = AsyncMock()
    await record_success(redis, "svc")
    redis.delete.assert_awaited_once_with("cb:svc:failures", "cb:svc:probe_lock")
    redis.set.assert_awaited_once_with("cb:svc:state", "CLOSED")

@pytest.mark.asyncio
async def test_cb_record_failure_opens_on_threshold():
    redis = AsyncMock()
    redis.get.return_value = b"CLOSED"
    redis.incr.return_value = 5

    with patch("app.policies.circuit_breaker.settings") as mock_settings:
        mock_settings.cb_failure_threshold = 5
        await record_failure(redis, "svc")

    redis.set.assert_any_await("cb:svc:state", "OPEN")
    redis.delete.assert_awaited_once_with("cb:svc:probe_lock")

@pytest.mark.asyncio
async def test_cb_record_failure_opens_from_half_open():
    redis = AsyncMock()
    redis.get.return_value = b"HALF_OPEN"
    redis.incr.return_value = 1

    with patch("app.policies.circuit_breaker.settings") as mock_settings:
        mock_settings.cb_failure_threshold = 5
        await record_failure(redis, "svc")

    redis.set.assert_any_await("cb:svc:state", "OPEN")

@pytest.mark.asyncio
async def test_cb_record_failure_below_threshold():
    redis = AsyncMock()
    redis.get.return_value = b"CLOSED"
    redis.incr.return_value = 2

    with patch("app.policies.circuit_breaker.settings") as mock_settings:
        mock_settings.cb_failure_threshold = 5
        await record_failure(redis, "svc")

    redis.set.assert_not_awaited()

def test_get_client_ip_variants():
    req_xff = _make_request({"X-Forwarded-For": "203.0.113.10, 10.0.0.1"})
    assert get_client_ip(req_xff) == "203.0.113.10"

    req_direct = _make_request({}, client_host="192.168.1.5")
    assert get_client_ip(req_direct) == "192.168.1.5"

    req_none = _make_request({}, client_host=None)
    assert get_client_ip(req_none) == "0.0.0.0"

def test_enforce_ip_policy_no_rules():
    enforce_ip_policy(_make_request(), None, None)
    enforce_ip_policy(_make_request(), [], [])

def test_enforce_ip_policy_invalid_ip():
    req = _make_request({"X-Forwarded-For": "not-an-ip"})
    with pytest.raises(HTTPException) as exc:
        enforce_ip_policy(req, ["10.0.0.0/8"], None)
    assert exc.value.status_code == 403

def test_enforce_ip_policy_blacklist():
    req = _make_request(client_host="10.0.0.5")
    with pytest.raises(HTTPException) as exc:
        enforce_ip_policy(req, None, ["invalid-cidr", "10.0.0.0/24"])
    assert exc.value.status_code == 403
    assert "blacklisted" in exc.value.detail

def test_enforce_ip_policy_whitelist():
    req_allowed = _make_request(client_host="192.168.1.10")
    enforce_ip_policy(req_allowed, ["192.168.1.0/24"], None)

    req_denied = _make_request(client_host="172.16.0.1")
    with pytest.raises(HTTPException) as exc:
        enforce_ip_policy(req_denied, ["192.168.1.0/24"], None)
    assert exc.value.status_code == 403
    assert "whitelisted" in exc.value.detail

def test_rewrite_path_variants():
    assert rewrite_path("", None, None) == ""
    assert rewrite_path("/api/v1/items", "/api/v1", None) == "items"
    assert rewrite_path("/api/v1", "/api/v1", None) == ""
    assert rewrite_path("users/1", None, "v2") == "v2/users/1"
    assert rewrite_path("", None, "v2") == "v2"
    assert rewrite_path("/old/orders", "/old", "/new") == "new/orders"

def test_transform_headers():
    headers = {"X-Remove-Me": "1", "Accept": "application/json"}
    result = transform_headers(
        headers=headers,
        headers_remove=["x-remove-me"],
        headers_add={"X-Custom": 123},
        jwt_payload={"sub": "user-42"},
    )
    assert "X-Remove-Me" not in result
    assert result["Accept"] == "application/json"
    assert result["X-Custom"] == "123"
    assert result["X-User-Id"] == "user-42"

def test_is_streaming_request():
    assert is_streaming_request(b"") is False
    assert is_streaming_request(b'{"stream": true}') is True
    assert is_streaming_request(b'{"stream": false}') is False
    assert is_streaming_request(b"not-json") is False

def test_build_post_cache_key_canonical():
    k1 = build_post_cache_key("ai", "chat", "a=1", b'{"b": 2, "a": 1}')
    k2 = build_post_cache_key("ai", "chat", "a=1", b'{"a":1,"b":2}')
    assert k1 == k2
    assert k1.startswith("cache:post:ai:chat?a=1:")

    k_raw = build_post_cache_key("ai", "chat", "", b"raw-bytes")
    assert k_raw.startswith("cache:post:ai:chat?:")

def test_extract_usage_from_dict_and_json():
    assert extract_usage_from_dict({}) is None
    assert extract_usage_from_dict({"usage": {"prompt_tokens": 0, "completion_tokens": 0}}) is None
    assert extract_usage_from_dict({"usage": {"input_tokens": 10, "output_tokens": 5}}) == {
        "prompt_tokens": 10,
        "completion_tokens": 5,
        "total_tokens": 15,
    }
    assert extract_usage_from_json(b"") is None
    assert extract_usage_from_json(b"[1, 2, 3]") is None
    assert extract_usage_from_json(b"bad-json") is None
    assert extract_usage_from_json(
        b'{"usage": {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}}'
    ) == {"prompt_tokens": 3, "completion_tokens": 4, "total_tokens": 7}

@pytest.mark.asyncio
async def test_record_and_get_client_ai_usage():
    redis = MagicMock()
    pipe = MagicMock()
    pipe.hincrby = MagicMock()
    pipe.execute = AsyncMock(return_value=[])
    redis.pipeline.return_value = pipe

    usage = {"prompt_tokens": 5, "completion_tokens": 7, "total_tokens": 12}
    await record_token_usage(redis, "client-1", "openai", usage)
    pipe.execute.assert_awaited_once()
    assert pipe.hincrby.call_count == 4

    redis.scan_iter = MagicMock(return_value=_async_iter([b"ai_usage:client-1:openai"]))
    redis.hgetall = AsyncMock(return_value={b"prompt_tokens": b"5", b"total_tokens": b"12"})
    stats = await get_client_ai_usage(redis, "client-1")
    assert stats == {"openai": {"prompt_tokens": 5, "total_tokens": 12}}

@pytest.mark.asyncio
async def test_sse_token_meter_stream_with_and_without_usage():
    redis = MagicMock()
    pipe = MagicMock()
    pipe.hincrby = MagicMock()
    pipe.execute = AsyncMock(return_value=[])
    redis.pipeline.return_value = pipe

    resp_with_usage = AsyncMock()
    resp_with_usage.aiter_lines = lambda: _async_iter([
        'data: {"choices": [{"delta": {"content": "hi"}}]}',
        'data: {"usage": {"prompt_tokens": 2, "completion_tokens": 3, "total_tokens": 5}}',
        "data: [DONE]",
    ])
    resp_with_usage.aclose = AsyncMock()

    chunks = [
        c async for c in sse_token_meter_stream(resp_with_usage, redis, "c1", "ai", "req-1")
    ]
    assert len(chunks) == 3
    resp_with_usage.aclose.assert_awaited_once()
    pipe.execute.assert_awaited_once()

    pipe.execute.reset_mock()
    resp_fallback = AsyncMock()
    resp_fallback.aiter_lines = lambda: _async_iter([
        'data: {"chunk": 1}',
        "data: not-json",
        "data: [DONE]",
    ])
    resp_fallback.aclose = AsyncMock()

    chunks2 = [
        c async for c in sse_token_meter_stream(resp_fallback, redis, "c1", "ai", "req-2")
    ]
    assert len(chunks2) == 3
    resp_fallback.aclose.assert_awaited_once()
    pipe.execute.assert_awaited_once()

@pytest.mark.asyncio
async def test_rate_limiter_allow_and_exceeded():
    limiter = RedisRateLimiter(max_requests=2, window_seconds=60)
    redis = MagicMock()
    pipe = MagicMock()
    pipe.zremrangebyscore = MagicMock()
    pipe.zcard = MagicMock()
    pipe.zadd = MagicMock()
    pipe.expire = MagicMock()
    pipe.execute = AsyncMock(return_value=[0, 0, 1, True])
    redis.pipeline.return_value = pipe
    redis.zremrangebyscore = AsyncMock()
    redis.zrange = AsyncMock(return_value=[(b"x", time.time() - 10)])

    req = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(redis=redis)),
        state=SimpleNamespace(
            request_id="req-1",
            api_key_info=SimpleNamespace(client_id="c1", tier="pro", rate_limit=2),
        ),
        client=SimpleNamespace(host="127.0.0.1"),
    )
    await limiter(req)
    assert req.state.rate_limit == 2
    assert req.state.rate_limit_remaining == 1

    pipe.execute = AsyncMock(return_value=[0, 2, 1, True])
    req_ip = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(redis=redis)),
        state=SimpleNamespace(request_id="req-2"),
        client=SimpleNamespace(host="10.0.0.1"),
    )
    with pytest.raises(HTTPException) as exc:
        await limiter(req_ip)
    assert exc.value.status_code == 429
    assert "Retry-After" in exc.value.headers

@pytest.mark.asyncio
async def test_execute_with_retry_status_and_exception():
    req = httpx.Request("GET", "http://upstream/test")
    resp_503 = httpx.Response(503, request=req)
    resp_200 = httpx.Response(200, request=req)

    send_mock = AsyncMock(side_effect=[resp_503, resp_200])
    with patch("app.policies.retry.asyncio.sleep", new_callable=AsyncMock):
        resp, err, retries = await execute_with_retry(send_mock, "GET", 2, 0.01, "req-1")
    assert resp.status_code == 200
    assert err is None
    assert retries == 1

    send_fail = AsyncMock(side_effect=[httpx.TimeoutException("timeout"), httpx.TimeoutException("timeout")])
    with patch("app.policies.retry.asyncio.sleep", new_callable=AsyncMock):
        resp, err, retries = await execute_with_retry(send_fail, "GET", 1, 0.01, "req-2")
    assert resp is None
    assert isinstance(err, httpx.TimeoutException)
    assert retries == 1

@pytest.mark.asyncio
async def test_select_upstream():
    redis = AsyncMock()
    with pytest.raises(ValueError):
        await select_upstream(redis, "svc", ())

    single = (UpstreamTarget(url="http://a", weight=1),)
    assert await select_upstream(redis, "svc", single) == "http://a"

    zero_weights = (
        UpstreamTarget(url="http://a", weight=0),
        UpstreamTarget(url="http://b", weight=0),
    )
    with pytest.raises(ValueError):
        await select_upstream(redis, "svc", zero_weights)

    targets = (
        UpstreamTarget(url="http://a", weight=1),
        UpstreamTarget(url="http://b", weight=2),
    )
    redis.incr.side_effect = [1, 2, 3]
    assert await select_upstream(redis, "svc", targets) == "http://a"
    assert await select_upstream(redis, "svc", targets) == "http://b"
    assert await select_upstream(redis, "svc", targets) == "http://b"

def test_verify_service_jwt():
    assert verify_service_jwt(_make_request(), False, None) is None

    with pytest.raises(HTTPException) as exc:
        verify_service_jwt(_make_request(), True, "secret")
    assert exc.value.status_code == 401

    with pytest.raises(HTTPException) as exc:
        verify_service_jwt(_make_request({"Authorization": "Bearer   "}), True, "secret")
    assert exc.value.status_code == 401

    with patch("app.policies.jwt_auth.settings", SimpleNamespace(jwt_secret=None)):
        with pytest.raises(HTTPException) as exc:
            verify_service_jwt(_make_request({"Authorization": "Bearer tok"}), True, None)
        assert exc.value.status_code == 500

    valid_token = jwt.encode({"sub": "u1"}, "secret", algorithm="HS256")
    payload = verify_service_jwt(
        _make_request({"Authorization": f"Bearer {valid_token}"}), True, "secret"
    )
    assert payload["sub"] == "u1"

    expired_token = jwt.encode({"sub": "u1", "exp": 1}, "secret", algorithm="HS256")
    with pytest.raises(HTTPException) as exc:
        verify_service_jwt(
            _make_request({"Authorization": f"Bearer {expired_token}"}), True, "secret"
        )
    assert exc.value.status_code == 401

    with pytest.raises(HTTPException) as exc:
        verify_service_jwt(_make_request({"Authorization": "Bearer bad.tok.en"}), True, "secret")
    assert exc.value.status_code == 401

@pytest.mark.asyncio
async def test_idempotency_lifecycle():
    redis = AsyncMock()

    redis.set.return_value = True
    assert await check_idempotency(redis, "svc", "k1") is None

    redis.set.return_value = False
    redis.get.return_value = None
    assert await check_idempotency(redis, "svc", "k1") is None

    redis.get.return_value = json.dumps({"status": "IN_PROGRESS"})
    assert await check_idempotency(redis, "svc", "k1") == "IN_PROGRESS"

    redis.get.return_value = json.dumps({"status": "SUCCESS", "status_code": 200})
    assert await check_idempotency(redis, "svc", "k1") == {"status": "SUCCESS", "status_code": 200}

    await save_idempotency(redis, "svc", "k1", 201, {"X-Test": "1"}, b"ok", ttl=60)
    redis.setex.assert_awaited_once()

    await release_idempotency(redis, "svc", "k1")
    redis.delete.assert_awaited_once_with("idempotency:svc:k1")

@pytest.mark.asyncio
async def test_cache_operations():
    assert build_cache_key("svc", "items", "p=1") == "cache:svc:items?p=1"

    redis = MagicMock()
    redis.get = AsyncMock(return_value=None)
    assert await get_cached_response(redis, "k") is None

    encoded = json.dumps({"body": base64.b64encode(b"hello").decode("ascii"), "headers": {"a": "b"}})
    redis.get = AsyncMock(return_value=encoded)
    assert await get_cached_response(redis, "k") == {"body": b"hello", "headers": {"a": "b"}}

    redis.setex = AsyncMock()
    await set_cached_response(redis, "k", b"hello", {"a": "b"}, 30)
    redis.setex.assert_awaited_once()

    redis.scan_iter = MagicMock(return_value=_async_iter([]))
    assert await invalidate_service_cache(redis, "svc") == 0

    redis.scan_iter = MagicMock(return_value=_async_iter(["cache:svc:1", "cache:svc:2"]))
    redis.delete = AsyncMock(return_value=2)
    assert await invalidate_service_cache(redis, "svc") == 2