import json
import zoneinfo
from datetime import datetime, time, timedelta, date
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select, func
from db.models import Appointment, AppointmentStatus, Salon, Stylist

# Horario si el salón no tiene uno propio: todos los días de 9:00 a 17:00 con
# almuerzo de 12:00 a 13:30 (lo que antes estaba fijo en el código).
DEFAULT_BUSINESS_HOURS = {str(d): [["09:00", "12:00"], ["13:30", "17:00"]] for d in range(7)}

DAY_NAMES = ["Lunes", "Martes", "Miércoles", "Jueves", "Viernes", "Sábado", "Domingo"]

SLOT_STEP_MINUTES = 30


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
        hours[day] = sorted(
            (time.fromisoformat(start), time.fromisoformat(end))
            for start, end in data.get(str(day), [])
        )
    return hours


def normalize_business_hours(hours: dict) -> dict:
    """
    Valida un horario {"0": [["09:00", "12:00"], ...], ...} y lo devuelve ordenado
    con los 7 días. Lanza ValueError si hay horas inválidas, invertidas o solapadas.
    """
    clean = {}
    for day in range(7):
        parsed = []
        for r in hours.get(str(day), []):
            try:
                start, end = time.fromisoformat(r[0]), time.fromisoformat(r[1])
            except (ValueError, IndexError, TypeError):
                raise ValueError(f"Hora inválida el día {day}: {r}")
            if start >= end:
                raise ValueError(f"El tramo {r} del día {day} cierra antes de abrir")
            parsed.append((start, end))
        parsed.sort()
        for (_, prev_end), (next_start, _) in zip(parsed, parsed[1:]):
            if next_start < prev_end:
                raise ValueError(f"Tramos solapados el día {day}")
        clean[str(day)] = [[s.strftime("%H:%M"), e.strftime("%H:%M")] for s, e in parsed]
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

    @classmethod
    def is_within_business_hours(cls, salon: Salon | None, requested_time: datetime, duration_mins: int = 60):
        """La cita debe empezar y terminar dentro de un mismo tramo del horario del salón."""
        local = requested_time.astimezone(cls._salon_tz(salon)) if requested_time.tzinfo else requested_time
        start = local.time()
        end_dt = local + timedelta(minutes=duration_mins)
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
    def _max_concurrent(appointments, start: datetime, end: datetime) -> int:
        """Pico de citas simultáneas dentro de [start, end), probando cada 15 minutos."""
        check_time = start
        max_concurrent = 0
        while check_time < end:
            current = sum(1 for appt in appointments if appt.start_time <= check_time < appt.end_time)
            max_concurrent = max(max_concurrent, current)
            check_time += timedelta(minutes=15)
        return max_concurrent

    @staticmethod
    async def _count_stylists(db: AsyncSession, salon_id) -> int:
        res = await db.execute(
            select(func.count(Stylist.id)).where(Stylist.salon_id == salon_id, Stylist.is_active == True)
        )
        return res.scalar() or 0

    @classmethod
    async def check_availability(cls, db: AsyncSession, salon_id: str, requested_time: datetime, duration_mins: int = 30, exclude_appointment_id=None):
        salon = await cls._get_salon(db, salon_id)
        if requested_time.tzinfo is None:
            requested_time = requested_time.replace(tzinfo=cls._salon_tz(salon))

        # Primero validamos horario de negocio
        is_ok, msg = cls.is_within_business_hours(salon, requested_time, duration_mins)
        if not is_ok:
            return False, msg

        end_time = requested_time + timedelta(minutes=duration_mins)

        total_stylists = await cls._count_stylists(db, salon_id)
        if total_stylists == 0:
            return False, "No hay estilistas activos en este salón."

        query = select(Appointment).where(
            Appointment.salon_id == salon_id,
            Appointment.status == AppointmentStatus.SCHEDULED,
            Appointment.start_time < end_time,
            Appointment.end_time > requested_time
        )
        if exclude_appointment_id:
            query = query.where(Appointment.id != exclude_appointment_id)

        res = await db.execute(query)
        overlapping_appts = res.scalars().all()

        if cls._max_concurrent(overlapping_appts, requested_time, end_time) >= total_stylists:
            return False, "Lo sentimos, no hay estilistas disponibles en este horario."

        return True, "Disponible"

    @classmethod
    async def get_available_datetimes(cls, db: AsyncSession, salon_id: str, target_date: date, duration_mins: int = 30, exclude_appointment_id=None) -> list[datetime]:
        """Inicios de cita libres ese día (hora local del salón), cada SLOT_STEP_MINUTES."""
        salon = await cls._get_salon(db, salon_id)
        tz = cls._salon_tz(salon)
        now_salon = datetime.now(tz)
        ranges = parse_business_hours(salon.business_hours if salon else None)[target_date.weekday()]
        if not ranges:
            return []

        total_stylists = await cls._count_stylists(db, salon_id)

        day_start = datetime.combine(target_date, time.min).replace(tzinfo=tz)
        day_end = datetime.combine(target_date, time.max).replace(tzinfo=tz)
        query = select(Appointment).where(
            Appointment.salon_id == salon_id,
            Appointment.status == AppointmentStatus.SCHEDULED,
            Appointment.start_time <= day_end,
            Appointment.end_time >= day_start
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
                # Evitamos slots en el pasado si es hoy
                if current_dt > now_salon and cls._max_concurrent(appointments, current_dt, slot_end) < total_stylists:
                    available.append(current_dt)
                current_dt += timedelta(minutes=SLOT_STEP_MINUTES)

        return available

    @classmethod
    async def get_available_slots(cls, db: AsyncSession, salon_id: str, target_date: date, duration_mins: int = 30, exclude_appointment_id=None) -> list[str]:
        slots = await cls.get_available_datetimes(db, salon_id, target_date, duration_mins, exclude_appointment_id)
        return [s.strftime("%I:%M %p") for s in slots]

    @classmethod
    async def find_next_slot(cls, db: AsyncSession, salon_id: str, from_dt: datetime, duration_mins: int = 30, exclude_appointment_id=None, days: int = 7) -> datetime | None:
        """Primer hueco libre desde from_dt, buscando en los próximos `days` días."""
        for i in range(days):
            day = (from_dt + timedelta(days=i)).date()
            for slot in await cls.get_available_datetimes(db, salon_id, day, duration_mins, exclude_appointment_id):
                if slot > from_dt:
                    return slot
        return None
