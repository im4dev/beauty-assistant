"""Shared FastAPI dependencies: DB session, authentication, RBAC, and UUID parsing."""
import hmac
import uuid

from fastapi import Depends, Header, HTTPException, Query
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from core.auth import decode_token
from core.config import settings
from db.connection import AsyncSessionLocal
from db.models import PanelUser


async def get_db():
    async with AsyncSessionLocal() as session:
        yield session


def parse_uuid(value: str, detail: str = "Recurso no encontrado") -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        raise HTTPException(status_code=404, detail=detail)


async def _authenticate_raw_token(raw: str | None, db: AsyncSession) -> dict:
    payload = decode_token(raw)
    if not payload:
        raise HTTPException(status_code=401, detail="No autenticado")

    src = payload.get("src")
    if src == "db":
        res = await db.execute(select(PanelUser).where(PanelUser.email == payload["sub"]))
        user = res.scalar_one_or_none()
        if not user or not user.is_active:
            raise HTTPException(status_code=401, detail="Cuenta inactiva o no autorizada")
        return {
            "sub": user.email,
            "role": user.role,
            "salon_id": str(user.salon_id) if user.salon_id else None,
            "src": "db",
        }

    if src == "env" and hmac.compare_digest(str(payload.get("sub", "")), settings.DASHBOARD_USERNAME):
        return {"sub": payload["sub"], "role": "admin", "salon_id": None, "src": "env"}

    raise HTTPException(status_code=401, detail="Token inválido")


async def require_auth(
    authorization: str = Header(None),
    db: AsyncSession = Depends(get_db),
) -> dict:
    raw = None
    if authorization and authorization.startswith("Bearer "):
        raw = authorization[len("Bearer "):]
    return await _authenticate_raw_token(raw, db)


async def require_sse_salon_access(
    salon_id: str,
    authorization: str = Header(None),
    token: str = Query(None),  # EventSource (SSE) no permite enviar headers
    db: AsyncSession = Depends(get_db),
) -> dict:
    raw = token
    if authorization and authorization.startswith("Bearer "):
        raw = authorization[len("Bearer "):]
    user = await _authenticate_raw_token(raw, db)
    if user["role"] != "admin" and user.get("salon_id") != str(salon_id):
        raise HTTPException(status_code=403, detail="No tienes acceso a este salón")
    return {**user, "_raw_token": raw}


def require_admin(user: dict = Depends(require_auth)) -> dict:
    if user["role"] != "admin":
        raise HTTPException(status_code=403, detail="Solo administradores")
    return user


def require_salon_access(salon_id: str, user: dict = Depends(require_auth)) -> dict:
    if user["role"] != "admin" and user.get("salon_id") != str(salon_id):
        raise HTTPException(status_code=403, detail="No tienes acceso a este salón")
    return user
