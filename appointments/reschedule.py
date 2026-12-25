from datetime import datetime, timedelta
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from db.models import Appointment, AppointmentStatus, Service, Salon, Stylist, Client
from services.availability import AvailabilityService, resolve_service
from notifications.sender import NotificationSender
from appointments.waitlist import WaitlistManager
import zoneinfo


class AppointmentRescheduler:
    """Lógica para reagendar citas existentes"""

    @classmethod
    async def reschedule_appointment(
        cls,
        db: AsyncSession,
        appointment: Appointment,
        new_start_time: datetime,
        service_name: str = None,
        is_flexible: bool = None
    ) -> tuple[bool, str]:
        """Reagenda una cita existente a un nuevo horario."""
        salon_res = await db.execute(
            select(Salon).where(Salon.id == appointment.salon_id).with_for_update()
        )
        salon_obj = salon_res.scalars().first()
        if not salon_obj:
            return False, "Salón no encontrado."

        await db.refresh(appointment)
        if appointment.status != AppointmentStatus.SCHEDULED:
            return False, "Esta cita ya no está programada."

        # 1. Determinar duración del servicio
        duration = max(1, int(round((appointment.end_time - appointment.start_time).total_seconds() / 60)))
        new_service_id = None
        canonical_service_name = service_name
        changing_service = bool(service_name and service_name != appointment.service_name)
        if changing_service:
            service = await resolve_service(db, appointment.salon_id, service_name)
            if not service:
                return False, f"Servicio '{service_name}' no encontrado o inactivo."
            duration = service.duration_minutes or duration
            new_service_id = service.id
            canonical_service_name = service.name
            changing_service = canonical_service_name != appointment.service_name
        elif appointment.service_id:
            service = await db.get(Service, appointment.service_id)
            if service:
                duration = service.duration_minutes or duration

        tz = AvailabilityService._salon_tz(salon_obj)
        if new_start_time.tzinfo is None:
            new_start_time = new_start_time.replace(tzinfo=tz)
        else:
            new_start_time = new_start_time.astimezone(tz)

        new_end_time = new_start_time + timedelta(minutes=duration)

        # 2. Validar disponibilidad real y estilista libre capacitada (priorizando el estilista actual)
        effective_service_id = new_service_id or appointment.service_id
        is_available, msg, assigned_stylist_id = await AvailabilityService.find_available_stylist(
            db,
            str(appointment.salon_id),
            new_start_time,
            duration,
            exclude_appointment_id=appointment.id,
            preferred_stylist_id=appointment.stylist_id,
            strict_stylist=False,
            service_id=effective_service_id,
        )

        if not is_available:
            return False, msg

        # 3. Actualizar la cita y resetear recordatorios
        old_time = appointment.start_time
        old_end_time = appointment.end_time
        old_stylist_id = appointment.stylist_id
        old_service_name = appointment.service_name

        appointment.start_time = new_start_time
        appointment.end_time = new_end_time
        appointment.stylist_id = assigned_stylist_id
        appointment.reminder_24h_sent = False
        appointment.reminder_1h_sent = False
        appointment.reminder_stylist_30min_sent = False

        if changing_service:
            appointment.service_name = canonical_service_name
            appointment.service_id = new_service_id

        if is_flexible is not None:
            appointment.is_flexible = is_flexible

        await db.commit()

        salon_tz = zoneinfo.ZoneInfo(salon_obj.timezone if salon_obj.timezone else 'UTC')
        old_local = old_time.astimezone(salon_tz)
        new_local = new_start_time.astimezone(salon_tz)

        # Notificar estilista(s)
        try:
            notification_sender = NotificationSender(salon_obj)
            client_obj = await db.get(Client, appointment.client_id)
            client_label = client_obj.name if client_obj and client_obj.name else "Cliente"

            if str(assigned_stylist_id) != str(old_stylist_id):
                old_stylist = await db.get(Stylist, old_stylist_id)
                new_stylist = await db.get(Stylist, assigned_stylist_id)
                if old_stylist and old_stylist.phone_number:
                    await notification_sender.notify_stylist_appointment_cancelled(
                        phone_number=old_stylist.phone_number,
                        client_name=client_label,
                        date_time=old_local.strftime("%d/%m a las %H:%M"),
                        service_name=old_service_name or "Servicio",
                    )
                if new_stylist and new_stylist.phone_number:
                    await notification_sender.notify_stylist_new_appointment(
                        phone_number=new_stylist.phone_number,
                        client_name=client_label,
                        service_name=appointment.service_name or "Servicio",
                        date_time=new_local.strftime("%d/%m a las %H:%M"),
                    )
            else:
                stylist_obj = await db.get(Stylist, appointment.stylist_id)
                if stylist_obj and stylist_obj.phone_number:
                    await notification_sender.notify_stylist_appointment_rescheduled(
                        phone_number=stylist_obj.phone_number,
                        client_name=client_label,
                        old_date_time=old_local.strftime("%d/%m a las %H:%M"),
                        new_date_time=new_local.strftime("%d/%m a las %H:%M"),
                        service_name=appointment.service_name or "Servicio",
                    )
        except Exception as e:
            print(f"❌ Error notificando al estilista en reprogramación: {e}")

        # 4. Iniciar cascada en sesión aislada para llenar el hueco que acabamos de liberar (old_time)
        try:
            from db.connection import AsyncSessionLocal

            salon_id_val = appointment.salon_id
            freed_duration = max(1, int(round((old_end_time - old_time).total_seconds() / 60)))
            async with AsyncSessionLocal() as cascade_db:
                waitlist_manager = WaitlistManager(cascade_db)
                await waitlist_manager.process_cascade(
                    salon_id=salon_id_val,
                    freed_start_time=old_time,
                    freed_duration=freed_duration,
                    service_name=old_service_name,
                    stylist_id=str(old_stylist_id)
                )
        except Exception as e:
            print(f"Error en cascada tras reprogramación: {e}")

        return True, f"Cita reprogramada de {old_local.strftime('%d/%m %H:%M')} a {new_local.strftime('%d/%m %H:%M')}."
