from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from db.connection import AsyncSessionLocal
from db.models import Appointment, AppointmentStatus, Stylist, Client, Salon
from appointments.waitlist import WaitlistManager
from notifications.sender import NotificationSender
import zoneinfo


class AppointmentCanceller:
    """Lógica para cancelar citas y gestionar lista de espera"""

    @staticmethod
    async def cancel_appointment(
        db: AsyncSession,
        appointment: Appointment,
        trigger_waitlist: bool = True
    ) -> tuple[bool, str]:
        """Cancela una cita de forma segura y opcionalmente inicia cascada de lista de espera."""
        salon_res = await db.execute(
            select(Salon).where(Salon.id == appointment.salon_id).with_for_update()
        )
        salon_obj = salon_res.scalars().first()
        if not salon_obj:
            return False, "Salón no encontrado."

        await db.refresh(appointment)
        if appointment.status != AppointmentStatus.SCHEDULED:
            return False, "Esta cita ya no está programada."

        salon_id = str(appointment.salon_id)
        freed_time = appointment.start_time
        freed_duration = int(round((appointment.end_time - freed_time).total_seconds() / 60))
        old_service_name = appointment.service_name
        old_stylist_id = str(appointment.stylist_id)

        # 1. Marcar como cancelada
        appointment.status = AppointmentStatus.CANCELLED
        await db.commit()

        # Notificar al estilista (best-effort)
        try:
            stylist_obj = await db.get(Stylist, appointment.stylist_id)
            client_obj = await db.get(Client, appointment.client_id)
            notification_sender = NotificationSender(salon_obj)

            if stylist_obj and stylist_obj.phone_number:
                tz = zoneinfo.ZoneInfo(salon_obj.timezone if salon_obj.timezone else "UTC")
                local_time = freed_time.astimezone(tz)
                formatted_time = local_time.strftime("%d/%m a las %H:%M")

                await notification_sender.notify_stylist_appointment_cancelled(
                    phone_number=stylist_obj.phone_number,
                    client_name=(client_obj.name if client_obj and client_obj.name else "Cliente"),
                    date_time=formatted_time,
                    service_name=old_service_name or "Servicio"
                )
        except Exception as e:
            print(f"❌ Error notificando al estilista en cancelación: {e}")

        # 2. Iniciar cascada de lista de espera en sesión aislada (nunca debe expirar ni romper una cancelación ya confirmada)
        if trigger_waitlist:
            try:
                async with AsyncSessionLocal() as cascade_db:
                    waitlist_manager = WaitlistManager(cascade_db)
                    booked_client = await waitlist_manager.process_cascade(
                        salon_id=salon_id,
                        freed_start_time=freed_time,
                        freed_duration=max(1, freed_duration),
                        service_name=old_service_name,
                        stylist_id=old_stylist_id
                    )
                    if booked_client:
                        return True, "Cita cancelada. El horario fue ofrecido a un cliente en lista de espera."
            except Exception as e:
                print(f"❌ Error en cascada de lista de espera tras cancelación: {e}")

        return True, "Cita cancelada exitosamente."
