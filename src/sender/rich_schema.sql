ALTER TABLE messages ADD COLUMN message_type TEXT NOT NULL DEFAULT 'text';
ALTER TABLE messages ADD COLUMN payload_json TEXT;

CREATE TABLE interactions (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    app_id TEXT NOT NULL,
    id TEXT NOT NULL,
    interaction_type INTEGER NOT NULL,
    target_type TEXT NOT NULL,
    target_openid TEXT NOT NULL,
    user_openid TEXT,
    button_id TEXT,
    button_data TEXT,
    received_at TEXT NOT NULL,
    ack_status TEXT NOT NULL DEFAULT 'attempting',
    UNIQUE (app_id, id)
);
CREATE INDEX idx_interactions_app_seq ON interactions(app_id, seq);
