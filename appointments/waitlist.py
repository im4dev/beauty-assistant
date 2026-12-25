from datetime import datetime, time, timedelta
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from db.models import (
    Waitlist, WaitlistRequestType, WaitlistStatus,
    Appointment, AppointmentStatus, ChatMessage, Client, Stylist, Service, Salon, SessionState
)
from appointments.create import AppointmentCreator
from core.session import SessionManager, is_human_mode_active
from notifications.sender import NotificationSender
from services.availability import AvailabilityService, resolve_service
import json
import zoneinfo


class WaitlistManager:
    """Gestiona la lista de espera y la cascada inversa"""

    def __init__(self, db: AsyncSession):
        self.db = db

    @staticmethod
    def _build_waitlist_context(
        existing_raw: str | None,
        extra: dict,
        offer_message: str | None = None,
    ) -> str:
        try:
            ctx = json.loads(existing_raw) if existing_raw else {}
        except (TypeError, ValueError):
            ctx = {}
        if not isinstance(ctx, dict):
            ctx = {}
        last_messages = ctx.get("last_messages") if isinstance(ctx.get("last_messages"), list) else []
        if offer_message:
            last_messages = last_messages + [{"role": "assistant", "content": offer_message}]
        expires_at = (datetime.utcnow() + timedelta(hours=2)).isoformat()
        return json.dumps({
            "last_messages": last_messages[-10:],
            "offer_expires_at": expires_at,
            **extra,
        })

    async def add_to_waitlist(
        self,
        salon_id: str,
        client_id: str,
        request_type: WaitlistRequestType,
        preferred_date: datetime = None,
        preferred_time: str = None,
        preferred_stylist_id: str = None,
        preferred_service_id: str = None
    ) -> Waitlist:
        """Agrega un cliente a la lista de espera (sin duplicar si ya está esperando)"""
        existing = await self.db.execute(
            select(Waitlist).where(
                Waitlist.salon_id == salon_id,
                Waitlist.client_id == client_id,
                Waitlist.request_type == request_type,
                Waitlist.preferred_service_id == preferred_service_id,
                Waitlist.status == WaitlistStatus.WAITING
            )
        )
        existing_entry = existing.scalars().first()
        if existing_entry:
            return existing_entry

        waitlist_entry = Waitlist(
            salon_id=salon_id,
            client_id=client_id,
            request_type=request_type,
            preferred_date=preferred_date,
            preferred_time=preferred_time,
            preferred_stylist_id=preferred_stylist_id,
            preferred_service_id=preferred_service_id,
            status=WaitlistStatus.WAITING
        )

        self.db.add(waitlist_entry)
        await self.db.commit()
        await self.db.refresh(waitlist_entry)

        return waitlist_entry

    async def process_cascade(
        self,
        salon_id: str,
        freed_start_time: datetime,
        freed_duration: int,
        service_name: str = None,
        stylist_id: str = None
    ) -> Client | None:
        """Ejecuta cascada inversa de lista de espera (un solo ofrecimiento a la vez)."""
        salon_res = await self.db.execute(select(Salon).where(Salon.id == salon_id))
        salon = salon_res.scalar_one_or_none()
        if not salon:
            return None

        tz_str = salon.timezone if salon.timezone else "UTC"
        tz = zoneinfo.ZoneInfo(tz_str)
        now_salon = datetime.now(tz)

        local_time = (
            freed_start_time.astimezone(tz)
            if freed_start_time.tzinfo
            else freed_start_time.replace(tzinfo=tz)
        )
        if local_time <= now_salon:
            return None

        formatted_time = local_time.strftime("%d/%m a las %H:%M")

        stylist_name = None
        if stylist_id:
            stylist_res = await self.db.execute(select(Stylist).where(Stylist.id == stylist_id))
            stylist = stylist_res.scalar_one_or_none()
            if stylist:
                stylist_name = stylist.name

        # Límites del día en la zona horaria del salón (no UTC)
        day_start = datetime.combine(local_time.date(), time.min).replace(tzinfo=tz)
        day_end = day_start + timedelta(days=1)

        move_up_query = select(Appointment).where(
            Appointment.salon_id == salon_id,
            Appointment.status == AppointmentStatus.SCHEDULED,
            Appointment.is_flexible == True,
            Appointment.start_time > local_time,
            Appointment.start_time < day_end,
        ).order_by(Appointment.start_time.asc())
        if stylist_id:
            move_up_query = move_up_query.where(Appointment.stylist_id == stylist_id)

        move_up_candidates = (await self.db.execute(move_up_query)).scalars().all()
        notification_sender = NotificationSender(salon)
        session_manager = SessionManager(self.db)

        for appt in move_up_candidates:
            client = await self.db.get(Client, appt.client_id)
            if not client or str(client.salon_id) != str(salon_id):
                continue

            appt_duration = max(1, int(round((appt.end_time - appt.start_time).total_seconds() / 60)))
            can_fit, _ = await AvailabilityService.check_availability(
                self.db,
                str(salon_id),
                local_time,
                appt_duration,
                exclude_appointment_id=appt.id,
                stylist_id=str(stylist_id) if stylist_id else None,
                service_id=appt.service_id,
            )
            if not can_fit:
                continue

            session = await session_manager.get_or_create(client.wa_id, salon_id)
            if is_human_mode_active(session):
                continue

            current_time = appt.start_time.astimezone(tz).strftime("%H:%M")
            success = await notification_sender.notify_move_up_offer(
                phone_number=client.wa_id,
                client_name=client.name or "Cliente",
                stylist_name=stylist_name,
                current_time=current_time,
                new_time=local_time.strftime("%H:%M")
            )
            if success:
                offer_summary = (
                    f"Te ofrecimos adelantar tu cita de {appt.service_name} de las {current_time} "
                    f"a las {local_time.strftime('%H:%M')} con {stylist_name}. "
                    f"Responde sí para cambiarla o no para mantener tu horario."
                )
                session.current_step = "CONFIRMING_WAITLIST"
                session.context_data = self._build_waitlist_context(
                    session.context_data,
                    {
                        "offered_slot": local_time.isoformat(),
                        "service": appt.service_name,
                        "stylist_id": str(stylist_id) if stylist_id else None,
                        "move_up_appointment_id": str(appt.id),
                        "is_move_up": True,
                    },
                    offer_message=offer_summary,
                )
                self.db.add(ChatMessage(
                    salon_id=salon_id,
                    wa_id=client.wa_id,
                    sender="bot",
                    body=offer_summary,
                ))
                await self.db.commit()
                return client

        # 1. Lista de espera FLEXIBLE en orden FIFO (primero en llegar)
        result = await self.db.execute(
            select(Waitlist)
            .where(
                Waitlist.salon_id == salon_id,
                Waitlist.request_type == WaitlistRequestType.FLEXIBLE,
                Waitlist.status == WaitlistStatus.WAITING
            )
            .order_by(Waitlist.created_at.asc())
        )
        waitlist_entries = result.scalars().all()

        for entry in waitlist_entries:
            client = await self.db.get(Client, entry.client_id)
            if not client or str(client.salon_id) != str(salon_id):
                continue

            # Resolver el servicio que pidió ESTE cliente (o usar el liberado como fallback)
            offer_service_name = service_name
            offer_service_id = None
            offer_duration = max(1, int(freed_duration or 30))

            if entry.preferred_service_id:
                svc = await self.db.get(Service, entry.preferred_service_id)
                if not svc or not svc.is_active or str(svc.salon_id) != str(salon_id):
                    continue
                offer_service_name = svc.name
                offer_service_id = svc.id
                offer_duration = svc.duration_minutes or 30
            elif service_name:
                svc = await resolve_service(self.db, salon_id, service_name)
                if svc:
                    offer_service_name = svc.name
                    offer_service_id = svc.id
                    offer_duration = svc.duration_minutes or offer_duration

            if not offer_service_name:
                continue

            # Verificar habilidad de la estilista + disponibilidad real para el servicio del cliente
            if stylist_id and offer_service_id:
                can_do = await AvailabilityService.stylist_can_perform_service(
                    self.db, stylist_id, offer_service_id
                )
                if not can_do:
                    continue

            can_fit, _ = await AvailabilityService.check_availability(
                self.db,
                str(salon_id),
                local_time,
                offer_duration,
                stylist_id=str(stylist_id) if stylist_id else None,
                service_id=offer_service_id,
            )
            if not can_fit:
                continue

            session = await session_manager.get_or_create(client.wa_id, salon_id)
            if is_human_mode_active(session):
                continue

            sent = await notification_sender.notify_waitlist_offer(
                phone_number=client.wa_id,
                service_name=offer_service_name,
                date_time=formatted_time,
                stylist_name=stylist_name,
                client_name=client.name or "Cliente"
            )
            if not sent:
                continue

            offer_summary = (
                f"Se liberó un turno para {offer_service_name} el {formatted_time} con {stylist_name}. "
                f"Responde sí para tomarlo o no para dejarlo pasar."
            )
            entry.status = WaitlistStatus.OFFERED
            entry.is_notified = True
            entry.updated_at = datetime.utcnow()
            session.current_step = "CONFIRMING_WAITLIST"
            session.context_data = self._build_waitlist_context(
                session.context_data,
                {
                    "offered_slot": local_time.isoformat(),
                    "service": offer_service_name,
                    "stylist_id": str(stylist_id) if stylist_id else None,
                    "waitlist_id": str(entry.id),
                },
                offer_message=offer_summary,
            )
            self.db.add(ChatMessage(
                salon_id=salon_id,
                wa_id=client.wa_id,
                sender="bot",
                body=offer_summary,
            ))
            await self.db.commit()
            return client

        return None

    async def handle_waitlist_response(
        self,
        waitlist_id: str,
        accepted: bool,
        salon_id: str,
        freed_start_time: datetime,
        service_name: str
    ) -> tuple[bool, str]:
        """Procesa la respuesta de un cliente de la lista de espera (con aislamiento por salón)."""
        result = await self.db.execute(
            select(Waitlist).where(
                Waitlist.id == waitlist_id,
                Waitlist.salon_id == salon_id,
            )
        )
        entry = result.scalar_one_or_none()

        if not entry:
            return False, "Entrada de lista de espera no encontrada."

        if accepted:
            success, msg, _ = await AppointmentCreator.create_appointment(
                self.db,
                salon_id=salon_id,
                client_id=str(entry.client_id),
                service_name=service_name,
                start_time=freed_start_time,
                stylist_id=str(entry.preferred_stylist_id) if entry.preferred_stylist_id else None,
                is_flexible=True,
            )

            if success:
                await self.db.delete(entry)
                await self.db.commit()
                return True, "Cita agendada exitosamente desde lista de espera."
            else:
                entry.status = WaitlistStatus.WAITING
                entry.updated_at = datetime.utcnow()
                await self.db.commit()
                return False, f"No se pudo agendar: {msg}"
        else:
            entry.status = WaitlistStatus.REJECTED
            entry.rejection_count += 1
            entry.updated_at = datetime.utcnow()

            if entry.rejection_count >= 3:
                entry.status = WaitlistStatus.NO_RESPONSE

            await self.db.commit()
            return True, "Respuesta registrada. Buscando siguiente cliente en lista de espera."

    async def _handle_no_response(self, entry: Waitlist):
        """Marca una entrada como no respondida después del timeout"""
        entry.status = WaitlistStatus.NO_RESPONSE
        entry.updated_at = datetime.utcnow()
        await self.db.commit()

    async def get_waiting_clients(self, salon_id: str) -> list[Waitlist]:
        """Obtiene todos los clientes en lista de espera de un salón"""
        result = await self.db.execute(
            select(Waitlist)
            .where(
                Waitlist.salon_id == salon_id,
                Waitlist.status == WaitlistStatus.WAITING
            )
            .order_by(Waitlist.created_at.asc())
        )
        return result.scalars().all()
