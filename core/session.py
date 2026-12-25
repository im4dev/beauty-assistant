import json
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from db.models import SessionState

HUMAN_MODE_TIMEOUT_HOURS = 4

_RETURN_TO_BOT_PHRASES = {
    "volver al bot",
    "regresar al bot",
    "activar bot",
    "modo bot",
    "hablar con el bot",
    "volver al asistente",
    "regresar al asistente",
    "activar asistente",
}


def is_human_mode_active(session: SessionState, now: datetime | None = None) -> bool:
    """Devuelve True si el modo asesor está encendido y no ha expirado por inactividad."""
    if not getattr(session, "human_mode", False):
        return False
    ref = session.human_mode_updated_at or session.updated_at
    if ref is None:
        return True
    current = now or datetime.utcnow()
    # Convertir a UTC naive antes de comparar para evitar desfases con zonas distintas
    if ref.tzinfo is not None:
        ref = ref.astimezone(timezone.utc).replace(tzinfo=None)
    if current.tzinfo is not None:
        current = current.astimezone(timezone.utc).replace(tzinfo=None)
    return (current - ref) < timedelta(hours=HUMAN_MODE_TIMEOUT_HOURS)


def is_return_to_bot_command(text: str) -> bool:
    """Detecta frases explícitas para salir del modo asesor y volver al bot."""
    if not text:
        return False
    normalized = "".join(
        ch for ch in unicodedata.normalize("NFD", text.lower())
        if unicodedata.category(ch) != "Mn"
    )
    cleaned = re.sub(r"[^a-z0-9\s]", " ", normalized)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if not cleaned or len(cleaned) > 80:
        return False
    return any(phrase in cleaned for phrase in _RETURN_TO_BOT_PHRASES)


class SessionManager:
    def __init__(self, db_session: AsyncSession):
        self.db = db_session

    async def get_or_create(self, wa_id: str, salon_id: str):
        result = await self.db.execute(
            select(SessionState).where(SessionState.wa_id == wa_id, SessionState.salon_id == salon_id)
        )
        session_state = result.scalar_one_or_none()

        if not session_state:
            session_state = SessionState(
                wa_id=wa_id,
                salon_id=salon_id,
                current_step="START",
                context_data="{}",
                human_mode=False,
            )
            self.db.add(session_state)
            try:
                await self.db.flush()
            except IntegrityError:
                await self.db.rollback()
                retry = await self.db.execute(
                    select(SessionState).where(SessionState.wa_id == wa_id, SessionState.salon_id == salon_id)
                )
                session_state = retry.scalar_one()

        return session_state

    async def update_step(self, session_state: SessionState, step: str, context: dict = None):
        session_state.current_step = step
        if context is not None:
            old_context = json.loads(session_state.context_data) if session_state.context_data else {}
            old_context.update(context)
            session_state.context_data = json.dumps(old_context)

        await self.db.commit()

    async def update_session(self, session, step: str, context: dict = None):
        session.current_step = step
        if context:
            existing_data = json.loads(session.context_data) if session.context_data else {}
            existing_data.update(context)
            session.context_data = json.dumps(existing_data)

        self.db.add(session)
        await self.db.commit()
        await self.db.refresh(session)
