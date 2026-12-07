CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER PRIMARY KEY,
    applied_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS targets (
    id TEXT PRIMARY KEY,                     -- 例如 tgt_01...
    app_id TEXT NOT NULL,
    target_type TEXT NOT NULL CHECK (target_type IN ('c2c', 'group')),
    openid TEXT NOT NULL,                    -- c2c 为 user_openid，group 为 group_openid
    alias TEXT,                              -- 未绑定为 NULL；绑定后同 app_id 内唯一
    local_enabled INTEGER NOT NULL DEFAULT 0 CHECK (local_enabled IN (0, 1)),
    relation_state TEXT NOT NULL DEFAULT 'active'
        CHECK (relation_state IN ('active', 'removed', 'unknown')),
    proactive_state TEXT NOT NULL DEFAULT 'unknown'
        CHECK (proactive_state IN ('allowed', 'rejected', 'unknown')),
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    bound_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (app_id, id),                     -- 供 messages 复合外键引用，强制同 AppID 隔离
    UNIQUE (app_id, target_type, openid),
    UNIQUE (app_id, alias)
);

CREATE INDEX IF NOT EXISTS idx_targets_app_alias ON targets (app_id, alias);
CREATE INDEX IF NOT EXISTS idx_targets_pending ON targets (app_id, bound_at, last_seen_at);

CREATE TABLE IF NOT EXISTS messages (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,   -- 严格单调入队次序，用于同目标 FIFO 决胜
    id TEXT NOT NULL UNIQUE,                 -- 对外暴露任务 ID，例如 msg_01...
    app_id TEXT NOT NULL,
    idempotency_key TEXT,                    -- 主动通知必填；被动回复为 NULL（由 received_events 去重）
    request_hash TEXT,                       -- SHA-256(canonical_json(target, text))
    mode TEXT NOT NULL CHECK (mode IN ('proactive', 'reply')),
    target_id TEXT NOT NULL,                 -- 创建时关联的 targets.id
    target_alias TEXT,                       -- 创建时快照的别名（未绑定回复可为 NULL）
    target_type TEXT NOT NULL CHECK (target_type IN ('c2c', 'group')),
    target_openid TEXT NOT NULL,             -- 创建时快照的 openid
    source_msg_id TEXT,                      -- 被动回复对应的平台 msg_id
    msg_seq INTEGER,                         -- 被动回复固定为 1
    content TEXT,                            -- 7 天后清理正文置 NULL
    content_purged_at TEXT,
    status TEXT NOT NULL CHECK (status IN (
        'queued', 'sending', 'retry_wait', 'sent', 'failed', 'unknown', 'expired'
    )),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_attempt_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    qq_msg_id TEXT,
    error_category TEXT,                     -- auth / permission / rate_limit / daily_quota / network / unknown / expired / ...
    qq_err_code INTEGER,
    qq_trace_id TEXT,
    error_message TEXT,                      -- 仅存简短技术错误，严禁包含消息正文
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (app_id, id),                     -- 供 received_events 复合外键引用
    UNIQUE (app_id, idempotency_key),
    FOREIGN KEY (app_id, target_id) REFERENCES targets (app_id, id)
);

CREATE INDEX IF NOT EXISTS idx_messages_app_status_exp
    ON messages (app_id, status, expires_at);
CREATE INDEX IF NOT EXISTS idx_messages_target_fifo
    ON messages (app_id, target_id, mode, status, seq);
CREATE INDEX IF NOT EXISTS idx_messages_cleanup
    ON messages (created_at, content_purged_at);

CREATE TABLE IF NOT EXISTS received_events (
    dedup_key TEXT PRIMARY KEY,              -- "{app_id}:{scene}:{openid}:{event_type}:{msg_id}"
    app_id TEXT NOT NULL,
    received_at TEXT NOT NULL,
    reply_message_id TEXT,
    FOREIGN KEY (app_id, reply_message_id) REFERENCES messages (app_id, id)
);

CREATE INDEX IF NOT EXISTS idx_received_events_app_time ON received_events (app_id, received_at);
