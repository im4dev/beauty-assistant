"""Salon list, appointments, SSE stream, stats, waitlist, and panel move/shift routes."""
import asyncio
from datetime import date, datetime, time as dt_time, timedelta
import json
import logging
import uuid
import zoneinfo

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel
from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from api.deps import (
    _authenticate_raw_token,
    get_db,
    parse_uuid,
    require_auth,
    require_salon_access,
    require_sse_salon_access,
)
from appointments.panel import (
    PanelActionError,
    move_appointment as panel_move_appointment,
    shift_appointments as panel_shift_appointments,
)
from appointments.waitlist import WaitlistManager
from db.connection import AsyncSessionLocal
from db.models import Appointment, AppointmentStatus, Salon

logger = logging.getLogger(__name__)
router = APIRouter()


def _serialize_appointment(apt: Appointment) -> dict:
    return {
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
    }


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


@router.get("/salons/{salon_id}/appointments/stream")
async def stream_appointments(
    request: Request,
    salon_id: str,
    date: str = None,
    sse_user: dict = Depends(require_sse_salon_access),
):
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
    raw_token = sse_user.get("_raw_token")

    async def event_generator():
        while True:
            if await request.is_disconnected():
                break
            try:
                async with AsyncSessionLocal() as session:
                    try:
                        current_user = await _authenticate_raw_token(raw_token, session)
                    except HTTPException:
                        yield f"data: {json.dumps({'error': 'Sesión expirada', 'auth_error': True})}\n\n"
                        break
                    if current_user["role"] != "admin" and current_user.get("salon_id") != str(salon_uuid):
                        yield f"data: {json.dumps({'error': 'Sin acceso a este salón', 'auth_error': True})}\n\n"
                        break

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
                        joinedload(Appointment.service),
                    ).where(
                        and_(
                            Appointment.salon_id == salon_uuid,
                            Appointment.start_time >= start_of_day,
                            Appointment.start_time < end_of_day,
                        )
                    ).order_by(Appointment.start_time)

                    result = await session.execute(query)
                    appointments = result.unique().scalars().all()
                    appointments_data = [_serialize_appointment(apt) for apt in appointments]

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
        },
    )


@router.get("/salons/{salon_id}/appointments", dependencies=[Depends(require_salon_access)])
async def get_appointments(
    salon_id: str,
    date: str = Query(None),  # formato: YYYY-MM-DD
    status: str = Query(None),  # scheduled, cancelled, completed, rescheduled
    session: AsyncSession = Depends(get_db),
):
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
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
        joinedload(Appointment.service),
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
            raise HTTPException(
                status_code=400,
                detail=f"Status inválido: {status}. Valores válidos: scheduled, cancelled, completed, rescheduled",
            )

    query = query.order_by(Appointment.start_time)
    result = await session.execute(query)
    appointments = result.unique().scalars().all()
    appointments_data = [_serialize_appointment(apt) for apt in appointments]

    return {
        "date": date or start_of_day.strftime("%Y-%m-%d"),
        "total": len(appointments_data),
        "appointments": appointments_data,
    }


@router.get("/salons/{salon_id}/stats", dependencies=[Depends(require_salon_access)])
async def get_stats(
    salon_id: str,
    days: int = Query(7, ge=1, le=365),
    session: AsyncSession = Depends(get_db),
):
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
    result = await session.execute(select(Salon).where(Salon.id == salon_uuid))
    salon = result.scalar_one_or_none()
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    tz = zoneinfo.ZoneInfo(salon.timezone if salon.timezone else "UTC")
    since = datetime.now(tz) - timedelta(days=days)

    async def _count(st: AppointmentStatus) -> int:
        return (await session.scalar(
            select(func.count(Appointment.id)).where(
                and_(
                    Appointment.salon_id == salon_uuid,
                    Appointment.status == st,
                    Appointment.start_time >= since,
                )
            )
        )) or 0

    s_cnt = await _count(AppointmentStatus.SCHEDULED)
    c_cnt = await _count(AppointmentStatus.CANCELLED)
    r_cnt = await _count(AppointmentStatus.RESCHEDULED)
    done_cnt = await _count(AppointmentStatus.COMPLETED)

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


@router.get("/salons/{salon_id}/upcoming", dependencies=[Depends(require_salon_access)])
async def get_upcoming(salon_id: str, session: AsyncSession = Depends(get_db)):
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
    result = await session.execute(select(Salon).where(Salon.id == salon_uuid))
    salon = result.scalar_one_or_none()
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    tz = zoneinfo.ZoneInfo(salon.timezone if salon.timezone else "UTC")
    query = select(Appointment).options(
        joinedload(Appointment.client),
        joinedload(Appointment.stylist),
    ).where(
        and_(
            Appointment.salon_id == salon_uuid,
            Appointment.status == AppointmentStatus.SCHEDULED,
            Appointment.start_time >= datetime.now(tz),
        )
    ).order_by(Appointment.start_time).limit(10)

    result = await session.execute(query)
    appointments = result.unique().scalars().all()

    return {
        "appointments": [
            {
                "id": str(apt.id),
                "client_name": apt.client.name or apt.client.wa_id if apt.client else "Sin cliente",
                "stylist_name": apt.stylist.name if apt.stylist else "Sin estilista",
                "start_time": apt.start_time.isoformat(),
                "status": apt.status.value if isinstance(apt.status, AppointmentStatus) else apt.status,
            }
            for apt in appointments
        ]
    }


@router.post("/waitlist/respond")
async def waitlist_response(
    waitlist_id: str,
    accepted: bool,
    salon_id: str,
    freed_start_time: str,
    service_name: str,
    user: dict = Depends(require_auth),
    db: AsyncSession = Depends(get_db),
):
    require_salon_access(salon_id, user)
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
    wl_uuid = parse_uuid(waitlist_id, detail="Entrada de lista de espera no encontrada")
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
        service_name=service_name,
    )
    if success:
        return {"status": "success", "message": msg}
    return {"status": "error", "message": msg}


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
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
    appt_uuid = parse_uuid(appointment_id, detail="Cita no encontrada")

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

    try:
        return await panel_move_appointment(
            db=db,
            salon_id=salon_uuid,
            appointment_id=appt_uuid,
            target_date=target_date,
            target_time=target_time,
            target_stylist_id=target_stylist_id,
            notify_client=body.notify_client,
            reason=body.reason,
        )
    except PanelActionError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)


@router.post("/salons/{salon_id}/appointments/shift", dependencies=[Depends(require_salon_access)])
async def shift_appointments(
    salon_id: str,
    body: AppointmentShiftRequest,
    db: AsyncSession = Depends(get_db),
):
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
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

    try:
        return await panel_shift_appointments(
            db=db,
            salon_id=salon_uuid,
            target_date=target_date,
            from_time=from_time,
            offset_minutes=body.offset_minutes,
            filter_stylist_id=filter_stylist_id,
            notify_clients=body.notify_clients,
            reason=body.reason,
            dry_run=body.dry_run,
        )
    except PanelActionError as e:
        raise HTTPException(status_code=e.status_code, detail=e.detail)
