from datetime import datetime, timedelta
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from db.models import Appointment, AppointmentStatus, Client, Stylist, Service, Salon
from services.availability import AvailabilityService, resolve_service
from notifications.sender import NotificationSender
import zoneinfo


class AppointmentCreator:
    """Lógica para crear nuevas citas"""
    
    @staticmethod
    async def create_appointment(
        db: AsyncSession,
        salon_id: str,
        client_id: str,
        service_name: str,
        start_time: datetime,
        stylist_id: str = None,
        is_flexible: bool = False
    ) -> tuple[bool, str, Appointment | None]:
        """
        Crea una nueva cita validando disponibilidad.
        
        Returns:
            (success, message, appointment)
        """
        # 0. Bloqueo por salón para serializar reservas concurrentes
        salon_res = await db.execute(
            select(Salon).where(Salon.id == salon_id).with_for_update()
        )
        salon_obj = salon_res.scalars().first()
        if not salon_obj:
            return False, "Salón no encontrado.", None

        # 1. Obtener el servicio activo (tolerando mayúsculas, tildes y typos menores)
        service = await resolve_service(db, salon_obj.id, service_name)
        if not service:
            return False, f"Servicio '{service_name}' no encontrado o inactivo.", None

        canonical_service_name = service.name
        if start_time.tzinfo is None:
            start_time = start_time.replace(tzinfo=AvailabilityService._salon_tz(salon_obj))

        duration = service.duration_minutes or 30
        end_time = start_time + timedelta(minutes=duration)

        # 1.1 Verificar que el cliente pertenezca al salón (evita enlaces cross-tenant)
        client_obj = await db.get(Client, client_id)
        if not client_obj or str(client_obj.salon_id) != str(salon_obj.id):
            return False, "Cliente no encontrado en este salón.", None

        # 1.2 Evitar doble reserva del mismo cliente en horario solapado (p. ej. doble toque en confirmar)
        overlap_res = await db.execute(
            select(Appointment.id).where(
                Appointment.salon_id == salon_obj.id,
                Appointment.client_id == client_id,
                Appointment.status == AppointmentStatus.SCHEDULED,
                Appointment.start_time < end_time,
                Appointment.end_time > start_time,
            ).limit(1)
        )
        if overlap_res.scalar_one_or_none():
            return False, "Ya tienes una cita agendada en ese horario.", None

        # 2. Validar disponibilidad real y asignar estilista libre capacitada de forma atómica
        is_available, msg, assigned_stylist_id = await AvailabilityService.find_available_stylist(
            db,
            salon_obj.id,
            start_time,
            duration,
            preferred_stylist_id=stylist_id,
            strict_stylist=bool(stylist_id),
            service_id=service.id,
        )

        if not is_available:
            return False, msg, None

        # 3. Crear la cita
        new_appointment = Appointment(
            salon_id=salon_obj.id,
            client_id=client_id,
            stylist_id=assigned_stylist_id,
            service_id=service.id,
            service_name=canonical_service_name,
            start_time=start_time,
            end_time=end_time,
            status=AppointmentStatus.SCHEDULED,
            is_flexible=is_flexible
        )

        db.add(new_appointment)
        await db.commit()
        await db.refresh(new_appointment)

        # 4. Notificar al estilista (background task o directo)
        try:
            # Cargar datos necesarios para la notificación
            stylist_obj = await db.get(Stylist, assigned_stylist_id)
            notification_sender = NotificationSender(salon_obj)
            
            if stylist_obj and stylist_obj.phone_number:
                tz = zoneinfo.ZoneInfo(salon_obj.timezone if salon_obj and salon_obj.timezone else "UTC")
                local_time = start_time.astimezone(tz)
                formatted_time = local_time.strftime("%d/%m a las %H:%M")
                
                print(f"DEBUG: Enviando notificación de nueva cita al estilista {stylist_obj.name} ({stylist_obj.phone_number})")
                await notification_sender.notify_stylist_new_appointment(
                    phone_number=stylist_obj.phone_number,
                    client_name=client_obj.name or "Cliente",
                    service_name=canonical_service_name,
                    date_time=formatted_time
                )
            else:
                print(f"DEBUG: No se notificó al estilista en creación. Objeto encontrado: {bool(stylist_obj)}, Teléfono: {stylist_obj.phone_number if stylist_obj else 'N/A'}")
        except Exception as e:
            print(f"❌ Error notificando al estilista en creación: {e}")
        
        return True, "Cita creada exitosamente.", new_appointment
