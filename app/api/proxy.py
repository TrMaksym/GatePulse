import base64
import logging

import httpx
from fastapi import APIRouter, Depends, Request, status
from fastapi.responses import JSONResponse, Response
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.responses import StreamingResponse

from app.core.config import UpstreamTarget
from app.core.constants import HOP_BY_HOP_HEADERS
from app.core.database import get_db
from app.core.security import verify_api_key
from app.policies.ai_profile import (
    build_post_cache_key,
    extract_usage_from_json,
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
from app.policies.ip_filter import enforce_ip_policy
from app.policies.jwt_auth import verify_service_jwt
from app.policies.load_balancer import select_upstream
from app.policies.rate_limiter import rate_limiter
from app.policies.retry import execute_with_retry
from app.policies.transformations import rewrite_path, transform_headers
from app.repositories.gateway import get_service_by_name

router = APIRouter(tags=["Proxy"])

logger = logging.getLogger("gateway.proxy")

STRIPPED_HEADERS = HOP_BY_HOP_HEADERS | {"x-api-key", "host"}
EXCLUDED_BUFFERED_HEADERS = {"content-encoding", "content-length"}


def _attach_rate_limit_headers(headers: dict[str, str], request: Request) -> None:
    rate_limit = getattr(request.state, "rate_limit", None)
    rate_limit_remaining = getattr(request.state, "rate_limit_remaining", None)
    if rate_limit is not None:
        headers["X-RateLimit-Limit"] = str(rate_limit)
    if rate_limit_remaining is not None:
        headers["X-RateLimit-Remaining"] = str(rate_limit_remaining)


def _clean_buffered_headers(headers: dict[str, str]) -> dict[str, str]:
    return {
        k: v
        for k, v in headers.items()
        if k.lower() not in EXCLUDED_BUFFERED_HEADERS
    }


def _attach_proxy_meta_headers(
    headers: dict[str, str],
    request: Request,
    *,
    used_fallback: bool = False,
    retries_used: int = 0,
    selected_upstream: str | None = None,
) -> None:
    _attach_rate_limit_headers(headers, request)
    if used_fallback:
        headers["X-Fallback"] = "true"
    if retries_used > 0:
        headers["X-Retries-Used"] = str(retries_used)
    if selected_upstream:
        headers["X-Upstream-Service"] = selected_upstream


def _build_cached_response(cached: dict, request: Request) -> Response:
    headers = dict(cached["headers"])
    headers["X-Cache"] = "HIT"
    _attach_rate_limit_headers(headers, request)
    return Response(cached["body"], status_code=200, headers=headers)


def _build_idempotent_hit_response(
    cached_item: dict,
    idempotency_key: str,
    request: Request,
) -> Response:
    body = base64.b64decode(cached_item["body"])
    headers = dict(cached_item["headers"])
    headers["X-Idempotency-Key"] = idempotency_key
    headers["X-Idempotency-Hit"] = "true"
    _attach_rate_limit_headers(headers, request)
    return Response(
        content=body,
        status_code=cached_item["status_code"],
        headers=headers,
    )


async def _send_upstream_request(
    client: httpx.AsyncClient,
    method: str,
    base_url: str,
    path: str,
    headers: dict[str, str],
    params: dict[str, str],
    body: bytes,
    request_id: str,
) -> httpx.Response:
    target_url = f"{base_url.rstrip('/')}/{path.lstrip('/')}"
    logger.info(f"[{request_id}] -> {method} {target_url}")
    upstream_req = client.build_request(
        method=method,
        url=target_url,
        headers=headers,
        params=params,
        content=body,
    )
    return await client.send(upstream_req, stream=True)


async def _try_fallback(
    client: httpx.AsyncClient,
    route,
    method: str,
    target_path: str,
    forward_headers: dict[str, str],
    query_params,
    request_body: bytes,
    request_id: str,
) -> tuple[httpx.Response | None, JSONResponse | None]:
    logger.warning(f"[{request_id}] Fallback to {route.fallback_url}")
    try:
        upstream_response = await _send_upstream_request(
            client=client,
            method=method,
            base_url=route.fallback_url,
            path=target_path,
            headers=forward_headers,
            params=query_params,
            body=request_body,
            request_id=request_id,
        )
        if upstream_response.status_code >= 500:
            logger.error(
                f"[{request_id}] Fallback {route.fallback_url} returned {upstream_response.status_code}"
            )
        return upstream_response, None
    except httpx.TimeoutException:
        return None, JSONResponse(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            content={
                "error": "Gateway Timeout",
                "message": "The upstream service timed out while processing the request.",
            },
        )
    except httpx.NetworkError:
        return None, JSONResponse(
            status_code=status.HTTP_502_BAD_GATEWAY,
            content={"error": "Bad Gateway"},
        )


def _stream_response_body(upstream_response: httpx.Response):
    async def body_stream():
        try:
            async for chunk in upstream_response.aiter_raw():
                yield chunk
        finally:
            await upstream_response.aclose()

    return body_stream()


@router.api_route(
    "/proxy/{service}/{path:path}",
    methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD"],
    dependencies=[Depends(verify_api_key), Depends(rate_limiter)],
)
async def proxy_endpoint(
    service: str,
    path: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    route = await get_service_by_name(db, service)

    if not route or not route.is_active:
        return JSONResponse(
            status_code=status.HTTP_404_NOT_FOUND,
            content={
                "error": "Service Not Found",
                "message": f"Target service '{service}' is not configured on the gateway.",
            },
        )

    enforce_ip_policy(request, route.ip_whitelist or [], route.ip_blacklist or [])
    jwt_payload = verify_service_jwt(
        request,
        bool(route.require_jwt),
        str(route.jwt_secret) if route.jwt_secret else None,
    )

    is_ai_service = bool(route.is_ai_service)
    api_client_id = str(getattr(request.state, "client_id", "unknown"))
    request_body: bytes | None = None
    is_ai_streaming = False

    cache_key: str | None = None
    redis = request.app.state.redis

    if request.method == "GET":
        cache_key = build_cache_key(service, path, str(request.url.query))
        cached = await get_cached_response(redis, cache_key)
        if cached is not None:
            return _build_cached_response(cached, request)

    if is_ai_service and request.method == "POST":
        request_body = await request.body()
        is_ai_streaming = is_streaming_request(request_body)
        if not is_ai_streaming:
            cache_key = build_post_cache_key(
                service, path, str(request.url.query), request_body
            )
            cached = await get_cached_response(redis, cache_key)
            if cached is not None:
                return _build_cached_response(cached, request)

    idempotency_key = request.headers.get("X-Idempotency-Key")
    use_idempotency = bool(
        idempotency_key
        and request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}
        and not is_ai_streaming
    )

    if use_idempotency:
        cached_item = await check_idempotency(redis, service, idempotency_key)
        if cached_item == "IN_PROGRESS":
            return JSONResponse(
                status_code=status.HTTP_409_CONFLICT,
                content={"detail": "Request already in progress"},
            )
        if isinstance(cached_item, dict):
            return _build_idempotent_hit_response(cached_item, idempotency_key, request)

    try:
        if not await can_execute(redis, service):
            if use_idempotency:
                await release_idempotency(redis, service, idempotency_key)
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={
                    "error": "Service Unavailable",
                    "message": f"The target service '{service}' is currently unavailable.",
                },
            )

        active_upstreams = tuple(
            UpstreamTarget(url=u.url, weight=u.weight)
            for u in route.upstreams
            if u.is_active
        )
        if not active_upstreams:
            if use_idempotency:
                await release_idempotency(redis, service, idempotency_key)
            return JSONResponse(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                content={
                    "error": "Service Unavailable",
                    "message": f"No active upstream services found for '{service}'.",
                },
            )

        client: httpx.AsyncClient = request.app.state.http_client
        request_id = getattr(request.state, "request_id", "unknown")

        forward_headers = {
            key: value
            for key, value in request.headers.items()
            if key.lower() not in STRIPPED_HEADERS
        }
        forward_headers["X-Request-ID"] = request_id

        if request_body is None:
            request_body = await request.body()

        target_path = rewrite_path(
            path,
            str(route.strip_prefix) if route.strip_prefix else None,
            str(route.path_prefix) if route.path_prefix else None,
        )
        forward_headers = transform_headers(
            forward_headers,
            list(route.request_headers_remove) if route.request_headers_remove else None,
            dict(route.request_headers_add) if route.request_headers_add else None,
            jwt_payload,
        )

        used_fallback = False
        selected_upstream: str | None = None

        async def attempt_primary():
            nonlocal selected_upstream
            selected_upstream = await select_upstream(redis, service, active_upstreams)
            return await _send_upstream_request(
                client=client,
                method=request.method,
                base_url=selected_upstream,
                path=target_path,
                headers=forward_headers,
                params=request.query_params,
                body=request_body,
                request_id=request_id,
            )

        upstream_response, primary_error, retries_used = await execute_with_retry(
            send_request=attempt_primary,
            method=request.method,
            max_retries=route.max_retries,
            retry_interval=route.retry_interval,
            request_id=request_id,
        )

        if primary_error is not None or (
            upstream_response is not None and upstream_response.status_code >= 500
        ):
            await record_failure(redis, service)

            if route.fallback_url:
                if upstream_response is not None:
                    await upstream_response.aclose()

                upstream_response, fallback_err_resp = await _try_fallback(
                    client=client,
                    route=route,
                    method=request.method,
                    target_path=target_path,
                    forward_headers=forward_headers,
                    query_params=request.query_params,
                    request_body=request_body,
                    request_id=request_id,
                )
                if fallback_err_resp is not None:
                    if use_idempotency:
                        await release_idempotency(redis, service, idempotency_key)
                    return fallback_err_resp

                used_fallback = True
                selected_upstream = route.fallback_url

            elif primary_error is not None:
                if use_idempotency:
                    await release_idempotency(redis, service, idempotency_key)
                if isinstance(primary_error, httpx.TimeoutException):
                    return JSONResponse(
                        status_code=status.HTTP_504_GATEWAY_TIMEOUT,
                        content={
                            "error": "Gateway Timeout",
                            "message": "The upstream service timed out while processing the request.",
                        },
                    )
                return JSONResponse(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    content={
                        "error": "Bad Gateway",
                        "message": "The upstream service encountered an error while processing the request.",
                    },
                )
        else:
            await record_success(redis, service)

        logger.info(f"[{request_id}] <- {upstream_response.status_code}")

        if (
            request.method in {"POST", "PUT", "PATCH", "DELETE"}
            and upstream_response.status_code < 300
            and not (is_ai_service and request.method == "POST")
        ):
            await invalidate_service_cache(redis, service)

        client_headers = {
            key: value
            for key, value in upstream_response.headers.items()
            if key.lower() not in HOP_BY_HOP_HEADERS
            and not key.lower().startswith("x-ratelimit-")
        }

        if request.method == "GET":
            body = await upstream_response.aread()
            await upstream_response.aclose()

            clean_headers = _clean_buffered_headers(client_headers)
            if upstream_response.status_code == 200 and cache_key:
                await set_cached_response(
                    redis,
                    cache_key,
                    body,
                    clean_headers,
                    route.cache_ttl,
                )

            clean_headers["X-Cache"] = "MISS"
            _attach_proxy_meta_headers(
                clean_headers,
                request,
                used_fallback=used_fallback,
                retries_used=retries_used,
                selected_upstream=selected_upstream,
            )
            return Response(
                content=body,
                status_code=upstream_response.status_code,
                headers=clean_headers,
            )

        _attach_proxy_meta_headers(
            client_headers,
            request,
            used_fallback=used_fallback,
            retries_used=retries_used,
            selected_upstream=selected_upstream,
        )

        if use_idempotency:
            body = await upstream_response.aread()
            await upstream_response.aclose()

            clean_headers = _clean_buffered_headers(client_headers)
            clean_headers["X-Idempotency-Key"] = idempotency_key
            clean_headers["X-Idempotency-Hit"] = "false"

            if is_ai_service:
                usage = extract_usage_from_json(body)
                if usage:
                    await record_token_usage(redis, api_client_id, service, usage)
                if upstream_response.status_code == 200 and cache_key:
                    await set_cached_response(
                        redis,
                        cache_key,
                        body,
                        clean_headers,
                        route.cache_ttl,
                    )
                    clean_headers["X-Cache"] = "MISS"

            if upstream_response.status_code >= 500:
                await release_idempotency(redis, service, idempotency_key)
            else:
                await save_idempotency(
                    redis,
                    service,
                    idempotency_key,
                    upstream_response.status_code,
                    clean_headers,
                    body,
                )

            return Response(
                content=body,
                status_code=upstream_response.status_code,
                headers=clean_headers,
            )

        if is_ai_service:
            is_sse = is_ai_streaming or upstream_response.headers.get(
                "Content-Type", ""
            ).startswith("text/event-stream")
            if is_sse:
                return StreamingResponse(
                    content=sse_token_meter_stream(
                        upstream_response,
                        redis,
                        api_client_id,
                        service,
                        request_id,
                    ),
                    status_code=upstream_response.status_code,
                    headers=client_headers,
                )

            body = await upstream_response.aread()
            await upstream_response.aclose()
            usage = extract_usage_from_json(body)
            if usage:
                await record_token_usage(redis, api_client_id, service, usage)

            clean_headers = _clean_buffered_headers(client_headers)
            if upstream_response.status_code == 200 and cache_key:
                await set_cached_response(
                    redis,
                    cache_key,
                    body,
                    clean_headers,
                    route.cache_ttl,
                )
                clean_headers["X-Cache"] = "MISS"

            return Response(
                content=body,
                status_code=upstream_response.status_code,
                headers=clean_headers,
            )

        return StreamingResponse(
            content=_stream_response_body(upstream_response),
            status_code=upstream_response.status_code,
            headers=client_headers,
        )
    except Exception:
        if use_idempotency:
            await release_idempotency(redis, service, idempotency_key)
        raise