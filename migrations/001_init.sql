-- All *_at columns are UTC epoch milliseconds. Conversion to IST happens at the API edge.

CREATE TABLE api_clients (
    id          INTEGER PRIMARY KEY,
    name        TEXT    NOT NULL UNIQUE,
    key_hash    TEXT    NOT NULL UNIQUE,
    role        TEXT    NOT NULL CHECK (role IN ('admin', 'sender')),
    created_at  INTEGER NOT NULL
);

CREATE TABLE templates (
    id                   INTEGER PRIMARY KEY,
    name                 TEXT    NOT NULL,
    channel              TEXT    NOT NULL CHECK (channel IN ('email', 'sms', 'whatsapp')),
    subject              TEXT,
    body                 TEXT    NOT NULL,
    variables            TEXT    NOT NULL,          -- JSON: {"name": "type"}
    provider_template_id TEXT,                      -- DLT (SMS) or Meta (WhatsApp) template id
    version              INTEGER NOT NULL DEFAULT 1,
    active               INTEGER NOT NULL DEFAULT 1,
    created_at           INTEGER NOT NULL,
    updated_at           INTEGER NOT NULL
);
CREATE UNIQUE INDEX ux_templates_active_name ON templates (name, channel) WHERE active = 1;

CREATE TABLE notifications (
    id               INTEGER PRIMARY KEY,
    client_id        INTEGER NOT NULL REFERENCES api_clients (id),
    template_id      INTEGER NOT NULL REFERENCES templates (id),
    template_version INTEGER NOT NULL,
    channel          TEXT    NOT NULL CHECK (channel IN ('email', 'sms', 'whatsapp')),
    recipient        TEXT    NOT NULL,
    subject          TEXT,                          -- rendered at enqueue time
    body             TEXT    NOT NULL,              -- rendered at enqueue time
    status           TEXT    NOT NULL DEFAULT 'queued'
                     CHECK (status IN ('queued', 'processing', 'retrying', 'sent', 'dead', 'cancelled')),
    attempts         INTEGER NOT NULL DEFAULT 0,
    max_attempts     INTEGER NOT NULL CHECK (max_attempts BETWEEN 1 AND 10),
    next_attempt_at  INTEGER NOT NULL,
    lease_token      TEXT,
    lease_expires_at INTEGER,
    last_error       TEXT,
    provider_msg_id  TEXT,
    idempotency_key  TEXT,
    request_hash     TEXT,
    created_at       INTEGER NOT NULL,
    updated_at       INTEGER NOT NULL,
    sent_at          INTEGER
);
CREATE UNIQUE INDEX ux_notifications_idempotency
    ON notifications (client_id, idempotency_key) WHERE idempotency_key IS NOT NULL;
-- Worker: next due job per channel.
CREATE INDEX ix_notifications_due
    ON notifications (channel, next_attempt_at, id) WHERE status IN ('queued', 'retrying');
-- Worker: recover jobs abandoned by a crashed worker.
CREATE INDEX ix_notifications_lease ON notifications (lease_expires_at) WHERE status = 'processing';
-- API list filters.
CREATE INDEX ix_notifications_status ON notifications (status, id DESC);
CREATE INDEX ix_notifications_channel ON notifications (channel, id DESC);

CREATE TABLE delivery_attempts (
    id              INTEGER PRIMARY KEY,
    notification_id INTEGER NOT NULL REFERENCES notifications (id),
    attempt_no      INTEGER NOT NULL,
    outcome         TEXT    NOT NULL CHECK (outcome IN ('sent', 'transient_error', 'permanent_error', 'lease_expired')),
    error           TEXT,
    started_at      INTEGER NOT NULL,
    finished_at     INTEGER NOT NULL
);
CREATE INDEX ix_attempts_notification ON delivery_attempts (notification_id, id);

CREATE TABLE dead_letters (
    id              INTEGER PRIMARY KEY,
    notification_id INTEGER NOT NULL REFERENCES notifications (id),
    reason          TEXT    NOT NULL CHECK (reason IN ('permanent_error', 'max_attempts_exhausted')),
    error           TEXT    NOT NULL,
    attempts        INTEGER NOT NULL,
    created_at      INTEGER NOT NULL,
    requeued_at     INTEGER
);
CREATE INDEX ix_dead_letters_open ON dead_letters (id DESC) WHERE requeued_at IS NULL;
CREATE UNIQUE INDEX ux_dead_letters_open_notification
    ON dead_letters (notification_id) WHERE requeued_at IS NULL;

CREATE TABLE rate_limits (
    channel    TEXT    PRIMARY KEY CHECK (channel IN ('email', 'sms', 'whatsapp')),
    capacity   INTEGER NOT NULL CHECK (capacity >= 1),     -- burst size
    per_minute INTEGER NOT NULL CHECK (per_minute >= 1),   -- sustained rate
    tokens     REAL    NOT NULL,
    updated_at INTEGER NOT NULL
);
