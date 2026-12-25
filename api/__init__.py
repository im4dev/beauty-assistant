"""Aggregated FastAPI router for all /api/* dashboard endpoints."""
from fastapi import APIRouter

from api import admin, advisor, appointments, auth, schedule, services, stylists

router = APIRouter(prefix="/api", tags=["Dashboard"])

for sub in (auth, appointments, schedule, stylists, services, advisor, admin):
    router.include_router(sub.router)
