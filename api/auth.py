"""Authentication routes: Google OAuth2 and env-based admin fallback."""
import hmac
import logging
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import RedirectResponse
import httpx
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_db, require_auth
from core.auth import create_oauth_state, create_token, verify_oauth_state
from core.config import settings
from db.models import PanelUser

logger = logging.getLogger(__name__)
router = APIRouter()

OAUTH_STATE_COOKIE = "agendita_oauth_state"


class LoginRequest(BaseModel):
    username: str
    password: str


def _google_redirect_uri(request: Request) -> str:
    base = settings.PUBLIC_URL.rstrip("/") if settings.PUBLIC_URL else str(request.base_url).rstrip("/")
    return f"{base}/api/auth/google/callback"


@router.get("/auth/config")
async def auth_config():
    return {"google_enabled": bool(settings.GOOGLE_CLIENT_ID and settings.GOOGLE_CLIENT_SECRET)}


@router.get("/auth/me")
async def auth_me(user: dict = Depends(require_auth)):
    return {"email": user["sub"], "role": user["role"], "salon_id": user["salon_id"]}


@router.post("/auth/login")
async def login(credentials: LoginRequest):
    """Login de respaldo para admin con DASHBOARD_USERNAME y DASHBOARD_PASSWORD del .env."""
    ok_user = hmac.compare_digest(credentials.username, settings.DASHBOARD_USERNAME)
    ok_pass = hmac.compare_digest(credentials.password, settings.DASHBOARD_PASSWORD)
    if not (ok_user and ok_pass):
        raise HTTPException(status_code=401, detail="Usuario o contraseña inválidos")

    return {
        "username": credentials.username,
        "role": "admin",
        "salon_id": None,
        "token": create_token(credentials.username, "admin", None, source="env"),
        "message": "Autenticado correctamente",
    }


@router.get("/auth/google/login")
async def google_login(request: Request):
    if not (settings.GOOGLE_CLIENT_ID and settings.GOOGLE_CLIENT_SECRET):
        raise HTTPException(status_code=503, detail="Google OAuth2 no está configurado")
    state = create_oauth_state()
    params = urlencode({
        "client_id": settings.GOOGLE_CLIENT_ID,
        "redirect_uri": _google_redirect_uri(request),
        "response_type": "code",
        "scope": "openid email profile",
        "state": state,
        "prompt": "select_account",
    })
    resp = RedirectResponse(f"https://accounts.google.com/o/oauth2/v2/auth?{params}", status_code=302)
    resp.set_cookie(
        key=OAUTH_STATE_COOKIE,
        value=state,
        max_age=600,
        httponly=True,
        samesite="lax",
        secure=bool(settings.PUBLIC_URL.startswith("https://")),
    )
    return resp


@router.get("/auth/google/callback")
async def google_callback(
    request: Request,
    code: str = Query(None),
    state: str = Query(None),
    db: AsyncSession = Depends(get_db),
):
    cookie_state = request.cookies.get(OAUTH_STATE_COOKIE) or ""
    if (
        not code
        or not state
        or not cookie_state
        or not hmac.compare_digest(cookie_state, state)
        or not verify_oauth_state(state)
    ):
        err_resp = RedirectResponse("/#auth_error=invalid_state", status_code=302)
        err_resp.delete_cookie(OAUTH_STATE_COOKIE)
        return err_resp

    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            token_res = await client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "code": code,
                    "client_id": settings.GOOGLE_CLIENT_ID,
                    "client_secret": settings.GOOGLE_CLIENT_SECRET,
                    "redirect_uri": _google_redirect_uri(request),
                    "grant_type": "authorization_code",
                },
            )
            token_res.raise_for_status()
            access_token = token_res.json().get("access_token")

            info_res = await client.get(
                "https://openidconnect.googleapis.com/v1/userinfo",
                headers={"Authorization": f"Bearer {access_token}"},
            )
            info_res.raise_for_status()
            info = info_res.json()
    except Exception as e:
        logger.error("Error en Google OAuth2 callback: %s", e)
        err_resp = RedirectResponse("/#auth_error=google_error", status_code=302)
        err_resp.delete_cookie(OAUTH_STATE_COOKIE)
        return err_resp

    email = (info.get("email") or "").strip().lower()
    if not email or info.get("email_verified") is not True:
        err_resp = RedirectResponse("/#auth_error=unauthorized", status_code=302)
        err_resp.delete_cookie(OAUTH_STATE_COOKIE)
        return err_resp

    res = await db.execute(select(PanelUser).where(PanelUser.email == email))
    user = res.scalar_one_or_none()
    if not user or not user.is_active:
        err_resp = RedirectResponse("/#auth_error=unauthorized", status_code=302)
        err_resp.delete_cookie(OAUTH_STATE_COOKIE)
        return err_resp

    incoming_sub = info.get("sub")
    if user.google_sub and incoming_sub and user.google_sub != incoming_sub:
        err_resp = RedirectResponse("/#auth_error=unauthorized", status_code=302)
        err_resp.delete_cookie(OAUTH_STATE_COOKIE)
        return err_resp

    if not user.google_sub and incoming_sub:
        user.google_sub = incoming_sub
    if info.get("name"):
        user.name = info["name"]
    try:
        await db.commit()
    except Exception as e:
        await db.rollback()
        logger.error("Error guardando usuario OAuth2: %s", e)
        err_resp = RedirectResponse("/#auth_error=google_error", status_code=302)
        err_resp.delete_cookie(OAUTH_STATE_COOKIE)
        return err_resp

    jwt_like = create_token(
        user.email,
        user.role,
        str(user.salon_id) if user.salon_id else None,
        source="db",
    )
    ok_resp = RedirectResponse(f"/#token={jwt_like}", status_code=302)
    ok_resp.delete_cookie(OAUTH_STATE_COOKIE)
    return ok_resp
