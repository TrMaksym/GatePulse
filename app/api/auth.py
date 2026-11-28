from datetime import datetime, timedelta, timezone
import hashlib
import json
import jwt
from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import get_db
from app.repositories.gateway import get_service_by_name
from app.schemas.schemas import TokenResponse, AuthRequest

router = APIRouter(prefix="/auth", tags=["Auth"])


def _hash_password(password: str) -> str:
    return hashlib.sha256(password.encode("utf-8")).hexdigest()


def _create_service_jwt(username: str, service: str, secret: str, expires_seconds: int = 3600) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": username,
        "service": service,
        "iat": now,
        "exp": now + timedelta(seconds=expires_seconds),
    }
    return jwt.encode(payload, secret, algorithm="HS256")


@router.post("/register", response_model=TokenResponse, status_code=status.HTTP_201_CREATED)
async def register_user(
    data: AuthRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    route = await get_service_by_name(db, data.service)
    if not route or not route.is_active:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Service '{data.service}' not found or inactive",
        )

    secret = str(route.jwt_secret) if route.jwt_secret else getattr(settings, "jwt_secret", None)
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="JWT secret is not configured for this service",
        )

    redis = request.app.state.redis
    user_key = f"user:{data.service}:{data.username}"

    if await redis.exists(user_key):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="User already exists for this service",
        )

    user_data = {
        "username": data.username,
        "password_hash": _hash_password(data.password),
        "service": data.service,
    }
    await redis.set(user_key, json.dumps(user_data))

    token = _create_service_jwt(data.username, data.service, secret)
    return TokenResponse(access_token=token)


@router.post("/login", response_model=TokenResponse)
async def login_user(
    data: AuthRequest,
    request: Request,
    db: AsyncSession = Depends(get_db),
):
    route = await get_service_by_name(db, data.service)
    if not route or not route.is_active:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Service '{data.service}' not found or inactive",
        )

    redis = request.app.state.redis
    user_key = f"user:{data.service}:{data.username}"
    raw_user = await redis.get(user_key)

    if not raw_user:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")

    if isinstance(raw_user, bytes):
        raw_user = raw_user.decode("utf-8")

    user_data = json.loads(raw_user)
    if user_data.get("password_hash") != _hash_password(data.password):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid credentials")

    secret = str(route.jwt_secret) if route.jwt_secret else getattr(settings, "jwt_secret", None)
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="JWT secret is not configured for this service",
        )

    token = _create_service_jwt(data.username, data.service, secret)
    return TokenResponse(access_token=token)