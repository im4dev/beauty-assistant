from fastapi import APIRouter, Request, HTTPException, Query, BackgroundTasks
from fastapi.responses import PlainTextResponse
from sqlalchemy import select
from core.orchestrator import Orchestrator
from core.session import is_human_mode_active, is_return_to_bot_command
from db.models import SessionState
from webhooks.verify import verify_signature
from tenants.resolver import resolve_tenant
from services.whatsapp_client import WhatsAppClient
from db.connection import AsyncSessionLocal
import hmac
import time
import logging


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


def _already_seen(message_id: str) -> bool:
    now = time.time()
    for mid, ts in list(_seen_message_ids.items()):
        if now - ts > _SEEN_TTL_SECONDS:
            del _seen_message_ids[mid]
    if message_id in _seen_message_ids:
        return True
    _seen_message_ids[message_id] = now
    return False


@router.post("")
async def receive_message(request: Request, background_tasks: BackgroundTasks):
    """
    Meta envía aquí todos los mensajes entrantes.
    Estructura típica del body:
    {
      "object": "whatsapp_business_account",
      "entry": [{
        "changes": [{
          "value": {
            "metadata": { "phone_number_id": "..." },
            "messages": [{ "from": "593...", "text": { "body": "Hola" } }]
          }
        }]
      }]
    }

    Respondemos 200 de inmediato y procesamos en segundo plano: si tardamos
    (el LLM puede tardar varios segundos), Meta reenvía el mismo mensaje.
    """
    # 1. Validar firma de Meta (seguridad)
    body_bytes = await request.body()
    signature = request.headers.get("X-Hub-Signature-256", "")
    if not verify_signature(body_bytes, signature):
        raise HTTPException(status_code=401, detail="Firma inválida")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="JSON inválido")

    # 2. Ignorar si no es un mensaje de WhatsApp
    if payload.get("object") != "whatsapp_business_account":
        return {"status": "ignored"}

    # 3. Extraer mensajes del payload
    current_time = int(time.time())
    for entry in payload.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            messages = value.get("messages", [])
            phone_number_id = value.get("metadata", {}).get("phone_number_id")

            for message in messages:
                msg_type = message.get("type")
                text_body = None

                if msg_type == "text":
                    text_body = message.get("text", {}).get("body", "")
                elif msg_type == "interactive":
                    interactive = message.get("interactive", {})
                    if interactive.get("type") == "button_reply":
                        btn = interactive.get("button_reply", {})
                        btn_id = btn.get("id", "")
                        btn_title = btn.get("title", "")
                        if btn_id == "confirm_yes":
                            text_body = "Sí, confirmo"
                        elif btn_id == "confirm_no":
                            text_body = "No"
                        else:
                            text_body = btn_title

                if not text_body:
                    logger.info(f"Tipo de mensaje ignorado: {msg_type}")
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
                    logger.info(f"Mensaje duplicado ignorado: {msg_id}")
                    continue

                background_tasks.add_task(
                    process_message,
                    phone_number_id,
                    sender_from,
                    text_body,
                    msg_id,
                )

    return {"status": "ok"}


async def process_message(
    phone_number_id: str,
    sender_phone: str,
    text: str,
    message_id: str | None = None,
):
    logger.info(f"Mensaje recibido de {sender_phone}: {text[:50]}")
    try:
        async with AsyncSessionLocal() as db_session:
            # 4. Resolver a qué salón pertenece este número destino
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

            # 5. Pasar al orquestador para procesar
            orchestrator = Orchestrator(db_session)
            response_text = await orchestrator.handle_message(
                phone_number=sender_phone,
                message_text=text,
                salon_id=tenant.id,
            )

            # 6. Responder desde el mismo número del salón que recibió el mensaje 🚀
            if response_text:
                if orchestrator.last_step == "CONFIRMING_APPOINTMENT":
                    await wa_client.send_reply_buttons(
                        sender_phone,
                        response_text,
                        [("confirm_yes", "Sí, confirmar"), ("confirm_no", "No, cambiar")],
                    )
                elif orchestrator.last_step == "CONFIRMING_CANCELLATION":
                    await wa_client.send_reply_buttons(
                        sender_phone,
                        response_text,
                        [("confirm_yes", "Sí, cancelar"), ("confirm_no", "No, mantener")],
                    )
                else:
                    await wa_client.send_text_message(sender_phone, response_text)
    except Exception:
        logger.exception(f"❌ Error procesando mensaje de {sender_phone}")
