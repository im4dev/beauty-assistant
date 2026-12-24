-- Tablas para habilidades por estilista y excepciones de horario por fecha.
-- Regla: si una estilista no tiene filas en stylist_services, realiza todos los servicios del salón.

CREATE TABLE IF NOT EXISTS stylist_services (
    stylist_id UUID NOT NULL REFERENCES stylists(id) ON DELETE CASCADE,
    service_id UUID NOT NULL REFERENCES services(id) ON DELETE CASCADE,
    PRIMARY KEY (stylist_id, service_id)
);

CREATE TABLE IF NOT EXISTS salon_schedule_overrides (
    id UUID PRIMARY KEY,
    salon_id UUID NOT NULL REFERENCES salons(id) ON DELETE CASCADE,
    override_date DATE NOT NULL,
    is_closed BOOLEAN NOT NULL DEFAULT TRUE,
    ranges_json TEXT,
    reason VARCHAR(200),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_salon_override_date UNIQUE (salon_id, override_date)
);

CREATE INDEX IF NOT EXISTS ix_salon_schedule_overrides_salon_id
    ON salon_schedule_overrides (salon_id);
