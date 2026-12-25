from contextlib import asynccontextmanager
import asyncio
import logging

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from api import router as api_router
from core.config import settings
from db.connection import AsyncSessionLocal, init_db
from notifications.scheduler import ReminderScheduler
from webhooks.whatsapp import router as whatsapp_router

# Configuración básica de logging para ver logs en consola
logging.basicConfig(
    level=logging.INFO,
    format="%(levelname)s:     %(message)s"
)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Inicializar DB al arrancar
    if not settings.APP_SECRET:
        logging.getLogger(__name__).warning(
            "APP_SECRET está vacío: en producción los webhooks de Meta serán rechazados; "
            "en development la verificación HMAC queda omitida."
        )
    await init_db()
    
    # Iniciar scheduler de recordatorios como tarea de fondo
    scheduler = ReminderScheduler(AsyncSessionLocal)
    scheduler_task = asyncio.create_task(scheduler.start_background_task(interval_minutes=5))
    
    yield
    
    # Limpiar: cancelar tarea de scheduler al apagar
    scheduler_task.cancel()
    try:
        await scheduler_task
    except asyncio.CancelledError:
        pass


app = FastAPI(
    title="Beauty Assistant",
    description="Asistente de agendamiento para talleres de belleza",
    version="0.1.0",
    lifespan=lifespan,
)

# CORS para el dashboard
_allowed_origins = (
    [settings.PUBLIC_URL.rstrip("/")]
    if settings.PUBLIC_URL
    else ["http://localhost:8000", "http://127.0.0.1:8000", "http://127.0.0.1:8088"]
)
app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
 
app.include_router(whatsapp_router, prefix="/webhook", tags=["WhatsApp"])
app.include_router(api_router)

app.mount("/static", StaticFiles(directory="./static"), name="static")


@app.get("/health")
async def health():
    return {"status": "ok"}

@app.get("/")
async def root():
    return FileResponse('static/index.html')