"""Panel-initiated single-appointment move and bulk-shift logic."""
from datetime import date, datetime, time as dt_time, timedelta
import json
import logging
import uuid

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from db.models import Appointment, AppointmentStatus, ChatMessage, Salon, SessionState, Stylist
from notifications.sender import NotificationSender
from services.availability import AvailabilityService

logger = logging.getLogger(__name__)


class PanelActionError(Exception):
    """Domain error carrying an HTTP-equivalent status code and user message."""

    def __init__(self, status_code: int, detail: str):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


async def is_within_24h_window(db: AsyncSession, salon_id, wa_id: str) -> bool:
    """True if the client sent a message within the last 23h50m (10-min safety margin)."""
    res = await db.execute(
        select(ChatMessage.created_at)
        .where(
            ChatMessage.salon_id == salon_id,
            ChatMessage.wa_id == wa_id,
            ChatMessage.sender == "client",
        )
        .order_by(ChatMessage.created_at.desc())
        .limit(1)
    )
    latest = res.scalar_one_or_none()
    if not latest:
        return False
    return (datetime.utcnow() - latest) < timedelta(hours=23, minutes=50)


async def record_bot_notice_in_session(db: AsyncSession, salon_id, wa_id: str, message_text: str):
    """Store a move/shift notice in SessionState so the bot has context for short replies."""
    res = await db.execute(
        select(SessionState).where(SessionState.salon_id == salon_id, SessionState.wa_id == wa_id)
    )
    session = res.scalar_one_or_none()
    if not session:
        session = SessionState(
            wa_id=wa_id,
            salon_id=salon_id,
            current_step="IDLE",
            context_data="{}",
            human_mode=False,
        )
        db.add(session)

    try:
        ctx = json.loads(session.context_data) if session.context_data else {}
    except (TypeError, ValueError):
        ctx = {}
    if not isinstance(ctx, dict):
        ctx = {}

    last_messages = ctx.get("last_messages")
    if not isinstance(last_messages, list):
        last_messages = []
    last_messages.append({"role": "assistant", "content": message_text})
    if len(last_messages) > 10:
        last_messages = last_messages[-10:]
    ctx["last_messages"] = last_messages

    for stale_key in (
        "datetime_iso",
        "service",
        "offered_slot",
        "waitlist_id",
        "move_up_appointment_id",
        "is_move_up",
    ):
        ctx.pop(stale_key, None)

    session.context_data = json.dumps(ctx)
    session.current_step = "IDLE"


async def _notify_and_record_client_move(
    db: AsyncSession,
    sender: NotificationSender,
    salon_id: uuid.UUID,
    client_obj,
    service_label: str,
    old_fmt: str,
    new_fmt: str,
    reason: str | None,
) -> bool:
    """Send move notice respecting Meta's 24h window and record ChatMessage + SessionState."""
    within_24h = await is_within_24h_window(db, salon_id, client_obj.wa_id)
    text_msg = sender.appointment_moved_text(
        client_name=client_obj.name or "",
        service_name=service_label,
        old_date_time=old_fmt,
        new_date_time=new_fmt,
        reason=reason,
    )
    sent = await sender.notify_client_appointment_moved(
        phone_number=client_obj.wa_id,
        client_name=client_obj.name or "",
        service_name=service_label,
        old_date_time=old_fmt,
        new_date_time=new_fmt,
        reason=reason,
        within_24h=within_24h,
    )
    if not sent:
        return False

    db.add(ChatMessage(
        salon_id=salon_id,
        wa_id=client_obj.wa_id,
        sender="advisor",
        body=text_msg,
    ))
    await record_bot_notice_in_session(db, salon_id, client_obj.wa_id, text_msg)
    return True


async def move_appointment(
    db: AsyncSession,
    salon_id: uuid.UUID,
    appointment_id: uuid.UUID,
    target_date: date,
    target_time: dt_time,
    target_stylist_id: uuid.UUID | None,
    notify_client: bool,
    reason: str | None,
) -> dict:
    """Move a single scheduled appointment from the dashboard panel."""
    salon_res = await db.execute(select(Salon).where(Salon.id == salon_id).with_for_update())
    salon = salon_res.scalars().first()
    if not salon:
        raise PanelActionError(404, "Salón no encontrado")

    res = await db.execute(
        select(Appointment)
        .options(joinedload(Appointment.client), joinedload(Appointment.stylist), joinedload(Appointment.service))
        .where(Appointment.id == appointment_id, Appointment.salon_id == salon.id)
    )
    appointment = res.unique().scalar_one_or_none()
    if not appointment:
        raise PanelActionError(404, "Cita no encontrada")
    if appointment.status != AppointmentStatus.SCHEDULED:
        raise PanelActionError(409, "Solo se pueden mover citas programadas")

    tz = AvailabilityService._salon_tz(salon)
    new_start_time = datetime.combine(target_date, target_time).replace(tzinfo=tz)
    duration_mins = max(1, int(round((appointment.end_time - appointment.start_time).total_seconds() / 60)))
    new_end_time = new_start_time + timedelta(minutes=duration_mins)

    is_ok, msg, assigned_stylist_id = await AvailabilityService.find_available_stylist(
        db,
        salon.id,
        new_start_time,
        duration_mins,
        exclude_appointment_id=appointment.id,
        preferred_stylist_id=target_stylist_id or appointment.stylist_id,
        strict_stylist=bool(target_stylist_id),
        service_id=appointment.service_id,
    )
    if not is_ok:
        raise PanelActionError(409, msg)

    old_start = appointment.start_time
    old_stylist_id = appointment.stylist_id
    appt_id_str = str(appointment.id)
    client_obj = appointment.client
    client_wa_id = client_obj.wa_id if client_obj else None
    client_name = (client_obj.name or "") if client_obj else ""
    client_label = client_obj.name if client_obj and client_obj.name else "Cliente"
    service_label = appointment.service_name or (appointment.service.name if appointment.service else "tu servicio")
    old_fmt = old_start.astimezone(tz).strftime("%d/%m a las %H:%M")
    new_fmt = new_start_time.astimezone(tz).strftime("%d/%m a las %H:%M")
    clean_reason = (reason or "").strip() or None

    appointment.start_time = new_start_time
    appointment.end_time = new_end_time
    appointment.stylist_id = assigned_stylist_id
    appointment.reminder_24h_sent = False
    appointment.reminder_1h_sent = False
    appointment.reminder_stylist_30min_sent = False
    await db.commit()

    client_notified = False
    salon_id_val = salon.id
    sender = NotificationSender(salon)
    if notify_client and client_wa_id:
        try:
            class _ClientRef:
                wa_id = client_wa_id
                name = client_name

            if await _notify_and_record_client_move(
                db, sender, salon_id_val, _ClientRef, service_label, old_fmt, new_fmt, clean_reason
            ):
                client_notified = True
                await db.commit()
        except Exception as e:
            logger.error(f"Error notificando movimiento de cita al cliente: {e}")
            try:
                await db.rollback()
            except Exception:
                pass

    try:
        if str(assigned_stylist_id) != str(old_stylist_id):
            old_stylist = await db.get(Stylist, old_stylist_id)
            new_stylist = await db.get(Stylist, assigned_stylist_id)
            if old_stylist and old_stylist.phone_number:
                await sender.notify_stylist_appointment_cancelled(
                    phone_number=old_stylist.phone_number,
                    client_name=client_label,
                    date_time=old_fmt,
                    service_name=service_label,
                )
            if new_stylist and new_stylist.phone_number:
                await sender.notify_stylist_new_appointment(
                    phone_number=new_stylist.phone_number,
                    client_name=client_label,
                    service_name=service_label,
                    date_time=new_fmt,
                )
        else:
            stylist_obj = await db.get(Stylist, assigned_stylist_id)
            if stylist_obj and stylist_obj.phone_number:
                await sender.notify_stylist_appointment_rescheduled(
                    phone_number=stylist_obj.phone_number,
                    client_name=client_label,
                    old_date_time=old_fmt,
                    new_date_time=new_fmt,
                    service_name=service_label,
                )
    except Exception as e:
        logger.error(f"Error notificando movimiento de cita a la estilista: {e}")

    return {
        "id": appt_id_str,
        "start_time": new_start_time.isoformat(),
        "end_time": new_end_time.isoformat(),
        "stylist_id": str(assigned_stylist_id),
        "client_notified": client_notified,
    }


async def shift_appointments(
    db: AsyncSession,
    salon_id: uuid.UUID,
    target_date: date,
    from_time: dt_time,
    offset_minutes: int,
    filter_stylist_id: uuid.UUID | None,
    notify_clients: bool,
    reason: str | None,
    dry_run: bool,
) -> dict:
    """Bulk-shift scheduled appointments from a cutoff time forward/backward."""
    salon_stmt = select(Salon).where(Salon.id == salon_id)
    if not dry_run:
        salon_stmt = salon_stmt.with_for_update()
    salon_res = await db.execute(salon_stmt)
    salon = salon_res.scalars().first()
    if not salon:
        raise PanelActionError(404, "Salón no encontrado")

    tz = AvailabilityService._salon_tz(salon)
    now_salon = datetime.now(tz)
    from_dt = datetime.combine(target_date, from_time).replace(tzinfo=tz)
    effective_from = max(from_dt, now_salon)
    day_start = datetime.combine(target_date, dt_time.min).replace(tzinfo=tz)
    day_end = day_start + timedelta(days=1)

    res = await db.execute(
        select(Appointment)
        .options(joinedload(Appointment.client), joinedload(Appointment.stylist), joinedload(Appointment.service))
        .where(
            Appointment.salon_id == salon.id,
            Appointment.status == AppointmentStatus.SCHEDULED,
            Appointment.start_time >= day_start,
            Appointment.start_time < day_end,
        )
        .order_by(Appointment.start_time.asc())
    )
    day_appts = res.unique().scalars().all()

    targets = []
    untouched = []
    for apt in day_appts:
        local_start = apt.start_time.astimezone(tz)
        matches_stylist = (filter_stylist_id is None) or (str(apt.stylist_id) == str(filter_stylist_id))
        if matches_stylist and local_start >= effective_from:
            targets.append(apt)
        else:
            untouched.append(apt)

    if not targets:
        return {"shifted_count": 0, "notified_count": 0, "warnings": [], "appointments": []}

    delta = timedelta(minutes=offset_minutes)
    override = await AvailabilityService.get_override(db, salon.id, target_date)
    proposed = []
    warnings = []

    for apt in targets:
        old_start = apt.start_time.astimezone(tz)
        new_start = old_start + delta
        new_end = apt.end_time.astimezone(tz) + delta

        if new_start.date() != target_date or new_end.date() != target_date:
            raise PanelActionError(
                409,
                f"El desplazamiento cruza de día para la cita de {apt.client.name if apt.client else 'cliente'} ({old_start.strftime('%H:%M')}).",
            )
        if offset_minutes < 0 and new_start <= now_salon:
            raise PanelActionError(
                409,
                f"No se puede adelantar al pasado la cita de {apt.client.name if apt.client else 'cliente'} ({old_start.strftime('%H:%M')}).",
            )

        for other in untouched:
            if str(other.stylist_id) != str(apt.stylist_id):
                continue
            other_start = other.start_time.astimezone(tz)
            other_end = other.end_time.astimezone(tz)
            if new_start < other_end and new_end > other_start:
                other_client = other.client.name if other.client and other.client.name else "otra cliente"
                raise PanelActionError(
                    409,
                    f"La cita movida ({new_start.strftime('%H:%M')}) se cruza con {other_client} "
                    f"({other_start.strftime('%H:%M')}–{other_end.strftime('%H:%M')}).",
                )

        duration_mins = max(1, int(round((new_end - new_start).total_seconds() / 60)))
        in_hours, _ = AvailabilityService.is_within_business_hours(salon, new_start, duration_mins, override=override)
        if not in_hours:
            cname = apt.client.name if apt.client and apt.client.name else "Cliente"
            warnings.append(f"{cname} quedaría fuera del horario habitual ({new_start.strftime('%H:%M')}–{new_end.strftime('%H:%M')}).")

        proposed.append((apt, old_start, new_start, new_end))

    summary_items = [
        {
            "id": str(apt.id),
            "client_name": (apt.client.name or apt.client.wa_id) if apt.client else "Sin cliente",
            "old_time": old_s.strftime("%H:%M"),
            "new_time": new_s.strftime("%H:%M"),
            "stylist_name": apt.stylist.name if apt.stylist else "Sin estilista",
        }
        for apt, old_s, new_s, _ in proposed
    ]

    if dry_run:
        return {
            "shifted_count": len(proposed),
            "notified_count": 0,
            "warnings": warnings,
            "appointments": summary_items,
        }

    shift_items = [
        {
            "id": str(apt.id),
            "client_wa_id": apt.client.wa_id if apt.client else None,
            "client_name": (apt.client.name or "") if apt.client else "",
            "client_label": apt.client.name if apt.client and apt.client.name else "Cliente",
            "service_label": apt.service_name or (apt.service.name if apt.service else "tu servicio"),
            "stylist_phone": apt.stylist.phone_number if apt.stylist else None,
            "old_fmt": old_s.strftime("%d/%m a las %H:%M"),
            "new_fmt": new_s.strftime("%d/%m a las %H:%M"),
        }
        for apt, old_s, new_s, _ in proposed
    ]

    for apt, _, new_s, new_e in proposed:
        apt.start_time = new_s
        apt.end_time = new_e
        apt.reminder_1h_sent = False
        apt.reminder_stylist_30min_sent = False
        if (new_s - now_salon) > timedelta(hours=24):
            apt.reminder_24h_sent = False
    await db.commit()

    notified_count = 0
    salon_id_val = salon.id
    clean_reason = (reason or "").strip() or None
    sender = NotificationSender(salon)
    if notify_clients:
        for item in shift_items:
            if not item["client_wa_id"]:
                continue
            try:
                class _ClientRef:
                    wa_id = item["client_wa_id"]
                    name = item["client_name"]

                sent = await _notify_and_record_client_move(
                    db,
                    sender,
                    salon_id_val,
                    _ClientRef,
                    item["service_label"],
                    item["old_fmt"],
                    item["new_fmt"],
                    clean_reason,
                )
                if sent:
                    await db.commit()
                    notified_count += 1
            except Exception as e:
                logger.error(f"Error notificando desplazamiento de cita {item['id']}: {e}")
                try:
                    await db.rollback()
                except Exception:
                    pass

    # Notificar estilistas afectadas (best-effort)
    for item in shift_items:
        try:
            if item["stylist_phone"]:
                await sender.notify_stylist_appointment_rescheduled(
                    phone_number=item["stylist_phone"],
                    client_name=item["client_label"],
                    old_date_time=item["old_fmt"],
                    new_date_time=item["new_fmt"],
                    service_name=item["service_label"],
                )
        except Exception as e:
            logger.error(f"Error notificando desplazamiento a estilista de cita {item['id']}: {e}")

    return {
        "shifted_count": len(proposed),
        "notified_count": notified_count,
        "warnings": warnings,
        "appointments": summary_items,
    }
