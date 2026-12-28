"""存储层：SQLite（WAL）单库 bond.db。

表结构对应 PLAN 第 3 节：users / events / judgments / stage_log。
零 astrbot 依赖（纯 sqlite3 + 标准库），便于独立单测。
写入路径为毫秒级同步操作，钩子里直接调用即可。
"""

from __future__ import annotations

import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from typing import Any, Iterator

from .backup import (
    AUTO_PREFIX,
    PRE_MIGRATION_PREFIX,
    PRE_RESTORE_PREFIX,
    BackupError,
    create_snapshot,
    inspect_snapshot,
    list_backups,
    prune_backups,
    validate_restore_name,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id TEXT PRIMARY KEY,
    fav REAL NOT NULL DEFAULT 0,
    intim REAL NOT NULL DEFAULT 0,
    impression TEXT NOT NULL DEFAULT '',
    im_turns INTEGER NOT NULL DEFAULT 0,
    im_pending INTEGER NOT NULL DEFAULT 0,
    stage_shown TEXT NOT NULL DEFAULT '',
    below_since INTEGER,
    first_seen_at INTEGER NOT NULL DEFAULT 0,
    last_seen_at INTEGER NOT NULL DEFAULT 0,
    last_judged_at INTEGER,
    last_fav_drop_at INTEGER,
    day_key TEXT NOT NULL DEFAULT '',
    fav_up_today REAL NOT NULL DEFAULT 0,
    fav_down_today REAL NOT NULL DEFAULT 0,
    intim_today REAL NOT NULL DEFAULT 0,
    passive_today REAL NOT NULL DEFAULT 0,
    streak_dir INTEGER NOT NULL DEFAULT 0,
    streak_len INTEGER NOT NULL DEFAULT 0,
    updated_at INTEGER NOT NULL DEFAULT 0,
    relation_label TEXT NOT NULL DEFAULT '',
    intim_down_today REAL NOT NULL DEFAULT 0,
    residual_level INTEGER NOT NULL DEFAULT 0,
    residual_until INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT '事件',
    text TEXT NOT NULL DEFAULT '',
    fav_delta REAL NOT NULL DEFAULT 0,
    int_delta REAL NOT NULL DEFAULT 0,
    scope TEXT NOT NULL DEFAULT 'group' CHECK (scope IN ('private', 'group')),
    umo TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL,
    importance INTEGER NOT NULL DEFAULT 0,
    pinned INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS idx_events_user ON events(user_id, created_at DESC, id DESC);
CREATE TABLE IF NOT EXISTS judgments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    umo TEXT NOT NULL DEFAULT '',
    mode TEXT NOT NULL DEFAULT '',
    missed INTEGER NOT NULL DEFAULT 0,
    fav_raw REAL NOT NULL DEFAULT 0,
    int_raw REAL NOT NULL DEFAULT 0,
    fav_applied REAL NOT NULL DEFAULT 0,
    int_applied REAL NOT NULL DEFAULT 0,
    ev TEXT NOT NULL DEFAULT '',
    im_updated INTEGER NOT NULL DEFAULT 0,
    source TEXT NOT NULL DEFAULT 'main',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_judgments_user ON judgments(user_id, created_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_judgments_created ON judgments(created_at);
CREATE TABLE IF NOT EXISTS stage_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    from_stage TEXT NOT NULL DEFAULT '',
    to_stage TEXT NOT NULL DEFAULT '',
    fav REAL NOT NULL DEFAULT 0,
    intim REAL NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_stage_log_user ON stage_log(user_id, created_at DESC, id DESC);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS daily_stats (
    day_key TEXT PRIMARY KEY,
    budget_hits INTEGER NOT NULL DEFAULT 0,
    passive_msgs INTEGER NOT NULL DEFAULT 0,
    passive_intim REAL NOT NULL DEFAULT 0,
    identity_hits INTEGER NOT NULL DEFAULT 0,
    identity_checks INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS decay_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    delta REAL NOT NULL,
    before_value REAL NOT NULL DEFAULT 0,
    after_value REAL NOT NULL DEFAULT 0,
    reason TEXT NOT NULL DEFAULT '',
    created_at INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_decay_user ON decay_log(user_id, created_at DESC, id DESC);
"""

# update_user 允许改写的列（其余列由专用逻辑维护）
_USER_WRITABLE_COLUMNS = frozenset(
    {
        "fav",
        "intim",
        "impression",
        "im_turns",
        "im_pending",
        "stage_shown",
        "below_since",
        "first_seen_at",
        "last_seen_at",
        "last_judged_at",
        "last_fav_drop_at",
        "day_key",
        "fav_up_today",
        "fav_down_today",
        "intim_today",
        "passive_today",
        "streak_dir",
        "streak_len",
        "updated_at",
        "relation_label",
        "intim_down_today",
    }
)

_EVENT_SCOPES = frozenset({"private", "group"})

# 事件分层（v2.1.1）：明显事件自动标记「重要」；重要/置顶近事不随 events_keep 滚动消失，
# 只受单用户核心近事总上限约束（置顶优先保留）。
EVENTS_IMPORTANT_FAV_ABS = 3.0
EVENTS_IMPORTANT_INT_ABS = 2.0
EVENTS_CORE_KEEP = 120


def auto_event_importance(fav_delta: Any, int_delta: Any) -> int:
    """按本轮好感/亲密变化幅度判定近事是否「重要」（1 重要 / 0 普通）。"""
    try:
        fav = abs(float(fav_delta or 0))
        intim = abs(float(int_delta or 0))
    except (TypeError, ValueError):
        return 0
    if fav >= EVENTS_IMPORTANT_FAV_ABS or intim >= EVENTS_IMPORTANT_INT_ABS:
        return 1
    return 0


def _ts(now: int | float | None) -> int:
    """统一时间戳口径：整数秒。"""
    return int(time.time() if now is None else now)


def _require_user_id(user_id: Any) -> str:
    uid = str(user_id or "").strip()
    if not uid:
        raise ValueError("user_id 不能为空")
    return uid


class Store:
    """bond.db 的同步访问层；每个方法自带锁与提交。"""

    def __init__(
        self,
        db_path: str,
        *,
        backups_dir: str | Path | None = None,
        logger: Any = None,
        backup_now: int | float | None = None,
    ):
        self.db_path = str(db_path)
        self._lock = threading.RLock()
        self._backup_lock = threading.Lock()
        self._tx_depth = 0
        self.logger = logger
        self.backup_now = backup_now
        self._base_dir = (
            Path(".") if self.db_path == ":memory:" else Path(self.db_path).parent
        )
        self.backups_dir = (
            Path(backups_dir) if backups_dir is not None else self._base_dir / "backups"
        )
        self.schema_version = 1
        self.migration_error: str | None = None
        self.migration_backup: dict[str, Any] | None = None
        if self.db_path != ":memory:":
            self._base_dir.mkdir(parents=True, exist_ok=True)
        self._con = sqlite3.connect(self.db_path, check_same_thread=False)
        self._con.row_factory = sqlite3.Row
        with self._lock:
            self._con.execute("PRAGMA journal_mode=WAL")
            self._con.execute("PRAGMA synchronous=NORMAL")
            self._con.execute("PRAGMA busy_timeout=5000")
            tables = {
                str(r[0])
                for r in self._con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "users" in tables:
                self.schema_version = self._detect_schema_version_locked(tables)
                if self.schema_version < 2:
                    self._migrate_v1_to_v2_locked()
                if self.schema_version >= 2:
                    self._con.executescript(_SCHEMA)
                    self._ensure_daily_columns_locked()
                    self._con.execute("PRAGMA user_version=2")
                    self._con.commit()
            else:
                # 新库：直接按 v2 建表
                self._con.executescript(_SCHEMA)
                self._con.execute(
                    "INSERT INTO meta(key, value) VALUES('schema_version', '2') "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
                )
                self._con.execute("PRAGMA user_version=2")
                self._con.commit()
                self.schema_version = 2

    def _detect_schema_version_locked(self, tables: set[str]) -> int:
        if "meta" not in tables:
            return 1
        try:
            row = self._con.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
        except Exception:
            return 1
        if not row:
            return 1
        try:
            return int(str(row[0]))
        except (TypeError, ValueError):
            return 1

    @staticmethod
    def _columns_locked(con: sqlite3.Connection, table: str) -> set[str]:
        try:
            return {str(r[1]) for r in con.execute(f"PRAGMA table_info({table})")}
        except Exception:
            return set()

    def _ensure_daily_columns_locked(self) -> None:
        """v2 增量列补齐（幂等）：J1 观察字段、短期余温字段、事件分层字段。"""
        cols = self._columns_locked(self._con, "daily_stats")
        if cols:
            if "identity_hits" not in cols:
                self._con.execute(
                    "ALTER TABLE daily_stats ADD COLUMN identity_hits INTEGER NOT NULL DEFAULT 0"
                )
            if "identity_checks" not in cols:
                self._con.execute(
                    "ALTER TABLE daily_stats ADD COLUMN identity_checks INTEGER NOT NULL DEFAULT 0"
                )
        user_cols = self._columns_locked(self._con, "users")
        if user_cols:
            if "residual_level" not in user_cols:
                self._con.execute(
                    "ALTER TABLE users ADD COLUMN residual_level INTEGER NOT NULL DEFAULT 0"
                )
            if "residual_until" not in user_cols:
                self._con.execute(
                    "ALTER TABLE users ADD COLUMN residual_until INTEGER NOT NULL DEFAULT 0"
                )
        event_cols = self._columns_locked(self._con, "events")
        if event_cols:
            added_importance = "importance" not in event_cols
            if added_importance:
                self._con.execute(
                    "ALTER TABLE events ADD COLUMN importance INTEGER NOT NULL DEFAULT 0"
                )
            if "pinned" not in event_cols:
                self._con.execute(
                    "ALTER TABLE events ADD COLUMN pinned INTEGER NOT NULL DEFAULT 0"
                )
            if added_importance:
                # 只为旧事件做一次回溯分层：达到明显幅度的历史近事补标重要
                self._con.execute(
                    "UPDATE events SET importance = 1 WHERE importance = 0 "
                    "AND (ABS(fav_delta) >= ? OR ABS(int_delta) >= ?)",
                    (EVENTS_IMPORTANT_FAV_ABS, EVENTS_IMPORTANT_INT_ABS),
                )
        judgment_cols = self._columns_locked(self._con, "judgments")
        if judgment_cols and "source" not in judgment_cols:
            # v2.1.8：判定来源（main=主回复标注, missed=主回复漏标, fallback=补判补全）
            self._con.execute(
                "ALTER TABLE judgments ADD COLUMN source TEXT NOT NULL DEFAULT ''"
            )
            self._con.execute(
                "UPDATE judgments SET source = CASE WHEN missed = 1 THEN 'missed' ELSE 'main' END "
                "WHERE source = ''"
            )

    def _migrate_v1_to_v2_locked(self) -> None:
        """v1 -> v2：先做 pre-v2 快照；备份/迁移失败保持 v1 结构不变。"""
        if self.db_path == ":memory:" and not self.backups_dir:
            self.migration_error = "内存库无法创建迁移前备份"
            self._log("error", f"[bond] 数据库迁移中止：{self.migration_error}")
            return
        try:
            self.backups_dir.mkdir(parents=True, exist_ok=True)
            meta = create_snapshot(
                self.db_path,
                self.backups_dir,
                PRE_MIGRATION_PREFIX,
                now=self.backup_now,
                source_conn=self._con,
            )
            self.migration_backup = meta
            prune_backups(self.backups_dir, keep_auto=None)
        except Exception as e:  # noqa: BLE001
            self.migration_error = f"迁移前备份失败: {e}"
            self._log("error", f"[bond] 数据库迁移中止：{self.migration_error}")
            return
        try:
            self._con.execute("BEGIN IMMEDIATE")
            user_cols = self._columns_locked(self._con, "users")
            if "relation_label" not in user_cols:
                self._con.execute(
                    "ALTER TABLE users ADD COLUMN relation_label TEXT NOT NULL DEFAULT ''"
                )
            if "intim_down_today" not in user_cols:
                self._con.execute(
                    "ALTER TABLE users ADD COLUMN intim_down_today REAL NOT NULL DEFAULT 0"
                )
            self._con.execute(
                """CREATE TABLE IF NOT EXISTS decay_log (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    delta REAL NOT NULL,
                    before_value REAL NOT NULL DEFAULT 0,
                    after_value REAL NOT NULL DEFAULT 0,
                    reason TEXT NOT NULL DEFAULT '',
                    created_at INTEGER NOT NULL
                )"""
            )
            self._con.execute(
                "CREATE INDEX IF NOT EXISTS idx_decay_user "
                "ON decay_log(user_id, created_at DESC, id DESC)"
            )
            self._con.execute(
                "CREATE INDEX IF NOT EXISTS idx_judgments_created ON judgments(created_at)"
            )
            self._con.execute(
                "INSERT INTO meta(key, value) VALUES('schema_version', '2') "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value"
            )
            self._con.execute("PRAGMA user_version=2")
            self._con.commit()
            self.schema_version = 2
            self._log(
                "info",
                f"[bond] 数据库迁移完成 v1 -> v2（迁移前备份：{meta.get('file')}）",
            )
        except Exception as e:  # noqa: BLE001
            try:
                self._con.rollback()
            except Exception:
                pass
            self.migration_error = f"迁移失败: {e}"
            self._log("error", f"[bond] 数据库迁移失败，保持 v1 结构: {e}")

    def _log(self, level: str, message: str) -> None:
        logger = self.logger
        if logger is None:
            return
        try:
            fn = getattr(logger, level, None) or getattr(logger, "warning", None)
            if callable(fn):
                fn(message)
        except Exception:
            pass

    def _commit_locked(self) -> None:
        """事务内推迟提交；事务外照常 commit。"""
        if self._tx_depth <= 0:
            self._con.commit()

    @contextmanager
    def write_tx(self) -> Iterator["Store"]:
        """写事务：同一线程内多个 Store 方法单事务提交/回滚；跨线程由锁串行。"""
        with self._lock:
            if self._tx_depth > 0:
                self._tx_depth += 1
                try:
                    yield self
                finally:
                    self._tx_depth -= 1
                return
            self._con.execute("BEGIN IMMEDIATE")
            self._tx_depth = 1
            try:
                yield self
            except BaseException:
                self._tx_depth = 0
                try:
                    self._con.rollback()
                except Exception:
                    pass
                raise
            else:
                self._tx_depth = 0
                self._con.commit()

    def close(self) -> None:
        with self._lock:
            self._con.close()

    # ==================== users ====================

    def get_user(self, user_id: str) -> dict[str, Any] | None:
        """按 user_id 取档案；不存在返回 None。"""
        uid = _require_user_id(user_id)
        with self._lock:
            row = self._con.execute(
                "SELECT * FROM users WHERE user_id = ?", (uid,)
            ).fetchone()
        return dict(row) if row else None

    def ensure_user(
        self,
        user_id: str,
        now: int | float | None = None,
        stage: str = "听众",
        fav: float = 0.0,
        intim: float = 0.0,
    ) -> dict[str, Any]:
        """建档（已存在则原样返回）。首次建档写入给定初始阶段与初始好感/亲密。"""
        uid = _require_user_id(user_id)
        ts = _ts(now)
        with self._lock:
            self._con.execute(
                """INSERT OR IGNORE INTO users
                   (user_id, stage_shown, fav, intim, first_seen_at, last_seen_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (uid, stage, float(fav), float(intim), ts, ts, ts),
            )
            self._commit_locked()
            row = self._con.execute(
                "SELECT * FROM users WHERE user_id = ?", (uid,)
            ).fetchone()
        return dict(row)

    def update_user(
        self, user_id: str, *, now: int | float | None = None, **fields: Any
    ) -> dict[str, Any] | None:
        """更新档案字段并返回更新后的档案；档案不存在返回 None。"""
        uid = _require_user_id(user_id)
        if not fields:
            return self.get_user(uid)
        unknown = set(fields) - _USER_WRITABLE_COLUMNS
        if unknown:
            raise ValueError(f"不允许更新的字段: {', '.join(sorted(unknown))}")

        payload = dict(fields)
        payload.setdefault("updated_at", _ts(now))
        columns = ", ".join(f"{col} = ?" for col in payload)
        with self._lock:
            cur = self._con.execute(
                f"UPDATE users SET {columns} WHERE user_id = ?",
                (*payload.values(), uid),
            )
            self._commit_locked()
            if cur.rowcount == 0:
                return None
            row = self._con.execute(
                "SELECT * FROM users WHERE user_id = ?", (uid,)
            ).fetchone()
        return dict(row) if row else None

    def delete_user(self, user_id: str) -> bool:
        """归零删除档案（含事件、判定台账、阶段记录）；返回是否存在档案。"""
        uid = _require_user_id(user_id)
        with self.write_tx():
            exists = self._con.execute(
                "SELECT 1 FROM users WHERE user_id = ?", (uid,)
            ).fetchone()
            if not exists:
                return False
            self._con.execute("DELETE FROM events WHERE user_id = ?", (uid,))
            self._con.execute("DELETE FROM judgments WHERE user_id = ?", (uid,))
            self._con.execute("DELETE FROM stage_log WHERE user_id = ?", (uid,))
            self._con.execute("DELETE FROM decay_log WHERE user_id = ?", (uid,))
            self._con.execute("DELETE FROM users WHERE user_id = ?", (uid,))
            self._commit_locked()
        return True

    def list_users(self) -> list[dict[str, Any]]:
        """按最近互动时间倒序列出全部档案。"""
        with self._lock:
            rows = self._con.execute(
                "SELECT * FROM users ORDER BY last_seen_at DESC, user_id ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    # ==================== events ====================

    def add_event(
        self,
        user_id: str,
        text: str,
        *,
        fav_delta: float = 0,
        int_delta: float = 0,
        scope: str = "group",
        umo: str = "",
        kind: str = "事件",
        created_at: int | float | None = None,
        keep: int | None = None,
        importance: int | None = None,
        pinned: int = 0,
    ) -> int:
        """写入事件；keep 给定时按该用户滚动保留（重要/置顶近事不随滚动消失）。

        importance 为 None 时按变化幅度自动判定（|fav|>=3 或 |int|>=2 → 1）。
        """
        uid = _require_user_id(user_id)
        if scope not in _EVENT_SCOPES:
            raise ValueError("scope 只能是 private 或 group")
        # 存储层兜底：事件文本上限 30 字（PLAN 第 3 节）
        event_text = str(text or "")[:30]
        ts = _ts(created_at)
        imp = (
            auto_event_importance(fav_delta, int_delta)
            if importance is None
            else (1 if int(importance) else 0)
        )
        pin = 1 if int(pinned or 0) else 0
        with self.write_tx():
            cur = self._con.execute(
                """INSERT INTO events
                   (user_id, kind, text, fav_delta, int_delta, scope, umo, created_at,
                    importance, pinned)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    uid,
                    str(kind or "事件"),
                    event_text,
                    float(fav_delta),
                    float(int_delta),
                    scope,
                    str(umo or ""),
                    ts,
                    imp,
                    pin,
                ),
            )
            event_id = int(cur.lastrowid)
            if keep is not None:
                self._prune_events_locked(uid, int(keep))
            self._commit_locked()
        return event_id

    def _prune_events_locked(self, user_id: str, keep: int) -> int:
        keep = max(0, keep)
        if keep == 0:
            cur = self._con.execute(
                "DELETE FROM events WHERE user_id = ?", (user_id,)
            )
            return cur.rowcount
        removed = 0
        # 普通近事：滚动保留最近 keep 条
        cur = self._con.execute(
            """DELETE FROM events
               WHERE user_id = ?
                 AND pinned = 0 AND importance = 0
                 AND id NOT IN (
                     SELECT id FROM events
                     WHERE user_id = ? AND pinned = 0 AND importance = 0
                     ORDER BY created_at DESC, id DESC
                     LIMIT ?
                 )""",
            (user_id, user_id, keep),
        )
        removed += int(cur.rowcount or 0)
        # 重要 / 置顶近事：不随滚动消失，只受核心总上限约束（置顶优先保留）
        cur = self._con.execute(
            """DELETE FROM events
               WHERE user_id = ?
                 AND (pinned = 1 OR importance <> 0)
                 AND id NOT IN (
                     SELECT id FROM events
                     WHERE user_id = ? AND (pinned = 1 OR importance <> 0)
                     ORDER BY pinned DESC, created_at DESC, id DESC
                     LIMIT ?
                 )""",
            (user_id, user_id, EVENTS_CORE_KEEP),
        )
        removed += int(cur.rowcount or 0)
        return removed

    def prune_events(self, user_id: str, keep: int) -> int:
        """把某人的事件裁剪到最近 keep 条，返回删除条数。"""
        uid = _require_user_id(user_id)
        with self._lock:
            n = self._prune_events_locked(uid, int(keep))
            self._commit_locked()
        return n

    def list_events(
        self, user_id: str, limit: int = 60, *, include_pinned: bool = False
    ) -> list[dict[str, Any]]:
        """按时间倒序列出某人的事件；include_pinned 时额外补入最近窗口外的置顶事件。"""
        uid = _require_user_id(user_id)
        limit = max(1, int(limit))
        with self._lock:
            rows = self._con.execute(
                """SELECT * FROM events WHERE user_id = ?
                   ORDER BY created_at DESC, id DESC LIMIT ?""",
                (uid, limit),
            ).fetchall()
            if not include_pinned:
                return [dict(r) for r in rows]
            seen = {int(r["id"]) for r in rows}
            out = [dict(r) for r in rows]
            extra = self._con.execute(
                """SELECT * FROM events WHERE user_id = ? AND pinned = 1
                   ORDER BY created_at DESC, id DESC""",
                (uid,),
            ).fetchall()
            for r in extra:
                if int(r["id"]) not in seen:
                    out.append(dict(r))
                    seen.add(int(r["id"]))
        return out

    def set_event_pinned(
        self, user_id: str, event_id: int | str, pinned: bool
    ) -> dict[str, Any] | None:
        """置顶 / 取消置顶某人的一条近事；不存在或不属于该用户返回 None。"""
        uid = _require_user_id(user_id)
        if isinstance(event_id, bool):
            raise ValueError("event_id 必须是正整数")
        try:
            eid = int(str(event_id).strip())
        except (TypeError, ValueError):
            raise ValueError("event_id 必须是正整数") from None
        if eid <= 0:
            raise ValueError("event_id 必须是正整数")
        with self._lock:
            cur = self._con.execute(
                "UPDATE events SET pinned = ? WHERE id = ? AND user_id = ?",
                (1 if pinned else 0, eid, uid),
            )
            self._commit_locked()
            if int(cur.rowcount or 0) <= 0:
                return None
            row = self._con.execute(
                "SELECT * FROM events WHERE id = ? AND user_id = ?", (eid, uid)
            ).fetchone()
        return dict(row) if row is not None else None

    def delete_event_with_info(
        self, user_id: str, event_id: int | str
    ) -> dict[str, Any]:
        """删除指定近事并返回 {deleted,key_event,im_pending_set,event_id}。

        v2.1.13（16b）：关键近事（importance=1 或 pinned=1）删除后自动把该用户
        im_pending 置 1，让下一轮 active 请求重写印象/关系定位；普通近事不置位。
        """
        uid = _require_user_id(user_id)
        try:
            if isinstance(event_id, bool):
                raise ValueError
            eid = int(str(event_id).strip())
        except (TypeError, ValueError):
            raise ValueError("event_id 必须是正整数") from None
        if eid <= 0:
            raise ValueError("event_id 必须是正整数")
        ts = int(time.time())
        with self.write_tx():
            row = self._con.execute(
                "SELECT importance, pinned FROM events WHERE id = ? AND user_id = ?",
                (eid, uid),
            ).fetchone()
            if row is None:
                return {"deleted": False, "key_event": False,
                        "im_pending_set": False, "event_id": eid}
            key_event = bool(int(row["importance"] or 0) or int(row["pinned"] or 0))
            cur = self._con.execute(
                "DELETE FROM events WHERE id = ? AND user_id = ?", (eid, uid)
            )
            deleted = int(cur.rowcount or 0) > 0
            im_pending_set = False
            if deleted and key_event:
                cur2 = self._con.execute(
                    "UPDATE users SET im_pending = 1, updated_at = ? WHERE user_id = ?",
                    (ts, uid),
                )
                im_pending_set = int(cur2.rowcount or 0) > 0
            self._commit_locked()
        return {"deleted": deleted, "key_event": key_event,
                "im_pending_set": im_pending_set, "event_id": eid}

    def delete_event(self, user_id: str, event_id: int | str) -> bool:
        """只删除属于该用户的指定事件；不存在/属于他人返回 False（幂等）。"""
        return bool(self.delete_event_with_info(user_id, event_id)["deleted"])

    # ==================== judgments ====================

    def add_judgment(
        self,
        user_id: str,
        *,
        umo: str = "",
        mode: str = "",
        missed: bool | int = False,
        fav_raw: float = 0,
        int_raw: float = 0,
        fav_applied: float = 0,
        int_applied: float = 0,
        ev: str = "",
        im_updated: bool | int = False,
        created_at: int | float | None = None,
        source: str | None = None,
    ) -> int:
        """写入一条判定台账（含漏标与观察模式记录）。

        source：main=主回复标注；missed=主回复漏标（待补判/保持漏标）；fallback=补判补全。
        未指定时按 missed 自动推断。
        """
        uid = _require_user_id(user_id)
        ts = _ts(created_at)
        src = str(source) if source is not None else ("missed" if missed else "main")
        with self._lock:
            cur = self._con.execute(
                """INSERT INTO judgments
                   (user_id, umo, mode, missed, fav_raw, int_raw,
                    fav_applied, int_applied, ev, im_updated, source, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    uid,
                    str(umo or ""),
                    str(mode or ""),
                    int(bool(missed)),
                    float(fav_raw),
                    float(int_raw),
                    float(fav_applied),
                    float(int_applied),
                    str(ev or ""),
                    int(bool(im_updated)),
                    src,
                    ts,
                ),
            )
            self._commit_locked()
        return int(cur.lastrowid)

    def get_judgment(self, judgment_id: int) -> dict[str, Any] | None:
        """按 id 取一条判定台账；不存在返回 None。"""
        try:
            jid = int(judgment_id)
        except (TypeError, ValueError):
            return None
        with self._lock:
            row = self._con.execute(
                "SELECT * FROM judgments WHERE id = ?", (jid,)
            ).fetchone()
        return dict(row) if row else None

    def complete_judgment(
        self,
        judgment_id: int,
        *,
        fav_raw: float,
        int_raw: float,
        fav_applied: float,
        int_applied: float,
        ev: str = "",
        im_updated: bool | int = False,
        source: str = "fallback",
    ) -> bool:
        """把漏标台账（missed=1 且 source='missed'）补全为有效判定；条件更新，幂等。"""
        try:
            jid = int(judgment_id)
        except (TypeError, ValueError):
            return False
        with self._lock:
            cur = self._con.execute(
                """UPDATE judgments
                   SET missed = 0, source = ?, fav_raw = ?, int_raw = ?,
                       fav_applied = ?, int_applied = ?, ev = ?, im_updated = ?
                   WHERE id = ? AND missed = 1 AND source = 'missed'""",
                (
                    str(source),
                    float(fav_raw),
                    float(int_raw),
                    float(fav_applied),
                    float(int_applied),
                    str(ev or ""),
                    int(bool(im_updated)),
                    jid,
                ),
            )
            self._commit_locked()
            return cur.rowcount > 0

    def list_judgments(
        self, user_id: str | None = None, limit: int = 100
    ) -> list[dict[str, Any]]:
        """按时间倒序列出判定台账；user_id 为空时列全部。"""
        limit = max(1, int(limit))
        with self._lock:
            if user_id is None:
                rows = self._con.execute(
                    """SELECT * FROM judgments
                       ORDER BY created_at DESC, id DESC LIMIT ?""",
                    (limit,),
                ).fetchall()
            else:
                uid = _require_user_id(user_id)
                rows = self._con.execute(
                    """SELECT * FROM judgments WHERE user_id = ?
                       ORDER BY created_at DESC, id DESC LIMIT ?""",
                    (uid, limit),
                ).fetchall()
        return [dict(r) for r in rows]

    # ==================== stage_log ====================

    def add_stage_log(
        self,
        user_id: str,
        from_stage: str,
        to_stage: str,
        *,
        fav: float = 0,
        intim: float = 0,
        reason: str = "",
        created_at: int | float | None = None,
    ) -> int:
        """写入阶段变更记录（v2 时间线面板预埋）。"""
        uid = _require_user_id(user_id)
        ts = _ts(created_at)
        with self._lock:
            cur = self._con.execute(
                """INSERT INTO stage_log
                   (user_id, from_stage, to_stage, fav, intim, reason, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    uid,
                    str(from_stage or ""),
                    str(to_stage or ""),
                    float(fav),
                    float(intim),
                    str(reason or ""),
                    ts,
                ),
            )
            self._commit_locked()
        return int(cur.lastrowid)

    def list_stage_log(
        self, user_id: str, limit: int = 100
    ) -> list[dict[str, Any]]:
        """按时间倒序列出某人的阶段变更。"""
        uid = _require_user_id(user_id)
        limit = max(1, int(limit))
        with self._lock:
            rows = self._con.execute(
                """SELECT * FROM stage_log WHERE user_id = ?
                   ORDER BY created_at DESC, id DESC LIMIT ?""",
                (uid, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    # ==================== V2-M1：自动回落记录 ====================

    def add_decay_log(
        self,
        user_id: str,
        kind: str,
        delta: float,
        *,
        before_value: float = 0,
        after_value: float = 0,
        reason: str = "",
        created_at: int | float | None = None,
    ) -> int:
        """写入一条自动回落/衰减记录（不进 events，不注入模型）。"""
        uid = _require_user_id(user_id)
        ts = _ts(created_at)
        with self._lock:
            cur = self._con.execute(
                """INSERT INTO decay_log
                   (user_id, kind, delta, before_value, after_value, reason, created_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)""",
                (
                    uid,
                    str(kind or ""),
                    float(delta),
                    float(before_value),
                    float(after_value),
                    str(reason or ""),
                    ts,
                ),
            )
            self._commit_locked()
        return int(cur.lastrowid)

    def list_decay_log(
        self, user_id: str, limit: int = 20
    ) -> list[dict[str, Any]]:
        """按时间倒序列出某人的自动回落记录。"""
        uid = _require_user_id(user_id)
        limit = max(1, int(limit))
        with self._lock:
            rows = self._con.execute(
                """SELECT * FROM decay_log WHERE user_id = ?
                   ORDER BY created_at DESC, id DESC LIMIT ?""",
                (uid, limit),
            ).fetchall()
        return [dict(r) for r in rows]

    # ==================== 内部元数据 ====================

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        """读取内部元数据（如门槛配置签名）。"""
        with self._lock:
            row = self._con.execute(
                "SELECT value FROM meta WHERE key = ?", (str(key),)
            ).fetchone()
        return str(row["value"]) if row else default

    def set_meta(self, key: str, value: str) -> None:
        """写入内部元数据。"""
        with self._lock:
            self._con.execute(
                """INSERT INTO meta (key, value) VALUES (?, ?)
                   ON CONFLICT(key) DO UPDATE SET value = excluded.value""",
                (str(key), str(value)),
            )
            self._commit_locked()

    # ==================== V2-M0：备份 / 恢复 ====================

    def create_backup(
        self,
        prefix: str = AUTO_PREFIX,
        *,
        keep: int | None = None,
        now: int | float | None = None,
    ) -> dict[str, Any]:
        """创建 SQLite 一致性快照（不阻塞写锁；用独立只读连接做在线备份）。"""
        with self._backup_lock:
            meta = create_snapshot(
                self.db_path,
                self.backups_dir,
                prefix,
                now if now is not None else self.backup_now,
            )
            removed: list[str] = []
            if prefix == AUTO_PREFIX and keep is not None:
                removed = prune_backups(self.backups_dir, keep_auto=int(keep))
            elif prefix != AUTO_PREFIX:
                removed = prune_backups(self.backups_dir, keep_auto=None)
            meta["pruned"] = removed
            return meta

    def list_backups(self, limit: int = 50) -> list[dict[str, Any]]:
        """列出备份快照元数据（新→旧）。"""
        return list_backups(self.backups_dir, limit)

    def _restore_copy(self, source_path: Path) -> None:
        """把快照写回活库连接（独立方法便于测试注入失败回滚）。"""
        src = sqlite3.connect(str(source_path))
        try:
            src.backup(self._con)
        finally:
            src.close()

    def restore_backup(
        self,
        filename: str,
        *,
        now: int | float | None = None,
        keep_protected: int = 3,
    ) -> dict[str, Any]:
        """校验并恢复 ``bond-*.db``；恢复前自动生成 pre-restore 快照，失败回滚。"""
        name = validate_restore_name(filename)
        path = self.backups_dir / name
        if not path.is_file():
            raise BackupError(f"备份不存在: {name}")
        info = inspect_snapshot(path)
        if info.get("integrity_check") != "ok":
            raise BackupError(f"备份完整性校验未通过: {info.get('integrity_check')}")
        if str(info.get("schema_version") or "") != "2":
            raise BackupError(
                f"仅支持恢复 schema_version=2 的备份（当前 {info.get('schema_version')}）"
            )
        with self._backup_lock:
            with self._lock:
                if self._tx_depth > 0:
                    raise BackupError("判定事务进行中，稍后再恢复")
                pre = create_snapshot(
                    self.db_path,
                    self.backups_dir,
                    PRE_RESTORE_PREFIX,
                    now if now is not None else self.backup_now,
                    source_conn=self._con,
                )
                prune_backups(
                    self.backups_dir, keep_auto=None, protected_keep=keep_protected
                )
                try:
                    self._restore_copy(path)
                    # 恢复后补齐结构：旧版 v2 快照可能缺后续增量列/索引（source、residual_*、
                    # importance/pinned、identity_*、decay_log 索引等），不补齐则运行期查询/写入报错
                    self._con.executescript(_SCHEMA)
                    self._ensure_daily_columns_locked()
                    self._con.execute("PRAGMA user_version=2")
                    self._con.commit()
                except Exception as e:  # noqa: BLE001
                    try:
                        self._restore_copy(Path(pre["path"]))
                    except Exception as e2:  # noqa: BLE001
                        raise BackupError(
                            f"恢复失败且回滚失败: {e}; rollback: {e2}"
                        ) from e
                    raise BackupError(f"恢复失败，已回滚到恢复前状态: {e}") from e
                row = self._con.execute(
                    "SELECT value FROM meta WHERE key = 'schema_version'"
                ).fetchone()
                self.schema_version = int(str(row[0])) if row else 1
                try:
                    self._con.execute("PRAGMA wal_checkpoint(PASSIVE)")
                except Exception:
                    pass
                return {
                    "restored": name,
                    "pre_restore": pre.get("file"),
                    "counts": info.get("counts", {}),
                    "schema_version": self.schema_version,
                }

    # ==================== 概况 ====================

    def counts(self) -> dict[str, int]:
        """各表行数（启动日志与测试用）。"""
        with self._lock:
            return {
                table: int(
                    self._con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                )
                for table in ("users", "events", "judgments", "stage_log")
            }

    # ==================== M3：面板查询与漂移统计 ====================

    @staticmethod
    def _like_escape(query: str) -> str:
        """转义 LIKE 通配符，让搜索按字面匹配（配合 ESCAPE '\\'）。"""
        text = str(query or "")
        return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")

    def list_users_filtered(
        self, query: str = "", limit: int = 300, *, offset: int = 0
    ) -> list[dict[str, Any]]:
        """按最近互动倒序列出用户；query 非空时在 QQ 号/印象/阶段上做字面模糊匹配。"""
        limit = max(1, min(1000, int(limit)))
        offset = max(0, int(offset))
        q = str(query or "").strip()
        with self._lock:
            if q:
                like = f"%{self._like_escape(q)}%"
                rows = self._con.execute(
                    """SELECT * FROM users
                       WHERE user_id LIKE ? ESCAPE '\\' OR impression LIKE ? ESCAPE '\\'
                             OR stage_shown LIKE ? ESCAPE '\\'
                       ORDER BY last_seen_at DESC, user_id ASC LIMIT ? OFFSET ?""",
                    (like, like, like, limit, offset),
                ).fetchall()
            else:
                rows = self._con.execute(
                    """SELECT * FROM users
                       ORDER BY last_seen_at DESC, user_id ASC LIMIT ? OFFSET ?""",
                    (limit, offset),
                ).fetchall()
        return [dict(r) for r in rows]

    def count_users_filtered(self, query: str = "") -> int:
        """与 list_users_filtered 相同口径的用户总数（分页/截断提示用）。"""
        q = str(query or "").strip()
        with self._lock:
            if q:
                like = f"%{self._like_escape(q)}%"
                row = self._con.execute(
                    """SELECT COUNT(*) FROM users
                       WHERE user_id LIKE ? ESCAPE '\\' OR impression LIKE ? ESCAPE '\\'
                             OR stage_shown LIKE ? ESCAPE '\\'""",
                    (like, like, like),
                ).fetchone()
            else:
                row = self._con.execute("SELECT COUNT(*) FROM users").fetchone()
        return int(row[0]) if row else 0

    def recent_events(
        self, limit: int = 100, user_id: str | None = None
    ) -> list[dict[str, Any]]:
        """全局或指定用户的事件流（按时间倒序）。"""
        limit = max(1, min(500, int(limit)))
        with self._lock:
            if user_id:
                uid = _require_user_id(user_id)
                rows = self._con.execute(
                    """SELECT * FROM events WHERE user_id = ?
                       ORDER BY created_at DESC, id DESC LIMIT ?""",
                    (uid, limit),
                ).fetchall()
            else:
                rows = self._con.execute(
                    """SELECT * FROM events
                       ORDER BY created_at DESC, id DESC LIMIT ?""",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    def set_residual(
        self, user_id: str, level: int, until: int, *, now: int | float | None = None
    ) -> None:
        """写入短期情绪余温（level -3..+2；until 到期 unix 秒）；不新建档案。"""
        uid = _require_user_id(user_id)
        ts = int(time.time() if now is None else now)
        with self._lock:
            self._con.execute(
                "UPDATE users SET residual_level = ?, residual_until = ?, updated_at = ? "
                "WHERE user_id = ?",
                (int(level), int(until), ts, uid),
            )
            self._commit_locked()

    def record_daily_stat(
        self,
        day_key: str,
        *,
        budget_hits: int = 0,
        passive_msgs: int = 0,
        passive_intim: float = 0.0,
    ) -> None:
        """累加当日漂移统计计数（面板用；不参与判定逻辑）。"""
        key = str(day_key or "").strip()
        if not key:
            return
        with self._lock:
            self._con.execute(
                """INSERT INTO daily_stats (day_key, budget_hits, passive_msgs, passive_intim)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(day_key) DO UPDATE SET
                     budget_hits = budget_hits + excluded.budget_hits,
                     passive_msgs = passive_msgs + excluded.passive_msgs,
                     passive_intim = passive_intim + excluded.passive_intim""",
                (key, int(budget_hits), int(passive_msgs), float(passive_intim)),
            )
            self._commit_locked()

    def record_identity_scan(
        self, hit: bool, *, now: int | float | None = None
    ) -> str:
        """J1 观察：记录一次 LLM 请求的上下文扫描（checks +1；命中则 hits +1）。

        只记整型计数，不落任何文本；day_key 按本地自然日。
        """
        ts = int(time.time() if now is None else now)
        key = self._local_day(ts)
        with self._lock:
            self._con.execute(
                """INSERT INTO daily_stats (day_key, identity_hits, identity_checks)
                   VALUES (?, ?, 1)
                   ON CONFLICT(day_key) DO UPDATE SET
                     identity_hits = identity_hits + excluded.identity_hits,
                     identity_checks = identity_checks + excluded.identity_checks""",
                (key, 1 if hit else 0),
            )
            self._commit_locked()
        return key

    @staticmethod
    def _local_day(ts: int | float) -> str:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d")

    def stats(self, days: int = 7, now: int | float | None = None) -> dict[str, Any]:
        """漂移监控统计：标注命中/漏标、平均好感变化、非零占比、预算触顶、在场累积。"""
        days = max(1, min(90, int(days)))
        ts_now = int(time.time() if now is None else now)
        today = datetime.fromtimestamp(ts_now).date()
        start_day = today - timedelta(days=days - 1)
        start_ts = int(
            datetime.combine(start_day, dtime.min).timestamp()
        )
        with self._lock:
            rows = self._con.execute(
                """SELECT user_id, mode, missed, source, fav_raw, fav_applied,
                          int_raw, int_applied, created_at
                   FROM judgments WHERE created_at >= ? ORDER BY created_at ASC""",
                (start_ts,),
            ).fetchall()
            stat_rows = self._con.execute(
                "SELECT * FROM daily_stats WHERE day_key >= ? ORDER BY day_key ASC",
                (start_day.strftime("%Y-%m-%d"),),
            ).fetchall()
            user_rows = self._con.execute(
                "SELECT stage_shown, fav FROM users"
            ).fetchall()
            ev_count = int(
                self._con.execute(
                    "SELECT COUNT(*) FROM events WHERE created_at >= ?", (start_ts,)
                ).fetchone()[0]
            )

        daily_map: dict[str, dict[str, Any]] = {}

        def bucket(day: str) -> dict[str, Any]:
            if day not in daily_map:
                daily_map[day] = {
                    "day": day,
                    "judgments": 0,
                    "missed": 0,
                    "fav_raw_sum": 0.0,
                    "fav_applied_sum": 0.0,
                    "int_raw_sum": 0.0,
                    "int_applied_sum": 0.0,
                    "nonzero_raw": 0,
                    "nonzero_applied": 0,
                    "budget_hits": 0,
                    "passive_msgs": 0,
                    "passive_intim": 0.0,
                    "identity_hits": 0,
                    "identity_checks": 0,
                    "fallback": 0,
                }
            return daily_map[day]

        for r in rows:
            day = self._local_day(int(r["created_at"]))
            b = bucket(day)
            b["judgments"] += 1
            if int(r["missed"] or 0):
                b["missed"] += 1
            else:
                if str(r["source"] or "") == "fallback":
                    b["fallback"] += 1
                fr, fa = float(r["fav_raw"] or 0), float(r["fav_applied"] or 0)
                b["fav_raw_sum"] += fr
                b["fav_applied_sum"] += fa
                b["int_raw_sum"] += float(r["int_raw"] or 0)
                b["int_applied_sum"] += float(r["int_applied"] or 0)
                if abs(fr) > 1e-9:
                    b["nonzero_raw"] += 1
                if abs(fa) > 1e-9:
                    b["nonzero_applied"] += 1
        for s in stat_rows:
            b = bucket(str(s["day_key"]))
            b["budget_hits"] += int(s["budget_hits"] or 0)
            b["passive_msgs"] += int(s["passive_msgs"] or 0)
            b["passive_intim"] += float(s["passive_intim"] or 0)
            keys = s.keys()
            if "identity_hits" in keys:
                b["identity_hits"] += int(s["identity_hits"] or 0)
            if "identity_checks" in keys:
                b["identity_checks"] += int(s["identity_checks"] or 0)

        def mean(total: float, n: int) -> float | None:
            return round(total / n, 4) if n else None

        def rate(num: int, den: int) -> float | None:
            return round(num / den, 4) if den else None

        daily: list[dict[str, Any]] = []
        totals = {
            "judgments": 0,
            "missed": 0,
            "valid": 0,
            "fav_raw_sum": 0.0,
            "fav_applied_sum": 0.0,
            "int_raw_sum": 0.0,
            "int_applied_sum": 0.0,
            "nonzero_raw": 0,
            "nonzero_applied": 0,
            "budget_hits": 0,
            "passive_msgs": 0,
            "passive_intim": 0.0,
            "identity_hits": 0,
            "identity_checks": 0,
            "fallback": 0,
        }
        for day in sorted(daily_map):
            b = daily_map[day]
            valid = b["judgments"] - b["missed"]
            daily.append(
                {
                    "day": day,
                    "judgments": b["judgments"],
                    "missed": b["missed"],
                    "hit_rate": rate(valid, b["judgments"]),
                    "missed_rate": rate(b["missed"], b["judgments"]),
                    "fallback": b["fallback"],
                    "fallback_rate": rate(b["fallback"], b["judgments"]),
                    "main_hit_rate": rate(valid - b["fallback"], b["judgments"]),
                    "avg_fav_raw": mean(b["fav_raw_sum"], valid),
                    "avg_fav_applied": mean(b["fav_applied_sum"], valid),
                    "avg_int_applied": mean(b["int_applied_sum"], valid),
                    "nonzero_rate": rate(b["nonzero_raw"], valid),
                    "applied_nonzero_rate": rate(b["nonzero_applied"], valid),
                    "budget_hits": b["budget_hits"],
                    "passive_msgs": b["passive_msgs"],
                    "passive_intim": round(b["passive_intim"], 4),
                    "identity_hits": b["identity_hits"],
                    "identity_checks": b["identity_checks"],
                }
            )
            for k in ("judgments", "missed", "nonzero_raw", "nonzero_applied",
                      "budget_hits", "passive_msgs", "identity_hits", "identity_checks", "fallback"):
                totals[k] += b[k]
            for k in ("fav_raw_sum", "fav_applied_sum", "int_raw_sum",
                      "int_applied_sum", "passive_intim"):
                totals[k] += b[k]
        totals["valid"] = totals["judgments"] - totals["missed"]
        stages: dict[str, int] = {}
        for u in user_rows:
            name = str(u["stage_shown"] or "听众")
            stages[name] = stages.get(name, 0) + 1
        return {
            "days": days,
            "generated_at": ts_now,
            "totals": {
                "users": len(user_rows),
                "events": ev_count,
                "judgments": totals["judgments"],
                "missed": totals["missed"],
                "valid": totals["valid"],
                "hit_rate": rate(totals["valid"], totals["judgments"]),
                "missed_rate": rate(totals["missed"], totals["judgments"]),
                "fallback": totals["fallback"],
                "fallback_rate": rate(totals["fallback"], totals["judgments"]),
                "main_hit_rate": rate(
                    totals["valid"] - totals["fallback"], totals["judgments"]
                ),
                "avg_fav_raw": mean(totals["fav_raw_sum"], totals["valid"]),
                "avg_fav_applied": mean(totals["fav_applied_sum"], totals["valid"]),
                "avg_int_raw": mean(totals["int_raw_sum"], totals["valid"]),
                "avg_int_applied": mean(totals["int_applied_sum"], totals["valid"]),
                "nonzero_rate": rate(totals["nonzero_raw"], totals["valid"]),
                "applied_nonzero_rate": rate(
                    totals["nonzero_applied"], totals["valid"]
                ),
                "budget_hits": totals["budget_hits"],
                "passive_msgs": totals["passive_msgs"],
                "passive_intim": round(totals["passive_intim"], 4),
                "identity_hits": totals["identity_hits"],
                "identity_checks": totals["identity_checks"],
                "identity_rate": rate(
                    totals["identity_hits"], totals["identity_checks"]
                ),
            },
            "daily": daily,
            "stages": [{"stage": k, "count": v} for k, v in stages.items()],
        }
