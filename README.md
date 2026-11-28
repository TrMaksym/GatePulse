# GatePulse — High-Performance AI & API Gateway

**GatePulse** is an asynchronous, modular API & AI Gateway built with **FastAPI**, **PostgreSQL**, and **Redis**. Designed around a clean layered architecture (`api`, `policies`, `repositories`, `core`), it acts as a unified entry point for microservices and LLM providers—handling authentication, idempotency, rate limiting, response caching, fault tolerance, and real-time token telemetry.

---

## Key Features

### Traffic Management & Routing
- **Dynamic Reverse Proxy (`/proxy/{service_name}/...`):** Routes incoming traffic to registered backend services with configurable path prefix stripping.
- **Weighted Load Balancing (`load_balancer.py`):** Distributes traffic across multiple upstream instances per service based on assigned weights and active health status.
- **Request Transformations (`transformations.py`):** Dynamically injects or strips custom HTTP headers before forwarding requests upstream.

### Resilience & Reliability
- **Stateful Circuit Breaker (`circuit_breaker.py`):** Tracks upstream failure rates and transitions across `CLOSED` → `OPEN` → `HALF-OPEN` states to prevent cascading failures.
- **Configurable Retry Policies (`retry.py`):** Automatically retries transient upstream failures with customizable `max_retries` and `retry_interval` backoff.
- **Idempotency Keys (`idempotency.py`):** Prevents duplicate execution of mutating requests (`POST`/`PUT`/`PATCH`) by caching responses against client-supplied idempotency keys in Redis.

### Performance, Security & AI Governance
- **Distributed Response Caching (`cache.py`):** Caches upstream responses in Redis with per-service TTL settings and exposes cache status via `X-Cache: HIT | MISS` headers.
- **Tier-Based Rate Limiting (`rate_limiter.py`):** Enforces per-client / per-API-key request quotas using Redis.
- **Dual Authentication & IP Access Control (`jwt_auth.py`, `ip_filter.py`, `security.py`):** Supports API Key (`X-API-Key`) and service-scoped JWT authentication (`/auth/register`, `/auth/login`) alongside per-service IP whitelisting and blacklisting.
- **AI Token Telemetry (`ai_profile.py`):** Parses LLM payloads (`prompt_tokens`, `completion_tokens`) for services flagged with `is_ai_service`, tracking token consumption per client and model.

### Administration & Observability
- **Admin API & Web Dashboard (`/admin/services`, `/dashboard`):** Full CRUD management of services and upstreams protected by `X-Admin-Key`, paired with interactive **Scalar** API documentation (`/scalar`).
- **Prometheus & Grafana Stack (`metrics.py`):** Exposes `/metrics` for real-time monitoring of RPS, P95 latency, cache HIT/MISS ratios, circuit breaker states, and AI token usage.

---

## Request Processing Pipeline

```text
Client Request
      │
      ▼
┌───────────────────────────────────────────────────────────────────┐
│                         GatePulse Gateway                         │
│                                                                   │
│  1. Middleware & Request ID  ──►  2. Auth (API Key / JWT)         │
│               │                                                   │
│  3. IP Whitelist / Blacklist ──►  4. Rate Limiter (Redis)         │
│               │                                                   │
│  5. Idempotency Check        ──►  6. Redis Cache Lookup           │
│                                         │ (on MISS)               │
│  9. AI Token Parser & Metrics ◄─  8. Circuit Breaker & Retries    │
│               │                         ▲                         │
│               ▼                  7. Load Balancer & Header Rules  │
└───────────────┼─────────────────────────┼─────────────────────────┘
                │                         │
                ▼                         ▼
      Prometheus / Grafana      Upstream / LLM Services
```

---

## Project Structure

```text
GatePulse/
├── alembic/                  # Database schema migrations
├── app/
│   ├── api/                  # Route handlers (auth, proxy, v1/admin)
│   ├── core/                 # Config, DB session, middleware, security, Prometheus metrics
│   ├── models/               # SQLAlchemy ORM models (Service, Upstream)
│   ├── policies/             # Modular gateway policies:
│   │   ├── ai_profile.py     # LLM token extraction & usage tracking
│   │   ├── cache.py          # Redis response caching
│   │   ├── circuit_breaker.py# Fault-tolerance state machine
│   │   ├── idempotency.py    # Duplicate request protection
│   │   ├── ip_filter.py      # Whitelist / blacklist enforcement
│   │   ├── jwt_auth.py       # JWT validation policy
│   │   ├── load_balancer.py  # Weighted upstream selection
│   │   ├── rate_limiter.py   # Redis-backed rate limiting
│   │   ├── retry.py          # Upstream retry logic
│   │   └── transformations.py# Request/response header manipulation
│   ├── repositories/         # Async data access layer
│   ├── schemas/              # Pydantic request/response schemas
│   ├── static/               # Built-in Admin Web UI
│   └── main.py               # FastAPI application entrypoint
├── docs/images/              # Documentation assets & dashboard screenshots
├── monitoring/               # Prometheus & Grafana configuration
├── docker-compose.yaml       # Multi-container orchestration
├── Dockerfile                # Production API container build
└── pyproject.toml            # Poetry dependencies
```

---

## Tech Stack

- **Backend:** Python 3.11+, FastAPI, Uvicorn, HTTPX (async)
- **Database & Migrations:** PostgreSQL 16, SQLAlchemy (asyncpg), Alembic
- **Cache, Rate Limiting & Idempotency:** Redis 7
- **Monitoring:** Prometheus, Grafana
- **Tooling & Deployment:** Docker, Docker Compose, Poetry

---

## Quick Start

### 1. Clone the repository & configure environment
```bash
git clone [https://github.com/](https://github.com/)<your-username>/GatePulse.git
cd GatePulse
cp .env.example .env
```

Generate cryptographically secure values for `ADMIN_API_KEY` and `JWT_SECRET` in `.env`:
```bash
python -c "import secrets; print('gp_' + secrets.token_urlsafe(32))"
```

### 2. Launch the stack via Docker Compose
```bash
docker-compose up -d --build
```

### 3. Available Endpoints
- **Interactive API Docs (Scalar):** `http://localhost:8000/scalar`
- **Admin Web Dashboard:** `http://localhost:8000/dashboard`
- **Prometheus Metrics:** `http://localhost:8000/metrics`
- **Grafana Dashboards:** `http://localhost:3000`

---

## Usage Example

### 1. Register an AI Upstream Service (Admin)
```bash
curl -X POST "http://localhost:8000/admin/services" \
  -H "X-Admin-Key: <your_admin_api_key>" \
  -H "Content-Type: application/json" \
  -d '{
    "name": "openai-gateway",
    "upstreams": [{"url": "[http://host.docker.internal:9001](http://host.docker.internal:9001)", "weight": 1}],
    "cache_ttl": 60,
    "max_retries": 2,
    "is_ai_service": true
  }'
```

### 2. Obtain a Service JWT Token (Client Auth)
Register a client account for the target service (or use `/auth/login` to refresh the token):
```bash
curl -X POST "http://localhost:8000/auth/register" \
  -H "Content-Type: application/json" \
  -d '{
    "service": "openai-gateway",
    "username": "demo_user",
    "password": "strong_password_123"
  }'
```

### 3. Send a Proxied Request with Idempotency
Use either your API key (`X-API-Key`) or the Bearer JWT returned in step 2:
```bash
curl -X POST "http://localhost:8000/proxy/openai-gateway/chat/completions" \
  -H "X-API-Key: <your_client_api_key>" \
  -H "Authorization: Bearer <your_jwt_access_token>" \
  -H "Idempotency-Key: req-unique-001" \
  -H "Content-Type: application/json" \
  -d '{"prompt": "Explain the Circuit Breaker pattern in distributed systems."}'
```

---

## Screenshots

### Admin Web Dashboard
![Admin Dashboard](docs/images/admin-dashboard.png)

### Grafana Real-Time Monitoring
![Grafana Dashboard](docs/images/grafana-dashboard.png)