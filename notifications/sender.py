from core.config import settings
from services.whatsapp_client import WhatsAppClient


class NotificationSender:
    """Envía notificaciones por WhatsApp desde el número del salón"""

    def __init__(self, salon=None):
        """
        Args:
            salon: Salon que envía (usa su wa_phone_number_id y su nombre en las
                plantillas). Sin salón se usa WHATSAPP_PHONE_ID.
        """
        self.salon_name = salon.name if salon else "el salón"
        self.wa_client = WhatsAppClient(salon.wa_phone_number_id if salon else None)

    async def send_to_client(self, phone_number: str, message: str) -> bool:
        """
        Envía un mensaje de texto libre (solo llega dentro de la ventana de 24 h).

        Returns:
            True si Meta aceptó el mensaje, False en caso contrario
        """
        try:
            return await self.wa_client.send_text_message(phone_number, message) is not None
        except Exception as e:
            print(f"Error enviando mensaje a {phone_number}: {e}")
            return False

    async def _send(self, phone_number: str, message: str, template: str, params: list[str]) -> bool:
        """
        Envía con plantilla de Meta si está configurada (llega aunque la ventana de
        24 h esté cerrada); si no, como texto libre.
        """
        if not template:
            return await self.send_to_client(phone_number, message)
        try:
            result = await self.wa_client.send_template_message(
                phone_number, template, params, settings.WA_TEMPLATE_LANG
            )
            return result is not None
        except Exception as e:
            print(f"Error enviando plantilla {template} a {phone_number}: {e}")
            return False

    async def notify_waitlist_offer(
        self,
        phone_number: str,
        service_name: str,
        date_time: str,
        stylist_name: str = None,
        client_name: str = None
    ) -> bool:
        """
        Notifica a un cliente en lista de espera sobre un horario disponible.

        Args:
            phone_number: Número del cliente
            service_name: Nombre del servicio
            date_time: Fecha y hora formateada
            stylist_name: Nombre del estilista (opcional)
            client_name: Nombre del cliente (opcional, para la plantilla)

        Returns:
            True si se envió exitosamente
        """
        stylist_text = f" con {stylist_name}" if stylist_name else ""
        message = (
            f"¡Buenas noticias! 🎉\n\n"
            f"Se liberó un horario para {service_name}{stylist_text} "
            f"el {date_time}.\n\n"
            f"¿Te interesa agendarlo? Responde 'sí' para confirmar o 'no' para pasar."
        )
        if settings.WA_TEMPLATE_OFFER:
            return await self._send(
                phone_number, message, settings.WA_TEMPLATE_OFFER,
                [client_name or "cliente", self.salon_name, f"{service_name}{stylist_text} el {date_time}"]
            )
        try:
            return await self.wa_client.send_reply_buttons(
                phone_number,
                message,
                [("confirm_yes", "Sí, la quiero"), ("confirm_no", "No, gracias")],
            ) is not None
        except Exception as e:
            print(f"Error enviando botones de oferta a {phone_number}: {e}")
            return False

    async def notify_move_up_offer(
        self,
        phone_number: str,
        client_name: str,
        stylist_name: str,
        current_time: str,
        new_time: str
    ) -> bool:
        """Ofrece adelantar una cita flexible a un horario liberado más temprano."""
        safe_name = client_name or "cliente"
        message = (
            f"¡Hola {safe_name}! 👋 Se liberó un espacio más temprano hoy con {stylist_name or 'tu estilista'} "
            f"a las {new_time}.\n\n"
            f"Actualmente tienes cita a las {current_time}. ¿Te gustaría adelantarla para las {new_time}?\n\n"
            f"Responde *sí* para moverla o ignora este mensaje si prefieres tu horario actual."
        )
        if settings.WA_TEMPLATE_OFFER:
            return await self._send(
                phone_number, message, settings.WA_TEMPLATE_OFFER,
                [safe_name, self.salon_name, f"adelantar tu cita de hoy de las {current_time} a las {new_time}"]
            )
        try:
            return await self.wa_client.send_reply_buttons(
                phone_number,
                message,
                [("confirm_yes", "Sí, la quiero"), ("confirm_no", "No, gracias")],
            ) is not None
        except Exception as e:
            print(f"Error enviando botones de adelanto a {phone_number}: {e}")
            return False

    async def notify_client_reminder(
        self,
        phone_number: str,
        client_name: str,
        service_name: str,
        when_text: str,
        message: str
    ) -> bool:
        """
        Recordatorio de cita al cliente.

        Args:
            when_text: Momento de la cita para la plantilla (ej: "mañana a las 15:00")
            message: Texto libre equivalente, si no hay plantilla configurada
        """
        return await self._send(
            phone_number, message, settings.WA_TEMPLATE_REMINDER,
            [client_name or "cliente", service_name or "tu servicio", self.salon_name, when_text]
        )

    @staticmethod
    def appointment_confirmed_text(
        service_name: str,
        date_time: str,
        stylist_name: str = None,
        title: str = "✅ ¡Cita confirmada!"
    ) -> str:
        """Texto de confirmación de cita (se usa como respuesta directa o como aviso)."""
        stylist_text = f" con {stylist_name}" if stylist_name else ""
        return (
            f"{title}\n\n"
            f"Servicio: {service_name}{stylist_text}\n"
            f"Fecha y hora: {date_time}\n\n"
            f"Te recordaremos 1 hora antes de tu cita. ¡Nos vemos!"
        )

    @staticmethod
    def appointment_cancelled_text(date_time: str) -> str:
        """Texto de cancelación de cita (se usa como respuesta directa o como aviso)."""
        return (
            f"Tu cita del {date_time} ha sido cancelada.\n\n"
            f"Si deseas reagendar, simplemente escríbenos y buscaremos un nuevo horario."
        )

    async def notify_appointment_confirmed(
        self,
        phone_number: str,
        service_name: str,
        date_time: str,
        stylist_name: str = None
    ) -> bool:
        """
        Notifica confirmación de cita.

        Args:
            phone_number: Número del cliente
            service_name: Nombre del servicio
            date_time: Fecha y hora formateada
            stylist_name: Nombre del estilista (opcional)

        Returns:
            True si se envió exitosamente
        """
        message = self.appointment_confirmed_text(service_name, date_time, stylist_name)
        return await self.send_to_client(phone_number, message)

    async def notify_appointment_cancelled(
        self,
        phone_number: str,
        date_time: str
    ) -> bool:
        """
        Notifica cancelación de cita.

        Args:
            phone_number: Número del cliente
            date_time: Fecha y hora de la cita cancelada

        Returns:
            True si se envió exitosamente
        """
        message = self.appointment_cancelled_text(date_time)
        return await self.send_to_client(phone_number, message)

    @staticmethod
    def appointment_moved_text(
        client_name: str,
        service_name: str,
        old_date_time: str,
        new_date_time: str,
        reason: str | None = None,
    ) -> str:
        name = (client_name or "").strip()
        greeting = f"Hola {name}, " if name else "Hola, "
        reason_line = f"\nMotivo: {reason.strip()}" if reason and reason.strip() else ""
        return (
            f"{greeting}te avisamos que tu cita de *{service_name}* fue movida "
            f"de *{old_date_time}* a *{new_date_time}*.{reason_line}\n\n"
            f"Si necesitas otro horario, responde a este mensaje y te ayudamos a ajustarlo."
        )

    async def notify_client_appointment_moved(
        self,
        phone_number: str,
        client_name: str,
        service_name: str,
        old_date_time: str,
        new_date_time: str,
        reason: str | None = None,
        within_24h: bool = False,
    ) -> bool:
        message = self.appointment_moved_text(
            client_name=client_name,
            service_name=service_name,
            old_date_time=old_date_time,
            new_date_time=new_date_time,
            reason=reason,
        )
        params = [
            client_name or "cliente",
            service_name,
            self.salon_name,
            old_date_time,
            new_date_time,
        ]
        if within_24h:
            if await self.send_to_client(phone_number, message):
                return True
            if settings.WA_TEMPLATE_RESCHEDULE:
                return await self._send(phone_number, message, settings.WA_TEMPLATE_RESCHEDULE, params)
            return False
        return await self._send(phone_number, message, settings.WA_TEMPLATE_RESCHEDULE, params)

    async def notify_salon(
        self,
        salon_phone: str,
        message: str
    ) -> bool:
        """
        Notifica al salón sobre cambios importantes.

        Args:
            salon_phone: Número de WhatsApp del salón
            message: Mensaje a enviar

        Returns:
            True si se envió exitosamente
        """
        return await self.send_to_client(salon_phone, message)

    async def notify_owner_handoff(
        self,
        owner_phone: str,
        client_name: str,
        client_phone: str,
        last_message: str,
    ) -> bool:
        """Alerta por WhatsApp a la dueña/asesor cuando un cliente activa modo asesor."""
        if not owner_phone:
            return False
        snippet = " ".join((last_message or "").split())
        if len(snippet) > 200:
            snippet = snippet[:197] + "..."
        message = (
            f"🙋 *Modo asesor activado*\n\n"
            f"👤 Cliente: {client_name} ({client_phone})\n"
            f"💬 Mensaje: {snippet}\n\n"
            f"Respóndele desde el panel de Agendita."
        )
        return await self._send(
            owner_phone,
            message,
            settings.WA_TEMPLATE_STYLIST,
            [self.salon_name, "solicita asesor", f"{client_name} ({client_phone})", snippet, "Responder en panel"],
        )

    # --- NOTIFICACIONES PARA ESTILISTAS ---
    # Los estilistas casi nunca le escriben al bot, así que su ventana de 24 h
    # suele estar cerrada: todas usan la plantilla WA_TEMPLATE_STYLIST si existe.

    async def _notify_stylist(self, phone_number, message, event, client_name, service_name, date_time) -> bool:
        return await self._send(
            phone_number, message, settings.WA_TEMPLATE_STYLIST,
            [self.salon_name, event, client_name or "Cliente", service_name or "-", date_time]
        )

    async def notify_stylist_new_appointment(
        self,
        phone_number: str,
        client_name: str,
        service_name: str,
        date_time: str
    ) -> bool:
        """Notifica al estilista sobre una nueva cita agendada."""
        if not phone_number: return False
        message = (
            f"🆕 *Nueva cita agendada*\n\n"
            f"👤 Cliente: {client_name}\n"
            f"✂️ Servicio: {service_name}\n"
            f"📅 Fecha: {date_time}\n\n"
            f"¡Prepárate! ✨"
        )
        return await self._notify_stylist(phone_number, message, "nueva cita", client_name, service_name, date_time)

    async def notify_stylist_appointment_cancelled(
        self,
        phone_number: str,
        client_name: str,
        date_time: str,
        service_name: str = None
    ) -> bool:
        """Notifica al estilista sobre una cancelación."""
        if not phone_number: return False
        message = (
            f"❌ *Cita cancelada*\n\n"
            f"👤 Cliente: {client_name}\n"
            f"📅 Fecha: {date_time}\n\n"
            f"Este horario ahora está disponible."
        )
        return await self._notify_stylist(phone_number, message, "cita cancelada", client_name, service_name, date_time)

    async def notify_stylist_appointment_rescheduled(
        self,
        phone_number: str,
        client_name: str,
        old_date_time: str,
        new_date_time: str,
        service_name: str = None
    ) -> bool:
        """Notifica al estilista sobre una reprogramación."""
        if not phone_number: return False
        message = (
            f"🔄 *Cita reprogramada*\n\n"
            f"👤 Cliente: {client_name}\n"
            f"📅 De: {old_date_time}\n"
            f"📅 A: {new_date_time}\n\n"
            f"Favor de actualizar tu agenda."
        )
        return await self._notify_stylist(
            phone_number, message, "cita reprogramada", client_name, service_name,
            f"{new_date_time} (antes {old_date_time})"
        )

    async def notify_stylist_upcoming_appointment(
        self,
        phone_number: str,
        client_name: str,
        service_name: str,
        date_time: str
    ) -> bool:
        """Recordatorio de 30 minutos para el estilista."""
        if not phone_number: return False
        message = (
            f"⏰ *Próximo cliente en 30 min*\n\n"
            f"👤 Cliente: {client_name}\n"
            f"✂️ Servicio: {service_name}\n"
            f"🕒 Hora: {date_time}\n\n"
            f"¡Casi es hora!"
        )
        return await self._notify_stylist(phone_number, message, "cliente en 30 minutos", client_name, service_name, date_time)
