"""Advisor mode routes: conversations, messages, handoff toggle, replies, and owner phone."""
from datetime import datetime
import json
import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from api.deps import get_db, parse_uuid, require_salon_access
from core.session import is_human_mode_active
from db.models import ChatMessage, Client, Salon, SessionState
from services.whatsapp_client import WhatsAppClient

router = APIRouter()


class AdvisorModeRequest(BaseModel):
    enabled: bool


class AdvisorReplyRequest(BaseModel):
    message: str


class OwnerPhoneRequest(BaseModel):
    owner_phone: str | None = None


@router.get("/salons/{salon_id}/conversations", dependencies=[Depends(require_salon_access)])
async def get_conversations(salon_id: str, db: AsyncSession = Depends(get_db)):
    """Lista conversaciones recientes del salón con su estado de modo asesor."""
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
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
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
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
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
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

    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        session_res = await db.execute(
            select(SessionState).where(SessionState.salon_id == salon_uuid, SessionState.wa_id == clean_wa)
        )
        session = session_res.scalar_one()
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
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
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

    def _append_advisor_history(sess: SessionState, text_msg: str):
        try:
            ctx = json.loads(sess.context_data) if sess.context_data else {}
        except (TypeError, ValueError):
            ctx = {}
        if not isinstance(ctx, dict):
            ctx = {}
        lm = ctx.get("last_messages") if isinstance(ctx.get("last_messages"), list) else []
        lm.append({"role": "assistant", "content": text_msg})
        ctx["last_messages"] = lm[-10:]
        sess.context_data = json.dumps(ctx)

    session.human_mode = True
    session.human_mode_updated_at = datetime.utcnow()
    _append_advisor_history(session, clean_msg)

    chat_msg = ChatMessage(
        salon_id=salon_uuid,
        wa_id=clean_wa,
        sender="advisor",
        body=clean_msg,
    )
    db.add(chat_msg)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        session_res = await db.execute(
            select(SessionState).where(SessionState.salon_id == salon_uuid, SessionState.wa_id == clean_wa)
        )
        session = session_res.scalar_one()
        session.human_mode = True
        session.human_mode_updated_at = datetime.utcnow()
        _append_advisor_history(session, clean_msg)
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
    salon_uuid = parse_uuid(salon_id, detail="Salón no encontrado")
    salon = await db.get(Salon, salon_uuid)
    if not salon:
        raise HTTPException(status_code=404, detail="Salón no encontrado")

    cleaned = re.sub(r"\D", "", body.owner_phone or "") or None
    if cleaned and len(cleaned) > 50:
        raise HTTPException(status_code=422, detail="Número demasiado largo (máximo 50 dígitos)")
    salon.owner_phone = cleaned
    await db.commit()
    return {"owner_phone": salon.owner_phone}
