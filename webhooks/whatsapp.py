from fastapi import APIRouter, Request, HTTPException, Query, BackgroundTasks
from fastapi.responses import PlainTextResponse
from sqlalchemy import select
import asyncio
import hmac
import logging
import time

from core.orchestrator import Orchestrator
from core.session import SessionManager, is_human_mode_active, is_return_to_bot_command
from db.connection import AsyncSessionLocal
from db.models import ChatMessage, SessionState
from services.whatsapp_client import WhatsAppClient
from tenants.resolver import resolve_tenant
from webhooks.verify import verify_signature

logger = logging.getLogger(__name__)
router = APIRouter()

# ─── Verificación del webhook (Meta lo llama una vez al configurar) ───────────

@router.get("")
async def verify_webhook(
    hub_mode: str = Query(alias="hub.mode"),
    hub_verify_token: str = Query(alias="hub.verify_token"),
    hub_challenge: str = Query(alias="hub.challenge"),
):
    from core.config import settings

    if hub_mode == "subscribe" and hmac.compare_digest(hub_verify_token, settings.VERIFY_TOKEN):
        logger.info("Webhook verificado correctamente")
        return PlainTextResponse(content=hub_challenge)

    raise HTTPException(status_code=403, detail="Token de verificación inválido")


# ─── Recepción de mensajes entrantes ─────────────────────────────────────────

# IDs de mensajes ya procesados. Meta reintenta la entrega si no recibe 200
# rápido, así que filtramos duplicados (en memoria: basta con un solo proceso).
_seen_message_ids: dict[str, float] = {}
_SEEN_TTL_SECONDS = 600

# Lock por (phone_number_id, sender_phone) para serializar mensajes en ráfaga
_user_locks: dict[tuple[str, str], asyncio.Lock] = {}

_UNSUPPORTED_MEDIA_LABELS = {
    "audio": "un audio / nota de voz",
    "image": "una imagen",
    "video": "un video",
    "document": "un documento",
    "sticker": "un sticker",
    "location": "una ubicación",
    "contacts": "un contacto",
}


def _get_user_lock(phone_number_id: str, sender_phone: str) -> asyncio.Lock:
    key = (str(phone_number_id or ""), str(sender_phone or ""))
    lock = _user_locks.get(key)
    if lock is None:
        if len(_user_locks) > 5000:
            stale_keys = [k for k, lk in list(_user_locks.items()) if not lk.locked()]
            for k in stale_keys:
                _user_locks.pop(k, None)
        lock = asyncio.Lock()
        _user_locks[key] = lock
    return lock


def _already_seen(message_id: str) -> bool:
    now = time.time()
    for mid, ts in list(_seen_message_ids.items()):
        if now - ts > _SEEN_TTL_SECONDS:
            del _seen_message_ids[mid]
    if message_id in _seen_message_ids:
        return True
    _seen_message_ids[message_id] = now
    return False


def _extract_incoming_content(message: dict) -> tuple[str | None, str | None, str | None]:
    """Return (text_body, button_id, unsupported_media_type)."""
    msg_type = message.get("type")

    if msg_type == "text":
        body = (message.get("text", {}).get("body") or "").strip()
        return (body or None), None, None

    if msg_type == "interactive":
        interactive = message.get("interactive", {})
        i_type = interactive.get("type")
        if i_type == "button_reply":
            btn = interactive.get("button_reply", {})
            btn_id = (btn.get("id") or "").strip() or None
            btn_title = (btn.get("title") or "").strip()
            if btn_id and (btn_id == "confirm_yes" or btn_id.startswith(("confirm_book:", "confirm_cancel:"))):
                return "Sí, confirmo", btn_id, None
            if btn_id and (btn_id == "confirm_no" or btn_id.startswith(("decline_book:", "decline_cancel:"))):
                return "No", btn_id, None
            return (btn_title or None), btn_id, None
        if i_type == "list_reply":
            title = (interactive.get("list_reply", {}).get("title") or "").strip()
            return (title or None), None, None
        return None, None, None

    if msg_type == "button":
        btn_text = (message.get("button", {}).get("text") or "").strip()
        return (btn_text or None), None, None

    if msg_type == "reaction":
        return None, None, None

    if msg_type in ("image", "video", "document"):
        caption = (message.get(msg_type, {}).get("caption") or "").strip()
        if caption:
            return caption, None, None
        return None, None, msg_type

    if msg_type in _UNSUPPORTED_MEDIA_LABELS:
        return None, None, msg_type

    return None, None, None


@router.post("")
async def receive_message(request: Request, background_tasks: BackgroundTasks):
    """Respondemos 200 de inmediato y procesamos en segundo plano serializado por usuario."""
    body_bytes = await request.body()
    signature = request.headers.get("X-Hub-Signature-256", "")
    if not verify_signature(body_bytes, signature):
        raise HTTPException(status_code=401, detail="Firma inválida")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON inválido")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="Payload JSON inválido")

    if payload.get("object") != "whatsapp_business_account":
        return {"status": "ignored"}

    current_time = int(time.time())
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            messages = value.get("messages", [])
            phone_number_id = value.get("metadata", {}).get("phone_number_id")

            for message in messages:
                text_body, button_id, unsupported_type = _extract_incoming_content(message)
                if not text_body and not unsupported_type:
                    logger.info("Tipo de mensaje ignorado: %s", message.get("type"))
                    continue

                # REGLA DE ORO: Si el mensaje tiene más de 120 segundos, no lo proceses
                try:
                    msg_ts = int(message.get("timestamp", 0))
                except (ValueError, TypeError):
                    logger.info("Timestamp inválido ignorado.")
                    continue
                if current_time - msg_ts > 120:
                    logger.info("⏳ Ignorando mensaje antiguo para evitar spam.")
                    continue

                msg_id = message.get("id")
                sender_from = message.get("from")
                if not msg_id or not sender_from:
                    logger.info("Mensaje sin id o remitente ignorado.")
                    continue

                if _already_seen(msg_id):
                    logger.info("Mensaje duplicado ignorado: %s", msg_id)
                    continue

                if unsupported_type:
                    background_tasks.add_task(
                        handle_unsupported_media,
                        phone_number_id,
                        sender_from,
                        unsupported_type,
                        msg_id,
                    )
                else:
                    background_tasks.add_task(
                        process_message,
                        phone_number_id,
                        sender_from,
                        text_body,
                        msg_id,
                        button_id,
                    )

    return {"status": "ok"}


async def handle_unsupported_media(
    phone_number_id: str,
    sender_phone: str,
    media_type: str,
    message_id: str | None = None,
):
    lock = _get_user_lock(phone_number_id, sender_phone)
    async with lock:
        try:
            async with AsyncSessionLocal() as db_session:
                tenant = await resolve_tenant(phone_number_id, db_session)
                if not tenant:
                    return

                label = _UNSUPPORTED_MEDIA_LABELS.get(media_type, "un archivo multimedia")
                session = await SessionManager(db_session).get_or_create(sender_phone, tenant.id)
                paused = is_human_mode_active(session)

                db_session.add(ChatMessage(
                    salon_id=tenant.id,
                    wa_id=sender_phone,
                    sender="client",
                    body=f"[El cliente envió {label}]",
                ))

                if paused:
                    await db_session.commit()
                    return

                reply = "Por ahora solo puedo leer mensajes de texto 🙏 ¿Me escribes lo que necesitas?"
                db_session.add(ChatMessage(
                    salon_id=tenant.id,
                    wa_id=sender_phone,
                    sender="bot",
                    body=reply,
                ))
                await db_session.commit()
                await WhatsAppClient(phone_number_id).send_text_message(sender_phone, reply)
        except Exception:
            logger.exception("❌ Error procesando multimedia (%s) de %s", media_type, sender_phone)


async def process_message(
    phone_number_id: str,
    sender_phone: str,
    text: str,
    message_id: str | None = None,
    button_id: str | None = None,
):
    logger.info("Mensaje recibido de %s: %s", sender_phone, text[:50])
    lock = _get_user_lock(phone_number_id, sender_phone)
    async with lock:
        try:
            async with AsyncSessionLocal() as db_session:
                tenant = await resolve_tenant(phone_number_id, db_session)
                if not tenant:
                    return

                wa_client = WhatsAppClient(phone_number_id)
                if message_id:
                    session_res = await db_session.execute(
                        select(SessionState).where(
                            SessionState.wa_id == sender_phone,
                            SessionState.salon_id == tenant.id,
                        )
                    )
                    existing_session = session_res.scalar_one_or_none()
                    paused = (
                        existing_session is not None
                        and is_human_mode_active(existing_session)
                        and not is_return_to_bot_command(text)
                    )
                    if not paused:
                        await wa_client.send_typing_indicator(message_id)

                orchestrator = Orchestrator(db_session)
                response_text = await orchestrator.handle_message(
                    phone_number=sender_phone,
                    message_text=text,
                    salon_id=tenant.id,
                    button_id=button_id,
                )

                if response_text:
                    tok = orchestrator.last_confirm_token or ""
                    if orchestrator.last_step == "CONFIRMING_APPOINTMENT":
                        await wa_client.send_reply_buttons(
                            sender_phone,
                            response_text,
                            [
                                (f"confirm_book:{tok}", "Sí, confirmar"),
                                (f"decline_book:{tok}", "No, cambiar"),
                            ],
                        )
                    elif orchestrator.last_step == "CONFIRMING_CANCELLATION":
                        await wa_client.send_reply_buttons(
                            sender_phone,
                            response_text,
                            [
                                (f"confirm_cancel:{tok}", "Sí, cancelar"),
                                (f"decline_cancel:{tok}", "No, mantener"),
                            ],
                        )
                    else:
                        await wa_client.send_text_message(sender_phone, response_text)
        except Exception:
            logger.exception("❌ Error procesando mensaje de %s", sender_phone)
