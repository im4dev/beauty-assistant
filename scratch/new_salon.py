"""
Da de alta (o actualiza) un salón desde un archivo JSON: nombre, número de WhatsApp,
zona horaria, horario, estilistas y servicios. Ver scratch/salon_ejemplo.json.

Se identifica al salón por wa_phone_number_id (el "Identificador de número de
teléfono" que muestra Meta para ese número). Si ya existe, actualiza sus datos y
los estilistas/servicios con el mismo nombre; los que no aparecen en el archivo
se desactivan.

Uso:
  python -m scratch.new_salon salon.json
  python -m scratch.new_salon salon.json --dry-run      # solo valida
  docker exec -i beauty-assistant python -m scratch.new_salon - < salon.json
"""
import asyncio
import json
import sys
import unicodedata
import zoneinfo
from decimal import Decimal

from sqlalchemy import select

from db.connection import AsyncSessionLocal, init_db
from db.models import Salon, Service, Stylist
from services.availability import describe_business_hours, normalize_business_hours

DAYS = ["lunes", "martes", "miercoles", "jueves", "viernes", "sabado", "domingo"]


def _plain(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", text.lower()) if unicodedata.category(c) != "Mn")


def parse_config(data: dict) -> dict:
    """Valida el JSON y lo deja listo para guardar. Lanza ValueError con el problema."""
    for key in ("name", "wa_phone_number_id", "timezone", "hours", "stylists", "services"):
        if key not in data:
            raise ValueError(f"Falta el campo '{key}'")

    phone_id = str(data["wa_phone_number_id"]).strip()
    if not phone_id.isdigit():
        raise ValueError("wa_phone_number_id debe ser el ID numérico de Meta, no el número de teléfono con +")

    try:
        zoneinfo.ZoneInfo(data["timezone"])
    except Exception:
        raise ValueError(f"Zona horaria desconocida: {data['timezone']}")

    hours = {}
    for day, ranges in data["hours"].items():
        key = day if day in [str(d) for d in range(7)] else str(DAYS.index(_plain(day))) if _plain(day) in DAYS else None
        if key is None:
            raise ValueError(f"Día desconocido en hours: {day}")
        hours[key] = ranges
    hours = normalize_business_hours(hours)

    if not data["stylists"]:
        raise ValueError("Hace falta al menos un estilista: sin estilistas no hay disponibilidad")
    for s in data["stylists"]:
        if not s.get("name"):
            raise ValueError(f"Estilista sin nombre: {s}")

    if not data["services"]:
        raise ValueError("Hace falta al menos un servicio")
    for s in data["services"]:
        if not s.get("name") or not int(s.get("minutes", 0)) > 0 or s.get("price") is None:
            raise ValueError(f"Servicio incompleto (name, price, minutes): {s}")

    return {**data, "wa_phone_number_id": phone_id, "hours": hours}


async def upsert_salon(cfg: dict) -> tuple[Salon, bool]:
    async with AsyncSessionLocal() as db:
        res = await db.execute(select(Salon).where(Salon.wa_phone_number_id == cfg["wa_phone_number_id"]))
        salon = res.scalar_one_or_none()
        created = salon is None
        if created:
            salon = Salon(wa_phone_number_id=cfg["wa_phone_number_id"])
            db.add(salon)
        salon.name = cfg["name"]
        salon.timezone = cfg["timezone"]
        salon.business_hours = json.dumps(cfg["hours"])
        salon.is_active = True
        await db.flush()

        existing = {s.name: s for s in (await db.execute(select(Stylist).where(Stylist.salon_id == salon.id))).scalars()}
        listed = set()
        for s in cfg["stylists"]:
            stylist = existing.get(s["name"]) or Stylist(salon_id=salon.id, name=s["name"])
            stylist.phone_number = s.get("phone")
            stylist.specialty = s.get("specialty")
            stylist.is_active = True
            db.add(stylist)
            listed.add(s["name"])
        for name, stylist in existing.items():
            if name not in listed:
                stylist.is_active = False

        existing = {s.name: s for s in (await db.execute(select(Service).where(Service.salon_id == salon.id))).scalars()}
        listed = set()
        for s in cfg["services"]:
            service = existing.get(s["name"]) or Service(salon_id=salon.id, name=s["name"])
            service.category = s.get("category")
            service.price = Decimal(str(s["price"]))
            service.duration_minutes = int(s["minutes"])
            service.is_active = True
            db.add(service)
            listed.add(s["name"])
        for name, service in existing.items():
            if name not in listed:
                service.is_active = False

        await db.commit()
        return salon, created


async def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    if len(args) != 1:
        sys.exit(__doc__)
    raw = sys.stdin.read() if args[0] == "-" else open(args[0], encoding="utf-8").read()

    try:
        cfg = parse_config(json.loads(raw))
    except (ValueError, json.JSONDecodeError) as e:
        sys.exit(f"❌ {e}")

    print(f"Salón: {cfg['name']} (phone_number_id {cfg['wa_phone_number_id']}, {cfg['timezone']})")
    print(f"Horario: {describe_business_hours(json.dumps(cfg['hours']))}")
    print(f"{len(cfg['stylists'])} estilistas, {len(cfg['services'])} servicios")
    if "--dry-run" in sys.argv:
        print("✅ Archivo válido (no se guardó nada)")
        return

    await init_db()
    salon, created = await upsert_salon(cfg)
    print(f"✅ Salón {'creado' if created else 'actualizado'}: {salon.id}")


if __name__ == "__main__":
    asyncio.run(main())
