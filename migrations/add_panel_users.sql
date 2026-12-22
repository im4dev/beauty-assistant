-- Migración para cuentas de panel con Google OAuth2 (invite-only)
-- Idempotente: seguro de ejecutar múltiples veces en PostgreSQL / Supabase

CREATE TABLE IF NOT EXISTS panel_users (
    id UUID PRIMARY KEY,
    email VARCHAR(255) NOT NULL UNIQUE,
    name VARCHAR(255),
    google_sub VARCHAR(255) UNIQUE,
    role VARCHAR(20) NOT NULL DEFAULT 'owner',
    salon_id UUID REFERENCES salons(id),
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    created_at TIMESTAMP NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_panel_users_email ON panel_users (email);
CREATE INDEX IF NOT EXISTS idx_panel_users_salon_id ON panel_users (salon_id);
