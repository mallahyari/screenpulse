"""SQLite storage layer for ScreenPulse schedules, captures, and events."""

from __future__ import annotations

import json
import sqlite3
import uuid
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from croniter import croniter

from screenpulse.config import get_db_path


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def utcnow_iso() -> str:
    return utcnow().isoformat()


def parse_iso(value: str | None) -> datetime | None:
    if not value:
        return None
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


@dataclass
class ScheduleRecord:
    id: str
    name: str
    enabled: bool
    trigger_type: str  # 'interval' | 'cron'
    trigger_value: str  # seconds string or cron expression
    target_type: str  # 'display' | 'window' | 'region'
    target_value: str
    hd_mode: bool
    caption_template: str
    only_if_changed: bool
    change_threshold: float
    stall_after_ticks: int | None
    unchanged_streak: int
    stall_notified: bool
    expires_at: str | None
    last_run_at: str | None
    last_status: str | None
    created_at: str
    updated_at: str

    def compute_next_run_at(self, now: datetime | None = None) -> datetime | None:
        if not self.enabled:
            return None
        now = now or utcnow()
        exp = parse_iso(self.expires_at)
        if exp and now >= exp:
            return None

        if self.trigger_type == "interval":
            interval = max(1, int(self.trigger_value))
            base = parse_iso(self.last_run_at)
            if base is None:
                # Never run yet: run immediately on next scheduler tick (or right after creation)
                created = parse_iso(self.created_at) or now
                nxt = created + timedelta(seconds=interval)
                return nxt
            return base + timedelta(seconds=interval)

        if self.trigger_type == "cron":
            base = parse_iso(self.last_run_at) or parse_iso(self.created_at) or now
            # Cron evaluates in local timezone so user cron like "0 9 * * *" matches local clock
            local_base = base.astimezone()
            it = croniter(self.trigger_value, local_base)
            nxt_local = it.get_next(datetime)
            return nxt_local.astimezone(timezone.utc)

        return None

    def to_dict(self, *, include_next_run: bool = True) -> dict[str, Any]:
        data = asdict(self)
        if include_next_run:
            nxt = self.compute_next_run_at()
            data["next_run_at"] = nxt.isoformat() if nxt else None
        return data


@dataclass
class CaptureRecord:
    id: str
    schedule_id: str | None
    schedule_name: str | None
    source: str  # 'schedule' | 'cli' | 'dashboard' | 'telegram'
    target_type: str
    target_value: str
    file_path: str
    width: int
    height: int
    file_size_bytes: int
    caption: str
    hd_mode: bool
    diff_score: float | None
    delivery_status: str  # 'sent' | 'skipped_unchanged' | 'skipped_locked' | 'local_only' | 'failed'
    telegram_message_id: int | None
    error_message: str | None
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class EventRecord:
    id: int
    level: str
    category: str
    message: str
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AgentSessionRecord:
    id: str
    provider: str  # 'claude' | 'pi'
    cwd: str
    session_id: str  # provider session UUID (empty until first turn for claude)
    is_active: bool
    turn_count: int
    last_prompt: str
    created_at: str
    updated_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class AgentMessageRecord:
    id: int
    session_record_id: str | None
    source: str  # 'telegram' | 'dashboard' | 'cli'
    provider: str
    cwd: str
    prompt: str
    reply: str
    status: str  # 'ok' | 'error' | 'cancelled' | 'timeout'
    duration_ms: int
    cost_usd: float | None
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schedules (
    id TEXT PRIMARY KEY,
    name TEXT UNIQUE NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1,
    trigger_type TEXT NOT NULL,
    trigger_value TEXT NOT NULL,
    target_type TEXT NOT NULL DEFAULT 'display',
    target_value TEXT NOT NULL DEFAULT '1',
    hd_mode INTEGER NOT NULL DEFAULT 0,
    caption_template TEXT NOT NULL DEFAULT '[{job_name}] {timestamp}',
    only_if_changed INTEGER NOT NULL DEFAULT 0,
    change_threshold REAL NOT NULL DEFAULT 0.005,
    stall_after_ticks INTEGER,
    unchanged_streak INTEGER NOT NULL DEFAULT 0,
    stall_notified INTEGER NOT NULL DEFAULT 0,
    expires_at TEXT,
    last_run_at TEXT,
    last_status TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS captures (
    id TEXT PRIMARY KEY,
    schedule_id TEXT,
    schedule_name TEXT,
    source TEXT NOT NULL,
    target_type TEXT NOT NULL,
    target_value TEXT NOT NULL,
    file_path TEXT NOT NULL,
    width INTEGER NOT NULL DEFAULT 0,
    height INTEGER NOT NULL DEFAULT 0,
    file_size_bytes INTEGER NOT NULL DEFAULT 0,
    caption TEXT NOT NULL DEFAULT '',
    hd_mode INTEGER NOT NULL DEFAULT 0,
    diff_score REAL,
    delivery_status TEXT NOT NULL,
    telegram_message_id INTEGER,
    error_message TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (schedule_id) REFERENCES schedules(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_captures_created_at ON captures(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_captures_schedule_id ON captures(schedule_id);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    level TEXT NOT NULL,
    category TEXT NOT NULL,
    message TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_events_created_at ON events(created_at DESC);

CREATE TABLE IF NOT EXISTS agent_sessions (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    cwd TEXT NOT NULL,
    session_id TEXT NOT NULL DEFAULT '',
    is_active INTEGER NOT NULL DEFAULT 1,
    turn_count INTEGER NOT NULL DEFAULT 0,
    last_prompt TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_sessions_active ON agent_sessions(is_active, updated_at DESC);

CREATE TABLE IF NOT EXISTS agent_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    session_record_id TEXT,
    source TEXT NOT NULL,
    provider TEXT NOT NULL,
    cwd TEXT NOT NULL,
    prompt TEXT NOT NULL,
    reply TEXT NOT NULL,
    status TEXT NOT NULL,
    duration_ms INTEGER NOT NULL DEFAULT 0,
    cost_usd REAL,
    created_at TEXT NOT NULL,
    FOREIGN KEY (session_record_id) REFERENCES agent_sessions(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_agent_messages_created ON agent_messages(id DESC);

CREATE TABLE IF NOT EXISTS human_requests (
    id TEXT PRIMARY KEY,
    agent TEXT,
    cwd TEXT,
    question TEXT NOT NULL,
    choices_json TEXT,
    default_answer TEXT,
    telegram_message_id INTEGER,
    status TEXT NOT NULL,
    answer TEXT,
    choice_index INTEGER,
    answered_via TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT,
    answered_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_human_requests_status ON human_requests(status, created_at DESC);
CREATE INDEX IF NOT EXISTS idx_human_requests_msg ON human_requests(telegram_message_id);

CREATE TABLE IF NOT EXISTS live_agents (
    id TEXT PRIMARY KEY,
    label TEXT NOT NULL,
    cwd TEXT,
    session_id TEXT,
    has_hook INTEGER NOT NULL DEFAULT 0,
    last_event TEXT,
    first_seen_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_live_agents_seen ON live_agents(last_seen_at DESC);

CREATE TABLE IF NOT EXISTS agent_outbound (
    telegram_message_id INTEGER PRIMARY KEY,
    agent_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS inbox_messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    agent_id TEXT NOT NULL,
    text TEXT NOT NULL,
    source TEXT NOT NULL,
    telegram_message_id INTEGER,
    status TEXT NOT NULL DEFAULT 'queued',
    created_at TEXT NOT NULL,
    delivered_at TEXT,
    delivered_via TEXT
);

CREATE INDEX IF NOT EXISTS idx_inbox_agent_status ON inbox_messages(agent_id, status, id);
"""


@dataclass
class HumanRequestRecord:
    id: str
    agent: str | None
    cwd: str | None
    question: str
    choices: list[str]
    default_answer: str | None
    telegram_message_id: int | None
    status: str  # 'pending' | 'answered' | 'expired' | 'cancelled'
    answer: str | None
    choice_index: int | None
    answered_via: str | None  # 'telegram_button' | 'telegram_reply' | 'telegram_command' | 'api' | 'default'
    created_at: str
    expires_at: str | None
    answered_at: str | None

    @property
    def is_pending(self) -> bool:
        return self.status == "pending"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


HUMAN_REQUEST_STATUSES = ("pending", "answered", "expired", "cancelled")


@dataclass
class LiveAgentRecord:
    id: str  # stable short hash of the session id (or label@cwd when there is none)
    label: str  # 'Claude Code', 'Pi', ...
    cwd: str | None
    session_id: str | None
    has_hook: bool  # True once the ScreenPulse hook has reported for this agent
    last_event: str | None  # last hook event ('PostToolUse', 'Stop', ...) or CLI action
    first_seen_at: str
    last_seen_at: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class InboxMessageRecord:
    id: int
    agent_id: str
    text: str
    source: str  # 'telegram_reply' | 'telegram_to' | 'cli'
    telegram_message_id: int | None
    status: str  # 'queued' | 'delivered'
    created_at: str
    delivered_at: str | None
    delivered_via: str | None  # hook event name, or 'inbox_cli'

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class Database:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or get_db_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.path, timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        try:
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript(SCHEMA_SQL)

    # ---------- Schedules ----------

    @staticmethod
    def _row_to_schedule(row: sqlite3.Row) -> ScheduleRecord:
        return ScheduleRecord(
            id=row["id"],
            name=row["name"],
            enabled=bool(row["enabled"]),
            trigger_type=row["trigger_type"],
            trigger_value=row["trigger_value"],
            target_type=row["target_type"],
            target_value=row["target_value"],
            hd_mode=bool(row["hd_mode"]),
            caption_template=row["caption_template"],
            only_if_changed=bool(row["only_if_changed"]),
            change_threshold=float(row["change_threshold"]),
            stall_after_ticks=row["stall_after_ticks"],
            unchanged_streak=int(row["unchanged_streak"]),
            stall_notified=bool(row["stall_notified"]),
            expires_at=row["expires_at"],
            last_run_at=row["last_run_at"],
            last_status=row["last_status"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    def create_schedule(
        self,
        *,
        name: str,
        trigger_type: str,
        trigger_value: str,
        target_type: str = "display",
        target_value: str = "1",
        hd_mode: bool = False,
        caption_template: str = "[{job_name}] {timestamp} • {target}",
        only_if_changed: bool = False,
        change_threshold: float = 0.005,
        stall_after_ticks: int | None = None,
        expires_at: str | None = None,
        enabled: bool = True,
    ) -> ScheduleRecord:
        now = utcnow_iso()
        sched_id = uuid.uuid4().hex[:10]
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO schedules (
                    id, name, enabled, trigger_type, trigger_value,
                    target_type, target_value, hd_mode, caption_template,
                    only_if_changed, change_threshold, stall_after_ticks,
                    unchanged_streak, stall_notified, expires_at,
                    last_run_at, last_status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, NULL, NULL, ?, ?)
                """,
                (
                    sched_id,
                    name.strip(),
                    int(enabled),
                    trigger_type,
                    trigger_value,
                    target_type,
                    target_value,
                    int(hd_mode),
                    caption_template,
                    int(only_if_changed),
                    float(change_threshold),
                    stall_after_ticks,
                    expires_at,
                    now,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM schedules WHERE id = ?", (sched_id,)
            ).fetchone()
        return self._row_to_schedule(row)

    def list_schedules(self) -> list[ScheduleRecord]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM schedules ORDER BY created_at DESC"
            ).fetchall()
        return [self._row_to_schedule(r) for r in rows]

    def get_schedule(self, id_or_name: str) -> ScheduleRecord | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM schedules WHERE id = ? OR name = ?",
                (id_or_name, id_or_name),
            ).fetchone()
        return self._row_to_schedule(row) if row else None

    def update_schedule(
        self, id_or_name: str, **fields: Any
    ) -> ScheduleRecord | None:
        sched = self.get_schedule(id_or_name)
        if not sched:
            return None

        allowed = {
            "name",
            "enabled",
            "trigger_type",
            "trigger_value",
            "target_type",
            "target_value",
            "hd_mode",
            "caption_template",
            "only_if_changed",
            "change_threshold",
            "stall_after_ticks",
            "unchanged_streak",
            "stall_notified",
            "expires_at",
            "last_run_at",
            "last_status",
        }
        updates: dict[str, Any] = {}
        for k, v in fields.items():
            if k not in allowed:
                continue
            if k in ("enabled", "hd_mode", "only_if_changed", "stall_notified"):
                updates[k] = int(bool(v))
            else:
                updates[k] = v

        if not updates:
            return sched

        updates["updated_at"] = utcnow_iso()
        cols = ", ".join(f"{k} = ?" for k in updates)
        params = list(updates.values()) + [sched.id]
        with self.connect() as conn:
            conn.execute(f"UPDATE schedules SET {cols} WHERE id = ?", params)
            row = conn.execute(
                "SELECT * FROM schedules WHERE id = ?", (sched.id,)
            ).fetchone()
        return self._row_to_schedule(row)

    def delete_schedule(self, id_or_name: str) -> bool:
        sched = self.get_schedule(id_or_name)
        if not sched:
            return False
        with self.connect() as conn:
            conn.execute("DELETE FROM schedules WHERE id = ?", (sched.id,))
        return True

    # ---------- Captures ----------

    @staticmethod
    def _row_to_capture(row: sqlite3.Row) -> CaptureRecord:
        return CaptureRecord(
            id=row["id"],
            schedule_id=row["schedule_id"],
            schedule_name=row["schedule_name"],
            source=row["source"],
            target_type=row["target_type"],
            target_value=row["target_value"],
            file_path=row["file_path"],
            width=int(row["width"]),
            height=int(row["height"]),
            file_size_bytes=int(row["file_size_bytes"]),
            caption=row["caption"],
            hd_mode=bool(row["hd_mode"]),
            diff_score=row["diff_score"],
            delivery_status=row["delivery_status"],
            telegram_message_id=row["telegram_message_id"],
            error_message=row["error_message"],
            created_at=row["created_at"],
        )

    def create_capture(
        self,
        *,
        capture_id: str | None = None,
        schedule_id: str | None = None,
        schedule_name: str | None = None,
        source: str,
        target_type: str,
        target_value: str,
        file_path: str,
        width: int = 0,
        height: int = 0,
        file_size_bytes: int = 0,
        caption: str = "",
        hd_mode: bool = False,
        diff_score: float | None = None,
        delivery_status: str = "local_only",
        telegram_message_id: int | None = None,
        error_message: str | None = None,
    ) -> CaptureRecord:
        cid = capture_id or uuid.uuid4().hex[:12]
        now = utcnow_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO captures (
                    id, schedule_id, schedule_name, source, target_type, target_value,
                    file_path, width, height, file_size_bytes, caption, hd_mode,
                    diff_score, delivery_status, telegram_message_id, error_message, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    schedule_id,
                    schedule_name,
                    source,
                    target_type,
                    target_value,
                    file_path,
                    width,
                    height,
                    file_size_bytes,
                    caption,
                    int(hd_mode),
                    diff_score,
                    delivery_status,
                    telegram_message_id,
                    error_message,
                    now,
                ),
            )
            row = conn.execute(
                "SELECT * FROM captures WHERE id = ?", (cid,)
            ).fetchone()
        return self._row_to_capture(row)

    def get_capture(self, capture_id: str) -> CaptureRecord | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM captures WHERE id = ?", (capture_id,)
            ).fetchone()
        return self._row_to_capture(row) if row else None

    def get_last_capture_for_schedule(self, schedule_id: str) -> CaptureRecord | None:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM captures
                WHERE schedule_id = ? AND file_path != ''
                ORDER BY created_at DESC LIMIT 1
                """,
                (schedule_id,),
            ).fetchone()
        return self._row_to_capture(row) if row else None

    def list_captures(
        self,
        *,
        limit: int = 50,
        offset: int = 0,
        source: str | None = None,
        schedule_id: str | None = None,
    ) -> list[CaptureRecord]:
        clauses: list[str] = []
        params: list[Any] = []
        if source:
            clauses.append("source = ?")
            params.append(source)
        if schedule_id:
            clauses.append("schedule_id = ?")
            params.append(schedule_id)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.extend([limit, offset])
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM captures {where} ORDER BY created_at DESC LIMIT ? OFFSET ?",
                params,
            ).fetchall()
        return [self._row_to_capture(r) for r in rows]

    def count_captures(self) -> int:
        with self.connect() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM captures").fetchone()
        return int(row["cnt"]) if row else 0

    def delete_capture(self, capture_id: str, *, delete_file: bool = True) -> bool:
        cap = self.get_capture(capture_id)
        if not cap:
            return False
        if delete_file and cap.file_path:
            p = Path(cap.file_path)
            if p.exists() and p.is_file():
                try:
                    p.unlink()
                except OSError:
                    pass
        with self.connect() as conn:
            conn.execute("DELETE FROM captures WHERE id = ?", (capture_id,))
        return True

    def prune_captures(self, *, max_captures: int = 200, max_days: int = 7) -> int:
        """Delete captures exceeding retention limits and remove their local files."""
        removed_ids: set[str] = set()
        paths_to_remove: list[Path] = []
        cutoff = (utcnow() - timedelta(days=max_days)).isoformat() if max_days > 0 else None

        with self.connect() as conn:
            if cutoff:
                old_rows = conn.execute(
                    "SELECT id, file_path FROM captures WHERE created_at < ?",
                    (cutoff,),
                ).fetchall()
                for row in old_rows:
                    removed_ids.add(row["id"])
                    if row["file_path"]:
                        paths_to_remove.append(Path(row["file_path"]))

            if max_captures > 0:
                excess_rows = conn.execute(
                    """
                    SELECT id, file_path FROM captures
                    ORDER BY created_at DESC
                    LIMIT -1 OFFSET ?
                    """,
                    (max_captures,),
                ).fetchall()
                for row in excess_rows:
                    if row["id"] not in removed_ids:
                        removed_ids.add(row["id"])
                        if row["file_path"]:
                            paths_to_remove.append(Path(row["file_path"]))

            if removed_ids:
                placeholders = ",".join("?" for _ in removed_ids)
                conn.execute(
                    f"DELETE FROM captures WHERE id IN ({placeholders})",
                    list(removed_ids),
                )

        for p in paths_to_remove:
            if p.exists() and p.is_file():
                try:
                    p.unlink()
                except OSError:
                    pass

        return len(removed_ids)

    # ---------- Events ----------

    def log_event(self, level: str, category: str, message: str) -> EventRecord:
        now = utcnow_iso()
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT INTO events (level, category, message, created_at) VALUES (?, ?, ?, ?)",
                (level, category, message, now),
            )
            # Keep events table bounded to latest 500 entries
            conn.execute(
                """
                DELETE FROM events WHERE id NOT IN (
                    SELECT id FROM events ORDER BY id DESC LIMIT 500
                )
                """
            )
            eid = int(cur.lastrowid or 0)
        return EventRecord(id=eid, level=level, category=category, message=message, created_at=now)

    def list_events(self, limit: int = 50) -> list[EventRecord]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [
            EventRecord(
                id=int(r["id"]),
                level=r["level"],
                category=r["category"],
                message=r["message"],
                created_at=r["created_at"],
            )
            for r in rows
        ]

    # ---------- Agent Sessions & Messages ----------

    @staticmethod
    def _row_to_agent_session(row: sqlite3.Row) -> AgentSessionRecord:
        return AgentSessionRecord(
            id=row["id"],
            provider=row["provider"],
            cwd=row["cwd"],
            session_id=row["session_id"],
            is_active=bool(row["is_active"]),
            turn_count=int(row["turn_count"]),
            last_prompt=row["last_prompt"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _row_to_agent_message(row: sqlite3.Row) -> AgentMessageRecord:
        return AgentMessageRecord(
            id=int(row["id"]),
            session_record_id=row["session_record_id"],
            source=row["source"],
            provider=row["provider"],
            cwd=row["cwd"],
            prompt=row["prompt"],
            reply=row["reply"],
            status=row["status"],
            duration_ms=int(row["duration_ms"]),
            cost_usd=row["cost_usd"],
            created_at=row["created_at"],
        )

    def get_active_agent_session(self) -> AgentSessionRecord | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM agent_sessions WHERE is_active = 1 ORDER BY updated_at DESC LIMIT 1"
            ).fetchone()
        return self._row_to_agent_session(row) if row else None

    def get_or_create_agent_session(
        self, *, provider: str, cwd: str, activate: bool = True
    ) -> AgentSessionRecord:
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM agent_sessions
                WHERE provider = ? AND cwd = ?
                ORDER BY updated_at DESC LIMIT 1
                """,
                (provider, cwd),
            ).fetchone()
            now = utcnow_iso()
            if row:
                sid = row["id"]
                if activate:
                    conn.execute("UPDATE agent_sessions SET is_active = 0")
                    conn.execute(
                        "UPDATE agent_sessions SET is_active = 1, updated_at = ? WHERE id = ?",
                        (now, sid),
                    )
                    row = conn.execute(
                        "SELECT * FROM agent_sessions WHERE id = ?", (sid,)
                    ).fetchone()
                return self._row_to_agent_session(row)

            rec_id = uuid.uuid4().hex[:10]
            if activate:
                conn.execute("UPDATE agent_sessions SET is_active = 0")
            conn.execute(
                """
                INSERT INTO agent_sessions (
                    id, provider, cwd, session_id, is_active, turn_count,
                    last_prompt, created_at, updated_at
                ) VALUES (?, ?, ?, '', ?, 0, '', ?, ?)
                """,
                (rec_id, provider, cwd, int(activate), now, now),
            )
            created = conn.execute(
                "SELECT * FROM agent_sessions WHERE id = ?", (rec_id,)
            ).fetchone()
        return self._row_to_agent_session(created)

    def reset_agent_session(self, *, provider: str, cwd: str) -> AgentSessionRecord:
        """Start a brand-new conversation session for (provider, cwd)."""
        now = utcnow_iso()
        rec_id = uuid.uuid4().hex[:10]
        with self.connect() as conn:
            conn.execute("UPDATE agent_sessions SET is_active = 0")
            conn.execute(
                """
                INSERT INTO agent_sessions (
                    id, provider, cwd, session_id, is_active, turn_count,
                    last_prompt, created_at, updated_at
                ) VALUES (?, ?, ?, '', 1, 0, '', ?, ?)
                """,
                (rec_id, provider, cwd, now, now),
            )
            row = conn.execute(
                "SELECT * FROM agent_sessions WHERE id = ?", (rec_id,)
            ).fetchone()
        return self._row_to_agent_session(row)

    def update_agent_session(
        self,
        rec_id: str,
        *,
        session_id: str | None = None,
        turn_count: int | None = None,
        last_prompt: str | None = None,
        is_active: bool | None = None,
    ) -> AgentSessionRecord | None:
        updates: dict[str, Any] = {"updated_at": utcnow_iso()}
        if session_id is not None:
            updates["session_id"] = session_id
        if turn_count is not None:
            updates["turn_count"] = turn_count
        if last_prompt is not None:
            updates["last_prompt"] = last_prompt[:500]
        if is_active is not None:
            updates["is_active"] = int(bool(is_active))
        cols = ", ".join(f"{k} = ?" for k in updates)
        params = list(updates.values()) + [rec_id]
        with self.connect() as conn:
            if is_active:
                conn.execute("UPDATE agent_sessions SET is_active = 0")
            conn.execute(f"UPDATE agent_sessions SET {cols} WHERE id = ?", params)
            row = conn.execute(
                "SELECT * FROM agent_sessions WHERE id = ?", (rec_id,)
            ).fetchone()
        return self._row_to_agent_session(row) if row else None

    def record_agent_message(
        self,
        *,
        session_record_id: str | None,
        source: str,
        provider: str,
        cwd: str,
        prompt: str,
        reply: str,
        status: str,
        duration_ms: int = 0,
        cost_usd: float | None = None,
    ) -> AgentMessageRecord:
        now = utcnow_iso()
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO agent_messages (
                    session_record_id, source, provider, cwd, prompt, reply,
                    status, duration_ms, cost_usd, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    session_record_id,
                    source,
                    provider,
                    cwd,
                    prompt,
                    reply,
                    status,
                    duration_ms,
                    cost_usd,
                    now,
                ),
            )
            # Keep message history bounded to latest 300 turns
            conn.execute(
                """
                DELETE FROM agent_messages WHERE id NOT IN (
                    SELECT id FROM agent_messages ORDER BY id DESC LIMIT 300
                )
                """
            )
            mid = int(cur.lastrowid or 0)
            row = conn.execute(
                "SELECT * FROM agent_messages WHERE id = ?", (mid,)
            ).fetchone()
        return self._row_to_agent_message(row)

    def list_agent_messages(self, *, limit: int = 40) -> list[AgentMessageRecord]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM agent_messages ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        # Return chronological order for chat rendering
        return [self._row_to_agent_message(r) for r in reversed(rows)]


    # ---------- Human Requests (ask-human) ----------

    @staticmethod
    def _row_to_human_request(row: sqlite3.Row) -> HumanRequestRecord:
        try:
            choices = json.loads(row["choices_json"]) if row["choices_json"] else []
        except (TypeError, ValueError):
            choices = []
        return HumanRequestRecord(
            id=row["id"],
            agent=row["agent"],
            cwd=row["cwd"],
            question=row["question"],
            choices=[str(c) for c in choices],
            default_answer=row["default_answer"],
            telegram_message_id=row["telegram_message_id"],
            status=row["status"],
            answer=row["answer"],
            choice_index=row["choice_index"],
            answered_via=row["answered_via"],
            created_at=row["created_at"],
            expires_at=row["expires_at"],
            answered_at=row["answered_at"],
        )

    def create_human_request(
        self,
        *,
        question: str,
        choices: list[str] | None = None,
        agent: str | None = None,
        cwd: str | None = None,
        default_answer: str | None = None,
        expires_at: str | None = None,
    ) -> HumanRequestRecord:
        req_id = f"hr_{uuid.uuid4().hex[:8]}"
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO human_requests (
                    id, agent, cwd, question, choices_json, default_answer,
                    status, created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    req_id,
                    agent,
                    cwd,
                    question,
                    json.dumps(list(choices or [])),
                    default_answer,
                    utcnow_iso(),
                    expires_at,
                ),
            )
        rec = self.get_human_request(req_id)
        assert rec is not None
        return rec

    def get_human_request(self, req_id: str) -> HumanRequestRecord | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM human_requests WHERE id = ?", (req_id,)).fetchone()
        return self._row_to_human_request(row) if row else None

    def get_pending_human_request_by_message(self, message_id: int) -> HumanRequestRecord | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM human_requests WHERE telegram_message_id = ? AND status = 'pending'",
                (int(message_id),),
            ).fetchone()
        return self._row_to_human_request(row) if row else None

    def list_human_requests(
        self, *, status: str | None = None, limit: int = 50
    ) -> list[HumanRequestRecord]:
        with self.connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM human_requests WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                    (status, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM human_requests ORDER BY created_at DESC LIMIT ?", (limit,)
                ).fetchall()
        return [self._row_to_human_request(r) for r in rows]

    def set_human_request_message_id(self, req_id: str, message_id: int | None) -> None:
        with self.connect() as conn:
            conn.execute(
                "UPDATE human_requests SET telegram_message_id = ? WHERE id = ?",
                (message_id, req_id),
            )

    def finish_human_request(
        self,
        req_id: str,
        *,
        status: str,
        answer: str | None = None,
        choice_index: int | None = None,
        answered_via: str | None = None,
    ) -> HumanRequestRecord | None:
        """Move a pending request to a final status. Returns None if it was no longer pending.

        The status check happens inside the UPDATE, so two answers racing (button tap and
        reply at the same moment) can never both win.
        """
        if status not in HUMAN_REQUEST_STATUSES or status == "pending":
            raise ValueError(f"Invalid final status {status!r}")
        with self.connect() as conn:
            cur = conn.execute(
                """
                UPDATE human_requests
                SET status = ?, answer = ?, choice_index = ?, answered_via = ?, answered_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (status, answer, choice_index, answered_via, utcnow_iso(), req_id),
            )
            changed = cur.rowcount > 0
        return self.get_human_request(req_id) if changed else None

    def list_expired_human_requests(self, now: datetime | None = None) -> list[HumanRequestRecord]:
        now_iso = (now or utcnow()).isoformat()
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT * FROM human_requests
                WHERE status = 'pending' AND expires_at IS NOT NULL AND expires_at <= ?
                """,
                (now_iso,),
            ).fetchall()
        return [self._row_to_human_request(r) for r in rows]

    # ---------- Live agents, outbound map, inbox ----------

    @staticmethod
    def _row_to_live_agent(row: sqlite3.Row) -> LiveAgentRecord:
        return LiveAgentRecord(
            id=row["id"],
            label=row["label"],
            cwd=row["cwd"],
            session_id=row["session_id"],
            has_hook=bool(row["has_hook"]),
            last_event=row["last_event"],
            first_seen_at=row["first_seen_at"],
            last_seen_at=row["last_seen_at"],
        )

    @staticmethod
    def _row_to_inbox(row: sqlite3.Row) -> InboxMessageRecord:
        return InboxMessageRecord(
            id=row["id"],
            agent_id=row["agent_id"],
            text=row["text"],
            source=row["source"],
            telegram_message_id=row["telegram_message_id"],
            status=row["status"],
            created_at=row["created_at"],
            delivered_at=row["delivered_at"],
            delivered_via=row["delivered_via"],
        )

    def touch_live_agent(
        self,
        *,
        agent_id: str,
        label: str,
        cwd: str | None,
        session_id: str | None,
        event: str | None = None,
        from_hook: bool = False,
    ) -> None:
        now = utcnow_iso()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO live_agents (id, label, cwd, session_id, has_hook, last_event, first_seen_at, last_seen_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    label = excluded.label,
                    cwd = COALESCE(excluded.cwd, live_agents.cwd),
                    session_id = COALESCE(excluded.session_id, live_agents.session_id),
                    has_hook = MAX(live_agents.has_hook, excluded.has_hook),
                    last_event = COALESCE(excluded.last_event, live_agents.last_event),
                    last_seen_at = excluded.last_seen_at
                """,
                (agent_id, label, cwd, session_id, 1 if from_hook else 0, event, now, now),
            )

    def get_live_agent(self, agent_id: str) -> LiveAgentRecord | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM live_agents WHERE id = ?", (agent_id,)).fetchone()
        return self._row_to_live_agent(row) if row else None

    def list_live_agents(self, *, since: datetime | None = None, limit: int = 20) -> list[LiveAgentRecord]:
        since_iso = (since or (utcnow() - timedelta(hours=24))).isoformat()
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM live_agents WHERE last_seen_at >= ? ORDER BY last_seen_at DESC LIMIT ?",
                (since_iso, limit),
            ).fetchall()
        return [self._row_to_live_agent(r) for r in rows]

    def record_outbound(self, telegram_message_id: int, agent_id: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO agent_outbound (telegram_message_id, agent_id, created_at) VALUES (?, ?, ?)",
                (int(telegram_message_id), agent_id, utcnow_iso()),
            )

    def get_outbound_agent_id(self, telegram_message_id: int) -> str | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT agent_id FROM agent_outbound WHERE telegram_message_id = ?",
                (int(telegram_message_id),),
            ).fetchone()
        return row["agent_id"] if row else None

    def enqueue_inbox(
        self, *, agent_id: str, text: str, source: str, telegram_message_id: int | None = None
    ) -> InboxMessageRecord:
        with self.connect() as conn:
            cur = conn.execute(
                """
                INSERT INTO inbox_messages (agent_id, text, source, telegram_message_id, status, created_at)
                VALUES (?, ?, ?, ?, 'queued', ?)
                """,
                (agent_id, text, source, telegram_message_id, utcnow_iso()),
            )
            row = conn.execute("SELECT * FROM inbox_messages WHERE id = ?", (cur.lastrowid,)).fetchone()
        return self._row_to_inbox(row)

    def claim_inbox(self, agent_id: str, *, via: str) -> list[InboxMessageRecord]:
        """Atomically mark this agent's queued messages delivered and return them (oldest first)."""
        with self.connect() as conn:
            rows = conn.execute(
                """
                UPDATE inbox_messages SET status = 'delivered', delivered_at = ?, delivered_via = ?
                WHERE agent_id = ? AND status = 'queued'
                RETURNING *
                """,
                (utcnow_iso(), via, agent_id),
            ).fetchall()
        return sorted((self._row_to_inbox(r) for r in rows), key=lambda m: m.id)

    def get_inbox_message(self, msg_id: int) -> InboxMessageRecord | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM inbox_messages WHERE id = ?", (int(msg_id),)).fetchone()
        return self._row_to_inbox(row) if row else None

    def claim_inbox_message(self, msg_id: int, *, via: str) -> InboxMessageRecord | None:
        """Claim one queued message (None if it was already delivered)."""
        with self.connect() as conn:
            row = conn.execute(
                """
                UPDATE inbox_messages SET status = 'delivered', delivered_at = ?, delivered_via = ?
                WHERE id = ? AND status = 'queued'
                RETURNING *
                """,
                (utcnow_iso(), via, int(msg_id)),
            ).fetchone()
        return self._row_to_inbox(row) if row else None

    def list_inbox(
        self, *, agent_id: str | None = None, status: str | None = None, limit: int = 50
    ) -> list[InboxMessageRecord]:
        clauses, params = [], []
        if agent_id:
            clauses.append("agent_id = ?")
            params.append(agent_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.connect() as conn:
            rows = conn.execute(
                f"SELECT * FROM inbox_messages {where} ORDER BY id DESC LIMIT ?", (*params, limit)
            ).fetchall()
        return [self._row_to_inbox(r) for r in rows]
