import asyncio
import hashlib
import json
import logging
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Event
from uuid import uuid4

from .commands import CommandReply
from .config import Settings
from .message_content import message_body
from .models import ConfigError, QQEvent, QQInteraction, SendResult, TargetType

log = logging.getLogger(__name__)
_ACTIVE = "('queued', 'retry_wait', 'sending')"
_WAITING = "('queued', 'retry_wait')"
_TERMINAL = "('sent', 'failed', 'unknown', 'expired')"
_RELATION = {"FRIEND_ADD": "active", "FRIEND_DEL": "removed",
             "GROUP_ADD_ROBOT": "active", "GROUP_DEL_ROBOT": "removed"}
_PROACTIVE = {"C2C_MSG_REJECT": "rejected", "C2C_MSG_RECEIVE": "allowed",
              "GROUP_MSG_REJECT": "rejected", "GROUP_MSG_RECEIVE": "allowed"}


def stamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat(timespec="microseconds")


class OperationError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class Repository:
    """SQLite operations, confined to the Storage worker thread and one AppID."""

    def __init__(self, db: sqlite3.Connection, settings: Settings, stopping: Event) -> None:
        self.db = db
        self.app_id = settings.qq_app_id
        self.limit = settings.outbox_limit
        self.reserve = settings.reply_reserve
        self.ttl = settings.message_ttl_seconds
        self.stopping = stopping

    @contextmanager
    def _write(self, *, admitting: bool = False):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            if admitting:
                self._require_running()
            yield
            if admitting:
                self._require_running()

    def _require_running(self) -> None:
        if self.stopping.is_set():
            raise OperationError(503, "SERVICE_UNAVAILABLE", "服务正在停止")

    def _one(self, sql, *args):
        return self.db.execute(sql, (self.app_id, *args)).fetchone()

    def _execute(self, sql, *args):
        return self.db.execute(sql, (self.app_id, *args))

    @staticmethod
    def _target(row):
        return {**dict(row), "local_enabled": bool(row["local_enabled"])}

    @staticmethod
    def _available(row) -> bool:
        return bool(row["local_enabled"] and row["relation_state"] != "removed"
                    and row["proactive_state"] != "rejected")

    def targets(self, pending: bool | None) -> list[dict]:
        clause = {None: "", True: "AND bound_at IS NULL", False: "AND bound_at IS NOT NULL"}[pending]
        return [self._target(row) for row in self._execute(f"""
            SELECT id,target_type,openid,alias,local_enabled,relation_state,proactive_state,
                   first_seen_at,last_seen_at,bound_at FROM targets WHERE app_id=? {clause}
            ORDER BY last_seen_at DESC,id
        """)]

    def bind(self, candidate: str, alias: str, now: datetime) -> dict:
        with self._write(admitting=True):
            row = self._one("SELECT * FROM targets WHERE app_id=? AND id=?", candidate)
            if row is None:
                raise OperationError(404, "NOT_FOUND", "接收对象不存在")
            if row["bound_at"] is not None or self._one(
                "SELECT id FROM targets WHERE app_id=? AND alias=?", alias
            ):
                raise OperationError(409, "CONFLICT", "候选已绑定或别名已占用")
            return self._target(self._set_binding(candidate, alias, stamp(now)))

    def _set_binding(self, candidate: str, alias: str, at: str):
        self.db.execute("""
            UPDATE targets SET alias=?,local_enabled=1,bound_at=?,updated_at=? WHERE app_id=? AND id=?
        """, (alias, at, at, self.app_id, candidate))
        return self._one("SELECT * FROM targets WHERE app_id=? AND id=?", candidate)

    def _bind_command(self, target, alias: str, at: str):
        if target["target_type"] != TargetType.C2C:
            return target, "请在与机器人的单聊中发送 /bind <QQ号或别名>。"
        if target["bound_at"] is not None:
            if target["alias"] != alias:
                return target, f"当前已绑定为 {target['alias']}，不能通过 /bind 更换别名。"
            if not target["local_enabled"]:
                return target, f"已绑定：{alias}，但接收已被停用，请联系管理员启用。"
        elif self._one("SELECT id FROM targets WHERE app_id=? AND alias=?", alias):
            return target, "绑定失败：别名已被占用，请换一个。"
        else:
            target = self._set_binding(target["id"], alias, at)
        return target, f"绑定成功：{alias}\n发送通知时使用 /v1/messages?target={alias}。"

    def enable(self, alias: str, enabled: bool, now: datetime) -> dict:
        with self._write(admitting=True):
            if not self.db.execute("""
                UPDATE targets SET local_enabled=?,updated_at=? WHERE app_id=? AND alias=?
            """, (enabled, stamp(now), self.app_id, alias)).rowcount:
                raise OperationError(404, "NOT_FOUND", "接收对象不存在")
            return self._target(self._one("SELECT * FROM targets WHERE app_id=? AND alias=?", alias))

    def message(self, task_id: str) -> dict:
        row = self._one("""
            SELECT id,target_alias,mode,message_type,status,attempts,qq_msg_id,error_category,
                   qq_err_code,qq_trace_id,created_at,updated_at,expires_at
            FROM messages WHERE app_id=? AND id=?
        """, task_id)
        if row is None:
            raise OperationError(404, "NOT_FOUND", "发送任务不存在")
        return dict(row)

    def ping(self) -> None:
        self.db.execute("SELECT version FROM schema_version").fetchone()

    def status(self) -> dict:
        counts = dict.fromkeys(("queued", "sending", "retry_wait", "unknown"), 0)
        counts.update({row[0]: row[1] for row in self._execute("""
            SELECT status,COUNT(*) FROM messages WHERE app_id=?
            AND status IN ('queued','sending','retry_wait','unknown') GROUP BY status
        """)})
        row = self._one("""
            SELECT error_category AS category,qq_err_code,updated_at AS at
            FROM messages WHERE app_id=? AND error_category IS NOT NULL ORDER BY updated_at DESC,seq DESC LIMIT 1
        """)
        return {"queue": counts, "last_error": dict(row) if row else None}

    def _expire(self, now: str) -> None:
        self.db.execute(f"""
            UPDATE messages SET status='expired',error_category='expired',updated_at=?
            WHERE app_id=? AND status IN {_WAITING} AND expires_at<=?
        """, (now, self.app_id, now))

    def _has_room(self, now: str, *, reserve: int = 0, needed: int = 1) -> bool:
        self._expire(now)
        count = self._one(f"SELECT COUNT(*) FROM messages WHERE app_id=? AND status IN {_ACTIVE}")[0]
        return count + needed <= self.limit - reserve

    def _enqueue(self, target, content, now, expires, *, source_id=None, key=None, digest=None) -> str:
        body = message_body(content)
        task_id = f"msg_{uuid4().hex}"
        self.db.execute("""
            INSERT INTO messages(id,app_id,idempotency_key,request_hash,mode,target_id,target_alias,
                target_type,target_openid,source_msg_id,msg_seq,content,status,next_attempt_at,expires_at,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'queued',?,?,?,?)
        """, (task_id, self.app_id, key, digest, "proactive" if source_id is None else "reply",
              target["id"], target["alias"], target["target_type"], target["openid"], source_id,
              None if source_id is None else 1, body.get("text", ""), now, expires, now, now))
        if set(body) != {"text"}:
            self.db.execute("UPDATE messages SET message_type=?,payload_json=? WHERE app_id=? AND id=?",
                            (body.get("type", "text"), json.dumps(body, ensure_ascii=False), self.app_id, task_id))
        return task_id

    def enqueue(self, alias: str, text: str | dict, key: str, now: datetime, allows) -> tuple[int, dict]:
        body = json.dumps({"target": alias, **message_body(text)}, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        digest = hashlib.sha256(body.encode()).hexdigest()
        with self._write(admitting=True):
            if self._one("SELECT id FROM message_batches WHERE app_id=? AND idempotency_key=?", key):
                raise OperationError(409, "IDEMPOTENCY_CONFLICT", "幂等键已用于不同请求")
            existing = self._one("SELECT id,request_hash FROM messages WHERE app_id=? AND idempotency_key=?", key)
            if existing:
                if existing["request_hash"] != digest:
                    raise OperationError(409, "IDEMPOTENCY_CONFLICT", "幂等键已用于不同请求")
                return 200, self.message(existing["id"])
            target = self._one("SELECT * FROM targets WHERE app_id=? AND alias=?", alias)
            if target is None:
                raise OperationError(404, "NOT_FOUND", "接收对象不存在")
            if not self._available(target) or not allows(target["target_type"], target["openid"]):
                raise OperationError(403, "TARGET_UNAVAILABLE", "接收对象当前不可用")
            if not self._has_room(stamp(now), reserve=self.reserve):
                # Commit expiry updates even when there is still no room.
                return 429, {}
            task_id = self._enqueue(target, text, stamp(now), stamp(now + timedelta(seconds=self.ttl)),
                                    key=key, digest=digest)
            return 202, {"id": task_id, "status": "queued"}

    def enqueue_openids(self, openids: list[str], text: str | dict, key: str, now: datetime, allows) -> tuple[int, dict]:
        # Recipient order and repetitions do not change the logical request.
        openids = sorted(set(openids))
        body = json.dumps({"openids": openids, **message_body(text)}, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        digest = hashlib.sha256(body.encode()).hexdigest()
        at = stamp(now)
        with self._write(admitting=True):
            if self._one("SELECT id FROM messages WHERE app_id=? AND idempotency_key=?", key):
                raise OperationError(409, "IDEMPOTENCY_CONFLICT", "幂等键已用于不同请求")
            existing = self._one("SELECT id,request_hash FROM message_batches WHERE app_id=? AND idempotency_key=?", key)
            if existing:
                if existing["request_hash"] != digest:
                    raise OperationError(409, "IDEMPOTENCY_CONFLICT", "幂等键已用于不同请求")
                rows = self._execute("""
                    SELECT m.id,m.target_openid FROM message_batch_items i
                    JOIN messages m ON (m.app_id,m.id)=(i.app_id,i.message_id)
                    WHERE i.app_id=? AND i.batch_id=? ORDER BY i.position
                """, existing["id"]).fetchall()
                return 200, {"items": [{"openid": row["target_openid"], **self.message(row["id"])} for row in rows]}

            targets = []
            for openid in openids:
                target = self._one("SELECT * FROM targets WHERE app_id=? AND target_type='c2c' AND openid=?", openid)
                if target is None:
                    raise OperationError(404, "NOT_FOUND", "存在未发现的单聊接收对象，整批未入队")
                if target["bound_at"] is None or not self._available(target) or not allows(TargetType.C2C, openid):
                    raise OperationError(403, "TARGET_UNAVAILABLE", "存在未绑定、停用或不可用的接收对象，整批未入队")
                targets.append(target)
            if not self._has_room(at, reserve=self.reserve, needed=len(targets)):
                return 429, {}

            batch_id = f"batch_{uuid4().hex}"
            self.db.execute("""
                INSERT INTO message_batches(id,app_id,idempotency_key,request_hash,created_at) VALUES (?,?,?,?,?)
            """, (batch_id, self.app_id, key, digest, at))
            items = []
            for position, target in enumerate(targets):
                task_id = self._enqueue(target, text, at, stamp(now + timedelta(seconds=self.ttl)))
                self.db.execute("""
                    INSERT INTO message_batch_items(app_id,batch_id,position,message_id) VALUES (?,?,?,?)
                """, (self.app_id, batch_id, position, task_id))
                items.append({"openid": target["openid"], "id": task_id, "status": "queued"})
            return 202, {"items": items}

    def receive_interaction(self, event: QQInteraction, now: datetime) -> bool:
        with self._write(admitting=True):
            inserted = self.db.execute("""
                INSERT OR IGNORE INTO interactions(app_id,id,interaction_type,target_type,target_openid,
                    user_openid,button_id,button_data,received_at) VALUES (?,?,?,?,?,?,?,?,?)
            """, (self.app_id, event.id, event.interaction_type, event.target_type, event.target_openid,
                  event.user_openid, event.button_id, event.button_data, stamp(now))).rowcount
            if not inserted:
                # Dispatches are serial. A replay of an unfinished ACK means its result was lost;
                # do not retry it or let it block the polling cursor until the process restarts.
                self.db.execute("""
                    UPDATE interactions SET ack_status='unknown' WHERE app_id=? AND id=? AND ack_status='attempting'
                """, (self.app_id, event.id))
            return bool(inserted)

    def finish_interaction(self, interaction_id: str, status: str) -> None:
        with self._write():
            self.db.execute("UPDATE interactions SET ack_status=? WHERE app_id=? AND id=?",
                            (status, self.app_id, interaction_id))

    def interactions(self, after: int, limit: int) -> list[dict]:
        return [dict(row) for row in self._execute("""
            SELECT seq,id,interaction_type,target_type,target_openid,user_openid,button_id,button_data,
                   received_at,ack_status FROM interactions WHERE app_id=?1 AND seq>?2 AND ack_status!='attempting'
            AND seq<COALESCE((SELECT MIN(seq) FROM interactions WHERE app_id=?1 AND ack_status='attempting'),
                            9223372036854775807) ORDER BY seq LIMIT ?3
        """, after, limit)]

    def receive(self, event: QQEvent, reply: CommandReply | None, now: datetime) -> None:
        at = stamp(now)
        expires = stamp(reply.expires_at) if reply else None
        with self._write(admitting=True):
            event_id = event.msg_id or event.event_id
            if event_id:
                dedup = json.dumps((self.app_id, event.target_type, event.openid, event.event_type, event_id))
                inserted = self.db.execute("""
                    INSERT OR IGNORE INTO received_events(dedup_key,app_id,received_at) VALUES (?,?,?)
                """, (dedup, self.app_id, at)).rowcount
                if not inserted:
                    return
            else:
                dedup = None
            relation = _RELATION.get(event.event_type)
            proactive = _PROACTIVE.get(event.event_type)
            initial_relation = relation or ("active" if event.msg_id else "unknown")
            self.db.execute("""
                INSERT INTO targets(id,app_id,target_type,openid,relation_state,proactive_state,
                                    first_seen_at,last_seen_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?)
                ON CONFLICT(app_id,target_type,openid) DO UPDATE SET
                    last_seen_at=excluded.last_seen_at,updated_at=excluded.updated_at,
                    relation_state=COALESCE(?,targets.relation_state),
                    proactive_state=COALESCE(?,targets.proactive_state)
            """, (f"tgt_{uuid4().hex}", self.app_id, event.target_type, event.openid,
                  initial_relation, proactive or "unknown", at, at, at, relation, proactive))
            if reply is None or event.msg_id is None or expires <= at:
                return
            target = self._one("SELECT * FROM targets WHERE app_id=? AND target_type=? AND openid=?",
                               event.target_type, event.openid)
            if not self._has_room(at):
                log.warning("QQ command ignored: reply queue full")
                return
            content = reply.content
            if reply.bind_alias is not None:
                target, content = self._bind_command(target, reply.bind_alias, at)
            task_id = self._enqueue(target, content, at, expires, source_id=event.msg_id)
            self._execute("UPDATE received_events SET reply_message_id=?2 WHERE app_id=?1 AND dedup_key=?3",
                          task_id, dedup)

    def recover(self, now: datetime) -> None:
        with self._write():
            self._execute("UPDATE interactions SET ack_status='unknown' WHERE app_id=? AND ack_status='attempting'")
            self.db.execute("""
                UPDATE messages SET status='unknown',error_category='process_crash_during_send',updated_at=?
                WHERE app_id=? AND status='sending'
            """, (stamp(now), self.app_id))
            self._expire(stamp(now))

    def claim(self, now: datetime, clock: float, ready: bool, blocked: dict[tuple[str, str], float],
              proactive_after: float, rate_after: float, allows) -> dict | None:
        at = stamp(now)
        with self._write():
            self._expire(at)
            if self.stopping.is_set() or not ready or clock < rate_after:
                return None
            heads = self._execute(f"""
                WITH heads AS (
                    SELECT id,ROW_NUMBER() OVER(PARTITION BY target_id,mode ORDER BY seq) AS position
                    FROM messages WHERE app_id=? AND status IN {_ACTIVE}
                )
                SELECT m.*,t.local_enabled,t.relation_state,t.proactive_state FROM heads
                JOIN messages m ON m.id=heads.id JOIN targets t ON (m.app_id,m.target_id)=(t.app_id,t.id)
                WHERE position=1 AND m.status IN {_WAITING} AND m.next_attempt_at<=?
                ORDER BY CASE mode WHEN 'reply' THEN 0 ELSE 1 END,m.seq
            """, at).fetchall()
            for row in heads:
                if not allows(row["target_type"], row["target_openid"]):
                    continue
                if row["mode"] == "proactive":
                    if not self._available(row):
                        self.db.execute("""
                            UPDATE messages SET status='failed',error_category='target_unavailable',updated_at=?
                            WHERE app_id=? AND id=?
                        """, (at, self.app_id, row["id"]))
                        continue
                    if clock < proactive_after:
                        continue
                if clock < blocked.get((row["mode"], row["target_id"]), 0):
                    continue
                self.db.execute("""
                    UPDATE messages SET status='sending',attempts=attempts+1,updated_at=? WHERE app_id=? AND id=?
                """, (at, self.app_id, row["id"]))
                return {**dict(row), "attempts": row["attempts"] + 1}
        return None

    def expire(self, now: datetime) -> None:
        with self._write():
            self._expire(stamp(now))

    def release_before_send(self, task: dict) -> None:
        with self._write():
            self.db.execute("""
                UPDATE messages SET status=?,attempts=attempts-1,updated_at=?
                WHERE app_id=? AND id=? AND status='sending'
            """, (task["status"], task["updated_at"], self.app_id, task["id"]))

    def finish(self, task: dict, result: SendResult, now: datetime, status: str,
               category: str | None, retry_at: datetime | None = None) -> None:
        at = stamp(now)
        with self._write():
            self.db.execute("""
                UPDATE messages SET status=?,updated_at=?,next_attempt_at=?,qq_msg_id=?,
                                    error_category=?,qq_err_code=?,qq_trace_id=?
                WHERE app_id=? AND id=? AND status='sending'
            """, (status, at, stamp(retry_at) if retry_at else at, result.qq_msg_id,
                  category, result.err_code, result.trace_id, self.app_id, task["id"]))

    def cleanup(self, now: datetime) -> None:
        at = stamp(now)
        week = stamp(now - timedelta(days=7))
        month = stamp(now - timedelta(days=30))
        with self._write():
            self._expire(at)
            self._execute("DELETE FROM interactions WHERE app_id=? AND received_at<=?", week)
            self.db.execute(f"""
                UPDATE messages SET content=NULL,payload_json=NULL,content_purged_at=? WHERE app_id=? AND created_at<=?
                AND status IN {_TERMINAL} AND (content IS NOT NULL OR payload_json IS NOT NULL)
            """, (at, self.app_id, week))
            self._execute("""
                DELETE FROM received_events WHERE app_id=?1 AND (received_at<=?2 OR reply_message_id IN (
                    SELECT id FROM messages WHERE app_id=?1 AND created_at<=?3
                    AND status IN ('sent','failed','unknown','expired')
                ))
            """, week, month)
            # Retain a batch and all its items until every delivery has finished.
            self._execute(f"""
                DELETE FROM message_batches WHERE app_id=? AND created_at<=? AND NOT EXISTS (
                    SELECT 1 FROM message_batch_items i
                    JOIN messages m ON (m.app_id,m.id)=(i.app_id,i.message_id)
                    WHERE i.app_id=message_batches.app_id AND i.batch_id=message_batches.id
                    AND m.status NOT IN {_TERMINAL}
                )
            """, month)
            self._execute(f"""
                DELETE FROM messages WHERE app_id=? AND created_at<=? AND status IN {_TERMINAL}
                AND NOT EXISTS (
                    SELECT 1 FROM message_batch_items i WHERE i.app_id=messages.app_id AND i.message_id=messages.id
                )
            """, month)
            self._execute("""
                DELETE FROM targets WHERE app_id=? AND bound_at IS NULL AND last_seen_at<=? AND NOT EXISTS (
                    SELECT 1 FROM messages WHERE messages.app_id=targets.app_id AND messages.target_id=targets.id
                )
            """, week)


class Storage:
    def __init__(self, settings: Settings, stopping: Event) -> None:
        self.settings = settings
        self.stopping = stopping
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sender-db")
        self._db: sqlite3.Connection | None = None

    def _open(self) -> Repository:
        database = self.settings.data_dir / "sender.db"
        try:
            os.close(os.open(database, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600))
        except OSError:
            raise ConfigError("无法打开 SQLite 数据库") from None
        db = sqlite3.connect(database, timeout=2)
        self._db = db
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not tables:
            schema = Path(__file__).with_name("schema.sql").read_text(encoding="utf-8")
            batch_schema = Path(__file__).with_name("batch_schema.sql").read_text(encoding="utf-8")
            rich_schema = Path(__file__).with_name("rich_schema.sql").read_text(encoding="utf-8")
            with db:
                db.executescript("BEGIN IMMEDIATE;\n" + schema + "\n" + batch_schema + "\n" + rich_schema)
                db.execute("INSERT INTO schema_version VALUES (3,?)", (stamp(datetime.now(UTC)),))
            versions = [3]
        else:
            if "schema_version" not in tables:
                raise ConfigError("SQLite 数据库缺少 schema_version")
            versions = [row[0] for row in db.execute("SELECT version FROM schema_version ORDER BY version")]
            if versions not in ([1], [2], [3]):
                raise ConfigError("SQLite 数据库版本与当前程序不兼容")
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
            raise ConfigError("SQLite 数据库完整性检查失败")
        if versions != [3]:
            self._migrate(db, database, versions[0])
        if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise ConfigError("SQLite 无法启用 WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        repo = Repository(db, self.settings, self.stopping)
        now = datetime.now(UTC)
        repo.recover(now)
        repo.cleanup(now)
        return repo

    @staticmethod
    def _migrate(db: sqlite3.Connection, database: Path, version: int) -> None:
        backup_path = database.with_name(f"sender.db.v{version}-{uuid4().hex}.bak")
        try:
            os.close(os.open(backup_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            backup = sqlite3.connect(backup_path)
            try:
                db.backup(backup)
            finally:
                backup.close()
        except OSError:
            raise ConfigError(f"无法备份 SQLite v{version}，已取消升级") from None
        files = (["batch_schema.sql"] if version == 1 else []) + ["rich_schema.sql"]
        schema = "\n".join(Path(__file__).with_name(name).read_text(encoding="utf-8") for name in files)
        with db:
            db.executescript("BEGIN IMMEDIATE;\n" + schema)
            db.execute("UPDATE schema_version SET version=3,applied_at=? WHERE version=?", (stamp(datetime.now(UTC)), version))
        log.info("SQLite schema migrated from v%s to v3; backup=%s", version, backup_path.name)

    async def __aenter__(self):
        try:
            self._repo = await self._submit(self._open)
        except BaseException:
            await self.__aexit__(None, None, None)
            raise
        return self

    async def _submit(self, operation, *args):
        return await asyncio.get_running_loop().run_in_executor(self._worker, operation, *args)

    async def call(self, operation, /, *args):
        return await self._submit(operation, self._repo, *args)

    def _close(self) -> None:
        if self._db is not None:
            self._db.close()

    async def __aexit__(self, *_):
        try:
            await self._submit(self._close)
        finally:
            self._worker.shutdown(wait=False)
