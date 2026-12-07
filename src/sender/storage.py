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
from .models import ConfigError, QQEvent, SendResult, TargetType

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
        return target, f"绑定成功：{alias}\n发送通知时将 target 设为 {alias}。"

    def enable(self, alias: str, enabled: bool, now: datetime) -> dict:
        with self._write(admitting=True):
            if not self.db.execute("""
                UPDATE targets SET local_enabled=?,updated_at=? WHERE app_id=? AND alias=?
            """, (enabled, stamp(now), self.app_id, alias)).rowcount:
                raise OperationError(404, "NOT_FOUND", "接收对象不存在")
            return self._target(self._one("SELECT * FROM targets WHERE app_id=? AND alias=?", alias))

    def message(self, task_id: str) -> dict:
        row = self._one("""
            SELECT id,target_alias,mode,status,attempts,qq_msg_id,error_category,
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

    def _has_room(self, now: str, *, reserve: int = 0) -> bool:
        self._expire(now)
        count = self._one(f"SELECT COUNT(*) FROM messages WHERE app_id=? AND status IN {_ACTIVE}")[0]
        return count < self.limit - reserve

    def _enqueue(self, target, content, now, expires, *, source_id=None, key=None, digest=None) -> str:
        task_id = f"msg_{uuid4().hex}"
        self.db.execute("""
            INSERT INTO messages(id,app_id,idempotency_key,request_hash,mode,target_id,target_alias,
                target_type,target_openid,source_msg_id,msg_seq,content,status,next_attempt_at,expires_at,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,'queued',?,?,?,?)
        """, (task_id, self.app_id, key, digest, "proactive" if source_id is None else "reply",
              target["id"], target["alias"], target["target_type"], target["openid"], source_id,
              None if source_id is None else 1, content, now, expires, now, now))
        return task_id

    def enqueue(self, alias: str, text: str, key: str, now: datetime, allows) -> tuple[int, dict]:
        body = json.dumps({"target": alias, "text": text}, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
        digest = hashlib.sha256(body.encode()).hexdigest()
        with self._write(admitting=True):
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
            self.db.execute(f"""
                UPDATE messages SET content=NULL,content_purged_at=? WHERE app_id=? AND created_at<=?
                AND status IN {_TERMINAL} AND content IS NOT NULL
            """, (at, self.app_id, week))
            self._execute("""
                DELETE FROM received_events WHERE app_id=?1 AND (received_at<=?2 OR reply_message_id IN (
                    SELECT id FROM messages WHERE app_id=?1 AND created_at<=?3
                    AND status IN ('sent','failed','unknown','expired')
                ))
            """, week, month)
            self._execute(f"DELETE FROM messages WHERE app_id=? AND created_at<=? AND status IN {_TERMINAL}", month)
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
            with db:
                db.executescript("BEGIN IMMEDIATE;\n" + schema)
                db.execute("INSERT INTO schema_version VALUES (1,?)", (stamp(datetime.now(UTC)),))
        else:
            if "schema_version" not in tables:
                raise ConfigError("SQLite 数据库缺少 schema_version")
            versions = [row[0] for row in db.execute("SELECT version FROM schema_version ORDER BY version")]
            if versions != [1]:
                raise ConfigError("SQLite 数据库版本与当前程序不兼容")
        if db.execute("PRAGMA quick_check").fetchone()[0] != "ok" or db.execute("PRAGMA foreign_key_check").fetchone():
            raise ConfigError("SQLite 数据库完整性检查失败")
        if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise ConfigError("SQLite 无法启用 WAL")
        db.execute("PRAGMA synchronous=NORMAL")
        repo = Repository(db, self.settings, self.stopping)
        now = datetime.now(UTC)
        repo.recover(now)
        repo.cleanup(now)
        return repo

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
