"""
Autoriza un correo Gmail en el panel de Agendita (admin u owner de un salón).

Uso:
  python -m scratch.create_user --email aurora@gmail.com --phone-id 123456789
  python -m scratch.create_user --email aurora@gmail.com --salon-id <uuid>
  python -m scratch.create_user --email yo@gmail.com --admin
"""
import argparse
import asyncio
import sys

from sqlalchemy import select

from db.connection import AsyncSessionLocal, init_db
from db.models import PanelUser, Salon


async def main():
    parser = argparse.ArgumentParser(description="Autoriza un correo Google en panel_users")
    parser.add_argument("--email", required=True, help="Correo Gmail a autorizar")
    parser.add_argument("--admin", action="store_true", help="Crear/actualizar como admin")
    parser.add_argument("--phone-id", help="wa_phone_number_id del salón")
    parser.add_argument("--salon-id", help="UUID del salón")
    args = parser.parse_args()

    email = args.email.strip().lower()
    if "@" not in email:
        sys.exit("❌ Correo inválido")
    if not args.admin and not (args.phone_id or args.salon_id):
        sys.exit("❌ Indica --admin o un salón (--phone-id / --salon-id)")

    await init_db()
    async with AsyncSessionLocal() as db:
        salon_id = None
        if not args.admin:
            if args.phone_id:
                res = await db.execute(select(Salon).where(Salon.wa_phone_number_id == args.phone_id.strip()))
                salon = res.scalar_one_or_none()
            else:
                salon = await db.get(Salon, args.salon_id.strip())
            if not salon:
                sys.exit("❌ Salón no encontrado")
            salon_id = salon.id

        res = await db.execute(select(PanelUser).where(PanelUser.email == email))
        user = res.scalar_one_or_none()
        created = user is None
        if created:
            user = PanelUser(email=email)
            db.add(user)

        user.role = "admin" if args.admin else "owner"
        user.salon_id = salon_id
        user.is_active = True
        await db.commit()
        print(f"✅ Usuario {'creado' if created else 'actualizado'}: {user.email} ({user.role}, salon_id={user.salon_id})")


if __name__ == "__main__":
    asyncio.run(main())
