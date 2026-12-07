CREATE TABLE message_batches (
    id TEXT PRIMARY KEY,
    app_id TEXT NOT NULL,
    idempotency_key TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (app_id, id),
    UNIQUE (app_id, idempotency_key)
);

CREATE INDEX idx_message_batches_cleanup ON message_batches (app_id, created_at);

CREATE TABLE message_batch_items (
    app_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    position INTEGER NOT NULL,
    message_id TEXT NOT NULL,
    PRIMARY KEY (app_id, batch_id, position),
    UNIQUE (app_id, message_id),
    FOREIGN KEY (app_id, batch_id) REFERENCES message_batches (app_id, id) ON DELETE CASCADE,
    FOREIGN KEY (app_id, message_id) REFERENCES messages (app_id, id)
);
