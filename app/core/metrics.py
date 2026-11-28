from prometheus_client import Counter, Histogram, generate_latest, CONTENT_TYPE_LATEST, Gauge
from fastapi import Response

GATEPULSE_REQUESTS_TOTAL = Counter (
    "gatepulse_requests_total",
    "Total HTTP requests processed by GatePulse",
    ["method", "status_code", "endpoint"],
)

GATEPULSE_REQUEST_DURATION = Histogram(
    "gatepulse_request_duration_seconds",
    "HTTPS request latency in seconds",
    ["method", "endpoint"],
    buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0),
)

GATEPULSE_CACHE_EVENTS = Counter(
    "gatepulse_cache_events_total",
    "cache hits and misses",
    ["service", "result"],
)

GATEPULSE_AI_TOKENS = Counter(
    "gatepulse_ai_tokens_total",
    "Total AI tokens used",
    ["service", "client_id", "token_type"],
)

GATEPULSE_CIRCUIT_BREAKER_STATE = Gauge(
    "gatepulse_circuit_breaker_state",
    "Circuit breaker state per service (0=CLOSED, 1=HALF_OPEN, 2=OPEN)",
    ["service"],
)

def metrics_response() -> Response:
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST)