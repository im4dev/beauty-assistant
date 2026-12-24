from pydantic_settings import BaseSettings

class Settings(BaseSettings):
    # Entorno
    ENV: str = "development"

    # WhatsApp / Meta
    VERIFY_TOKEN: str           # El token que pusiste en Meta Developers
    APP_SECRET: str = ""        # App Secret de tu app en Meta
    WA_ACCESS_TOKEN: str        # Token de acceso permanente de WhatsApp
    WHATSAPP_PHONE_ID: str 
    WA_API_VERSION: str = "v24.0"  # Versión de la Graph API de Meta

    # Plantillas de Meta para avisos fuera de la ventana de 24 h (ver docs/plantillas-whatsapp.md).
    # Si están vacías se envía texto libre, que Meta solo entrega dentro de la ventana.
    WA_TEMPLATE_LANG: str = "es"
    WA_TEMPLATE_REMINDER: str = ""   # recordatorio de cita al cliente
    WA_TEMPLATE_STYLIST: str = ""    # avisos de agenda al estilista
    WA_TEMPLATE_OFFER: str = ""      # oferta de horario liberado (lista de espera / adelanto)
    WA_TEMPLATE_RESCHEDULE: str = "" # aviso al cliente cuando se mueve/desplaza una cita

    # DeepSeek
    DEEPSEEK_API_KEY: str
    DEEPSEEK_MODEL: str = "deepseek-chat"

    # Base de datos
    DATABASE_URL: str = "sqlite+aiosqlite:///./beauty.db"
    SUPABASE_URL: str = ""
    SUPABASE_KEY: str = "" 

    # Servidor
    PORT: int = 8000

    # Credenciales del dashboard
    DASHBOARD_USERNAME: str
    DASHBOARD_PASSWORD: str
    SECRET_KEY: str = ""         # Firma de tokens del dashboard (si está vacío se deriva de DASHBOARD_PASSWORD)
    TOKEN_TTL_HOURS: int = 12

    # Google OAuth2 (cuentas por salón sin contraseñas)
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    PUBLIC_URL: str = ""         # Ej: https://beauty.apeiriumx.com

    class Config:
        env_file = ".env"
        env_file_encoding = "utf-8"
        extra = "ignore"


settings = Settings()