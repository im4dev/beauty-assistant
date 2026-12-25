from datetime import datetime
import json
import logging
import unicodedata
import uuid
import zoneinfo

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from appointments.cancel import AppointmentCanceller
from appointments.create import AppointmentCreator
from appointments.reschedule import AppointmentRescheduler
from appointments.waitlist import WaitlistManager
from core.llm import LLMService
from core.session import SessionManager, is_human_mode_active, is_return_to_bot_command
from db.models import (
    Appointment,
    AppointmentStatus,
    ChatMessage,
    Client,
    Salon,
    Service,
    Waitlist,
    WaitlistRequestType,
    WaitlistStatus,
)
from notifications.sender import NotificationSender
from services.availability import AvailabilityService, describe_business_hours, resolve_service

logger = logging.getLogger(__name__)

_HANDOFF_REPLY = (
    "Te paso con un asesor del salón 💛 En un momento te respondemos por aquí mismo. "
    "(Si quieres volver al asistente automático, escribe *volver al bot*)."
)

_CLEAR_FLOW_KEYS = (
    "service",
    "datetime_iso",
    "is_flexible",
    "action",
    "pending_token",
    "offered_slot",
    "waitlist_id",
    "move_up_appointment_id",
    "is_move_up",
    "offer_expires_at",
)

_NO_PENDING_CONFIRM_REPLY = (
    "No tienes ninguna acción pendiente por confirmar en este momento 😊 "
    "¿Quieres agendar, cambiar o consultar un horario?"
)

_STALE_BUTTON_REPLY = "Ese botón ya expiró 😊 ¿En qué te puedo ayudar?"


def _safe_load_context(raw: str | None) -> dict:
    try:
        data = json.loads(raw) if raw else {}
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _clear_flow_keys(ctx: dict) -> None:
    for key in _CLEAR_FLOW_KEYS:
        ctx.pop(key, None)


def _normalize_cat(cat: str | None) -> str:
    if not cat:
        return "Otros"
    n = "".join(ch for ch in unicodedata.normalize("NFD", cat) if unicodedata.category(ch) != "Mn")
    mapping = {
        "colorimetria": "Colorimetría",
        "barberia": "Barbería",
        "peluqueria": "Peluquería",
        "estetica": "Estética",
    }
    return mapping.get(n.lower(), n.title())


class Orchestrator:
    def __init__(self, db_session: AsyncSession):
        self.db = db_session
        self.session_manager = SessionManager(db_session)
        self.llm = LLMService()
        self.notification_sender = NotificationSender()
        self.last_step = None
        self.last_confirm_token = None

    async def handle_message(
        self,
        phone_number: str,
        message_text: str,
        salon_id: str,
        button_id: str | None = None,
    ):
        self.last_confirm_token = None
        intent = "UNKNOWN"
        entities = {}

        # 1. Recuperar sesión, cliente y salón (para timezone)
        session = await self.session_manager.get_or_create(phone_number, salon_id)
        step_at_start = session.current_step
        current_context = _safe_load_context(session.context_data)

        result = await self.db.execute(
            select(Client).where(Client.wa_id == phone_number, Client.salon_id == salon_id)
        )
        client = result.scalars().first()

        salon_res = await self.db.execute(select(Salon).where(Salon.id == salon_id))
        salon = salon_res.scalar_one_or_none()
        salon_tz_str = salon.timezone if salon and salon.timezone else "UTC"
        salon_tz = zoneinfo.ZoneInfo(salon_tz_str)
        business_hours_text = describe_business_hours(salon.business_hours if salon else None)

        now = datetime.now(salon_tz)
        if salon:
            overrides_text = await AvailabilityService.describe_upcoming_overrides(
                self.db, salon.id, now.date(), days=14
            )
            if overrides_text:
                business_hours_text += f". Excepciones próximas: {overrides_text}"

        # Persistir mensaje entrante del cliente para el mini-chat del panel
        self.db.add(ChatMessage(
            salon_id=salon_id,
            wa_id=phone_number,
            sender="client",
            body=message_text,
        ))

        # --- MODO ASESOR (pausa del bot) ---
        if session.human_mode:
            handled, reply = await self._handle_human_mode(
                session, phone_number, message_text, salon_id
            )
            if handled:
                return reply

        # --- VALIDACIÓN DE BOTÓN INTERACTIVO CADUCADO / FUERA DE CONTEXTO ---
        if button_id and not self._is_valid_button_tap(button_id, step_at_start, current_context):
            self.db.add(ChatMessage(
                salon_id=salon_id,
                wa_id=phone_number,
                sender="bot",
                body=_STALE_BUTTON_REPLY,
            ))
            await self.db.commit()
            self.last_step = "IDLE"
            return _STALE_BUTTON_REPLY

        # 2. FLUJO DE REGISTRO (Si no existe el cliente)
        if not client:
            client, early_reply, replayed_message = await self._handle_registration(
                session, salon, phone_number, message_text, salon_id, salon_tz_str, business_hours_text
            )
            if early_reply is not None or client is None:
                return early_reply
            if replayed_message:
                message_text = replayed_message
            current_context = _safe_load_context(session.context_data)

        # Buscar si existe una cita futura programada para este cliente
        appointment_res = await self.db.execute(
            select(Appointment)
            .where(
                Appointment.client_id == client.id,
                Appointment.salon_id == salon_id,
                Appointment.start_time >= now,
                Appointment.status == AppointmentStatus.SCHEDULED,
            )
            .order_by(Appointment.start_time)
        )
        active_appointment = appointment_res.scalars().first()
        if active_appointment:
            logger.debug(
                "Cita activa encontrada para %s: %s (%s)",
                phone_number, active_appointment.id, active_appointment.start_time,
            )
        else:
            logger.debug("No se encontró cita activa para %s", phone_number)

        # 3. PREPARAR CONTEXTO Y CATÁLOGO
        res = await self.db.execute(
            select(Service).where(Service.salon_id == salon_id, Service.is_active == True)
        )
        db_services = res.scalars().all()

        services_by_cat: dict[str, set[str]] = {}
        for s in db_services:
            cat = _normalize_cat(s.category)
            services_by_cat.setdefault(cat, set()).add(f"{s.name} ({s.duration_minutes} min): ${s.price}")

        catalogo_str = ""
        for cat in sorted(services_by_cat.keys()):
            items = sorted(services_by_cat[cat])
            catalogo_str += f"\n*{cat}*:\n- " + "\n- ".join(items) + "\n"

        history_list = current_context.get("last_messages", [])
        if not isinstance(history_list, list):
            history_list = []
        history_list.append({"role": "user", "content": message_text})
        if len(history_list) > 10:
            history_list = history_list[-10:]
        history_text = "\n".join(f"{m['role']}: {m['content']}" for m in history_list)

        # 4. ANÁLISIS DEL LLM
        current_entities = {
            "service": current_context.get("service"),
            "datetime_iso": current_context.get("datetime_iso"),
        }

        if active_appointment:
            fecha_cita = active_appointment.start_time.astimezone(salon_tz).strftime("%d/%m a las %H:%M")
            svc_label = active_appointment.service_name or "su servicio"
            history_text += (
                f"\nSYSTEM: El usuario ya tiene una cita agendada de '{svc_label}' para el {fecha_cita}. "
                f"Si responde solo con una hora o día (ej: 'a las 4', 'mejor mañana', '3pm'), trátalo como RESCHEDULE "
                f"de esta cita existente sin volver a pedir el servicio. "
                f"Si pide una cita adicional, otro servicio o para otra persona, usa BOOK_APPOINTMENT. "
                f"Si solo confirma o agradece el aviso (ej: 'ok', 'listo', 'gracias'), respóndele amablemente sin agendar otra cita. "
                f"Si quiere cancelar su cita, es un CANCEL_APPOINTMENT."
            )

        analysis = await self.llm.analyze_message(
            message_text=message_text,
            client_name=client.name,
            current_entities=current_entities,
            context_services=catalogo_str,
            history=history_text,
            current_step=session.current_step,
            salon_timezone=salon_tz_str,
            business_hours=business_hours_text,
        )

        # 5. Extraer intent y entidades
        intent = analysis.get("intent", "UNKNOWN")
        entities = analysis.get("entities") or {}
        response_message = analysis.get("response_message") or "Lo siento, hubo un pequeño problema técnico. ¿Me puedes repetir?"

        # --- MODO ASESOR (derivación solicitada por el cliente) ---
        if intent == "HUMAN_HANDOFF":
            return await self._trigger_handoff(
                session,
                salon,
                phone_number,
                salon_id,
                client.name or phone_number,
                message_text,
                current_context=current_context,
                history_list=history_list,
            )

        # --- RESOLUCIÓN CANÓNICA DE SERVICIO (tolerar mayúsculas/tildes/typos; rechazar combos o inexistentes) ---
        service_rejected = False
        if entities.get("service"):
            matched_svc = await resolve_service(self.db, salon_id, entities["service"])
            if matched_svc:
                entities["service"] = matched_svc.name
            else:
                raw_srv = entities["service"]
                entities["service"] = None
                service_rejected = True
                current_context["service"] = None
                current_context.pop("pending_token", None)
                if session.current_step == "CONFIRMING_APPOINTMENT":
                    await self.session_manager.update_step(session, "IDLE")
                history_text += (
                    f"\nSYSTEM: '{raw_srv}' no coincide con un único servicio activo del catálogo. "
                    f"Si pidió varios servicios a la vez, dile amablemente que agendamos uno a la vez y pregúntale con cuál prefiere empezar. "
                    f"Si no existe, muéstrale las opciones del catálogo para que elija un nombre válido."
                )

        # --- GUARDIA DE CONTRADICCIÓN ("sí pero mejor a las 5" durante CONFIRMING_APPOINTMENT) ---
        if intent == "CONFIRM" and session.current_step == "CONFIRMING_APPOINTMENT":
            new_dt = entities.get("datetime_iso")
            new_srv = entities.get("service")
            dt_changed = bool(new_dt and new_dt != current_context.get("datetime_iso"))
            srv_changed = bool(new_srv and new_srv != current_context.get("service"))
            if dt_changed or srv_changed or service_rejected:
                intent = "RESCHEDULE" if current_context.get("action") == "reschedule" else "BOOK_APPOINTMENT"

        # --- "cancelar" durante CONFIRMING_APPOINTMENT sin cita activa => abortar borrador ---
        if intent == "CANCEL_APPOINTMENT" and not active_appointment and step_at_start == "CONFIRMING_APPOINTMENT":
            intent = "DECLINE"

        # --- LÓGICA TWO-PASS PARA DISPONIBILIDAD (o re-análisis si el servicio no fue válido) ---
        intent, entities, response_message, clear_datetime = await self._check_availability_and_reanalyze(
            session=session,
            client=client,
            active_appointment=active_appointment,
            salon_id=salon_id,
            salon_tz=salon_tz,
            salon_tz_str=salon_tz_str,
            business_hours_text=business_hours_text,
            now=now,
            message_text=message_text,
            catalogo_str=catalogo_str,
            history_text=history_text,
            current_context=current_context,
            current_entities=current_entities,
            intent=intent,
            entities=entities,
            response_message=response_message,
            force_reanalysis=service_rejected,
        )

        # Si el 2.º pase devolvió un servicio distinto, volver a normalizarlo
        if entities.get("service"):
            matched_svc2 = await resolve_service(self.db, salon_id, entities["service"])
            entities["service"] = matched_svc2.name if matched_svc2 else None

        # 6. Actualizar Contexto con nuevas entidades encontradas
        if intent == "BOOK_APPOINTMENT":
            current_context["action"] = "book"
        elif intent == "RESCHEDULE":
            current_context["action"] = "reschedule"
            current_context["is_flexible"] = False

        if entities.get("service"):
            current_context["service"] = entities["service"]

        if entities.get("datetime_iso") and not clear_datetime:
            if (
                entities["datetime_iso"] == "ANY"
                and current_context.get("datetime_iso")
                and current_context["datetime_iso"] != "ANY"
            ):
                pass
            else:
                current_context["datetime_iso"] = entities["datetime_iso"]
                if entities["datetime_iso"] == "ANY":
                    current_context["is_flexible"] = True

        # Si es RESCHEDULE y no tenemos servicio en el contexto, lo tomamos de la cita activa
        if intent == "RESCHEDULE" and not current_context.get("service") and active_appointment and not service_rejected:
            current_context["service"] = active_appointment.service_name

        # Si la fecha fue limpiada o inválida mientras confirmábamos, volver a IDLE para no dejar botones colgados
        if clear_datetime and session.current_step == "CONFIRMING_APPOINTMENT":
            await self.session_manager.update_step(session, "IDLE")

        # Si el cliente cambia de tema desde una confirmación de cancelación o waitlist, limpiar el paso pendiente
        if session.current_step in ("CONFIRMING_CANCELLATION", "CONFIRMING_WAITLIST") and intent in (
            "BOOK_APPOINTMENT", "RESCHEDULE", "CHECK_AVAILABILITY"
        ):
            await self.session_manager.update_step(session, "IDLE")
            for k in (
                "pending_token", "offered_slot", "waitlist_id",
                "move_up_appointment_id", "is_move_up", "offer_expires_at",
            ):
                current_context.pop(k, None)

        # Si es BOOK_APPOINTMENT o RESCHEDULE y ya tenemos ambas cosas válidas (no "ANY"), pasamos a CONFIRMING
        if (
            intent in ("BOOK_APPOINTMENT", "RESCHEDULE")
            and current_context.get("service")
            and current_context.get("datetime_iso")
            and current_context.get("datetime_iso") != "ANY"
            and (not service_rejected or bool(entities.get("service")))
        ):
            current_context["pending_token"] = uuid.uuid4().hex[:8]
            await self.session_manager.update_step(session, "CONFIRMING_APPOINTMENT")

        # Si el intent es CANCEL_APPOINTMENT y tenemos cita activa, pasamos a CONFIRMING_CANCELLATION
        if intent == "CANCEL_APPOINTMENT" and active_appointment and step_at_start != "CONFIRMING_CANCELLATION":
            current_context["pending_token"] = uuid.uuid4().hex[:8]
            await self.session_manager.update_step(session, "CONFIRMING_CANCELLATION")
            fecha_cita = active_appointment.start_time.astimezone(salon_tz).strftime("%d/%m a las %H:%M")
            response_message = (
                f"¿Seguro que quieres cancelar tu cita de {active_appointment.service_name} "
                f"del {fecha_cita}? Responde *sí* para cancelarla o *no* para mantenerla."
            )

        # 7. Ejecutar acción de CONFIRM o DECLINE si aplica
        if intent == "DECLINE":
            logger.debug("Intent DECLINE detectado. Reseteando sesión a IDLE.")
            if session.current_step == "CONFIRMING_WAITLIST":
                try:
                    is_move_up = current_context.get("is_move_up")
                    move_up_id = current_context.get("move_up_appointment_id")

                    if is_move_up and move_up_id:
                        await self.db.execute(
                            update(Appointment)
                            .where(
                                Appointment.id == move_up_id,
                                Appointment.salon_id == salon_id,
                                Appointment.client_id == client.id,
                            )
                            .values(is_flexible=False)
                        )
                        logger.debug("Cliente rechazó adelanto. Cita %s marcada como NO flexible.", move_up_id)

                    waitlist_id = current_context.get("waitlist_id")
                    if waitlist_id:
                        await self.db.execute(
                            update(Waitlist)
                            .where(Waitlist.id == waitlist_id, Waitlist.salon_id == salon_id)
                            .values(
                                status=WaitlistStatus.REJECTED,
                                rejection_count=Waitlist.rejection_count + 1,
                            )
                        )
                except Exception as e:
                    logger.error("Error actualizando waitlist/adelanto en DECLINE: %s", e)
                    try:
                        await self.db.rollback()
                        await self.db.refresh(session)
                    except Exception:
                        pass

            await self.session_manager.update_step(session, "IDLE")
            _clear_flow_keys(current_context)

        if intent == "CONFIRM" or (
            intent == "CANCEL_APPOINTMENT" and step_at_start == "CONFIRMING_CANCELLATION"
        ):
            current_context, response_message = await self._handle_confirm(
                session=session,
                client=client,
                active_appointment=active_appointment,
                salon_id=salon_id,
                salon_tz=salon_tz,
                current_context=current_context,
                intent=intent,
                response_message=response_message,
            )

        # --- GUARDAR HISTORIAL ---
        await self._save_history(
            session=session,
            salon_id=salon_id,
            phone_number=phone_number,
            current_context=current_context,
            history_list=history_list,
            response_message=response_message,
            intent=intent,
        )
        return response_message

    @staticmethod
    def _is_valid_button_tap(button_id: str, step_at_start: str, current_context: dict) -> bool:
        if button_id in ("confirm_yes", "confirm_no"):
            return step_at_start == "CONFIRMING_WAITLIST"

        expected_step = None
        if button_id.startswith(("confirm_book:", "decline_book:")):
            expected_step = "CONFIRMING_APPOINTMENT"
        elif button_id.startswith(("confirm_cancel:", "decline_cancel:")):
            expected_step = "CONFIRMING_CANCELLATION"
        else:
            return True

        _, token = button_id.split(":", 1)
        expected_token = current_context.get("pending_token")
        return step_at_start == expected_step and bool(token) and token == expected_token

    async def _handle_human_mode(
        self, session, phone_number: str, message_text: str, salon_id: str
    ):
        if is_return_to_bot_command(message_text):
            session.human_mode = False
            session.human_mode_updated_at = None
            session.current_step = "IDLE"
            reply = "¡Listo! Ya volví a atenderte 😊 ¿En qué te puedo ayudar?"
            self.db.add(ChatMessage(
                salon_id=salon_id,
                wa_id=phone_number,
                sender="bot",
                body=reply,
            ))
            await self.db.commit()
            self.last_step = "IDLE"
            return True, reply
        if is_human_mode_active(session):
            # NO extender human_mode_updated_at con mensajes sin respuesta de la clienta
            await self.db.commit()
            self.last_step = "HUMAN_HANDOFF"
            return True, None
        # Expiró el timeout de inactividad: reactivar el bot automáticamente
        session.human_mode = False
        session.human_mode_updated_at = None
        session.current_step = "IDLE"
        return False, None

    async def _trigger_handoff(
        self,
        session,
        salon,
        phone_number: str,
        salon_id: str,
        client_label: str,
        message_text: str,
        current_context=None,
        history_list=None,
    ):
        session.human_mode = True
        session.human_mode_updated_at = datetime.utcnow()
        session.current_step = "IDLE"
        if salon and salon.owner_phone:
            try:
                await NotificationSender(salon).notify_owner_handoff(
                    salon.owner_phone, client_label, phone_number, message_text
                )
            except Exception as e:
                logger.error("Error alertando al asesor: %s", e)

        ctx = current_context if isinstance(current_context, dict) else _safe_load_context(session.context_data)
        _clear_flow_keys(ctx)
        if history_list is not None:
            history_list.append({"role": "assistant", "content": _HANDOFF_REPLY})
            ctx["last_messages"] = history_list[-10:]
        session.context_data = json.dumps(ctx)

        self.db.add(ChatMessage(
            salon_id=salon_id,
            wa_id=phone_number,
            sender="bot",
            body=_HANDOFF_REPLY,
        ))
        await self.db.commit()
        self.last_step = "HUMAN_HANDOFF"
        return _HANDOFF_REPLY

    async def _handle_registration(
        self,
        session,
        salon,
        phone_number: str,
        message_text: str,
        salon_id: str,
        salon_tz_str: str,
        business_hours_text: str,
    ):
        analysis = await self.llm.analyze_message(
            message_text=message_text,
            client_name="Nuevo Usuario",
            current_entities={},
            context_services="",
            history="",
            current_step="REGISTRATION",
            salon_timezone=salon_tz_str,
            business_hours=business_hours_text,
        )
        if analysis.get("intent") == "HUMAN_HANDOFF":
            reply = await self._trigger_handoff(
                session, salon, phone_number, salon_id, phone_number, message_text
            )
            return None, reply, None

        entities = analysis.get("entities") or {}
        extracted_name = entities.get("name")
        if extracted_name:
            # Evitar duplicados si otro mensaje concurrente ya creó el cliente
            existing_res = await self.db.execute(
                select(Client).where(Client.wa_id == phone_number, Client.salon_id == salon_id)
            )
            new_client = existing_res.scalars().first()
            if not new_client:
                new_client = Client(wa_id=phone_number, salon_id=salon_id, name=extracted_name)
                self.db.add(new_client)
                await self.db.commit()

            context = _safe_load_context(session.context_data)
            pending_msg = context.pop("pending_message", None)
            has_turn2_request = (
                bool(entities.get("service") or entities.get("datetime_iso"))
                or analysis.get("intent") not in ("GREETING", "CHITCHAT", "UNKNOWN")
            )
            if pending_msg:
                session.context_data = json.dumps(context)
                await self.db.commit()
                if has_turn2_request:
                    return new_client, None, f"{pending_msg}\n{message_text}"
                return new_client, None, pending_msg

            # Solo cortar si fue únicamente saludo sin pedido de cita ni servicio
            has_booking_info = bool(entities.get("service") or entities.get("datetime_iso"))
            if analysis.get("intent") == "GREETING" and not has_booking_info and analysis.get("response_message"):
                response_message = analysis["response_message"]
                lm = context.get("last_messages") if isinstance(context.get("last_messages"), list) else []
                lm.extend([
                    {"role": "user", "content": message_text},
                    {"role": "assistant", "content": response_message},
                ])
                context["last_messages"] = lm[-10:]
                session.context_data = json.dumps(context)
                self.db.add(ChatMessage(
                    salon_id=salon_id,
                    wa_id=phone_number,
                    sender="bot",
                    body=response_message,
                ))
                await self.db.commit()
                self.last_step = session.current_step
                return new_client, response_message, None

            return new_client, None, None

        # Guardar el mensaje original para no perder el pedido cuando diga su nombre
        ask_name = "¡Hola! ✨ Bienvenido. No te tengo en mis registros, ¿cómo te llamas?"
        context = _safe_load_context(session.context_data)
        prev_pending = context.get("pending_message")
        if not prev_pending:
            context["pending_message"] = message_text
        elif len(prev_pending) < 120 and message_text.lower() != prev_pending.lower():
            context["pending_message"] = f"{prev_pending}\n{message_text}"
        lm = context.get("last_messages") if isinstance(context.get("last_messages"), list) else []
        lm.extend([
            {"role": "user", "content": message_text},
            {"role": "assistant", "content": ask_name},
        ])
        context["last_messages"] = lm[-10:]
        session.context_data = json.dumps(context)
        self.db.add(ChatMessage(
            salon_id=salon_id,
            wa_id=phone_number,
            sender="bot",
            body=ask_name,
        ))
        await self.db.commit()
        self.last_step = session.current_step
        return None, ask_name, None

    async def _check_availability_and_reanalyze(
        self,
        session,
        client,
        active_appointment,
        salon_id: str,
        salon_tz,
        salon_tz_str: str,
        business_hours_text: str,
        now: datetime,
        message_text: str,
        catalogo_str: str,
        history_text: str,
        current_context: dict,
        current_entities: dict,
        intent: str,
        entities: dict,
        response_message: str,
        force_reanalysis: bool = False,
    ):
        dt_iso = (
            (entities.get("datetime_iso") or current_context.get("datetime_iso"))
            if intent in ("BOOK_APPOINTMENT", "RESCHEDULE", "CHECK_AVAILABILITY")
            else None
        )
        if force_reanalysis and not (entities.get("service") or current_context.get("service")):
            dt_iso = None
        needs_reanalysis = force_reanalysis
        suggested_iso = None
        clear_datetime = False
        reanalysis_fallback = None

        if dt_iso:
            # Calcular duración y service_id primero
            duration = 30
            srv_obj = None
            srv_name = entities.get("service") or current_context.get("service")
            if srv_name:
                srv_obj = await resolve_service(self.db, salon_id, srv_name)
                if srv_obj:
                    duration = srv_obj.duration_minutes or 30
            elif active_appointment and intent == "RESCHEDULE":
                duration = max(
                    1,
                    int(round((active_appointment.end_time - active_appointment.start_time).total_seconds() / 60)),
                )

            effective_service_id = (
                srv_obj.id
                if srv_obj
                else (active_appointment.service_id if active_appointment and intent == "RESCHEDULE" else None)
            )
            is_reschedule_ctx = intent == "RESCHEDULE" or current_context.get("action") == "reschedule"
            exclude_id = active_appointment.id if (active_appointment and is_reschedule_ctx) else None

            # --- LÓGICA DE AGENDAMIENTO AUTOMÁTICO (ANY) ---
            if dt_iso == "ANY":
                # Solo buscar hueco automático cuando ya conocemos el servicio (evita huecos de 30 min para Balayage)
                if srv_obj or (active_appointment and intent == "RESCHEDULE"):
                    found_slot = await AvailabilityService.find_next_slot(
                        self.db,
                        str(salon_id),
                        now,
                        duration,
                        exclude_appointment_id=exclude_id,
                        service_id=effective_service_id,
                    )

                    if found_slot:
                        entities["datetime_iso"] = found_slot.isoformat()
                        dt_iso = entities["datetime_iso"]
                        suggested_iso = dt_iso
                        current_context["is_flexible"] = True
                        fecha_sug = found_slot.astimezone(salon_tz).strftime("%d/%m a las %H:%M")
                        history_text += (
                            f"\nSYSTEM: El usuario pidió el más cercano. Sugerimos {fecha_sug}. "
                            f"Pregúntale si le va bien ese horario."
                        )
                        reanalysis_fallback = f"El horario más cercano disponible es el {fecha_sug}. ¿Te parece bien?"
                        needs_reanalysis = True
                    else:
                        history_text += (
                            "\nSYSTEM: No hay huecos disponibles en los próximos 7 días. "
                            "Infórmale que ya lo anotamos en la lista de espera para avisarle si se libera un espacio."
                        )
                        waitlist_manager = WaitlistManager(self.db)
                        srv_id = srv_obj.id if srv_obj else effective_service_id
                        await waitlist_manager.add_to_waitlist(
                            salon_id=salon_id,
                            client_id=str(client.id),
                            request_type=WaitlistRequestType.FLEXIBLE,
                            preferred_service_id=srv_id,
                        )
                        entities["datetime_iso"] = None
                        current_context["datetime_iso"] = None
                        current_context["is_flexible"] = False
                        clear_datetime = True
                        reanalysis_fallback = (
                            "Por ahora no tenemos espacios libres en los próximos 7 días, "
                            "pero te anoté en la lista de espera para avisarte apenas se libere un turno."
                        )
                        needs_reanalysis = True

            # --- LÓGICA NORMAL ---
            else:
                try:
                    start_dt = datetime.fromisoformat(dt_iso)
                except (ValueError, TypeError):
                    logger.warning("Fecha/hora inválida devuelta por LLM: %r", dt_iso)
                    entities["datetime_iso"] = None
                    current_context["datetime_iso"] = None
                    clear_datetime = True
                    history_text += (
                        f"\nSYSTEM: La fecha/hora '{dt_iso}' no es válida en el calendario. "
                        f"Pídele amablemente otra fecha u hora válida."
                    )
                    reanalysis_fallback = "Esa fecha no es válida en el calendario 😊 ¿Para qué día y hora te gustaría agendar?"
                    needs_reanalysis = True
                else:
                    if start_dt.tzinfo is None:
                        start_dt = start_dt.replace(tzinfo=salon_tz)
                    else:
                        start_dt = start_dt.astimezone(salon_tz)

                    is_date_only = start_dt.hour == 0 and start_dt.minute == 0 and start_dt.second == 0
                    if intent == "CHECK_AVAILABILITY" or is_date_only:
                        slots = await AvailabilityService.get_available_slots(
                            self.db,
                            str(salon_id),
                            start_dt.date(),
                            duration,
                            exclude_appointment_id=exclude_id,
                            service_id=effective_service_id,
                        )
                        slots_txt = ", ".join(slots) if slots else "Ninguno"
                        history_text += (
                            f"\nSYSTEM: El usuario {'indicó el día sin hora' if is_date_only else 'pregunta disponibilidad'} "
                            f"para {start_dt.date()}. Los horarios libres son: {slots_txt}. "
                            f"Muéstraselos y pídele que elija una hora."
                        )
                        if is_date_only or intent == "CHECK_AVAILABILITY":
                            entities["datetime_iso"] = None
                            current_context["datetime_iso"] = None
                            clear_datetime = True
                        reanalysis_fallback = (
                            f"Para el {start_dt.strftime('%d/%m')} tengo estos horarios libres: {slots_txt}. ¿Cuál prefieres?"
                            if slots
                            else f"No tengo horarios disponibles el {start_dt.strftime('%d/%m')}. ¿Probamos otro día?"
                        )
                        needs_reanalysis = True
                    else:
                        is_ok, msg = await AvailabilityService.check_availability(
                            self.db,
                            str(salon_id),
                            start_dt,
                            duration,
                            exclude_appointment_id=exclude_id,
                            service_id=effective_service_id,
                        )

                        if not is_ok:
                            slots = await AvailabilityService.get_available_slots(
                                self.db,
                                str(salon_id),
                                start_dt.date(),
                                duration,
                                exclude_appointment_id=exclude_id,
                                service_id=effective_service_id,
                            )
                            slots_txt = ", ".join(slots) if slots else "Ninguno"
                            history_text += (
                                f"\nSYSTEM: La hora solicitada ({start_dt.strftime('%H:%M')}) no es válida o ya está ocupada: {msg}. "
                                f"Los horarios libres para ese día son: {slots_txt}. "
                                f"Pídele que elija uno de esos horarios."
                            )
                            entities["datetime_iso"] = None
                            current_context["datetime_iso"] = None
                            clear_datetime = True
                            reanalysis_fallback = (
                                f"Ese horario no está disponible ({msg}). Libres para ese día: {slots_txt}."
                                if slots
                                else f"Ese horario no está disponible ({msg}) y no quedan más turnos ese día."
                            )
                            needs_reanalysis = True

        if needs_reanalysis:
            analysis = await self.llm.analyze_message(
                message_text=message_text,
                client_name=client.name,
                current_entities=current_entities,
                context_services=catalogo_str,
                history=history_text,
                current_step=session.current_step,
                salon_timezone=salon_tz_str,
                business_hours=business_hours_text,
            )
            if analysis.get("_error"):
                response_message = reanalysis_fallback or analysis.get("response_message") or response_message
                if suggested_iso:
                    entities = dict(entities)
                    entities["datetime_iso"] = suggested_iso
                else:
                    intent = "UNKNOWN"
                    entities = {}
            else:
                intent = analysis.get("intent", intent)
                new_entities = analysis.get("entities")
                if isinstance(new_entities, dict):
                    merged = dict(entities)
                    for k, v in new_entities.items():
                        if v is not None:
                            merged[k] = v
                    entities = merged
                response_message = analysis.get("response_message") or reanalysis_fallback or response_message

            if clear_datetime:
                entities["datetime_iso"] = None
                current_context["datetime_iso"] = None
            elif suggested_iso and entities.get("datetime_iso") in (None, "ANY"):
                entities["datetime_iso"] = suggested_iso

        return intent, entities, response_message, clear_datetime

    async def _handle_confirm(
        self,
        session,
        client,
        active_appointment,
        salon_id: str,
        salon_tz,
        current_context: dict,
        intent: str,
        response_message: str,
    ):
        logger.debug("Ejecutando confirmación. Intent: %s, Step actual: %s", intent, session.current_step)

        if session.current_step == "CONFIRMING_WAITLIST":
            return await self._handle_waitlist_confirm(
                session, client, salon_id, salon_tz, current_context
            )

        if session.current_step == "CONFIRMING_CANCELLATION":
            return await self._handle_cancellation_confirm(
                session, active_appointment, salon_tz, current_context
            )

        if session.current_step == "CONFIRMING_APPOINTMENT":
            return await self._handle_booking_or_reschedule_confirm(
                session, client, active_appointment, salon_id, salon_tz, current_context
            )

        # En IDLE/START nunca devolver una falsa confirmación generada por el LLM
        return current_context, _NO_PENDING_CONFIRM_REPLY

    async def _handle_waitlist_confirm(
        self,
        session,
        client,
        salon_id: str,
        salon_tz,
        current_context: dict,
    ):
        expires_raw = current_context.get("offer_expires_at")
        if expires_raw:
            try:
                if datetime.utcnow() > datetime.fromisoformat(expires_raw):
                    _clear_flow_keys(current_context)
                    await self.session_manager.update_step(session, "IDLE")
                    return current_context, "Esa oferta de horario ya expiró 😊 Si quieres buscar otro turno, dime qué servicio y día prefieres."
            except (ValueError, TypeError):
                pass

        offered_slot = current_context.get("offered_slot")
        service_name = current_context.get("service")
        waitlist_id = current_context.get("waitlist_id")

        if not (offered_slot and service_name):
            _clear_flow_keys(current_context)
            await self.session_manager.update_step(session, "IDLE")
            return current_context, _NO_PENDING_CONFIRM_REPLY

        try:
            start_dt = datetime.fromisoformat(offered_slot)
            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=salon_tz)

            move_up_id = current_context.get("move_up_appointment_id")
            if move_up_id:
                appt_res = await self.db.execute(
                    select(Appointment).where(
                        Appointment.id == move_up_id,
                        Appointment.salon_id == salon_id,
                        Appointment.client_id == client.id,
                    )
                )
                old_appt = appt_res.scalars().first()
                if old_appt:
                    success, msg = await AppointmentRescheduler.reschedule_appointment(
                        self.db, old_appt, start_dt, service_name, is_flexible=False
                    )
                else:
                    success, msg = False, "No se encontró la cita original para adelantar."
            else:
                success, msg, _ = await AppointmentCreator.create_appointment(
                    self.db,
                    salon_id=salon_id,
                    client_id=str(client.id),
                    service_name=service_name,
                    start_time=start_dt,
                    stylist_id=current_context.get("stylist_id"),
                    is_flexible=True,
                )

            if success:
                if waitlist_id:
                    wl_row = await self.db.get(Waitlist, waitlist_id)
                    if wl_row:
                        await self.db.delete(wl_row)

                _clear_flow_keys(current_context)
                await self.session_manager.update_step(session, "IDLE")
                response_message = self.notification_sender.appointment_confirmed_text(
                    service_name,
                    start_dt.astimezone(salon_tz).strftime("%d/%m a las %H:%M"),
                )
            else:
                if waitlist_id:
                    await self.db.execute(
                        update(Waitlist)
                        .where(Waitlist.id == waitlist_id, Waitlist.salon_id == salon_id)
                        .values(status=WaitlistStatus.WAITING)
                    )
                _clear_flow_keys(current_context)
                await self.session_manager.update_step(session, "IDLE")
                response_message = f"Lo siento, parece que ese horario ya no está disponible: {msg}"
        except Exception as e:
            logger.error("Error al agendar desde waitlist: %s", e)
            await self.db.rollback()
            try:
                await self.db.refresh(session)
            except Exception:
                pass
            _clear_flow_keys(current_context)
            session.current_step = "IDLE"
            response_message = "Hubo un problema técnico al confirmar tu cita de lista de espera."

        return current_context, response_message

    async def _handle_cancellation_confirm(
        self, session, active_appointment, salon_tz, current_context: dict
    ):
        if not active_appointment:
            _clear_flow_keys(current_context)
            await self.session_manager.update_step(session, "IDLE")
            return current_context, "No encontré una cita activa para cancelar."

        try:
            cancelled_time_str = active_appointment.start_time.astimezone(salon_tz).strftime("%d/%m a las %H:%M")
            logger.debug("Cancelando cita ID: %s", active_appointment.id)
            success, msg = await AppointmentCanceller.cancel_appointment(
                self.db, active_appointment, trigger_waitlist=True
            )
            _clear_flow_keys(current_context)
            await self.session_manager.update_step(session, "IDLE")
            if success:
                response_message = self.notification_sender.appointment_cancelled_text(cancelled_time_str)
                logger.debug("Cita cancelada con éxito.")
            else:
                response_message = f"Hubo un problema al cancelar: {msg}"
        except Exception as e:
            logger.error("Error al cancelar cita: %s", e)
            await self.db.rollback()
            try:
                await self.db.refresh(session)
            except Exception:
                pass
            _clear_flow_keys(current_context)
            session.current_step = "IDLE"
            response_message = "Hubo un problema técnico al intentar cancelar tu cita. ¿Podrías intentarlo de nuevo?"

        return current_context, response_message

    async def _handle_booking_or_reschedule_confirm(
        self,
        session,
        client,
        active_appointment,
        salon_id: str,
        salon_tz,
        current_context: dict,
    ):
        service_name = current_context.get("service") or (
            active_appointment.service_name if active_appointment and current_context.get("action") == "reschedule" else None
        )
        dt_iso = current_context.get("datetime_iso")

        if not (service_name and dt_iso):
            _clear_flow_keys(current_context)
            await self.session_manager.update_step(session, "IDLE")
            return current_context, _NO_PENDING_CONFIRM_REPLY

        try:
            start_dt = datetime.fromisoformat(dt_iso)
            if start_dt.tzinfo is None:
                start_dt = start_dt.replace(tzinfo=salon_tz)

            should_reschedule = bool(active_appointment and current_context.get("action") == "reschedule")
            if should_reschedule:
                logger.debug("Intentando reprogramar cita %s a %s", active_appointment.id, start_dt)
                success, msg = await AppointmentRescheduler.reschedule_appointment(
                    self.db,
                    active_appointment,
                    start_dt,
                    service_name,
                    is_flexible=current_context.get("is_flexible", False),
                )
                if success:
                    _clear_flow_keys(current_context)
                    await self.session_manager.update_step(session, "IDLE")
                    response_message = self.notification_sender.appointment_confirmed_text(
                        service_name,
                        start_dt.astimezone(salon_tz).strftime("%d/%m a las %H:%M"),
                        title="🔄 ¡Cita reprogramada!",
                    )
                else:
                    current_context["datetime_iso"] = None
                    current_context.pop("pending_token", None)
                    await self.session_manager.update_step(session, "IDLE")
                    response_message = msg
            else:
                logger.debug("Intentando crear nueva cita para %s a las %s", service_name, start_dt)
                success, msg, _ = await AppointmentCreator.create_appointment(
                    self.db,
                    salon_id=salon_id,
                    client_id=str(client.id),
                    service_name=service_name,
                    start_time=start_dt,
                    is_flexible=current_context.get("is_flexible", False),
                )
                if success:
                    _clear_flow_keys(current_context)
                    await self.session_manager.update_step(session, "IDLE")
                    response_message = self.notification_sender.appointment_confirmed_text(
                        service_name,
                        start_dt.astimezone(salon_tz).strftime("%d/%m a las %H:%M"),
                    )
                else:
                    current_context["datetime_iso"] = None
                    current_context.pop("pending_token", None)
                    await self.session_manager.update_step(session, "IDLE")
                    response_message = msg
        except Exception as e:
            logger.error("Error al crear/actualizar cita: %s", e)
            await self.db.rollback()
            try:
                await self.db.refresh(session)
            except Exception:
                pass
            current_context["datetime_iso"] = None
            current_context.pop("pending_token", None)
            session.current_step = "IDLE"
            response_message = "Hubo un problema técnico al guardar tu cita. ¿Podrías intentarlo de nuevo?"

        return current_context, response_message

    async def _save_history(
        self,
        session,
        salon_id: str,
        phone_number: str,
        current_context: dict,
        history_list: list,
        response_message: str,
        intent: str,
    ):
        history_list.append({"role": "assistant", "content": response_message})
        current_context["last_messages"] = history_list[-10:]

        session.context_data = json.dumps(current_context)
        if response_message:
            self.db.add(ChatMessage(
                salon_id=salon_id,
                wa_id=phone_number,
                sender="bot",
                body=response_message,
            ))
        await self.db.commit()

        step = session.current_step
        if step == "CONFIRMING_APPOINTMENT" and (
            intent in ("ASK_SERVICES", "CHITCHAT", "GREETING", "UNKNOWN", "CANCEL_APPOINTMENT")
            or not current_context.get("datetime_iso")
        ):
            self.last_step = "IDLE"
        elif step == "CONFIRMING_CANCELLATION" and intent != "CANCEL_APPOINTMENT":
            self.last_step = "IDLE"
        else:
            self.last_step = step

        if self.last_step in ("CONFIRMING_APPOINTMENT", "CONFIRMING_CANCELLATION"):
            self.last_confirm_token = current_context.get("pending_token")
        else:
            self.last_confirm_token = None
