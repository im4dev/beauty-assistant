from core.config import settings
import httpx

class WhatsAppClient:
    def __init__(self, phone_number_id: str | None = None):
        """phone_number_id: número del salón que envía; si falta se usa WHATSAPP_PHONE_ID."""
        self.token = settings.WA_ACCESS_TOKEN
        self.phone_number_id = phone_number_id or settings.WHATSAPP_PHONE_ID
        self.base_url = f"https://graph.facebook.com/{settings.WA_API_VERSION}/{self.phone_number_id}/messages"

    async def _post(self, payload: dict):
        headers = {
            "Authorization": f"Bearer {self.token}",
            "Content-Type": "application/json",
        }
        async with httpx.AsyncClient(timeout=15.0) as client:
            try:
                response = await client.post(self.base_url, json=payload, headers=headers)
                response.raise_for_status()
                return response.json()
            except httpx.HTTPStatusError as e:
                print(f"❌ Error enviando a WhatsApp ({self.phone_number_id}): {e.response.status_code} {e.response.text}")
                return None
            except Exception as e:
                print(f"❌ Error enviando a WhatsApp ({self.phone_number_id}): {str(e)}")
                return None

    async def send_typing_indicator(self, message_id: str):
        """Marca el mensaje como leído y muestra 'escribiendo...' (máx. 25 s o hasta responder)."""
        return await self._post({
            "messaging_product": "whatsapp",
            "status": "read",
            "message_id": message_id,
            "typing_indicator": {"type": "text"},
        })

    async def send_text_message(self, to_phone: str, message: str):
        """Texto libre: Meta solo lo entrega si el destinatario escribió en las últimas 24 h."""
        return await self._post({
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_phone,
            "type": "text",
            "text": {"preview_url": False, "body": message[:4096]},
        })

    async def send_reply_buttons(
        self,
        to_phone: str,
        body: str,
        buttons: list[tuple[str, str]],
    ):
        """Botones de respuesta rápida (máx. 3 botones, título máx. 20 caracteres)."""
        formatted = [
            {"type": "reply", "reply": {"id": btn_id, "title": title[:20]}}
            for btn_id, title in buttons[:3]
        ]
        return await self._post({
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_phone,
            "type": "interactive",
            "interactive": {
                "type": "button",
                "body": {"text": body[:1024]},
                "action": {"buttons": formatted},
            },
        })

    async def send_template_message(self, to_phone: str, template_name: str, params: list[str], language: str = "es"):
        """Plantilla aprobada en Meta: se entrega aunque la ventana de 24 h esté cerrada."""
        return await self._post({
            "messaging_product": "whatsapp",
            "recipient_type": "individual",
            "to": to_phone,
            "type": "template",
            "template": {
                "name": template_name,
                "language": {"code": language},
                "components": [{
                    "type": "body",
                    # Meta rechaza parámetros vacíos o con saltos de línea
                    "parameters": [
                        {"type": "text", "text": (" ".join(str(p).split()) if p is not None else "") or "-"}
                        for p in params
                    ],
                }],
            },
        })
