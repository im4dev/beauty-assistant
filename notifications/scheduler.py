"""
Scheduler para envío automático de recordatorios de citas.

Este módulo ejecuta tareas periódicas para enviar recordatorios
a clientes 24 horas y 1 hora antes de sus citas.
"""
from datetime import datetime, timedelta
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update
from db.models import Appointment, AppointmentStatus, Client, Salon, Stylist
from notifications.sender import NotificationSender
import asyncio
import logging

logger = logging.getLogger(__name__)


class ReminderScheduler:
    """Scheduler para envío de recordatorios automáticos"""
    
    def __init__(self, db_session_factory):
        """
        Args:
            db_session_factory: Factory para crear sesiones de DB
        """
        self.db_session_factory = db_session_factory
    
    async def check_and_send_reminders(self):
        """
        Busca citas que requieren recordatorio y los envía.
        
        Se ejecuta periódicamente (recomendado: cada 5-10 minutos)
        """
        async with self.db_session_factory() as db:
            from datetime import timezone; now = datetime.now(timezone.utc)
            
            # 1. Recordatorios de 24 horas
            await self._send_24h_reminders(db, now)
            
            # 2. Recordatorios de 1 hora
            await self._send_1h_reminders(db, now)

            # 3. Recordatorios de 30 minutos para ESTILISTAS
            await self._send_stylist_30min_reminders(db, now)
    
    async def _send_24h_reminders(self, db: AsyncSession, now: datetime):
        """
        Envía recordatorios 24 horas antes de la cita.
        
        Busca citas que:
        - Están SCHEDULED
        - Son en aproximadamente 24 horas (entre 23h y 25h desde ahora)
        - No tienen recordatorio de 24h enviado
        """
        reminder_window_start = now + timedelta(hours=23)
        reminder_window_end = now + timedelta(hours=25)
        
        query = select(Appointment).where(
            Appointment.status == AppointmentStatus.SCHEDULED,
            Appointment.start_time >= reminder_window_start,
            Appointment.start_time <= reminder_window_end,
            Appointment.reminder_24h_sent == False
        ).with_for_update(skip_locked=True)

        result = await db.execute(query)
        rows = [
            {
                "id": apt.id,
                "client_id": apt.client_id,
                "salon_id": apt.salon_id,
                "start_time": apt.start_time,
                "service_name": apt.service_name,
            }
            for apt in result.scalars().all()
        ]

        for item in rows:
            apt_id = item["id"]
            try:
                client = await db.get(Client, item["client_id"])
                salon = await db.get(Salon, item["salon_id"])

                if not client or not salon:
                    continue

                import zoneinfo
                salon_tz = zoneinfo.ZoneInfo(salon.timezone if salon.timezone else "UTC")
                local_time = item["start_time"].astimezone(salon_tz)
                client_name = client.name or "Cliente"
                service_name = item["service_name"] or "tu servicio"

                success = await NotificationSender(salon).notify_client_reminder(
                    client.wa_id,
                    client_name,
                    service_name,
                    f"mañana a las {local_time.strftime('%H:%M')}",
                    f"📅 Recordatorio de cita\n\n"
                    f"Hola {client_name}, te recordamos que tienes una cita "
                    f"mañana a las {local_time.strftime('%H:%M')} para {service_name}.\n\n"
                    f"¡Te esperamos!"
                )

                if success:
                    await db.execute(
                        update(Appointment)
                        .where(Appointment.id == apt_id)
                        .values(reminder_24h_sent=True)
                    )
                    await db.commit()
                    logger.info(f"Recordatorio 24h enviado para cita {apt_id}")

            except Exception as e:
                logger.error(f"Error enviando recordatorio 24h para cita {apt_id}: {e}")
                try:
                    await db.rollback()
                except Exception:
                    pass
    
    async def _send_1h_reminders(self, db: AsyncSession, now: datetime):
        """
        Envía recordatorios 1 hora antes de la cita.
        
        Busca citas que:
        - Están SCHEDULED
        - Son en aproximadamente 1 hora (entre 50min y 70min desde ahora)
        - No tienen recordatorio de 1h enviado
        """
        reminder_window_start = now + timedelta(minutes=50)
        reminder_window_end = now + timedelta(minutes=70)
        
        query = select(Appointment).where(
            Appointment.status == AppointmentStatus.SCHEDULED,
            Appointment.start_time >= reminder_window_start,
            Appointment.start_time <= reminder_window_end,
            Appointment.reminder_1h_sent == False
        ).with_for_update(skip_locked=True)

        result = await db.execute(query)
        rows = [
            {
                "id": apt.id,
                "client_id": apt.client_id,
                "salon_id": apt.salon_id,
                "start_time": apt.start_time,
                "service_name": apt.service_name,
            }
            for apt in result.scalars().all()
        ]

        for item in rows:
            apt_id = item["id"]
            try:
                client = await db.get(Client, item["client_id"])
                salon = await db.get(Salon, item["salon_id"])

                if not client or not salon:
                    continue

                import zoneinfo
                salon_tz = zoneinfo.ZoneInfo(salon.timezone if salon.timezone else "UTC")
                local_time = item["start_time"].astimezone(salon_tz)
                client_name = client.name or "Cliente"
                service_name = item["service_name"] or "tu servicio"

                success = await NotificationSender(salon).notify_client_reminder(
                    client.wa_id,
                    client_name,
                    service_name,
                    f"hoy a las {local_time.strftime('%H:%M')}",
                    f"⏰ Tu cita es en 1 hora\n\n"
                    f"Hola {client_name}, te recordamos que tu cita "
                    f"es a las {local_time.strftime('%H:%M')} para {service_name}.\n\n"
                    f"¡Por favor llega puntual!"
                )

                if success:
                    await db.execute(
                        update(Appointment)
                        .where(Appointment.id == apt_id)
                        .values(reminder_1h_sent=True)
                    )
                    await db.commit()
                    logger.info(f"Recordatorio 1h enviado para cita {apt_id}")

            except Exception as e:
                logger.error(f"Error enviando recordatorio 1h para cita {apt_id}: {e}")
                try:
                    await db.rollback()
                except Exception:
                    pass

    async def _send_stylist_30min_reminders(self, db: AsyncSession, now: datetime):
        """
        Envía recordatorios a estilistas 30 minutos antes de la cita.
        
        Busca citas que:
        - Están SCHEDULED
        - Son en aproximadamente 30 minutos (entre 25min y 35min desde ahora)
        - No tienen recordatorio de estilista enviado
        """
        reminder_window_start = now + timedelta(minutes=25)
        reminder_window_end = now + timedelta(minutes=35)
        
        query = select(Appointment).where(
            Appointment.status == AppointmentStatus.SCHEDULED,
            Appointment.start_time >= reminder_window_start,
            Appointment.start_time <= reminder_window_end,
            Appointment.reminder_stylist_30min_sent == False
        ).with_for_update(skip_locked=True)

        result = await db.execute(query)
        rows = [
            {
                "id": apt.id,
                "stylist_id": apt.stylist_id,
                "client_id": apt.client_id,
                "salon_id": apt.salon_id,
                "start_time": apt.start_time,
                "service_name": apt.service_name,
            }
            for apt in result.scalars().all()
        ]

        for item in rows:
            apt_id = item["id"]
            try:
                stylist = await db.get(Stylist, item["stylist_id"])
                client = await db.get(Client, item["client_id"])
                salon = await db.get(Salon, item["salon_id"])

                if not stylist or not stylist.phone_number or not client or not salon:
                    continue

                import zoneinfo
                salon_tz = zoneinfo.ZoneInfo(salon.timezone if salon.timezone else "UTC")
                local_time = item["start_time"].astimezone(salon_tz)

                success = await NotificationSender(salon).notify_stylist_upcoming_appointment(
                    phone_number=stylist.phone_number,
                    client_name=client.name or "Cliente",
                    service_name=item["service_name"] or "Servicio",
                    date_time=local_time.strftime("%H:%M")
                )

                if success:
                    await db.execute(
                        update(Appointment)
                        .where(Appointment.id == apt_id)
                        .values(reminder_stylist_30min_sent=True)
                    )
                    await db.commit()
                    logger.info(f"Recordatorio 30min estilista enviado para cita {apt_id}")

            except Exception as e:
                logger.error(f"Error enviando recordatorio 30min estilista para cita {apt_id}: {e}")
                try:
                    await db.rollback()
                except Exception:
                    pass
    
    async def start_background_task(self, interval_minutes: int = 5):
        """
        Inicia la tarea de fondo que ejecuta el scheduler periódicamente.
        
        Args:
            interval_minutes: Intervalo en minutos entre ejecuciones
        """
        logger.info(f"Iniciando scheduler de recordatorios (intervalo: {interval_minutes} min)")
        
        while True:
            try:
                await self.check_and_send_reminders()
                await asyncio.sleep(interval_minutes * 60)
            except Exception as e:
                logger.error(f"Error en scheduler: {e}")
                await asyncio.sleep(60)  # Esperar 1 min antes de reintentar
