from fastapi import APIRouter, HTTPException, Query, Depends, Header, Request
from fastapi.responses import StreamingResponse, RedirectResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, and_, func, text
from sqlalchemy.orm import DeclarativeBase
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import List, Literal
from urllib.parse import urlencode
import asyncio
import hmac
import httpx
import json
import re
import uuid
import zoneinfo
from db.connection import AsyncSessionLocal
from db.models import (
    Appointment,
    AppointmentStatus,
    ChatMessage,
    Client,
    PanelUser,
    Salon,
    SalonScheduleOverride,
    Service,
    SessionState,
    Stylist,
    StylistService,
    Waitlist,
)
from core.auth import create_oauth_state, create_token, decode_token, verify_oauth_state
from core.config import settings
from core.session import is_human_mode_active
from services.whatsapp_client import WhatsAppClient
import logging

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api", tags=["Dashboard"])



# Dependency para obtener la sesión de DB
async def get_db():
    async with AsyncSessionLocal() as session:
        yield session


# ─── Autenticación (Google OAuth2 + respaldo admin en .env) ──────────────────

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


class LoginRequest(BaseModel):
    username: str
    password: str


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


def _google_redirect_uri(request: Request) -> str:
    base = settings.PUBLIC_URL.rstrip("/") if settings.PUBLIC_URL else str(request.base_url).rstrip("/")
    return f"{base}/api/auth/google/callback"


OAUTH_STATE_COOKIE = "agendita_oauth_state"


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


# ─── Obtener salones visibles según rol ───────────────────────────────────────

@router.get("/salons")
async def get_salons(user: dict = Depends(require_auth), db: AsyncSession = Depends(get_db)):
    try:
        query = select(Salon).where(Salon.is_active == True)
        if user["role"] != "admin":
            if not user.get("salon_id"):
                return {"salons": []}
            query = query.where(Salon.id == user["salon_id"])

        result = await db.execute(query.order_by(Salon.name))
        salons = result.scalars().all()
        return {
            "salons": [
                {"id": str(salon.id), "name": salon.name, "timezone": salon.timezone or "UTC"}
                for salon in salons
            ]
        }
    except Exception as e:
        logger.error(f"Error al obtener salones: {str(e)}")
        raise HTTPException(status_code=500, detail="Error interno al obtener salones")

# ─── SSE: Stream de citas en tiempo real ──────────────────────────────────────

@router.get("/salons/{salon_id}/appointments/stream")
async def stream_appointments(
    request: Request,
    salon_id: str,
    date: str = None,
    sse_user: dict = Depends(require_sse_salon_access),
):
    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    raw_token = sse_user.get("_raw_token")

    async def event_generator():
        while True:
            if await request.is_disconnected():
                break
            try:
                async with AsyncSessionLocal() as session:
                    # Re-validar expiración del token y estado activo en cada ciclo
                    try:
                        await _authenticate_raw_token(raw_token, session)
                    except HTTPException:
                        yield f"data: {json.dumps({'error': 'Sesión expirada', 'auth_error': True})}\n\n"
                        break

                    from sqlalchemy.orm import joinedload

                    salon_res = await session.execute(select(Salon).where(Salon.id == salon_uuid))
                    salon = salon_res.scalar_one_or_none()
                    if not salon:
                        yield f"data: {json.dumps({'error': 'Salón no encontrado'})}\n\n"
                        break
                    tz_str = salon.timezone if salon.timezone else "UTC"
                    tz = zoneinfo.ZoneInfo(tz_str)

                    if date:
                        try:
                            dt_obj = datetime.strptime(date, "%Y-%m-%d")
                            start_of_day = dt_obj.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=tz)
                        except ValueError:
                            start_of_day = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
                    else:
                        start_of_day = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)

                    end_of_day = start_of_day + timedelta(days=1)

                    query = select(Appointment).options(
                        joinedload(Appointment.client),
                        joinedload(Appointment.stylist),
                        joinedload(Appointment.service)
                    ).where(
                        and_(
                            Appointment.salon_id == salon_uuid,
                            Appointment.start_time >= start_of_day,
                            Appointment.start_time < end_of_day,
                        )
                    ).order_by(Appointment.start_time)

                    result = await session.execute(query)
                    appointments = result.unique().scalars().all()

                    appointments_data = []
                    for apt in appointments:
                        appointments_data.append({
                            "id": str(apt.id),
                            "client_name": apt.client.name or apt.client.wa_id if apt.client else "Sin cliente",
                            "stylist_id": str(apt.stylist_id) if apt.stylist_id else None,
                            "stylist_name": apt.stylist.name if apt.stylist else "Sin estilista",
                            "service_id": str(apt.service_id) if apt.service_id else None,
                            "service_name": apt.service_name or (apt.service.name if apt.service else "Sin servicio"),
                            "start_time": apt.start_time.isoformat(),
                            "end_time": apt.end_time.isoformat(),
                            "status": apt.status.value if isinstance(apt.status, AppointmentStatus) else apt.status,
                            "duration_minutes": (apt.end_time - apt.start_time).total_seconds() / 60,
                        })

                    yield f"data: {json.dumps({'appointments': appointments_data, 'salon_timezone': tz_str})}\n\n"

                await asyncio.sleep(5)

            except Exception:
                logger.exception("Error en SSE para salon %s", salon_id)
                yield f"data: {json.dumps({'error': 'Error al cargar citas'})}\n\n"
                await asyncio.sleep(10)
    
    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
            "Connection": "keep-alive",
        }
    )

@router.get("/salons/{salon_id}/appointments", dependencies=[Depends(require_salon_access)])
async def get_appointments(
    salon_id: str,
    date: str = Query(None),  # formato: YYYY-MM-DD
    status: str = Query(None),  # scheduled, cancelled, completed, rescheduled
):
    from sqlalchemy.orm import joinedload

    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(Salon).where(Salon.id == salon_uuid))
        salon = result.scalar_one_or_none()
        if not salon:
            raise HTTPException(status_code=404, detail="Salón no encontrado")

        tz = zoneinfo.ZoneInfo(salon.timezone if salon.timezone else "UTC")
        if date:
            try:
                target_date = datetime.strptime(date, "%Y-%m-%d")
                start_of_day = target_date.replace(hour=0, minute=0, second=0, microsecond=0, tzinfo=tz)
                end_of_day = start_of_day + timedelta(days=1)
            except ValueError:
                raise HTTPException(status_code=400, detail="Formato de fecha inválido: YYYY-MM-DD")
        else:
            start_of_day = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
            end_of_day = start_of_day + timedelta(days=1)

        query = select(Appointment).options(
            joinedload(Appointment.client),
            joinedload(Appointment.stylist),
            joinedload(Appointment.service)
        ).where(
            and_(
                Appointment.salon_id == salon_uuid,
                Appointment.start_time >= start_of_day,
                Appointment.start_time < end_of_day,
            )
        )

        if status:
            status_upper = status.upper()
            try:
                status_enum = AppointmentStatus[status_upper]
                query = query.where(Appointment.status == status_enum)
            except KeyError:
                raise HTTPException(status_code=400, detail=f"Status inválido: {status}. Valores válidos: scheduled, cancelled, completed, rescheduled")

        query = query.order_by(Appointment.start_time)
        result = await session.execute(query)
        appointments = result.unique().scalars().all()

        appointments_data = []
        for apt in appointments:
            appointments_data.append({
                "id": str(apt.id),
                "client_name": apt.client.name or apt.client.wa_id if apt.client else "Sin cliente",
                "stylist_id": str(apt.stylist_id) if apt.stylist_id else None,
                "stylist_name": apt.stylist.name if apt.stylist else "Sin estilista",
                "service_id": str(apt.service_id) if apt.service_id else None,
                "service_name": apt.service_name or (apt.service.name if apt.service else "Sin servicio"),
                "start_time": apt.start_time.isoformat(),
                "end_time": apt.end_time.isoformat(),
                "status": apt.status.value if isinstance(apt.status, AppointmentStatus) else apt.status,
                "duration_minutes": (apt.end_time - apt.start_time).total_seconds() / 60,
            })

        return {
            "date": date or start_of_day.strftime("%Y-%m-%d"),
            "total": len(appointments_data),
            "appointments": appointments_data,
        }


# ─── Estadísticas del salón ───────────────────────────────────────────────────

@router.get("/salons/{salon_id}/stats", dependencies=[Depends(require_salon_access)])
async def get_stats(
    salon_id: str,
    days: int = Query(7, ge=1, le=365),
):
    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(Salon).where(Salon.id == salon_uuid))
        salon = result.scalar_one_or_none()
        if not salon:
            raise HTTPException(status_code=404, detail="Salón no encontrado")

        tz = zoneinfo.ZoneInfo(salon.timezone if salon.timezone else "UTC")
        since = datetime.now(tz) - timedelta(days=days)

        scheduled = await session.scalar(
            select(func.count(Appointment.id)).where(
                and_(
                    Appointment.salon_id == salon_uuid,
                    Appointment.status == AppointmentStatus.SCHEDULED,
                    Appointment.start_time >= since,
                )
            )
        )
        cancelled = await session.scalar(
            select(func.count(Appointment.id)).where(
                and_(
                    Appointment.salon_id == salon_uuid,
                    Appointment.status == AppointmentStatus.CANCELLED,
                    Appointment.start_time >= since,
                )
            )
        )
        rescheduled = await session.scalar(
            select(func.count(Appointment.id)).where(
                and_(
                    Appointment.salon_id == salon_uuid,
                    Appointment.status == AppointmentStatus.RESCHEDULED,
                    Appointment.start_time >= since,
                )
            )
        )
        completed = await session.scalar(
            select(func.count(Appointment.id)).where(
                and_(
                    Appointment.salon_id == salon_uuid,
                    Appointment.status == AppointmentStatus.COMPLETED,
                    Appointment.start_time >= since,
                )
            )
        )

        s_cnt = scheduled or 0
        c_cnt = cancelled or 0
        r_cnt = rescheduled or 0
        done_cnt = completed or 0

        return {
            "period_days": days,
            "scheduled": s_cnt,
            "confirmed": s_cnt,
            "cancelled": c_cnt,
            "rescheduled": r_cnt,
            "no_show": 0,
            "completed": done_cnt,
            "total": s_cnt + c_cnt + r_cnt + done_cnt,
        }


# ─── Próximas citas (siguientes 7 días) ──────────────────────────────────────

@router.get("/salons/{salon_id}/upcoming", dependencies=[Depends(require_salon_access)])
async def get_upcoming(salon_id: str):
    from sqlalchemy.orm import joinedload

    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    async with AsyncSessionLocal() as session:
        result = await session.execute(select(Salon).where(Salon.id == salon_uuid))
        salon = result.scalar_one_or_none()
        if not salon:
            raise HTTPException(status_code=404, detail="Salón no encontrado")

        tz = zoneinfo.ZoneInfo(salon.timezone if salon.timezone else "UTC")
        query = select(Appointment).options(
            joinedload(Appointment.client),
            joinedload(Appointment.stylist)
        ).where(
            and_(
                Appointment.salon_id == salon_uuid,
                Appointment.status == AppointmentStatus.SCHEDULED,
                Appointment.start_time >= datetime.now(tz),
            )
        ).order_by(Appointment.start_time).limit(10)

        result = await session.execute(query)
        appointments = result.unique().scalars().all()

        appointments_data = []
        for apt in appointments:
            appointments_data.append({
                "id": str(apt.id),
                "client_name": apt.client.name or apt.client.wa_id if apt.client else "Sin cliente",
                "stylist_name": apt.stylist.name if apt.stylist else "Sin estilista",
                "start_time": apt.start_time.isoformat(),
                "status": apt.status.value if isinstance(apt.status, AppointmentStatus) else apt.status,
            })

        return {"appointments": appointments_data}


# ─── Webhook para respuestas de lista de espera ───────────────────────────────

@router.post("/waitlist/respond")
async def waitlist_response(
    waitlist_id: str,
    accepted: bool,
    salon_id: str,
    freed_start_time: str,
    service_name: str,
    user: dict = Depends(require_auth),
    db: AsyncSession = Depends(get_db)
):
    require_salon_access(salon_id, user)
    from appointments.waitlist import WaitlistManager

    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    wl_uuid = _parse_uuid(waitlist_id, detail="Entrada de lista de espera no encontrada")
    try:
        freed_dt = datetime.fromisoformat(freed_start_time)
    except (ValueError, TypeError):
        raise HTTPException(status_code=422, detail="Fecha/hora liberada inválida")

    waitlist_manager = WaitlistManager(db)
    success, msg = await waitlist_manager.handle_waitlist_response(
        waitlist_id=wl_uuid,
        accepted=accepted,
        salon_id=salon_uuid,
        freed_start_time=freed_dt,
        service_name=service_name
    )

    if success:
        return {"status": "success", "message": msg}
    return {"status": "error", "message": msg}

# ─── Horario de atención del salón ────────────────────────────────────────────

class BusinessHoursRequest(BaseModel):
    # {"0": [["09:00", "12:00"], ["13:30", "17:00"]], ..., "6": []}  (0 = lunes)
    hours: dict[str, List[List[str]]]


class ScheduleOverrideRequest(BaseModel):
    date: str  # YYYY-MM-DD
    is_closed: bool = True
    ranges: List[List[str]] = []
    reason: str | None = None


def _serialize_override(ov: SalonScheduleOverride) -> dict:
    ranges = []
    if not ov.is_closed and ov.ranges_json:
        try:
            ranges = json.loads(ov.ranges_json)
        except (TypeError, ValueError):
            ranges = []
    return {
        "id": str(ov.id),
        "date": ov.override_date.isoformat(),
        "is_closed": bool(ov.is_closed),
        "ranges": ranges,
        "reason": ov.reason,
    }


async def _count_schedule_conflicts(
    db: AsyncSession,
    salon: Salon,
    target_date: date | None = None,
) -> int:
    from services.availability import AvailabilityService

    tz = AvailabilityService._salon_tz(salon)
    now_salon = datetime.now(tz)
    appts_res = await db.execute(
        select(Appointment).where(
            Appointment.salon_id == salon.id,
            Appointment.status == AppointmentStatus.SCHEDULED,
            Appointment.start_time >= now_salon,
        )
    )
    appts = appts_res.scalars().all()
    if not appts:
        return 0

    ov_res = await db.execute(
        select(SalonScheduleOverride).where(
            SalonScheduleOverride.salon_id == salon.id,
            SalonScheduleOverride.override_date >= now_salon.date(),
        )
    )
    overrides_by_date = {ov.override_date: ov for ov in ov_res.scalars().all()}

    conflicts = 0
    for appt in appts:
        local_dt = appt.start_time.astimezone(tz)
        if target_date is not None and local_dt.date() != target_date:
            continue
        duration_mins = max(1, int(round((appt.end_time - appt.start_time).total_seconds() / 60)))
        ov = overrides_by_date.get(local_dt.date())
        is_ok, _ = AvailabilityService.is_within_business_hours(salon, local_dt, duration_mins, override=ov)
        if not is_ok:
            conflicts += 1
    return conflicts


@router.get("/salons/{salon_id}/hours", dependencies=[Depends(require_salon_access)])
async def get_business_hours(salon_id: str, db: AsyncSession = Depends(get_db)):
    from services.availability import DEFAULT_BUSINESS_HOURS, describe_business_hours

    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    salon = await db.get(Salon, salon_uuid)
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")
    hours = json.loads(salon.business_hours) if salon.business_hours else DEFAULT_BUSINESS_HOURS
    return {"hours": hours, "summary": describe_business_hours(salon.business_hours)}


@router.put("/salons/{salon_id}/hours", dependencies=[Depends(require_salon_access)])
async def set_business_hours(salon_id: str, body: BusinessHoursRequest, db: AsyncSession = Depends(get_db)):
    from services.availability import describe_business_hours, normalize_business_hours

    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    salon = await db.get(Salon, salon_uuid)
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")
    try:
        clean = normalize_business_hours(body.hours)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=str(e))

    salon.business_hours = json.dumps(clean)
    await db.commit()
    conflicts = await _count_schedule_conflicts(db, salon)
    return {
        "hours": clean,
        "summary": describe_business_hours(salon.business_hours),
        "conflicts_count": conflicts,
    }


@router.get("/salons/{salon_id}/hours/overrides", dependencies=[Depends(require_salon_access)])
async def list_schedule_overrides(salon_id: str, db: AsyncSession = Depends(get_db)):
    from services.availability import AvailabilityService

    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    salon = await db.get(Salon, salon_uuid)
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    today_local = datetime.now(AvailabilityService._salon_tz(salon)).date()
    res = await db.execute(
        select(SalonScheduleOverride)
        .where(
            SalonScheduleOverride.salon_id == salon.id,
            SalonScheduleOverride.override_date >= today_local,
        )
        .order_by(SalonScheduleOverride.override_date.asc())
    )
    return {"overrides": [_serialize_override(ov) for ov in res.scalars().all()]}


@router.post("/salons/{salon_id}/hours/overrides", dependencies=[Depends(require_salon_access)])
async def upsert_schedule_override(
    salon_id: str,
    body: ScheduleOverrideRequest,
    db: AsyncSession = Depends(get_db),
):
    from services.availability import normalize_day_ranges

    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    salon = await db.get(Salon, salon_uuid)
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    try:
        ov_date = date.fromisoformat(body.date.strip())
    except (ValueError, TypeError):
        raise HTTPException(status_code=422, detail="Fecha inválida (usa formato YYYY-MM-DD)")

    ranges_json = None
    if not body.is_closed:
        if not body.ranges:
            raise HTTPException(status_code=422, detail="Indica al menos un tramo de atención para el horario especial")
        try:
            clean_ranges = normalize_day_ranges(body.ranges, label=ov_date.isoformat())
        except ValueError as e:
            raise HTTPException(status_code=422, detail=str(e))
        ranges_json = json.dumps(clean_ranges)

    reason = (body.reason or "").strip() or None
    if reason and len(reason) > 200:
        raise HTTPException(status_code=422, detail="El motivo no puede exceder 200 caracteres")

    existing_res = await db.execute(
        select(SalonScheduleOverride).where(
            SalonScheduleOverride.salon_id == salon.id,
            SalonScheduleOverride.override_date == ov_date,
        )
    )
    ov = existing_res.scalar_one_or_none()
    if ov:
        ov.is_closed = bool(body.is_closed)
        ov.ranges_json = ranges_json
        ov.reason = reason
    else:
        ov = SalonScheduleOverride(
            salon_id=salon.id,
            override_date=ov_date,
            is_closed=bool(body.is_closed),
            ranges_json=ranges_json,
            reason=reason,
        )
        db.add(ov)

    await db.commit()
    await db.refresh(ov)
    conflicts = await _count_schedule_conflicts(db, salon, target_date=ov_date)
    return {**_serialize_override(ov), "conflicts_count": conflicts}


@router.delete("/salons/{salon_id}/hours/overrides/{override_id}", dependencies=[Depends(require_salon_access)])
async def delete_schedule_override(
    salon_id: str,
    override_id: str,
    db: AsyncSession = Depends(get_db),
):
    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    override_uuid = _parse_uuid(override_id, detail="Excepción no encontrada")
    salon = await db.get(Salon, salon_uuid)
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    res = await db.execute(
        select(SalonScheduleOverride).where(
            SalonScheduleOverride.id == override_uuid,
            SalonScheduleOverride.salon_id == salon.id,
        )
    )
    ov = res.scalar_one_or_none()
    if not ov:
        raise HTTPException(status_code=404, detail="Excepción no encontrada")

    await db.delete(ov)
    await db.commit()
    return {"deleted": True, "id": str(ov.id)}


# ─── Equipo (Estilistas y servicios que realizan) ──────────────────────────────

class StylistCreateRequest(BaseModel):
    name: str
    phone_number: str | None = None
    specialty: str | None = None
    service_ids: List[str] = []


class StylistUpdateRequest(BaseModel):
    name: str | None = None
    phone_number: str | None = None
    specialty: str | None = None
    is_active: bool | None = None
    service_ids: List[str] | None = None


async def _validate_salon_service_ids(db: AsyncSession, salon_id, raw_ids: list[str]) -> list[uuid.UUID]:
    if not raw_ids:
        return []
    parsed_ids: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()
    for raw in raw_ids:
        try:
            uid = uuid.UUID(str(raw))
        except (ValueError, TypeError):
            raise HTTPException(status_code=422, detail="ID de servicio inválido")
        if uid not in seen:
            seen.add(uid)
            parsed_ids.append(uid)

    res = await db.execute(
        select(Service.id).where(Service.salon_id == salon_id, Service.id.in_(parsed_ids))
    )
    valid = set(res.scalars().all())
    if len(valid) != len(parsed_ids):
        raise HTTPException(status_code=422, detail="Uno o más servicios no pertenecen a este salón")
    return parsed_ids


async def _replace_stylist_services(db: AsyncSession, stylist_id, service_ids: list[uuid.UUID]):
    from sqlalchemy import delete

    await db.execute(delete(StylistService).where(StylistService.stylist_id == stylist_id))
    for sv_id in service_ids:
        db.add(StylistService(stylist_id=stylist_id, service_id=sv_id))


def _serialize_stylist(st: Stylist, service_ids: list[str]) -> dict:
    return {
        "id": str(st.id),
        "name": st.name,
        "phone_number": st.phone_number,
        "specialty": st.specialty,
        "is_active": bool(st.is_active),
        "service_ids": service_ids,
    }


@router.get("/salons/{salon_id}/stylists", dependencies=[Depends(require_salon_access)])
async def list_stylists(salon_id: str, db: AsyncSession = Depends(get_db)):
    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    salon = await db.get(Salon, salon_uuid)
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    res = await db.execute(
        select(Stylist)
        .where(Stylist.salon_id == salon.id)
        .order_by(Stylist.is_active.desc(), Stylist.name.asc())
    )
    stylists = res.scalars().all()
    if not stylists:
        return {"stylists": []}

    st_ids = [s.id for s in stylists]
    map_res = await db.execute(
        select(StylistService.stylist_id, StylistService.service_id).where(
            StylistService.stylist_id.in_(st_ids)
        )
    )
    skills: dict[str, list[str]] = {str(sid): [] for sid in st_ids}
    for st_id, sv_id in map_res.all():
        skills[str(st_id)].append(str(sv_id))

    return {"stylists": [_serialize_stylist(s, skills.get(str(s.id), [])) for s in stylists]}


@router.post("/salons/{salon_id}/stylists", status_code=201, dependencies=[Depends(require_salon_access)])
async def create_stylist(salon_id: str, body: StylistCreateRequest, db: AsyncSession = Depends(get_db)):
    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    salon = await db.get(Salon, salon_uuid)
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    name = body.name.strip()
    if not name or len(name) > 255:
        raise HTTPException(status_code=422, detail="El nombre de la estilista es obligatorio (máximo 255 caracteres)")

    phone = re.sub(r"\D", "", body.phone_number or "") or None
    if phone and len(phone) > 50:
        raise HTTPException(status_code=422, detail="Número de WhatsApp demasiado largo (máximo 50 dígitos)")
    specialty = (body.specialty or "").strip() or None
    if specialty and len(specialty) > 255:
        raise HTTPException(status_code=422, detail="La especialidad no puede exceder 255 caracteres")

    valid_service_ids = await _validate_salon_service_ids(db, salon.id, body.service_ids)

    stylist = Stylist(
        salon_id=salon.id,
        name=name,
        phone_number=phone,
        specialty=specialty,
        is_active=True,
    )
    db.add(stylist)
    await db.flush()
    for sv_id in valid_service_ids:
        db.add(StylistService(stylist_id=stylist.id, service_id=sv_id))

    await db.commit()
    await db.refresh(stylist)
    return _serialize_stylist(stylist, [str(x) for x in valid_service_ids])


@router.patch("/salons/{salon_id}/stylists/{stylist_id}", dependencies=[Depends(require_salon_access)])
async def update_stylist(
    salon_id: str,
    stylist_id: str,
    body: StylistUpdateRequest,
    db: AsyncSession = Depends(get_db),
):
    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    stylist_uuid = _parse_uuid(stylist_id, detail="Estilista no encontrada")
    salon = await db.get(Salon, salon_uuid)
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    res = await db.execute(
        select(Stylist).where(Stylist.id == stylist_uuid, Stylist.salon_id == salon.id)
    )
    stylist = res.scalar_one_or_none()
    if not stylist:
        raise HTTPException(status_code=404, detail="Estilista no encontrada")

    fields = body.model_fields_set
    if "name" in fields:
        if body.name is None:
            raise HTTPException(status_code=422, detail="El nombre de la estilista es obligatorio")
        name = body.name.strip()
        if not name or len(name) > 255:
            raise HTTPException(status_code=422, detail="El nombre de la estilista es obligatorio (máximo 255 caracteres)")
        stylist.name = name

    if "phone_number" in fields:
        cleaned_phone = re.sub(r"\D", "", body.phone_number or "") or None
        if cleaned_phone and len(cleaned_phone) > 50:
            raise HTTPException(status_code=422, detail="Número de WhatsApp demasiado largo (máximo 50 dígitos)")
        stylist.phone_number = cleaned_phone

    if "specialty" in fields:
        specialty = (body.specialty or "").strip() or None
        if specialty and len(specialty) > 255:
            raise HTTPException(status_code=422, detail="La especialidad no puede exceder 255 caracteres")
        stylist.specialty = specialty

    if "is_active" in fields:
        if body.is_active is None:
            raise HTTPException(status_code=422, detail="Estado inválido")
        stylist.is_active = bool(body.is_active)

    if "service_ids" in fields:
        if body.service_ids is None:
            raise HTTPException(status_code=422, detail="service_ids debe ser una lista")
        valid_service_ids = await _validate_salon_service_ids(db, salon.id, body.service_ids)
        await _replace_stylist_services(db, stylist.id, valid_service_ids)
        current_skill_ids = [str(x) for x in valid_service_ids]
    else:
        map_res = await db.execute(
            select(StylistService.service_id).where(StylistService.stylist_id == stylist.id)
        )
        current_skill_ids = [str(x) for x in map_res.scalars().all()]

    await db.commit()
    await db.refresh(stylist)
    return _serialize_stylist(stylist, current_skill_ids)


@router.delete("/salons/{salon_id}/stylists/{stylist_id}", dependencies=[Depends(require_salon_access)])
async def delete_stylist(
    salon_id: str,
    stylist_id: str,
    db: AsyncSession = Depends(get_db),
):
    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    stylist_uuid = _parse_uuid(stylist_id, detail="Estilista no encontrada")
    salon = await db.get(Salon, salon_uuid)
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    res = await db.execute(
        select(Stylist).where(Stylist.id == stylist_uuid, Stylist.salon_id == salon.id)
    )
    stylist = res.scalar_one_or_none()
    if not stylist:
        raise HTTPException(status_code=404, detail="Estilista no encontrada")

    appt_ref = await db.execute(
        select(Appointment.id).where(Appointment.stylist_id == stylist.id).limit(1)
    )
    wl_ref = await db.execute(
        select(Waitlist.id).where(Waitlist.preferred_stylist_id == stylist.id).limit(1)
    )
    if appt_ref.scalar_one_or_none() or wl_ref.scalar_one_or_none():
        raise HTTPException(
            status_code=409,
            detail="Esta estilista tiene citas registradas; desactívala en su lugar",
        )

    await db.delete(stylist)
    await db.commit()
    return {"deleted": True, "id": str(stylist.id)}


# ─── Desplazamiento y reagendamiento manual de citas desde el panel ───────────

async def _is_within_24h_window(db: AsyncSession, salon_id, wa_id: str) -> bool:
    """True si la clienta escribió en las últimas 23h50m (margen de seguridad de 10 min)."""
    res = await db.execute(
        select(ChatMessage.created_at)
        .where(
            ChatMessage.salon_id == salon_id,
            ChatMessage.wa_id == wa_id,
            ChatMessage.sender == "client",
        )
        .order_by(ChatMessage.created_at.desc())
        .limit(1)
    )
    latest = res.scalar_one_or_none()
    if not latest:
        return False
    return (datetime.utcnow() - latest) < timedelta(hours=23, minutes=50)


async def _record_bot_notice_in_session(db: AsyncSession, salon_id, wa_id: str, message_text: str):
    """Guarda el aviso de cambio/desplazamiento en SessionState para que el bot tenga contexto si la clienta responde."""
    res = await db.execute(
        select(SessionState).where(SessionState.salon_id == salon_id, SessionState.wa_id == wa_id)
    )
    session = res.scalar_one_or_none()
    if not session:
        session = SessionState(
            wa_id=wa_id,
            salon_id=salon_id,
            current_step="IDLE",
            context_data="{}",
            human_mode=False,
        )
        db.add(session)

    try:
        ctx = json.loads(session.context_data) if session.context_data else {}
    except (TypeError, ValueError):
        ctx = {}
    if not isinstance(ctx, dict):
        ctx = {}

    last_messages = ctx.get("last_messages")
    if not isinstance(last_messages, list):
        last_messages = []
    last_messages.append({"role": "assistant", "content": message_text})
    if len(last_messages) > 10:
        last_messages = last_messages[-10:]
    ctx["last_messages"] = last_messages

    for stale_key in ("datetime_iso", "service", "offered_slot", "waitlist_id", "move_up_appointment_id", "is_move_up"):
        ctx.pop(stale_key, None)

    session.context_data = json.dumps(ctx)
    session.current_step = "IDLE"


class AppointmentMoveRequest(BaseModel):
    date: str  # YYYY-MM-DD
    time: str  # HH:MM
    stylist_id: str | None = None
    notify_client: bool = True
    reason: str | None = None


class AppointmentShiftRequest(BaseModel):
    date: str  # YYYY-MM-DD
    from_time: str  # HH:MM
    offset_minutes: int
    stylist_id: str | None = None
    notify_clients: bool = True
    reason: str | None = None
    dry_run: bool = False


@router.patch("/salons/{salon_id}/appointments/{appointment_id}/reschedule", dependencies=[Depends(require_salon_access)])
async def move_appointment_from_panel(
    salon_id: str,
    appointment_id: str,
    body: AppointmentMoveRequest,
    db: AsyncSession = Depends(get_db),
):
    from datetime import time as dt_time
    from sqlalchemy.orm import joinedload
    from notifications.sender import NotificationSender
    from services.availability import AvailabilityService

    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    appt_uuid = _parse_uuid(appointment_id, detail="Cita no encontrada")

    salon_res = await db.execute(select(Salon).where(Salon.id == salon_uuid).with_for_update())
    salon = salon_res.scalars().first()
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    res = await db.execute(
        select(Appointment)
        .options(joinedload(Appointment.client), joinedload(Appointment.stylist), joinedload(Appointment.service))
        .where(Appointment.id == appt_uuid, Appointment.salon_id == salon.id)
    )
    appointment = res.unique().scalar_one_or_none()
    if not appointment:
        raise HTTPException(status_code=404, detail="Cita no encontrada")
    if appointment.status != AppointmentStatus.SCHEDULED:
        raise HTTPException(status_code=409, detail="Solo se pueden mover citas programadas")

    try:
        target_date = date.fromisoformat(body.date.strip())
        target_time = dt_time.fromisoformat(body.time.strip())
    except (ValueError, TypeError):
        raise HTTPException(status_code=422, detail="Fecha u hora inválida")

    target_stylist_id = None
    if body.stylist_id:
        try:
            target_stylist_id = uuid.UUID(str(body.stylist_id))
        except (ValueError, TypeError):
            raise HTTPException(status_code=422, detail="ID de estilista inválido")

    tz = AvailabilityService._salon_tz(salon)
    new_start_time = datetime.combine(target_date, target_time).replace(tzinfo=tz)
    duration_mins = max(1, int(round((appointment.end_time - appointment.start_time).total_seconds() / 60)))
    new_end_time = new_start_time + timedelta(minutes=duration_mins)

    is_ok, msg, assigned_stylist_id = await AvailabilityService.find_available_stylist(
        db,
        salon.id,
        new_start_time,
        duration_mins,
        exclude_appointment_id=appointment.id,
        preferred_stylist_id=target_stylist_id or appointment.stylist_id,
        strict_stylist=bool(target_stylist_id),
        service_id=appointment.service_id,
    )
    if not is_ok:
        raise HTTPException(status_code=409, detail=msg)

    old_start = appointment.start_time
    old_stylist_id = appointment.stylist_id
    appointment.start_time = new_start_time
    appointment.end_time = new_end_time
    appointment.stylist_id = assigned_stylist_id
    appointment.reminder_24h_sent = False
    appointment.reminder_1h_sent = False
    appointment.reminder_stylist_30min_sent = False
    await db.commit()

    client_obj = appointment.client
    service_label = appointment.service_name or (appointment.service.name if appointment.service else "tu servicio")
    old_fmt = old_start.astimezone(tz).strftime("%d/%m a las %H:%M")
    new_fmt = new_start_time.astimezone(tz).strftime("%d/%m a las %H:%M")
    reason = (body.reason or "").strip() or None

    client_notified = False
    sender = NotificationSender(salon)
    if body.notify_client and client_obj and client_obj.wa_id:
        try:
            within_24h = await _is_within_24h_window(db, salon.id, client_obj.wa_id)
            text_msg = sender.appointment_moved_text(
                client_name=client_obj.name or "",
                service_name=service_label,
                old_date_time=old_fmt,
                new_date_time=new_fmt,
                reason=reason,
            )
            sent = await sender.notify_client_appointment_moved(
                phone_number=client_obj.wa_id,
                client_name=client_obj.name or "",
                service_name=service_label,
                old_date_time=old_fmt,
                new_date_time=new_fmt,
                reason=reason,
                within_24h=within_24h,
            )
            if sent:
                client_notified = True
                db.add(ChatMessage(
                    salon_id=salon.id,
                    wa_id=client_obj.wa_id,
                    sender="advisor",
                    body=text_msg,
                ))
                await _record_bot_notice_in_session(db, salon.id, client_obj.wa_id, text_msg)
                await db.commit()
        except Exception as e:
            logger.error(f"Error notificando movimiento de cita al cliente: {e}")
            try:
                await db.rollback()
            except Exception:
                pass

    try:
        client_label = client_obj.name if client_obj and client_obj.name else "Cliente"
        if str(assigned_stylist_id) != str(old_stylist_id):
            old_stylist = await db.get(Stylist, old_stylist_id)
            new_stylist = await db.get(Stylist, assigned_stylist_id)
            if old_stylist and old_stylist.phone_number:
                await sender.notify_stylist_appointment_cancelled(
                    phone_number=old_stylist.phone_number,
                    client_name=client_label,
                    date_time=old_fmt,
                    service_name=service_label,
                )
            if new_stylist and new_stylist.phone_number:
                await sender.notify_stylist_new_appointment(
                    phone_number=new_stylist.phone_number,
                    client_name=client_label,
                    service_name=service_label,
                    date_time=new_fmt,
                )
        else:
            stylist_obj = await db.get(Stylist, assigned_stylist_id)
            if stylist_obj and stylist_obj.phone_number:
                await sender.notify_stylist_appointment_rescheduled(
                    phone_number=stylist_obj.phone_number,
                    client_name=client_label,
                    old_date_time=old_fmt,
                    new_date_time=new_fmt,
                    service_name=service_label,
                )
    except Exception as e:
        logger.error(f"Error notificando movimiento de cita a la estilista: {e}")

    return {
        "id": str(appointment.id),
        "start_time": new_start_time.isoformat(),
        "end_time": new_end_time.isoformat(),
        "stylist_id": str(assigned_stylist_id),
        "client_notified": client_notified,
    }


@router.post("/salons/{salon_id}/appointments/shift", dependencies=[Depends(require_salon_access)])
async def shift_appointments(
    salon_id: str,
    body: AppointmentShiftRequest,
    db: AsyncSession = Depends(get_db),
):
    from datetime import time as dt_time
    from sqlalchemy.orm import joinedload
    from notifications.sender import NotificationSender
    from services.availability import AvailabilityService

    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    if body.offset_minutes == 0 or body.offset_minutes < -180 or body.offset_minutes > 180:
        raise HTTPException(status_code=422, detail="El desplazamiento debe estar entre -180 y +180 minutos (distinto de 0)")

    try:
        target_date = date.fromisoformat(body.date.strip())
        from_time = dt_time.fromisoformat(body.from_time.strip())
    except (ValueError, TypeError):
        raise HTTPException(status_code=422, detail="Fecha u hora de inicio inválida")

    filter_stylist_id = None
    if body.stylist_id:
        try:
            filter_stylist_id = uuid.UUID(str(body.stylist_id))
        except (ValueError, TypeError):
            raise HTTPException(status_code=422, detail="ID de estilista inválido")

    salon_stmt = select(Salon).where(Salon.id == salon_uuid)
    if not body.dry_run:
        salon_stmt = salon_stmt.with_for_update()
    salon_res = await db.execute(salon_stmt)
    salon = salon_res.scalars().first()
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    tz = AvailabilityService._salon_tz(salon)
    now_salon = datetime.now(tz)
    from_dt = datetime.combine(target_date, from_time).replace(tzinfo=tz)
    effective_from = max(from_dt, now_salon)
    day_start = datetime.combine(target_date, dt_time.min).replace(tzinfo=tz)
    day_end = day_start + timedelta(days=1)

    res = await db.execute(
        select(Appointment)
        .options(joinedload(Appointment.client), joinedload(Appointment.stylist), joinedload(Appointment.service))
        .where(
            Appointment.salon_id == salon.id,
            Appointment.status == AppointmentStatus.SCHEDULED,
            Appointment.start_time >= day_start,
            Appointment.start_time < day_end,
        )
        .order_by(Appointment.start_time.asc())
    )
    day_appts = res.unique().scalars().all()

    targets = []
    untouched = []
    for apt in day_appts:
        local_start = apt.start_time.astimezone(tz)
        matches_stylist = (filter_stylist_id is None) or (str(apt.stylist_id) == str(filter_stylist_id))
        if matches_stylist and local_start >= effective_from:
            targets.append(apt)
        else:
            untouched.append(apt)

    if not targets:
        return {"shifted_count": 0, "notified_count": 0, "warnings": [], "appointments": []}

    delta = timedelta(minutes=body.offset_minutes)
    override = await AvailabilityService.get_override(db, salon.id, target_date)
    proposed = []
    warnings = []

    for apt in targets:
        old_start = apt.start_time.astimezone(tz)
        new_start = old_start + delta
        new_end = apt.end_time.astimezone(tz) + delta

        if new_start.date() != target_date or new_end.date() != target_date:
            raise HTTPException(
                status_code=409,
                detail=f"El desplazamiento cruza de día para la cita de {apt.client.name if apt.client else 'cliente'} ({old_start.strftime('%H:%M')}).",
            )
        if body.offset_minutes < 0 and new_start <= now_salon:
            raise HTTPException(
                status_code=409,
                detail=f"No se puede adelantar al pasado la cita de {apt.client.name if apt.client else 'cliente'} ({old_start.strftime('%H:%M')}).",
            )

        for other in untouched:
            if str(other.stylist_id) != str(apt.stylist_id):
                continue
            other_start = other.start_time.astimezone(tz)
            other_end = other.end_time.astimezone(tz)
            if new_start < other_end and new_end > other_start:
                other_client = other.client.name if other.client and other.client.name else "otra cliente"
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"La cita movida ({new_start.strftime('%H:%M')}) se cruza con {other_client} "
                        f"({other_start.strftime('%H:%M')}–{other_end.strftime('%H:%M')})."
                    ),
                )

        duration_mins = max(1, int(round((new_end - new_start).total_seconds() / 60)))
        in_hours, _ = AvailabilityService.is_within_business_hours(salon, new_start, duration_mins, override=override)
        if not in_hours:
            cname = apt.client.name if apt.client and apt.client.name else "Cliente"
            warnings.append(f"{cname} quedaría fuera del horario habitual ({new_start.strftime('%H:%M')}–{new_end.strftime('%H:%M')}).")

        proposed.append((apt, old_start, new_start, new_end))

    summary_items = [
        {
            "id": str(apt.id),
            "client_name": (apt.client.name or apt.client.wa_id) if apt.client else "Sin cliente",
            "old_time": old_s.strftime("%H:%M"),
            "new_time": new_s.strftime("%H:%M"),
            "stylist_name": apt.stylist.name if apt.stylist else "Sin estilista",
        }
        for apt, old_s, new_s, _ in proposed
    ]

    if body.dry_run:
        return {
            "shifted_count": len(proposed),
            "notified_count": 0,
            "warnings": warnings,
            "appointments": summary_items,
        }

    for apt, _, new_s, new_e in proposed:
        apt.start_time = new_s
        apt.end_time = new_e
        apt.reminder_1h_sent = False
        apt.reminder_stylist_30min_sent = False
        if (new_s - now_salon) > timedelta(hours=24):
            apt.reminder_24h_sent = False
    await db.commit()

    notified_count = 0
    reason = (body.reason or "").strip() or None
    sender = NotificationSender(salon)
    if body.notify_clients:
        for apt, old_s, new_s, _ in proposed:
            client_obj = apt.client
            if not client_obj or not client_obj.wa_id:
                continue
            try:
                within_24h = await _is_within_24h_window(db, salon.id, client_obj.wa_id)
                service_label = apt.service_name or (apt.service.name if apt.service else "tu servicio")
                old_fmt = old_s.strftime("%d/%m a las %H:%M")
                new_fmt = new_s.strftime("%d/%m a las %H:%M")
                text_msg = sender.appointment_moved_text(
                    client_name=client_obj.name or "",
                    service_name=service_label,
                    old_date_time=old_fmt,
                    new_date_time=new_fmt,
                    reason=reason,
                )
                sent = await sender.notify_client_appointment_moved(
                    phone_number=client_obj.wa_id,
                    client_name=client_obj.name or "",
                    service_name=service_label,
                    old_date_time=old_fmt,
                    new_date_time=new_fmt,
                    reason=reason,
                    within_24h=within_24h,
                )
                if sent:
                    notified_count += 1
                    db.add(ChatMessage(
                        salon_id=salon.id,
                        wa_id=client_obj.wa_id,
                        sender="advisor",
                        body=text_msg,
                    ))
                    await _record_bot_notice_in_session(db, salon.id, client_obj.wa_id, text_msg)
            except Exception as e:
                logger.error(f"Error notificando desplazamiento de cita {apt.id}: {e}")
                try:
                    await db.rollback()
                except Exception:
                    pass
        if notified_count > 0:
            try:
                await db.commit()
            except Exception as e:
                logger.error(f"Error guardando historial de desplazamiento: {e}")
                try:
                    await db.rollback()
                except Exception:
                    pass

    # Notificar estilistas afectadas (best-effort)
    for apt, old_s, new_s, _ in proposed:
        try:
            stylist_obj = apt.stylist
            if stylist_obj and stylist_obj.phone_number:
                await sender.notify_stylist_appointment_rescheduled(
                    phone_number=stylist_obj.phone_number,
                    client_name=(apt.client.name if apt.client and apt.client.name else "Cliente"),
                    old_date_time=old_s.strftime("%d/%m a las %H:%M"),
                    new_date_time=new_s.strftime("%d/%m a las %H:%M"),
                    service_name=(apt.service_name or (apt.service.name if apt.service else "Servicio")),
                )
        except Exception as e:
            logger.error(f"Error notificando desplazamiento a estilista de cita {apt.id}: {e}")

    return {
        "shifted_count": len(proposed),
        "notified_count": notified_count,
        "warnings": warnings,
        "appointments": summary_items,
    }


# ─── Servicios del salón ──────────────────────────────────────────────────────

def _parse_uuid(value: str, detail: str = "Servicio no encontrado") -> uuid.UUID:
    try:
        return uuid.UUID(str(value))
    except (ValueError, TypeError):
        raise HTTPException(status_code=404, detail=detail)


def _validate_service_price(value: Decimal) -> Decimal:
    try:
        price = Decimal(str(value))
        if not price.is_finite() or price < 0 or price > Decimal("99999999.99"):
            raise HTTPException(status_code=422, detail="El precio debe estar entre 0 y 99,999,999.99")
        return price.quantize(Decimal("0.01"))
    except (InvalidOperation, ValueError, TypeError):
        raise HTTPException(status_code=422, detail="Precio inválido")


def _validate_service_duration(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 5 or value > 600:
        raise HTTPException(status_code=422, detail="La duración debe estar entre 5 y 600 minutos")
    return value


def _serialize_service(s: Service) -> dict:
    return {
        "id": str(s.id),
        "name": s.name,
        "category": s.category,
        "price": float(s.price) if s.price is not None else 0.0,
        "duration_minutes": s.duration_minutes or 30,
        "is_active": bool(s.is_active),
    }


class ServiceCreateRequest(BaseModel):
    name: str
    category: str | None = None
    price: Decimal
    duration_minutes: int = 30


class ServiceUpdateRequest(BaseModel):
    name: str | None = None
    category: str | None = None
    price: Decimal | None = None
    duration_minutes: int | None = None
    is_active: bool | None = None


@router.get("/salons/{salon_id}/services", dependencies=[Depends(require_salon_access)])
async def list_services(salon_id: str, db: AsyncSession = Depends(get_db)):
    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    salon = await db.get(Salon, salon_uuid)
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    res = await db.execute(
        select(Service)
        .where(Service.salon_id == salon.id)
        .order_by(Service.is_active.desc(), Service.category.asc().nulls_last(), Service.name.asc())
    )
    return {"services": [_serialize_service(s) for s in res.scalars().all()]}


@router.post("/salons/{salon_id}/services", status_code=201, dependencies=[Depends(require_salon_access)])
async def create_service(salon_id: str, body: ServiceCreateRequest, db: AsyncSession = Depends(get_db)):
    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    salon = await db.get(Salon, salon_uuid)
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    name = body.name.strip()
    if not name or len(name) > 255:
        raise HTTPException(status_code=422, detail="El nombre del servicio es obligatorio (máximo 255 caracteres)")

    category = (body.category or "").strip() or None
    if category and len(category) > 120:
        raise HTTPException(status_code=422, detail="La categoría no puede exceder 120 caracteres")

    price = _validate_service_price(body.price)
    duration = _validate_service_duration(body.duration_minutes)

    dup = await db.execute(
        select(Service).where(Service.salon_id == salon.id, func.lower(Service.name) == name.lower())
    )
    if dup.scalars().first():
        raise HTTPException(status_code=409, detail="Ya existe un servicio con ese nombre en este salón")

    service = Service(
        salon_id=salon.id,
        name=name,
        category=category,
        price=price,
        duration_minutes=duration,
        is_active=True,
    )
    db.add(service)
    await db.commit()
    await db.refresh(service)
    return _serialize_service(service)


@router.patch("/salons/{salon_id}/services/{service_id}", dependencies=[Depends(require_salon_access)])
async def update_service(
    salon_id: str,
    service_id: str,
    body: ServiceUpdateRequest,
    db: AsyncSession = Depends(get_db),
):
    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    service_uuid = _parse_uuid(service_id, detail="Servicio no encontrado")
    salon = await db.get(Salon, salon_uuid)
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    res = await db.execute(
        select(Service).where(Service.id == service_uuid, Service.salon_id == salon.id)
    )
    service = res.scalar_one_or_none()
    if not service:
        raise HTTPException(status_code=404, detail="Servicio no encontrado")

    fields = body.model_fields_set
    if "name" in fields:
        if body.name is None:
            raise HTTPException(status_code=422, detail="El nombre del servicio es obligatorio")
        name = body.name.strip()
        if not name or len(name) > 255:
            raise HTTPException(status_code=422, detail="El nombre del servicio es obligatorio (máximo 255 caracteres)")
        dup = await db.execute(
            select(Service).where(
                Service.salon_id == salon.id,
                func.lower(Service.name) == name.lower(),
                Service.id != service.id,
            )
        )
        if dup.scalars().first():
            raise HTTPException(status_code=409, detail="Ya existe un servicio con ese nombre en este salón")
        service.name = name

    if "category" in fields:
        category = (body.category or "").strip() or None
        if category and len(category) > 120:
            raise HTTPException(status_code=422, detail="La categoría no puede exceder 120 caracteres")
        service.category = category

    if "price" in fields:
        if body.price is None:
            raise HTTPException(status_code=422, detail="Precio inválido")
        service.price = _validate_service_price(body.price)

    if "duration_minutes" in fields:
        if body.duration_minutes is None:
            raise HTTPException(status_code=422, detail="La duración debe estar entre 5 y 600 minutos")
        service.duration_minutes = _validate_service_duration(body.duration_minutes)

    if "is_active" in fields:
        if body.is_active is None:
            raise HTTPException(status_code=422, detail="Estado inválido")
        service.is_active = bool(body.is_active)

    await db.commit()
    await db.refresh(service)
    return _serialize_service(service)


@router.delete("/salons/{salon_id}/services/{service_id}", dependencies=[Depends(require_salon_access)])
async def delete_service(
    salon_id: str,
    service_id: str,
    db: AsyncSession = Depends(get_db),
):
    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    service_uuid = _parse_uuid(service_id, detail="Servicio no encontrado")
    salon = await db.get(Salon, salon_uuid)
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    res = await db.execute(
        select(Service).where(Service.id == service_uuid, Service.salon_id == salon.id)
    )
    service = res.scalar_one_or_none()
    if not service:
        raise HTTPException(status_code=404, detail="Servicio no encontrado")

    appt_ref = await db.execute(
        select(Appointment.id).where(Appointment.service_id == service.id).limit(1)
    )
    wl_ref = await db.execute(
        select(Waitlist.id).where(Waitlist.preferred_service_id == service.id).limit(1)
    )
    if appt_ref.scalar_one_or_none() or wl_ref.scalar_one_or_none():
        raise HTTPException(
            status_code=409,
            detail="Este servicio tiene citas registradas; desactívalo en su lugar",
        )

    # Evitar que borrar el único servicio de una estilista especialista la convierta en generalista
    assigned_res = await db.execute(
        select(StylistService.stylist_id).where(StylistService.service_id == service.id)
    )
    affected_stylists = list(assigned_res.scalars().all())
    if affected_stylists:
        cnt_res = await db.execute(
            select(StylistService.stylist_id, func.count(StylistService.service_id))
            .where(StylistService.stylist_id.in_(affected_stylists))
            .group_by(StylistService.stylist_id)
        )
        if any(cnt == 1 for _, cnt in cnt_res.all()):
            raise HTTPException(
                status_code=409,
                detail="Este servicio es el único asignado a una estilista; reasigna sus servicios o desactiva el servicio en su lugar",
            )

    await db.delete(service)
    await db.commit()
    return {"deleted": True, "id": str(service.id)}


# ─── Modo Asesor: conversaciones, toggle y respuesta desde el panel ───────────

class AdvisorModeRequest(BaseModel):
    enabled: bool


class AdvisorReplyRequest(BaseModel):
    message: str


class OwnerPhoneRequest(BaseModel):
    owner_phone: str | None = None


@router.get("/salons/{salon_id}/conversations", dependencies=[Depends(require_salon_access)])
async def get_conversations(salon_id: str, db: AsyncSession = Depends(get_db)):
    """Lista conversaciones recientes del salón con su estado de modo asesor."""
    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    salon = await db.get(Salon, salon_uuid)
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    sessions_res = await db.execute(
        select(SessionState).where(SessionState.salon_id == salon_uuid)
    )
    sessions = sessions_res.scalars().all()

    clients_res = await db.execute(
        select(Client).where(Client.salon_id == salon_uuid)
    )
    clients_by_wa = {c.wa_id: c.name for c in clients_res.scalars().all()}

    # Cargar solo el último mensaje por wa_id (DISTINCT ON en PostgreSQL)
    msgs_res = await db.execute(
        select(ChatMessage)
        .where(ChatMessage.salon_id == salon_uuid)
        .distinct(ChatMessage.wa_id)
        .order_by(ChatMessage.wa_id, ChatMessage.created_at.desc())
    )
    latest_by_wa: dict[str, ChatMessage] = {
        m.wa_id: m for m in msgs_res.scalars().all()
    }

    now = datetime.utcnow()
    dirty = False
    conversations = []
    seen_wa = set()

    for s in sessions:
        seen_wa.add(s.wa_id)
        active = is_human_mode_active(s, now)
        if s.human_mode and not active:
            s.human_mode = False
            s.human_mode_updated_at = None
            dirty = True

        last_msg = latest_by_wa.get(s.wa_id)
        last_at = last_msg.created_at if last_msg else s.updated_at
        conversations.append({
            "wa_id": s.wa_id,
            "client_name": clients_by_wa.get(s.wa_id) or s.wa_id,
            "human_mode": active,
            "last_message": last_msg.body if last_msg else "",
            "last_sender": last_msg.sender if last_msg else None,
            "last_message_at": last_at.isoformat() if last_at else None,
        })

    for wa_id, last_msg in latest_by_wa.items():
        if wa_id in seen_wa:
            continue
        conversations.append({
            "wa_id": wa_id,
            "client_name": clients_by_wa.get(wa_id) or wa_id,
            "human_mode": False,
            "last_message": last_msg.body,
            "last_sender": last_msg.sender,
            "last_message_at": last_msg.created_at.isoformat() if last_msg.created_at else None,
        })

    if dirty:
        await db.commit()

    conversations.sort(
        key=lambda c: (1 if c["human_mode"] else 0, c["last_message_at"] or ""),
        reverse=True,
    )

    return {
        "owner_phone": salon.owner_phone,
        "conversations": conversations,
    }


@router.get("/salons/{salon_id}/conversations/{wa_id}/messages", dependencies=[Depends(require_salon_access)])
async def get_conversation_messages(
    salon_id: str,
    wa_id: str,
    db: AsyncSession = Depends(get_db),
):
    """Obtiene los últimos 50 mensajes de una conversación."""
    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    salon = await db.get(Salon, salon_uuid)
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    client_res = await db.execute(
        select(Client).where(Client.salon_id == salon_uuid, Client.wa_id == wa_id)
    )
    client = client_res.scalars().first()

    session_res = await db.execute(
        select(SessionState).where(SessionState.salon_id == salon_uuid, SessionState.wa_id == wa_id)
    )
    session = session_res.scalar_one_or_none()
    human_mode = is_human_mode_active(session) if session else False
    if session and session.human_mode and not human_mode:
        session.human_mode = False
        session.human_mode_updated_at = None
        await db.commit()

    msgs_res = await db.execute(
        select(ChatMessage)
        .where(ChatMessage.salon_id == salon_uuid, ChatMessage.wa_id == wa_id)
        .order_by(ChatMessage.created_at.desc())
        .limit(50)
    )
    msgs = list(reversed(msgs_res.scalars().all()))

    return {
        "wa_id": wa_id,
        "client_name": (client.name if client and client.name else wa_id),
        "human_mode": human_mode,
        "messages": [
            {
                "id": str(m.id),
                "sender": m.sender,
                "body": m.body,
                "created_at": m.created_at.isoformat() if m.created_at else None,
            }
            for m in msgs
        ],
    }


@router.post("/salons/{salon_id}/conversations/{wa_id}/advisor-mode", dependencies=[Depends(require_salon_access)])
async def set_advisor_mode(
    salon_id: str,
    wa_id: str,
    body: AdvisorModeRequest,
    db: AsyncSession = Depends(get_db),
):
    """Activa o desactiva manualmente el modo asesor para un cliente."""
    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    clean_wa = (wa_id or "").strip()
    if not clean_wa or len(clean_wa) > 50:
        raise HTTPException(status_code=422, detail="wa_id inválido")

    salon = await db.get(Salon, salon_uuid)
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    session_res = await db.execute(
        select(SessionState).where(SessionState.salon_id == salon_uuid, SessionState.wa_id == clean_wa)
    )
    session = session_res.scalar_one_or_none()
    if not session:
        session = SessionState(
            wa_id=clean_wa,
            salon_id=salon_uuid,
            current_step="IDLE",
            context_data="{}",
        )
        db.add(session)

    if body.enabled:
        session.human_mode = True
        session.human_mode_updated_at = datetime.utcnow()
    else:
        session.human_mode = False
        session.human_mode_updated_at = None
        session.current_step = "IDLE"

    await db.commit()
    return {"wa_id": clean_wa, "human_mode": session.human_mode}


@router.post("/salons/{salon_id}/conversations/{wa_id}/reply", dependencies=[Depends(require_salon_access)])
async def reply_as_advisor(
    salon_id: str,
    wa_id: str,
    body: AdvisorReplyRequest,
    db: AsyncSession = Depends(get_db),
):
    """Envía una respuesta manual desde el número del salón y mantiene activo el modo asesor."""
    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    clean_wa = (wa_id or "").strip()
    if not clean_wa or len(clean_wa) > 50:
        raise HTTPException(status_code=422, detail="wa_id inválido")

    clean_msg = body.message.strip()
    if not clean_msg:
        raise HTTPException(status_code=422, detail="El mensaje no puede estar vacío")

    salon = await db.get(Salon, salon_uuid)
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    wa_result = await WhatsAppClient(salon.wa_phone_number_id).send_text_message(clean_wa, clean_msg)
    if wa_result is None:
        raise HTTPException(status_code=502, detail="No se pudo enviar el mensaje por WhatsApp")

    session_res = await db.execute(
        select(SessionState).where(SessionState.salon_id == salon_uuid, SessionState.wa_id == clean_wa)
    )
    session = session_res.scalar_one_or_none()
    if not session:
        session = SessionState(
            wa_id=clean_wa,
            salon_id=salon_uuid,
            current_step="IDLE",
            context_data="{}",
        )
        db.add(session)

    session.human_mode = True
    session.human_mode_updated_at = datetime.utcnow()

    chat_msg = ChatMessage(
        salon_id=salon_uuid,
        wa_id=clean_wa,
        sender="advisor",
        body=clean_msg,
    )
    db.add(chat_msg)
    await db.commit()
    await db.refresh(chat_msg)

    return {
        "id": str(chat_msg.id),
        "sender": "advisor",
        "body": chat_msg.body,
        "created_at": chat_msg.created_at.isoformat() if chat_msg.created_at else None,
        "human_mode": True,
    }


@router.put("/salons/{salon_id}/owner-phone", dependencies=[Depends(require_salon_access)])
async def set_owner_phone(
    salon_id: str,
    body: OwnerPhoneRequest,
    db: AsyncSession = Depends(get_db),
):
    """Guarda el WhatsApp donde se reciben alertas cuando un cliente pide asesor."""
    salon_uuid = _parse_uuid(salon_id, detail="Salón no encontrado")
    salon = await db.get(Salon, salon_uuid)
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    cleaned = re.sub(r"\D", "", body.owner_phone or "") or None
    if cleaned and len(cleaned) > 50:
        raise HTTPException(status_code=422, detail="Número demasiado largo (máximo 50 dígitos)")
    salon.owner_phone = cleaned
    await db.commit()
    return {"owner_phone": salon.owner_phone}


# ─── Administración: salones y correos autorizados (solo admin) ───────────────

class AdminUserCreateRequest(BaseModel):
    email: str
    role: Literal["admin", "owner"] = "owner"
    salon_id: str | None = None


class AdminUserUpdateRequest(BaseModel):
    is_active: bool | None = None
    role: Literal["admin", "owner"] | None = None
    salon_id: str | None = None


class AdminSalonCreateRequest(BaseModel):
    name: str
    wa_phone_number_id: str
    timezone: str = "America/Guayaquil"
    owner_phone: str | None = None


@router.get("/admin/users", dependencies=[Depends(require_admin)])
async def admin_list_users(db: AsyncSession = Depends(get_db)):
    salons_res = await db.execute(select(Salon))
    salons_by_id = {str(s.id): s.name for s in salons_res.scalars().all()}

    users_res = await db.execute(select(PanelUser).order_by(PanelUser.created_at.desc()))
    return {
        "users": [
            {
                "id": str(u.id),
                "email": u.email,
                "name": u.name,
                "role": u.role,
                "salon_id": str(u.salon_id) if u.salon_id else None,
                "salon_name": salons_by_id.get(str(u.salon_id)) if u.salon_id else None,
                "is_active": u.is_active,
            }
            for u in users_res.scalars().all()
        ]
    }


@router.post("/admin/users", status_code=201, dependencies=[Depends(require_admin)])
async def admin_create_user(body: AdminUserCreateRequest, db: AsyncSession = Depends(get_db)):
    from sqlalchemy.exc import IntegrityError

    email = body.email.strip().lower()
    if "@" not in email or len(email) > 255 or any(ch.isspace() for ch in email) or email.startswith("@") or email.endswith("@"):
        raise HTTPException(status_code=422, detail="Correo inválido")

    existing = await db.execute(select(PanelUser).where(PanelUser.email == email))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="Ese correo ya está registrado")

    salon_id = None
    if body.role == "owner":
        if not body.salon_id:
            raise HTTPException(status_code=422, detail="Debes asignar un salón al owner")
        salon_uuid = _parse_uuid(body.salon_id, detail="Salón no encontrado")
        salon = await db.get(Salon, salon_uuid)
        if not salon:
            raise HTTPException(status_code=404, detail="Salón no encontrado")
        salon_id = salon.id

    user = PanelUser(email=email, role=body.role, salon_id=salon_id, is_active=True)
    db.add(user)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Ese correo ya está registrado")
    await db.refresh(user)
    return {
        "id": str(user.id),
        "email": user.email,
        "role": user.role,
        "salon_id": str(user.salon_id) if user.salon_id else None,
        "is_active": user.is_active,
    }


@router.patch("/admin/users/{user_id}", dependencies=[Depends(require_admin)])
async def admin_update_user(
    user_id: str,
    body: AdminUserUpdateRequest,
    db: AsyncSession = Depends(get_db),
):
    user_uuid = _parse_uuid(user_id, detail="Usuario no encontrado")
    user = await db.get(PanelUser, user_uuid)
    if not user:
        raise HTTPException(status_code=404, detail="Usuario no encontrado")

    if body.is_active is not None:
        user.is_active = body.is_active
    if body.role is not None:
        user.role = body.role
    if body.salon_id is not None:
        if body.salon_id == "":
            user.salon_id = None
        else:
            salon_uuid = _parse_uuid(body.salon_id, detail="Salón no encontrado")
            salon = await db.get(Salon, salon_uuid)
            if not salon:
                raise HTTPException(status_code=404, detail="Salón no encontrado")
            user.salon_id = salon.id
    if user.role == "admin":
        user.salon_id = None
    elif not user.salon_id:
        raise HTTPException(status_code=422, detail="Un owner debe tener un salón asignado")

    await db.commit()
    return {
        "id": str(user.id),
        "email": user.email,
        "role": user.role,
        "salon_id": str(user.salon_id) if user.salon_id else None,
        "is_active": user.is_active,
    }


@router.post("/admin/salons", status_code=201, dependencies=[Depends(require_admin)])
async def admin_create_salon(body: AdminSalonCreateRequest, db: AsyncSession = Depends(get_db)):
    from sqlalchemy.exc import IntegrityError

    name = body.name.strip()
    phone_id = body.wa_phone_number_id.strip()
    if not name or len(name) > 255:
        raise HTTPException(status_code=422, detail="Nombre del salón requerido (máximo 255 caracteres)")
    if not phone_id.isdigit() or len(phone_id) > 50:
        raise HTTPException(status_code=422, detail="wa_phone_number_id debe ser numérico (máximo 50 dígitos)")
    try:
        zoneinfo.ZoneInfo(body.timezone)
    except Exception:
        raise HTTPException(status_code=422, detail="Zona horaria inválida")

    existing = await db.execute(select(Salon).where(Salon.wa_phone_number_id == phone_id))
    if existing.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="Ese wa_phone_number_id ya está enlazado a otro salón")

    owner_phone = re.sub(r"\D", "", body.owner_phone or "") or None
    if owner_phone and len(owner_phone) > 50:
        raise HTTPException(status_code=422, detail="WhatsApp de alertas demasiado largo (máximo 50 dígitos)")
    salon = Salon(
        name=name,
        wa_phone_number_id=phone_id,
        timezone=body.timezone,
        owner_phone=owner_phone,
        is_active=True,
    )
    db.add(salon)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="Ese wa_phone_number_id ya está enlazado a otro salón")
    await db.refresh(salon)
    return {
        "id": str(salon.id),
        "name": salon.name,
        "wa_phone_number_id": salon.wa_phone_number_id,
        "owner_phone": salon.owner_phone,
        "timezone": salon.timezone or "UTC",
    }
