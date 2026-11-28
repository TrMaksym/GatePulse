import logging
import time
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import Request

from fastapi.responses import FileResponse
import httpx
import redis.asyncio as redis
from fastapi import FastAPI
from scalar_fastapi import get_scalar_api_reference

from app.api.proxy import router as proxy_router
from app.api.v1.admin import router as admin_router
from app.api.auth import router as auth_router
from app.core.config import settings
from app.core.metrics import GATEPULSE_REQUESTS_TOTAL, GATEPULSE_REQUEST_DURATION, GATEPULSE_CACHE_EVENTS, \
    metrics_response
from app.core.middleware import RequestTrackingMiddleware

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
)

BASE_DIR = Path(__file__).resolve().parent

@asynccontextmanager
async def lifespan(application: FastAPI):
    limits = httpx.Limits(
        max_keepalive_connections=settings.MAX_KEEPALIVE_CONNECTIONS,
        max_connections=settings.MAX_CONNECTIONS,
    )
    redis_client = redis.from_url(settings.REDIS_URL, decode_responses=True)
    async with httpx.AsyncClient(limits=limits, timeout=settings.TIMEOUT_SECONDS) as client:
        application.state.http_client = client
        application.state.redis = redis_client
        try:
            yield
        finally:
            await redis_client.close()


app = FastAPI(
    title=settings.PROJECT_NAME,
    description="High-throughput API Gateway & Smart Reverse Proxy",
    version=settings.VERSION,
    lifespan=lifespan,
    docs_url=None,
    redoc_url=None,
)


app.add_middleware(RequestTrackingMiddleware)  # type: ignore[arg-type]
app.include_router(admin_router)
app.include_router(proxy_router)
app.include_router(auth_router)


@app.middleware("http")
async def prometheus_metrics_middleware(request: Request, call_next):
    if request.url.path == "/metrics":
        return await call_next(request)

    start = time.perf_counter()
    response = await call_next(request)
    duration = time.perf_counter() - start

    parts = request.url.path.split("/")
    endpoint = f"/proxy/{parts[2]}" if len(parts) > 2 and parts[1] == "proxy" else request.url.path

    GATEPULSE_REQUESTS_TOTAL.labels(
        method=request.method,
        endpoint=endpoint,
        status_code=str(response.status_code),
    ).inc()
    GATEPULSE_REQUEST_DURATION.labels(method=request.method, endpoint=endpoint).observe(duration)

    cache_status = response.headers.get("X-Cache")
    if cache_status and len(parts) > 2 and parts[1] == "proxy":
        GATEPULSE_CACHE_EVENTS.labels(service=parts[2], result=cache_status).inc()

    return response

@app.get("/metrics", include_in_schema=False)
async def get_metrics():
    return metrics_response()

@app.get("/dashboard", include_in_schema=False)
async def admin_dashboard():
    return FileResponse(BASE_DIR / "static" / "admin.html")

@app.get("/health", tags=["System"])
async def health_check():
    return {
        "status": "healthy",
        "service": settings.PROJECT_NAME,
        "version": settings.VERSION,
    }


@app.get("/scalar", include_in_schema=False)
async def scalar_docs():
    return get_scalar_api_reference(
        openapi_url=app.openapi_url,
        title=f"{settings.PROJECT_NAME} API Reference",
    )