from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update
from core.session import SessionManager, is_human_mode_active, is_return_to_bot_command
from core.llm import LLMService
from datetime import datetime, timedelta
from services.availability import AvailabilityService, describe_business_hours
from appointments.create import AppointmentCreator
from appointments.reschedule import AppointmentRescheduler
from appointments.cancel import AppointmentCanceller
from appointments.waitlist import WaitlistManager
from notifications.sender import NotificationSender
import json

from db.models import (
    Appointment,
    AppointmentStatus,
    ChatMessage,
    Client,
    Service,
    Stylist,
    Salon,
    Waitlist,
    WaitlistRequestType,
    WaitlistStatus,
)
import zoneinfo

class Orchestrator:
    def __init__(self, db_session: AsyncSession):
        self.db = db_session
        self.session_manager = SessionManager(db_session)
        self.llm = LLMService()
        self.notification_sender = NotificationSender()
        self.last_step = None

    async def handle_message(self, phone_number: str, message_text: str, salon_id: str):
        intent = "UNKNOWN"
        entities = {}
        # 1. Recuperar sesión, cliente y salón (para timezone)
        
        session = await self.session_manager.get_or_create(phone_number, salon_id)
        # Paso en el que estaba la conversación ANTES de este mensaje (el de la
        # sesión puede cambiar durante el procesamiento)
        step_at_start = session.current_step
        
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
                return reply
            if is_human_mode_active(session):
                session.human_mode_updated_at = datetime.utcnow()
                await self.db.commit()
                self.last_step = "HUMAN_HANDOFF"
                return None
            # Expiró el timeout de inactividad: reactivar el bot automáticamente
            session.human_mode = False
            session.human_mode_updated_at = None
            session.current_step = "IDLE"

        # 2. FLUJO DE REGISTRO (Si no existe el cliente)
        if not client:
            # Usamos el LLM para ver si el usuario se está presentando
            analysis = await self.llm.analyze_message(
                message_text=message_text,
                client_name="Nuevo Usuario",
                current_entities={},
                context_services="",
                history="",
                current_step="REGISTRATION",
                salon_timezone=salon_tz_str,
                business_hours=business_hours_text
            )
            if analysis.get("intent") == "HUMAN_HANDOFF":
                session.human_mode = True
                session.human_mode_updated_at = datetime.utcnow()
                session.current_step = "IDLE"
                handoff_reply = (
                    "Te paso con un asesor del salón 💛 En un momento te respondemos por aquí mismo. "
                    "(Si quieres volver al asistente automático, escribe *volver al bot*)."
                )
                if salon and salon.owner_phone:
                    try:
                        await NotificationSender(salon).notify_owner_handoff(
                            salon.owner_phone, phone_number, phone_number, message_text
                        )
                    except Exception as e:
                        print(f"❌ Error alertando al asesor: {e}")
                self.db.add(ChatMessage(
                    salon_id=salon_id,
                    wa_id=phone_number,
                    sender="bot",
                    body=handoff_reply,
                ))
                await self.db.commit()
                self.last_step = "HUMAN_HANDOFF"
                return handoff_reply

            extracted_name = analysis.get("entities", {}).get("name")
            
            if extracted_name:
                # Si la IA logró extraer un nombre propio
                new_client = Client(wa_id=phone_number, salon_id=salon_id, name=extracted_name)
                self.db.add(new_client)
                await self.db.commit()
                # Refrescamos para tener el objeto client disponible para el resto del flujo
                client = new_client

                # Si solo se presentó, la respuesta del análisis de registro basta:
                # evitamos una segunda llamada al LLM
                if analysis.get("intent") == "GREETING" and analysis.get("response_message"):
                    response_message = analysis["response_message"]
                    context = json.loads(session.context_data) if session.context_data else {}
                    context["last_messages"] = (context.get("last_messages", []) + [
                        {"role": "user", "content": message_text},
                        {"role": "assistant", "content": response_message},
                    ])[-10:]
                    session.context_data = json.dumps(context)
                    self.db.add(ChatMessage(
                        salon_id=salon_id,
                        wa_id=phone_number,
                        sender="bot",
                        body=response_message,
                    ))
                    await self.db.commit()
                    self.last_step = session.current_step
                    return response_message
            else:
                # Si no se pudo extraer un nombre, preguntamos amablemente
                ask_name = "¡Hola! ✨ Bienvenido. No te tengo en mis registros, ¿cómo te llamas?"
                self.db.add(ChatMessage(
                    salon_id=salon_id,
                    wa_id=phone_number,
                    sender="bot",
                    body=ask_name,
                ))
                await self.db.commit()
                self.last_step = session.current_step
                return ask_name


        # --- NEW: SEARCH ACTIVE APPOINTMENT ---
        # Buscamos si existe una cita para este cliente que sea hoy o en el futuro
        appointment_res = await self.db.execute(
            select(Appointment)
            .where( 
                Appointment.client_id == client.id,
                Appointment.start_time >= now, 
                Appointment.status == AppointmentStatus.SCHEDULED
            )
            .order_by(Appointment.start_time)
        )
        active_appointment = appointment_res.scalars().first()
        if active_appointment:
            print(f"DEBUG: Cita activa encontrada para {phone_number}: {active_appointment.id} ({active_appointment.start_time})")
        else:
            print(f"DEBUG: No se encontró cita activa para {phone_number}")
        # ---------------------------------

        # 3. PREPARAR CONTEXTO Y CATÁLOGO
        # Cargamos lo que el bot ya sabía de mensajes anteriores
        current_context = json.loads(session.context_data) if session.context_data else {}
        
        # Preparamos catálogo y historial para el LLM
        res = await self.db.execute(select(Service).where(Service.salon_id == salon_id, Service.is_active == True))
        db_services = res.scalars().all()
        
        # Agrupamos por categoría con normalización para evitar duplicados por tildes/mayúsculas
        services_by_cat = {}
        import unicodedata
        def normalize_cat(c):
            if not c: return "Otros"
            # Quitar tildes y normalizar para comparar
            n = ''.join(ch for ch in unicodedata.normalize('NFD', c) if unicodedata.category(ch) != 'Mn')
            mapping = {"colorimetria": "Colorimetría", "barberia": "Barbería", "peluqueria": "Peluquería", "estetica": "Estética"}
            return mapping.get(n.lower(), n.title())

        for s in db_services:
            cat = normalize_cat(s.category)
            if cat not in services_by_cat:
                services_by_cat[cat] = set() # Usar set para evitar servicios idénticos en la misma categoría
            services_by_cat[cat].add(f"{s.name} ({s.duration_minutes} min): ${s.price}")
        
        catalogo_str = ""
        for cat in sorted(services_by_cat.keys()):
            items = sorted(list(services_by_cat[cat]))
            catalogo_str += f"\n*{cat}*:\n- " + "\n- ".join(items) + "\n"
        
        history_list = current_context.get("last_messages", [])
        history_list.append({"role": "user", "content": message_text})
        if len(history_list) > 10:
            history_list = history_list[-10:]
            
        history_text = "\n".join([f"{m['role']}: {m['content']}" for m in history_list])

        # 4. ANÁLISIS DEL LLM
        current_entities = {
            "service": current_context.get("service"),
            "datetime_iso": current_context.get("datetime_iso")
        }

        if active_appointment:
            fecha_cita = active_appointment.start_time.astimezone(salon_tz).strftime('%d/%m a las %H:%M')
            svc_label = active_appointment.service_name or "su servicio"
            history_text += (
                f"\nSYSTEM: El usuario ya tiene una cita agendada de '{svc_label}' para el {fecha_cita}. "
                f"Si responde solo con una hora o día (ej: 'a las 4', 'mejor mañana', '3pm'), trátalo como RESCHEDULE "
                f"de esta cita existente sin volver a pedir el servicio. "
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
            business_hours=business_hours_text
        )

        # 5. Extraer intent y entidades
        intent = analysis.get("intent", "UNKNOWN")
        entities = analysis.get("entities", {})
        response_message = analysis.get("response_message", "Lo siento, hubo un pequeño problema técnico. ¿Me puedes repetir?")

        # --- MODO ASESOR (derivación solicitada por el cliente) ---
        if intent == "HUMAN_HANDOFF":
            session.human_mode = True
            session.human_mode_updated_at = datetime.utcnow()
            session.current_step = "IDLE"
            response_message = (
                "Te paso con un asesor del salón 💛 En un momento te respondemos por aquí mismo. "
                "(Si quieres volver al asistente automático, escribe *volver al bot*)."
            )
            if salon and salon.owner_phone:
                try:
                    await NotificationSender(salon).notify_owner_handoff(
                        salon.owner_phone,
                        client.name or phone_number,
                        phone_number,
                        message_text,
                    )
                except Exception as e:
                    print(f"❌ Error alertando al asesor: {e}")

            history_list.append({"role": "assistant", "content": response_message})
            current_context["last_messages"] = history_list[-10:]
            session.context_data = json.dumps(current_context)
            self.db.add(ChatMessage(
                salon_id=salon_id,
                wa_id=phone_number,
                sender="bot",
                body=response_message,
            ))
            await self.db.commit()
            self.last_step = "HUMAN_HANDOFF"
            return response_message

        # --- LÓGICA TWO-PASS PARA DISPONIBILIDAD ---
        dt_iso = (
            (entities.get("datetime_iso") or current_context.get("datetime_iso"))
            if intent in ("BOOK_APPOINTMENT", "RESCHEDULE", "CHECK_AVAILABILITY")
            else None
        )
        needs_reanalysis = False
        suggested_iso = None  # horario que sugerimos al pedir "el más cercano"

        if dt_iso:
            try:
                # 1. Calcular duración y service_id primero para usarlos en ANY o en específico
                duration = 30
                srv_obj = None
                if current_context.get("service") or entities.get("service"):
                    srv_name = entities.get("service") or current_context.get("service")
                    srv_res = await self.db.execute(
                        select(Service).where(
                            Service.name == srv_name,
                            Service.salon_id == salon_id,
                            Service.is_active == True,
                        )
                    )
                    srv_obj = srv_res.scalars().first()
                    if srv_obj:
                        duration = srv_obj.duration_minutes or 30
                elif active_appointment:
                    # Respuesta corta tras mover/desplazar cita (ej: "a las 4"): usar duración real de la cita activa
                    duration = max(1, int(round((active_appointment.end_time - active_appointment.start_time).total_seconds() / 60)))

                effective_service_id = (
                    srv_obj.id
                    if srv_obj
                    else (active_appointment.service_id if active_appointment and intent == "RESCHEDULE" else None)
                )
                exclude_id = active_appointment.id if active_appointment else None

                # --- LÓGICA DE AGENDAMIENTO AUTOMÁTICO (ANY) ---
                if dt_iso == "ANY":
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
                        fecha_sug = found_slot.astimezone(salon_tz).strftime('%d/%m a las %H:%M')
                        history_text += f"\nSYSTEM: El usuario pidió el más cercano. Sugerimos {fecha_sug}. Pregúntale si le va bien ese horario."
                        needs_reanalysis = True
                    else:
                        history_text += "\nSYSTEM: No hay huecos disponibles en los próximos 7 días. Infórmale al usuario y dile que lo pondrás en lista de espera si lo desea."
                        waitlist_manager = WaitlistManager(self.db)
                        srv_id = srv_obj.id if srv_obj else effective_service_id
                        await waitlist_manager.add_to_waitlist(
                            salon_id=salon_id,
                            client_id=str(client.id),
                            request_type=WaitlistRequestType.FLEXIBLE,
                            preferred_service_id=srv_id
                        )
                        entities["datetime_iso"] = None
                        current_context["datetime_iso"] = None
                        current_context["is_flexible"] = False
                        needs_reanalysis = True

                # --- LÓGICA NORMAL ---
                else:
                    start_dt = datetime.fromisoformat(dt_iso)
                    if start_dt.tzinfo is None:
                        start_dt = start_dt.replace(tzinfo=salon_tz)
                    else:
                        start_dt = start_dt.astimezone(salon_tz)

                    is_date_only = (start_dt.hour == 0 and start_dt.minute == 0 and start_dt.second == 0)
                    if intent == "CHECK_AVAILABILITY" or is_date_only:
                        slots = await AvailabilityService.get_available_slots(
                            self.db,
                            str(salon_id),
                            start_dt.date(),
                            duration,
                            exclude_appointment_id=exclude_id,
                            service_id=effective_service_id,
                        )
                        history_text += (
                            f"\nSYSTEM: El usuario {'indicó el día sin hora' if is_date_only else 'pregunta disponibilidad'} "
                            f"para {start_dt.date()}. Los horarios libres son: {', '.join(slots) if slots else 'Ninguno'}. "
                            f"Muéstraselos y pídele que elija una hora."
                        )
                        if is_date_only:
                            entities["datetime_iso"] = None
                            current_context["datetime_iso"] = None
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
                            history_text += f"\nSYSTEM: La hora solicitada ({start_dt.strftime('%H:%M')}) no es válida o ya está ocupada: {msg}. Los horarios libres para ese día son: {', '.join(slots) if slots else 'Ninguno'}. Pídele que elija uno de esos horarios."
                            entities["datetime_iso"] = None
                            current_context["datetime_iso"] = None
                            needs_reanalysis = True

            except Exception as e:
                print(f"Error parseando fecha para availability: {e}")
                
        if needs_reanalysis:
            analysis = await self.llm.analyze_message(
                message_text=message_text,
                client_name=client.name,
                current_entities=current_entities,
                context_services=catalogo_str,
                history=history_text,
                current_step=session.current_step,
                salon_timezone=salon_tz_str,
                business_hours=business_hours_text
            )
            intent = analysis.get("intent", intent)
            entities = analysis.get("entities", entities)
            response_message = analysis.get("response_message", response_message)
            # El segundo análisis no conoce el horario sugerido: si no trae uno
            # concreto, conservamos la sugerencia para que el "sí" la agende
            if suggested_iso and entities.get("datetime_iso") in (None, "ANY"):
                entities["datetime_iso"] = suggested_iso
        # -------------------------------------------

        # 6. Actualizar Contexto con nuevas entidades encontradas
        if entities.get("service"):
            current_context["service"] = entities["service"]
        
        if entities.get("datetime_iso"):
            if entities["datetime_iso"] == "ANY" and current_context.get("datetime_iso") and current_context["datetime_iso"] != "ANY":
                pass 
            else:
                current_context["datetime_iso"] = entities["datetime_iso"]
                # Si es ANY, marcamos la sesión como flexible
                if entities["datetime_iso"] == "ANY":
                    current_context["is_flexible"] = True


        # Si es RESCHEDULE y no tenemos servicio en el contexto, lo tomamos de la cita activa
        if intent == "RESCHEDULE" and not current_context.get("service") and active_appointment:
            current_context["service"] = active_appointment.service_name

        # Si el intent es RESCHEDULE, apagamos la flexibilidad automática (fue un cambio manual)
        if intent == "RESCHEDULE":
            current_context["is_flexible"] = False

        # Si el intent es BOOK_APPOINTMENT o RESCHEDULE y ya tenemos ambas cosas, pasamos a CONFIRMING
        if intent in ["BOOK_APPOINTMENT", "RESCHEDULE"] and current_context.get("service") and current_context.get("datetime_iso"):
            await self.session_manager.update_step(session, "CONFIRMING_APPOINTMENT")
        
        # Si el intent es CANCEL_APPOINTMENT y tenemos cita activa, pasamos a CONFIRMING_CANCELLATION
        if intent == "CANCEL_APPOINTMENT" and active_appointment and step_at_start != "CONFIRMING_CANCELLATION":
            await self.session_manager.update_step(session, "CONFIRMING_CANCELLATION")
            fecha_cita = active_appointment.start_time.astimezone(salon_tz).strftime('%d/%m a las %H:%M')
            response_message = (
                f"¿Seguro que quieres cancelar tu cita de {active_appointment.service_name} "
                f"del {fecha_cita}? Responde *sí* para cancelarla o *no* para mantenerla."
            )

        # 7. Ejecutar acción de CONFIRM o DECLINE si aplica
        if intent == "DECLINE":
            print(f"DEBUG: Intent DECLINE detectado. Reseteando sesión a IDLE.")
            if session.current_step == "CONFIRMING_WAITLIST":
                # Marcar en lista de espera como rechazado
                try:
                    is_move_up = current_context.get("is_move_up")
                    move_up_id = current_context.get("move_up_appointment_id")
                    
                    if is_move_up and move_up_id:
                        # Si rechazó un ADELANTO, lo marcamos como NO flexible para no volver a preguntarle
                        await self.db.execute(
                            update(Appointment)
                            .where(Appointment.id == move_up_id)
                            .values(is_flexible=False)
                        )
                        print(f"DEBUG: Cliente rechazó adelanto. Cita {move_up_id} marcada como NO flexible.")
                    
                    waitlist_id = current_context.get("waitlist_id")
                    if waitlist_id:
                        await self.db.execute(
                            update(Waitlist)
                            .where(Waitlist.id == waitlist_id)
                            .values(status=WaitlistStatus.REJECTED, rejection_count=Waitlist.rejection_count + 1)
                        )
                except Exception as e:
                    print(f"Error actualizando waitlist/adelanto en DECLINE: {e}")
            
            await self.session_manager.update_step(session, "IDLE")
            current_context["service"] = None
            current_context["datetime_iso"] = None
            current_context["is_flexible"] = False

        # Si el intent es CONFIRM (o CANCEL_APPOINTMENT pero ya estábamos confirmando)
        if intent == "CONFIRM" or (intent == "CANCEL_APPOINTMENT" and step_at_start == "CONFIRMING_CANCELLATION"):
            print(f"DEBUG: Ejecutando confirmación. Intent: {intent}, Step actual: {session.current_step}")
            
            if session.current_step == "CONFIRMING_WAITLIST":
                offered_slot = current_context.get("offered_slot")
                service_name = current_context.get("service")
                waitlist_id = current_context.get("waitlist_id")
                
                if offered_slot and service_name:
                    try:
                        start_dt = datetime.fromisoformat(offered_slot)
                        if start_dt.tzinfo is None:
                            start_dt = start_dt.replace(tzinfo=salon_tz)
                        
                        # AGENDAR DESDE LISTA DE ESPERA O ADELANTAR CITA
                        move_up_id = current_context.get("move_up_appointment_id")
                        if move_up_id:
                            # Es un ADELANTO de una cita existente
                            appt_res = await self.db.execute(select(Appointment).where(Appointment.id == move_up_id))
                            old_appt = appt_res.scalars().first()
                            if old_appt:
                                success, msg = await AppointmentRescheduler.reschedule_appointment(
                                    self.db, old_appt, start_dt, service_name, is_flexible=False
                                )
                                new_appointment = old_appt
                            else:
                                success, msg = False, "No se encontró la cita original para adelantar."
                        else:
                            # Es una NUEVA CITA desde lista de espera
                            success, msg, new_appointment = await AppointmentCreator.create_appointment(
                                self.db,
                                salon_id=salon_id,
                                client_id=str(client.id),
                                service_name=service_name,
                                start_time=start_dt,
                                stylist_id=current_context.get("stylist_id"),
                                is_flexible=True
                            )

                        if success:
                            if waitlist_id:
                                wl_row = await self.db.get(Waitlist, waitlist_id)
                                if wl_row:
                                    await self.db.delete(wl_row)

                            current_context = {}
                            await self.session_manager.update_step(session, "IDLE", context=current_context)
                            response_message = self.notification_sender.appointment_confirmed_text(
                                service_name,
                                start_dt.astimezone(salon_tz).strftime('%d/%m a las %H:%M')
                            )
                        else:
                            if waitlist_id:
                                await self.db.execute(
                                    update(Waitlist)
                                    .where(Waitlist.id == waitlist_id)
                                    .values(status=WaitlistStatus.WAITING)
                                )
                            response_message = f"Lo siento, parece que ese horario ya no está disponible: {msg}"
                            await self.session_manager.update_step(session, "IDLE")
                    except Exception as e:
                        print(f"❌ Error al agendar desde waitlist: {e}")
                        await self.db.rollback()
                        response_message = "Hubo un problema técnico al confirmar tu cita de lista de espera."
            
            elif session.current_step == "CONFIRMING_CANCELLATION":
                if active_appointment:
                    try:
                        print(f"DEBUG: Cancelando cita ID: {active_appointment.id}")
                        success, msg = await AppointmentCanceller.cancel_appointment(
                            self.db, active_appointment, trigger_waitlist=True
                        )
                        if success:
                            current_context = {}
                            await self.session_manager.update_step(session, "IDLE", context=current_context)
                            response_message = self.notification_sender.appointment_cancelled_text(
                                active_appointment.start_time.astimezone(salon_tz).strftime('%d/%m a las %H:%M')
                            )
                            print(f"DEBUG: Cita cancelada con éxito.")
                        else:
                            response_message = f"Hubo un problema al cancelar: {msg}"
                    except Exception as e:
                        print(f"❌ Error al cancelar cita: {e}")
                        await self.db.rollback()
                        response_message = "Hubo un problema técnico al intentar cancelar tu cita. ¿Podrías intentarlo de nuevo?"
                else:
                    await self.session_manager.update_step(session, "IDLE")
                    response_message = "No encontré una cita activa para cancelar."
            
            elif session.current_step in ["IDLE", "START", "CONFIRMING_APPOINTMENT"]:
                service_name = current_context.get("service") or (active_appointment.service_name if active_appointment else None)
                dt_iso = current_context.get("datetime_iso")
                
                if service_name and dt_iso:
                    try:
                        start_dt = datetime.fromisoformat(dt_iso)
                        if start_dt.tzinfo is None:
                            start_dt = start_dt.replace(tzinfo=salon_tz)
                        
                        if active_appointment:
                            print(f"DEBUG: Intentando reprogramar cita {active_appointment.id} a {start_dt}")
                            success, msg = await AppointmentRescheduler.reschedule_appointment(
                                self.db, active_appointment, start_dt, service_name, 
                                is_flexible=current_context.get("is_flexible", False)
                            )
                            print(f"DEBUG: Resultado reprogramación: success={success}, msg={msg}")
                            if success:
                                current_context = {}
                                await self.session_manager.update_step(session, "IDLE", context=current_context)
                                response_message = self.notification_sender.appointment_confirmed_text(
                                    service_name,
                                    start_dt.astimezone(salon_tz).strftime('%d/%m a las %H:%M'),
                                    title="🔄 ¡Cita reprogramada!"
                                )
                            else:
                                current_context["datetime_iso"] = None
                                response_message = msg
                        else:
                            # AGENDAR NUEVA CITA
                            print(f"DEBUG: Intentando crear nueva cita para {service_name} a las {start_dt}")
                            success, msg, new_appointment = await AppointmentCreator.create_appointment(
                                self.db,
                                salon_id=salon_id,
                                client_id=str(client.id),
                                service_name=service_name,
                                start_time=start_dt,
                                is_flexible=current_context.get("is_flexible", False)
                            )
                            print(f"DEBUG: Resultado creación: success={success}, msg={msg}")
                            if success:
                                current_context = {}
                                await self.session_manager.update_step(session, "IDLE", context=current_context)
                                response_message = self.notification_sender.appointment_confirmed_text(
                                    service_name,
                                    start_dt.astimezone(salon_tz).strftime('%d/%m a las %H:%M')
                                )
                            else:
                                current_context["datetime_iso"] = None
                                response_message = msg
                    except Exception as e:
                        print(f"❌ Error al crear/actualizar cita: {e}")
                        await self.db.rollback()
                        response_message = "Hubo un problema técnico al guardar tu cita. ¿Podrías intentarlo de nuevo?"

        # --- GUARDAR HISTORIAL ---
        # history_list ya incluye el mensaje del usuario; se usa la variable local
        # porque current_context pudo reiniciarse tras agendar/cancelar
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

        # Evitar adjuntar botones de confirmar/cancelar a respuestas fuera de tema (ej: catálogo o saludo)
        if intent in ("ASK_SERVICES", "CHITCHAT", "GREETING") and session.current_step in ("CONFIRMING_APPOINTMENT", "CONFIRMING_CANCELLATION"):
            self.last_step = "IDLE"
        else:
            self.last_step = session.current_step
        return response_message