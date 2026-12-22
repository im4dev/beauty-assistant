-- Migración para Modo Asesor (handoff humano + mini-chat en panel)
-- Idempotente: seguro de ejecutar múltiples veces en PostgreSQL / Supabase

ALTER TABLE salons
ADD COLUMN IF NOT EXISTS owner_phone VARCHAR(50);

ALTER TABLE session_states
ADD COLUMN IF NOT EXISTS human_mode BOOLEAN NOT NULL DEFAULT FALSE;

ALTER TABLE session_states
ADD COLUMN IF NOT EXISTS human_mode_updated_at TIMESTAMP;

CREATE TABLE IF NOT EXISTS chat_messages (
    id UUID PRIMARY KEY,
    salon_id UUID NOT NULL REFERENCES salons(id),
    wa_id VARCHAR(50) NOT NULL,
    sender VARCHAR(20) NOT NULL,
    body TEXT NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_chat_messages_salon_wa_created
ON chat_messages (salon_id, wa_id, created_at);
