"""Stylists and skill-assignment routes."""
import re
from typing import List
import uuid

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_db, parse_uuid, require_salon_access
from db.models import Appointment, Salon, Service, Stylist, StylistService, Waitlist

router = APIRouter()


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
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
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
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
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
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
    stylist_uuid = parse_uuid(stylist_id, detail="Estilista no encontrada")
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
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
    stylist_uuid = parse_uuid(stylist_id, detail="Estilista no encontrada")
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

    try:
        await db.delete(stylist)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Esta estilista tiene citas registradas; desactívala en su lugar",
        )
    return {"deleted": True, "id": str(stylist.id)}
