"""Weekly business hours and date-specific schedule override routes."""
from datetime import date, datetime
import json
from typing import List

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_db, parse_uuid, require_salon_access
from db.models import Appointment, AppointmentStatus, Salon, SalonScheduleOverride
from services.availability import (
    AvailabilityService,
    DEFAULT_BUSINESS_HOURS,
    describe_business_hours,
    normalize_business_hours,
    normalize_day_ranges,
)

router = APIRouter()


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
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
    salon = await db.get(Salon, salon_uuid)
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")
    hours = json.loads(salon.business_hours) if salon.business_hours else DEFAULT_BUSINESS_HOURS
    return {"hours": hours, "summary": describe_business_hours(salon.business_hours)}


@router.put("/salons/{salon_id}/hours", dependencies=[Depends(require_salon_access)])
async def set_business_hours(salon_id: str, body: BusinessHoursRequest, db: AsyncSession = Depends(get_db)):
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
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
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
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
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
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

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing_res = await db.execute(
            select(SalonScheduleOverride).where(
                SalonScheduleOverride.salon_id == salon.id,
                SalonScheduleOverride.override_date == ov_date,
            )
        )
        ov = existing_res.scalar_one()
        ov.is_closed = bool(body.is_closed)
        ov.ranges_json = ranges_json
        ov.reason = reason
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
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
    override_uuid = parse_uuid(override_id, detail="Excepción no encontrada")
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
