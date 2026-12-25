"""Salon service catalog CRUD routes."""
from decimal import Decimal, InvalidOperation

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_db, parse_uuid, require_salon_access
from db.models import Appointment, Salon, Service, StylistService, Waitlist

router = APIRouter()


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
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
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
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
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
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
    service_uuid = parse_uuid(service_id, detail="Servicio no encontrado")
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
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
    service_uuid = parse_uuid(service_id, detail="Servicio no encontrado")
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

    try:
        await db.delete(service)
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Este servicio tiene citas registradas; desactívalo en su lugar",
        )
    return {"deleted": True, "id": str(service.id)}
