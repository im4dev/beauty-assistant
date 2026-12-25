import difflib
import json
import re
import unicodedata
import zoneinfo
from datetime import datetime, time, timedelta, date
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from db.models import (
    Appointment,
    AppointmentStatus,
    Salon,
    SalonScheduleOverride,
    Service,
    Stylist,
    StylistService,
)

# Horario si el salón no tiene uno propio: todos los días de 9:00 a 17:00 con
# almuerzo de 12:00 a 13:30 (lo que antes estaba fijo en el código).
DEFAULT_BUSINESS_HOURS = {str(d): [["09:00", "12:00"], ["13:30", "17:00"]] for d in range(7)}

DAY_NAMES = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]

SLOT_STEP_MINUTES = 30


def _normalize_service_key(text: str) -> str:
    nfd = "".join(
        ch for ch in unicodedata.normalize("NFD", text.strip().lower())
        if unicodedata.category(ch) != "Mn"
    )
    return re.sub(r"\s+", " ", nfd).strip()


async def resolve_service(db: AsyncSession, salon_id, raw_name: str | None) -> Service | None:
    """Resolve an active salon Service by exact, normalized (case/accent), or close typo match."""
    if not isinstance(raw_name, str):
        return None
    cleaned = raw_name.strip()
    if not cleaned:
        return None

    res = await db.execute(
        select(Service).where(Service.salon_id == salon_id, Service.is_active == True)
    )
    services = res.scalars().all()
    if not services:
        return None

    # 1. Exact match
    for svc in services:
        if svc.name == cleaned:
            return svc

    # 2. Case/accent/whitespace-normalized match
    target_key = _normalize_service_key(cleaned)
    by_key: dict[str, Service] = {}
    for svc in services:
        key = _normalize_service_key(svc.name)
        by_key.setdefault(key, svc)
    if target_key in by_key:
        return by_key[target_key]

    # 3. Close typo match (skip multi-service "X y Y" strings so combos never map to a single service)
    if " y " in target_key:
        return None
    matches = difflib.get_close_matches(target_key, list(by_key.keys()), n=1, cutoff=0.74)
    if matches:
        return by_key[matches[0]]
    return None


def parse_ranges_list(raw_list: list | None) -> list[tuple[time, time]]:
    if not raw_list:
        return []
    return sorted((time.fromisoformat(start), time.fromisoformat(end)) for start, end in raw_list)


def normalize_day_ranges(ranges: list, label: str = "día") -> list[list[str]]:
    """Valida una lista de tramos [["09:00", "12:00"], ...] y la devuelve ordenada sin solapes."""
    parsed = []
    for r in ranges or []:
        try:
            start, end = time.fromisoformat(r[0]), time.fromisoformat(r[1])
        except (ValueError, IndexError, TypeError):
            raise ValueError(f"Hora inválida en {label}: {r}")
        if start.tzinfo is not None or end.tzinfo is not None:
            raise ValueError(f"No incluyas zona horaria en {label}: {r}")
        start_hm = (start.hour, start.minute)
        end_hm = (end.hour, end.minute)
        if start_hm >= end_hm:
            raise ValueError(f"El tramo {r} en {label} cierra antes de abrir")
        parsed.append((time(start.hour, start.minute), time(end.hour, end.minute)))
    parsed.sort()
    for (_, prev_end), (next_start, _) in zip(parsed, parsed[1:]):
        if next_start < prev_end:
            raise ValueError(f"Tramos solapados en {label}")
    return [[s.strftime("%H:%M"), e.strftime("%H:%M")] for s, e in parsed]


def parse_business_hours(raw: str | None) -> dict[int, list[tuple[time, time]]]:
    """Convierte el JSON de Salon.business_hours en {día_semana: [(abre, cierra), ...]}."""
    data = DEFAULT_BUSINESS_HOURS
    if raw:
        try:
            data = json.loads(raw)
        except (TypeError, ValueError):
            print(f"⚠️ business_hours inválido, se usa el horario por defecto: {raw!r}")
    hours = {}
    for day in range(7):
        hours[day] = parse_ranges_list(data.get(str(day), []))
    return hours


def normalize_business_hours(hours: dict) -> dict:
    """
    Valida un horario {"0": [["09:00", "12:00"], ...], ...} y lo devuelve ordenado
    con los 7 días. Lanza ValueError si hay claves desconocidas, horas inválidas,
    invertidas o solapadas.
    """
    valid_keys = {str(d) for d in range(7)}
    unknown = set(hours.keys()) - valid_keys
    if unknown:
        raise ValueError(f"Días inválidos en el horario: {sorted(unknown)}")
    clean = {}
    for day in range(7):
        clean[str(day)] = normalize_day_ranges(
            hours.get(str(day), []),
            label=f"el día {DAY_NAMES[day].lower()}",
        )
    return clean


def describe_business_hours(raw: str | None) -> str:
    """Texto legible del horario, para el prompt del LLM y los mensajes al cliente."""
    hours = parse_business_hours(raw)
    lines = []
    for day in range(7):
        ranges = hours[day]
        text = ", ".join(f"{s.strftime('%H:%M')}-{e.strftime('%H:%M')}" for s, e in ranges) if ranges else "cerrado"
        lines.append(f"{DAY_NAMES[day]}: {text}")
    return "; ".join(lines)


class AvailabilityService:

    @staticmethod
    async def _get_salon(db: AsyncSession, salon_id) -> Salon | None:
        res = await db.execute(select(Salon).where(Salon.id == salon_id))
        return res.scalars().first()

    @staticmethod
    def _salon_tz(salon: Salon | None) -> zoneinfo.ZoneInfo:
        return zoneinfo.ZoneInfo(salon.timezone if salon and salon.timezone else "UTC")

    @staticmethod
    async def get_override(
        db: AsyncSession,
        salon_id,
        target_date: date,
    ) -> SalonScheduleOverride | None:
        res = await db.execute(
            select(SalonScheduleOverride).where(
                SalonScheduleOverride.salon_id == salon_id,
                SalonScheduleOverride.override_date == target_date,
            )
        )
        return res.scalar_one_or_none()

    @classmethod
    def _ranges_from_override(cls, override: SalonScheduleOverride) -> list[tuple[time, time]]:
        if override.is_closed:
            return []
        try:
            raw_list = json.loads(override.ranges_json) if override.ranges_json else []
        except (TypeError, ValueError):
            return []
        return parse_ranges_list(raw_list)

    @classmethod
    async def get_day_ranges(
        cls,
        db: AsyncSession,
        salon: Salon | None,
        target_date: date,
    ) -> tuple[list[tuple[time, time]], str | None]:
        if salon:
            override = await cls.get_override(db, salon.id, target_date)
            if override is not None:
                return cls._ranges_from_override(override), override.reason
        ranges = parse_business_hours(salon.business_hours if salon else None)[target_date.weekday()]
        return ranges, None

    @classmethod
    async def describe_upcoming_overrides(
        cls,
        db: AsyncSession,
        salon_id,
        from_date: date,
        days: int = 14,
    ) -> str:
        end_date = from_date + timedelta(days=days)
        res = await db.execute(
            select(SalonScheduleOverride)
            .where(
                SalonScheduleOverride.salon_id == salon_id,
                SalonScheduleOverride.override_date >= from_date,
                SalonScheduleOverride.override_date <= end_date,
            )
            .order_by(SalonScheduleOverride.override_date.asc())
        )
        rows = res.scalars().all()
        if not rows:
            return ""
        parts = []
        for ov in rows:
            day_label = ov.override_date.strftime("%d/%m")
            reason = f" ({ov.reason})" if ov.reason else ""
            if ov.is_closed:
                parts.append(f"{day_label}: cerrado{reason}")
            else:
                ranges = cls._ranges_from_override(ov)
                if ranges:
                    r_txt = ", ".join(f"{s.strftime('%H:%M')}-{e.strftime('%H:%M')}" for s, e in ranges)
                    parts.append(f"{day_label}: horario especial {r_txt}{reason}")
                else:
                    parts.append(f"{day_label}: cerrado{reason}")
        return "; ".join(parts)

    @classmethod
    def is_within_business_hours(
        cls,
        salon: Salon | None,
        requested_time: datetime,
        duration_mins: int = 60,
        override: SalonScheduleOverride | None = None,
    ):
        """La cita debe empezar y terminar dentro de un mismo tramo del horario del salón."""
        local = requested_time.astimezone(cls._salon_tz(salon)) if requested_time.tzinfo else requested_time
        start = local.time()
        end_dt = local + timedelta(minutes=duration_mins)

        if override is not None:
            ranges = cls._ranges_from_override(override)
            if not ranges:
                reason_suffix = f" ({override.reason})" if override.reason else ""
                return False, f"Lo siento, el salón estará cerrado el {local.strftime('%d/%m')}{reason_suffix}."
        else:
            ranges = parse_business_hours(salon.business_hours if salon else None)[local.weekday()]
            if not ranges:
                return False, f"Lo siento, el salón no atiende los {DAY_NAMES[local.weekday()].lower()}."

        for open_t, close_t in ranges:
            if open_t <= start and end_dt.date() == local.date() and end_dt.time() <= close_t:
                return True, "Disponible"

        horario = ", ".join(f"{s.strftime('%H:%M')} a {e.strftime('%H:%M')}" for s, e in ranges)
        return False, (
            f"Esa hora está fuera del horario de atención. Ese día atendemos de {horario}, "
            f"y el servicio ({duration_mins} min) tiene que terminar antes del cierre."
        )

    @staticmethod
    async def stylist_can_perform_service(db: AsyncSession, stylist_id, service_id) -> bool:
        """0 filas en stylist_services = realiza todos los servicios."""
        if not stylist_id or not service_id:
            return True
        res = await db.execute(
            select(StylistService.service_id).where(StylistService.stylist_id == stylist_id)
        )
        assigned = {str(x) for x in res.scalars().all()}
        if not assigned:
            return True
        return str(service_id) in assigned

    @staticmethod
    async def _get_active_stylist_ids(db: AsyncSession, salon_id, service_id=None) -> list:
        res = await db.execute(
            select(Stylist.id, Stylist.name)
            .where(Stylist.salon_id == salon_id, Stylist.is_active == True)
            .order_by(Stylist.name, Stylist.id)
        )
        stylists = list(res.all())
        if not stylists or service_id is None:
            return [sid for sid, _ in stylists]

        ids = [sid for sid, _ in stylists]
        map_res = await db.execute(
            select(StylistService.stylist_id, StylistService.service_id).where(
                StylistService.stylist_id.in_(ids)
            )
        )
        assigned_by_stylist: dict[str, set[str]] = {str(sid): set() for sid in ids}
        for st_id, sv_id in map_res.all():
            assigned_by_stylist[str(st_id)].add(str(sv_id))

        target_svc = str(service_id)
        eligible = []
        for sid, name in stylists:
            assigned = assigned_by_stylist[str(sid)]
            if not assigned or target_svc in assigned:
                # Specialist-first: estilistas con lista específica (y más acotada) primero
                priority = (0 if assigned else 1, len(assigned), (name or "").lower(), str(sid))
                eligible.append((priority, sid))

        eligible.sort(key=lambda item: item[0])
        return [sid for _, sid in eligible]

    @staticmethod
    def _find_free_stylist_id(
        stylist_ids: list,
        appointments: list,
        start: datetime,
        end: datetime,
        preferred_stylist_id=None,
    ):
        busy_ids = {
            str(appt.stylist_id)
            for appt in appointments
            if appt.start_time < end and appt.end_time > start
        }
        if preferred_stylist_id is not None:
            pref_str = str(preferred_stylist_id)
            for sid in stylist_ids:
                if str(sid) == pref_str and pref_str not in busy_ids:
                    return sid
        for sid in stylist_ids:
            if str(sid) not in busy_ids:
                return sid
        return None

    @classmethod
    async def find_available_stylist(
        cls,
        db: AsyncSession,
        salon_id: str,
        requested_time: datetime,
        duration_mins: int = 30,
        exclude_appointment_id=None,
        preferred_stylist_id=None,
        strict_stylist: bool = False,
        service_id=None,
    ):
        salon = await cls._get_salon(db, salon_id)
        if not salon:
            return False, "Salón no encontrado.", None

        tz = cls._salon_tz(salon)
        if requested_time.tzinfo is None:
            requested_time = requested_time.replace(tzinfo=tz)

        if requested_time <= datetime.now(tz):
            return False, "Esa fecha y hora ya pasaron. Por favor elige un horario futuro.", None

        local_date = requested_time.astimezone(tz).date()
        override = await cls.get_override(db, salon.id, local_date)

        # Primero validamos horario de negocio (respetando excepciones por fecha)
        is_ok, msg = cls.is_within_business_hours(salon, requested_time, duration_mins, override=override)
        if not is_ok:
            return False, msg, None

        end_time = requested_time + timedelta(minutes=duration_mins)

        all_active = await cls._get_active_stylist_ids(db, salon.id)
        if not all_active:
            return False, "No hay estilistas activos en este salón.", None

        stylist_ids = await cls._get_active_stylist_ids(db, salon.id, service_id=service_id) if service_id else all_active
        if not stylist_ids:
            return False, "Por el momento no tenemos estilistas disponibles para ese servicio.", None

        if strict_stylist and preferred_stylist_id is not None:
            pref_str = str(preferred_stylist_id)
            matched = [sid for sid in stylist_ids if str(sid) == pref_str]
            if not matched:
                return False, "El estilista seleccionado no realiza este servicio o no está disponible.", None
            candidate_ids = matched
        else:
            candidate_ids = stylist_ids

        query = select(Appointment).where(
            Appointment.salon_id == salon.id,
            Appointment.status == AppointmentStatus.SCHEDULED,
            Appointment.start_time < end_time,
            Appointment.end_time > requested_time,
        )
        if exclude_appointment_id:
            query = query.where(Appointment.id != exclude_appointment_id)

        res = await db.execute(query)
        overlapping_appts = res.scalars().all()

        free_stylist_id = cls._find_free_stylist_id(
            candidate_ids,
            overlapping_appts,
            requested_time,
            end_time,
            preferred_stylist_id=preferred_stylist_id,
        )
        if free_stylist_id is None:
            return False, "Lo sentimos, no hay estilistas disponibles en este horario.", None

        return True, "Disponible", free_stylist_id

    @classmethod
    async def check_availability(
        cls,
        db: AsyncSession,
        salon_id: str,
        requested_time: datetime,
        duration_mins: int = 30,
        exclude_appointment_id=None,
        stylist_id=None,
        service_id=None,
    ):
        is_ok, msg, _ = await cls.find_available_stylist(
            db,
            salon_id,
            requested_time,
            duration_mins,
            exclude_appointment_id=exclude_appointment_id,
            preferred_stylist_id=stylist_id,
            strict_stylist=bool(stylist_id),
            service_id=service_id,
        )
        return is_ok, msg

    @classmethod
    async def get_available_datetimes(
        cls,
        db: AsyncSession,
        salon_id: str,
        target_date: date,
        duration_mins: int = 30,
        exclude_appointment_id=None,
        service_id=None,
    ) -> list[datetime]:
        """Inicios de cita libres ese día (hora local del salón), cada SLOT_STEP_MINUTES."""
        salon = await cls._get_salon(db, salon_id)
        if not salon:
            return []
        tz = cls._salon_tz(salon)
        now_salon = datetime.now(tz)
        ranges, _ = await cls.get_day_ranges(db, salon, target_date)
        if not ranges:
            return []

        stylist_ids = await cls._get_active_stylist_ids(db, salon.id, service_id=service_id)
        if not stylist_ids:
            return []

        day_start = datetime.combine(target_date, time.min).replace(tzinfo=tz)
        day_end = datetime.combine(target_date, time.max).replace(tzinfo=tz)
        query = select(Appointment).where(
            Appointment.salon_id == salon.id,
            Appointment.status == AppointmentStatus.SCHEDULED,
            Appointment.start_time < day_end,
            Appointment.end_time > day_start,
        )
        if exclude_appointment_id:
            query = query.where(Appointment.id != exclude_appointment_id)

        res = await db.execute(query)
        appointments = res.scalars().all()

        available = []
        for open_t, close_t in ranges:
            current_dt = datetime.combine(target_date, open_t).replace(tzinfo=tz)
            closing_dt = datetime.combine(target_date, close_t).replace(tzinfo=tz)
            while current_dt + timedelta(minutes=duration_mins) <= closing_dt:
                slot_end = current_dt + timedelta(minutes=duration_mins)
                if current_dt > now_salon and cls._find_free_stylist_id(stylist_ids, appointments, current_dt, slot_end) is not None:
                    available.append(current_dt)
                current_dt += timedelta(minutes=SLOT_STEP_MINUTES)

        return available

    @classmethod
    async def get_available_slots(
        cls,
        db: AsyncSession,
        salon_id: str,
        target_date: date,
        duration_mins: int = 30,
        exclude_appointment_id=None,
        service_id=None,
    ) -> list[str]:
        slots = await cls.get_available_datetimes(
            db, salon_id, target_date, duration_mins, exclude_appointment_id, service_id=service_id
        )
        return [s.strftime("%I:%M %p") for s in slots]

    @classmethod
    async def find_next_slot(
        cls,
        db: AsyncSession,
        salon_id: str,
        from_dt: datetime,
        duration_mins: int = 30,
        exclude_appointment_id=None,
        days: int = 7,
        service_id=None,
    ) -> datetime | None:
        """Primer hueco libre desde from_dt, buscando en los próximos `days` días."""
        salon = await cls._get_salon(db, salon_id)
        if not salon:
            return None
        tz = cls._salon_tz(salon)
        ref = from_dt.astimezone(tz) if from_dt.tzinfo else from_dt.replace(tzinfo=tz)
        for i in range(days):
            day = (ref + timedelta(days=i)).date()
            for slot in await cls.get_available_datetimes(
                db, salon_id, day, duration_mins, exclude_appointment_id, service_id=service_id
            ):
                if slot > ref:
                    return slot
        return None
