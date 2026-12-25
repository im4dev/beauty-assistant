"""Admin-only routes: panel users and salon provisioning."""
import re
from typing import Literal
import zoneinfo

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_db, parse_uuid, require_admin
from db.models import PanelUser, Salon

router = APIRouter()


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
        salon_uuid = parse_uuid(body.salon_id, detail="Salón no encontrado")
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
    user_uuid = parse_uuid(user_id, detail="Usuario no encontrado")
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
            salon_uuid = parse_uuid(body.salon_id, detail="Salón no encontrado")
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
