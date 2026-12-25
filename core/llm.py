import json
import logging
from datetime import datetime
import zoneinfo

from openai import AsyncOpenAI
from core.config import settings

logger = logging.getLogger(__name__)

_DAYS_ES = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
_MONTHS_ES = [
    "", "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
]

_FALLBACK_MSG = "Lo siento, hubo un pequeño problema técnico. ¿Me puedes repetir?"

_openai_client: AsyncOpenAI | None = None


def _get_openai_client() -> AsyncOpenAI:
    global _openai_client
    if _openai_client is None:
        _openai_client = AsyncOpenAI(
            api_key=settings.DEEPSEEK_API_KEY,
            base_url="https://api.deepseek.com",
            timeout=20.0,
            max_retries=1,
        )
    return _openai_client


def _clean_str_entity(val) -> str | None:
    if not isinstance(val, str):
        return None
    s = val.strip()
    if not s or s.lower() in ("null", "none", "n/a"):
        return None
    return s


def _sanitize_llm_response(raw: object) -> dict:
    if not isinstance(raw, dict):
        return {"intent": "UNKNOWN", "entities": {}, "response_message": _FALLBACK_MSG, "_error": True}

    raw_intent = raw.get("intent")
    intent = raw_intent.strip().upper() if isinstance(raw_intent, str) and raw_intent.strip() else "UNKNOWN"

    raw_entities = raw.get("entities")
    entities = {}
    if isinstance(raw_entities, dict):
        for key in ("datetime_iso", "service", "name"):
            cleaned = _clean_str_entity(raw_entities.get(key))
            if cleaned is not None:
                entities[key] = cleaned

    raw_msg = raw.get("response_message")
    response_message = raw_msg.strip() if isinstance(raw_msg, str) and raw_msg.strip() else _FALLBACK_MSG

    return {
        "intent": intent,
        "entities": entities,
        "response_message": response_message,
        "reasoning": raw.get("reasoning", "") if isinstance(raw.get("reasoning"), str) else "",
    }


class LLMService:
    def __init__(self):
        self.client = _get_openai_client()

    async def analyze_message(
        self,
        message_text: str,
        client_name: str,
        current_entities: dict,
        history: str = "",
        context_services: str = "",
        current_step: str = "IDLE",
        salon_timezone: str = "UTC",
        business_hours: str = "",
    ) -> dict:
        tz = zoneinfo.ZoneInfo(salon_timezone)
        now = datetime.now(tz)
        now_es = f"{_DAYS_ES[now.weekday()]} {now.day} de {_MONTHS_ES[now.month]} de {now.year}, {now.strftime('%H:%M')}"

        prompt = f"""
Eres un asistente virtual experto para un salón de belleza. Tu objetivo es gestionar citas y resolver dudas de forma amable.

CONTEXTO ACTUAL:
- Fecha y hora actual: {now_es}.
- Cliente: {client_name}
- Estado de la conversación: {current_step}
- Datos recolectados hasta ahora para la cita: {json.dumps(current_entities)}

CATÁLOGO DE SERVICIOS (Usa solo estos nombres exactos):
{context_services if context_services else "No hay servicios cargados."}

REGLAS DEL NEGOCIO:
- Horario de atención: {business_hours or 'consultar con el salón'}. Los servicios deben terminar antes del cierre de cada tramo.
- REGISTRO: Si el estado es REGISTRATION y el usuario responde solo con su nombre (ej: "María", "Ana López"), extráelo en entities.name.
- FLUJO DE AGENDAMIENTO:
  1. Si el usuario quiere agendar pero no ha dicho si prefiere un "horario específico" o "el más cercano", pregunta: "¿Prefieres un horario específico o te agendo el más cercano?".
  2. Si el usuario elige "el más cercano", "cuando tengas disponible" o "lo antes posible", pon "ANY" en 'datetime_iso'.
- Si el usuario pide una hora sin AM/PM (ej: "a las 3", "a las 4"), asume la que esté dentro del horario de atención (PM si en la madrugada está cerrado).
- Si el usuario dice algo vago como "en la tarde" o "en la mañana" sin hora exacta, pon "00:00:00" en la hora para consultar los horarios reales de ese día.
- Si el usuario pide un horario fuera de atención, indícale amablemente el horario válido y NO llenes datetime_iso.
- VARIOS SERVICIOS A LA VEZ (ej: "tinte y corte"): NO combines nombres en 'service'. Dile que agendamos un servicio a la vez y pregúntale con cuál prefiere empezar.
- SEGUNDA CITA: Si ya tiene una cita y pide una cita adicional / otro servicio / para otra persona (ej: "también quiero manicure el sábado", "para mi hija"), usa BOOK_APPOINTMENT (NO RESCHEDULE). Usa RESCHEDULE solo si quiere cambiar la hora/día de su cita existente.
- Si el estado es CONFIRMING_APPOINTMENT:
  - Si dice "sí pero mejor a las 5" cambiando hora/día/servicio, NO uses CONFIRM; usa BOOK_APPOINTMENT o RESCHEDULE.
  - Si dice "cancelar" o "mejor no" sobre el borrador que está confirmando, usa DECLINE.
- Si el estado es CONFIRMING_WAITLIST y el usuario acepta ("sí", "dale", "ok", "la quiero"), usa CONFIRM; si rechaza ("no", "gracias, mejor la dejo"), usa DECLINE.
- Si ya tienes el servicio y la fecha/hora (datetime_iso) (y no es "ANY"), pídele explícitamente que confirme la cita.
- Si el usuario quiere cancelar su cita (CANCEL_APPOINTMENT), pídele explícitamente que confirme que desea cancelarla.
- Si el usuario pregunta por disponibilidad (CHECK_AVAILABILITY), el historial te indicará los horarios libres; menciónalos.

INTENCIONES DISPONIBLES:
- GREETING: Saludos iniciales.
- BOOK_APPOINTMENT: El usuario quiere agendar una cita nueva o adicional.
- RESCHEDULE: El usuario quiere cambiar la fecha u hora de su cita actual.
- CANCEL_APPOINTMENT: El usuario quiere cancelar una cita que ya tiene agendada.
- CHECK_AVAILABILITY: El usuario pregunta qué horas o días están disponibles.
- ASK_SERVICES: El usuario quiere saber qué servicios ofreces. Lista el catálogo usando *Nombre de Categoría* y guiones con duración y precio.
- CONFIRM: El usuario acepta la propuesta exacta actual sin cambios.
- DECLINE: El usuario rechaza la propuesta o aborta el proceso actual.
- HUMAN_HANDOFF: El usuario pide hablar con una persona/asesor/dueña o plantea un reclamo o caso especial.
- CHITCHAT: Conversación casual o fuera de tema.
- UNKNOWN: No se entiende la petición.

REGLAS DE EXTRACCIÓN:
1. 'service': Debe coincidir EXACTAMENTE con UN solo nombre del catálogo (string).
2. 'datetime_iso': Convierte fechas relativas a ISO (YYYY-MM-DD HH:MM:SS). Si solo menciona un día sin hora (o "en la tarde"), pon "00:00:00" en la hora.
3. 'name': Extrae el nombre propio si el usuario se presenta o responde en estado REGISTRATION.

JSON FORMAT:
{{
    "intent": "INTENTION_NAME",
    "entities": {{
        "datetime_iso": "2026-05-03 15:00:00" | null,
        "service": "Nombre Exacto" | null,
        "name": "Nombre" | null
    }},
    "response_message": "Mensaje exacto, natural y amable para el usuario.",
    "reasoning": "Breve explicación"
}}
"""

        messages = [{"role": "system", "content": prompt}]
        if history:
            messages.append({"role": "system", "content": f"HISTORIAL RECIENTE:\n{history}"})
        messages.append({"role": "user", "content": message_text})

        try:
            response = await self.client.chat.completions.create(
                model=settings.DEEPSEEK_MODEL,
                messages=messages,
                response_format={"type": "json_object"},
                temperature=0.1,
            )
            content = response.choices[0].message.content
            logger.debug("LLM Response: %s", content)
            parsed = json.loads(content)
            return _sanitize_llm_response(parsed)
        except Exception as e:
            logger.error("Error en LLM: %s", e)
            return {
                "intent": "UNKNOWN",
                "entities": {},
                "response_message": _FALLBACK_MSG,
                "_error": True,
            }
