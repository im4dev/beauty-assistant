"""
Scheduler para envío automático de recordatorios de citas.

Este módulo ejecuta tareas periódicas para enviar recordatorios
a clientes 24 horas y 1 hora antes de sus citas.
"""
from datetime import datetime, timedelta, timezone
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, update
from db.models import Appointment, AppointmentStatus, Client, Salon, Stylist
from notifications.sender import NotificationSender
import asyncio
import logging
import zoneinfo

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
            now = datetime.now(timezone.utc)
            
            # 1. Recordatorios de 24 horas
            await self._send_24h_reminders(db, now)
            
            # 2. Recordatorios de 1 hora
            await self._send_1h_reminders(db, now)

            # 3. Recordatorios de 30 minutos para ESTILISTAS
            await self._send_stylist_30min_reminders(db, now)

    async def _send_client_reminders(
        self,
        db: AsyncSession,
        now: datetime,
        window_start: timedelta,
        window_end: timedelta,
        sent_flag_column,
        sent_flag_name: str,
        label: str,
        when_template: str,
        body_template: str,
    ):
        query = select(Appointment).where(
            Appointment.status == AppointmentStatus.SCHEDULED,
            Appointment.start_time >= now + window_start,
            Appointment.start_time <= now + window_end,
            sent_flag_column == False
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

                salon_tz = zoneinfo.ZoneInfo(salon.timezone if salon.timezone else "UTC")
                local_time = item["start_time"].astimezone(salon_tz)
                client_name = client.name or "Cliente"
                service_name = item["service_name"] or "tu servicio"
                time_str = local_time.strftime('%H:%M')

                success = await NotificationSender(salon).notify_client_reminder(
                    client.wa_id,
                    client_name,
                    service_name,
                    when_template.format(time=time_str),
                    body_template.format(
                        client_name=client_name,
                        time=time_str,
                        service_name=service_name,
                    ),
                )

                if success:
                    await db.execute(
                        update(Appointment)
                        .where(Appointment.id == apt_id)
                        .values(**{sent_flag_name: True})
                    )
                    await db.commit()
                    logger.info(f"Recordatorio {label} enviado para cita {apt_id}")

            except Exception as e:
                logger.error(f"Error enviando recordatorio {label} para cita {apt_id}: {e}")
                try:
                    await db.rollback()
                except Exception:
                    pass

    async def _send_24h_reminders(self, db: AsyncSession, now: datetime):
        """
        Envía recordatorios 24 horas antes de la cita.
        
        Busca citas que:
        - Están SCHEDULED
        - Son en aproximadamente 24 horas (entre 23h y 25h desde ahora)
        - No tienen recordatorio de 24h enviado
        """
        await self._send_client_reminders(
            db,
            now,
            window_start=timedelta(hours=23),
            window_end=timedelta(hours=25),
            sent_flag_column=Appointment.reminder_24h_sent,
            sent_flag_name="reminder_24h_sent",
            label="24h",
            when_template="mañana a las {time}",
            body_template=(
                "📅 Recordatorio de cita\n\n"
                "Hola {client_name}, te recordamos que tienes una cita "
                "mañana a las {time} para {service_name}.\n\n"
                "¡Te esperamos!"
            ),
        )
    
    async def _send_1h_reminders(self, db: AsyncSession, now: datetime):
        """
        Envía recordatorios 1 hora antes de la cita.
        
        Busca citas que:
        - Están SCHEDULED
        - Son en aproximadamente 1 hora (entre 50min y 70min desde ahora)
        - No tienen recordatorio de 1h enviado
        """
        await self._send_client_reminders(
            db,
            now,
            window_start=timedelta(minutes=50),
            window_end=timedelta(minutes=70),
            sent_flag_column=Appointment.reminder_1h_sent,
            sent_flag_name="reminder_1h_sent",
            label="1h",
            when_template="hoy a las {time}",
            body_template=(
                "⏰ Tu cita es en 1 hora\n\n"
                "Hola {client_name}, te recordamos que tu cita "
                "es a las {time} para {service_name}.\n\n"
                "¡Por favor llega puntual!"
            ),
        )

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
