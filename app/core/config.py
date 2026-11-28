import json
import os
from dataclasses import dataclass, field


@dataclass(frozen=True)
class APIKeyConfig:
    client_id: str
    tier: str
    rate_limit: int

def _load_api_keys() -> dict[str, APIKeyConfig]:
    raw = os.getenv("API_KEYS_JSON", "{}")
    parsed = json.loads(raw)
    return {
        api_key: APIKeyConfig(**data)
        for api_key, data in parsed.items()
    }

@dataclass(frozen=True)
class UpstreamTarget:
    url: str
    weight: int = 1

@dataclass(frozen=True)
class RoutePolicy:
    targets: tuple[UpstreamTarget, ...]
    fallback_url: str | None = None
    cache_ttl: int = 60
    max_retries: int = 2
    retry_interval: float = 0.2

@dataclass(frozen=True)
class Settings:
    PROJECT_NAME: str = "GatePulse"
    VERSION: str = "0.1.0"

    TIMEOUT_SECONDS: float = 30.0
    MAX_KEEPALIVE_CONNECTIONS: int = 50
    MAX_CONNECTIONS: int = 200

    REDIS_HOST: str = os.getenv("REDIS_HOST", "redis")
    REDIS_PORT: int = int(os.getenv("REDIS_PORT", "6379"))
    REDIS_URL: str = os.getenv("REDIS_URL", "")

    POSTGRES_USER: str = os.getenv("POSTGRES_USER", "")
    POSTGRES_PASSWORD: str = os.getenv("POSTGRES_PASSWORD", "")
    POSTGRES_HOST: str = os.getenv("POSTGRES_HOST", "postgres")
    POSTGRES_PORT: int = int(os.getenv("POSTGRES_PORT", "5432"))
    POSTGRES_DB: str = os.getenv("POSTGRES_DB", "")
    ADMIN_API_KEY: str = os.getenv("ADMIN_API_KEY", "")
    JWT_SECRET: str = os.getenv("JWT_SECRET", "")

    RATE_LIMIT_REQUESTS: int = 50
    RATE_LIMIT_INTERVAL_SECONDS: int = 60

    cache_ttl_seconds: int = 60

    cb_failure_threshold: int = 5
    cb_recovery_timeout: int = 30

    API_KEYS: dict[str, APIKeyConfig] = field(default_factory=_load_api_keys)

    ROUTES: dict[str, RoutePolicy] = field(
        default_factory=lambda: {
            "httpbin": RoutePolicy(
                targets=(
                    UpstreamTarget(url="https://httpbin.org", weight=3),
                    UpstreamTarget(url="https://postman-echo.com", weight=1),
                ),
                cache_ttl=60,
            ),
            "dummy": RoutePolicy(
                targets=(
                    UpstreamTarget(url="https://dummyjson.com", weight=1),
                ),
                fallback_url="https://httpbin.org",
                cache_ttl=60,
            ),
        }
    )

    @property
    def redis_url(self) -> str:
        return f"redis://{self.REDIS_HOST}:{self.REDIS_PORT}/0"

    @property
    def database_url(self) -> str:
        return (
            f"postgresql+asyncpg://{self.POSTGRES_USER}:{self.POSTGRES_PASSWORD}"
            f"@{self.POSTGRES_HOST}:{self.POSTGRES_PORT}/{self.POSTGRES_DB}"
        )

settings = Settings()