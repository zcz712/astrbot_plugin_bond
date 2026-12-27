"""SQLite 快照备份 / 校验 / 保留 / 恢复名解析（V2-M0 D2）。

零 astrbot 依赖（纯 sqlite3 + 标准库），供 Store 与测试直接使用。
命名：``<prefix>-YYYYMMDD-HHMMSS[-N].db`` + 同名 ``.json`` 元数据。
prefix：``bond``（自动/手动，可恢复）、``pre-v2``（迁移前）、``pre-restore``（恢复前）。
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any

AUTO_PREFIX = "bond"
PRE_MIGRATION_PREFIX = "pre-v2"
PRE_RESTORE_PREFIX = "pre-restore"
ALLOWED_PREFIXES = (AUTO_PREFIX, PRE_MIGRATION_PREFIX, PRE_RESTORE_PREFIX)
RESTORABLE_PREFIX = AUTO_PREFIX
PROTECTED_PREFIXES = (PRE_MIGRATION_PREFIX, PRE_RESTORE_PREFIX)
PROTECTED_KEEP = 3
DEFAULT_LIST_LIMIT = 50
MAX_LIST_LIMIT = 200
REQUIRED_SCHEMA_VERSION = "2"
BACKUP_TABLES = ("users", "events", "judgments", "stage_log", "decay_log")

_SNAPSHOT_RE = re.compile(r"^(bond|pre-v2|pre-restore)-(\d{8}-\d{6})(?:-(\d+))?\.db$")


class BackupError(RuntimeError):
    """备份 / 恢复失败。"""


def _ts(now: int | float | None) -> int:
    return int(time.time() if now is None else now)


def backups_dir_path(backups_dir: str | Path) -> Path:
    return Path(backups_dir)


def parse_snapshot_name(name: str) -> tuple[str, str, int] | None:
    """解析快照基名 -> (prefix, YYYYMMDD-HHMMSS, seq)；不匹配返回 None。"""
    m = _SNAPSHOT_RE.match(str(name or ""))
    if not m:
        return None
    return m.group(1), m.group(2), int(m.group(3) or 1)


def _sort_key(path: Path) -> tuple[int, int]:
    parsed = parse_snapshot_name(path.name)
    if not parsed:
        return (0, 0)
    _prefix, stamp, seq = parsed
    return (int(stamp.replace("-", "")), seq)


def _meta_path(snapshot_path: str | Path) -> Path:
    return Path(str(snapshot_path) + ".json")


def _unique_snapshot_path(backups_dir: Path, prefix: str, ts: int) -> Path:
    base = f"{prefix}-{datetime.fromtimestamp(ts).strftime('%Y%m%d-%H%M%S')}"
    candidate = backups_dir / f"{base}.db"
    n = 2
    while candidate.exists() or _meta_path(candidate).exists():
        candidate = backups_dir / f"{base}-{n}.db"
        n += 1
    return candidate


def _sha256_16(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def inspect_snapshot(path: str | Path) -> dict[str, Any]:
    """对单个快照做完整性检查并返回元数据（不抛 SQLite 杂错，统一成字段）。"""
    p = Path(path)
    if not p.is_file():
        raise BackupError(f"快照不存在: {p.name}")
    size = p.stat().st_size
    sha = _sha256_16(p)
    integrity = "error"
    schema_version: str | None = None
    counts: dict[str, int] = {}
    con = None
    try:
        con = sqlite3.connect(str(p))
        rows = con.execute("PRAGMA integrity_check").fetchall()
        integrity = "ok" if rows == [("ok",)] else "; ".join(str(r[0]) for r in rows)[:200]
        tables = {
            str(r[0])
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if "meta" in tables:
            row = con.execute(
                "SELECT value FROM meta WHERE key = 'schema_version'"
            ).fetchone()
            schema_version = str(row[0]) if row else "1"
        for table in BACKUP_TABLES:
            if table in tables:
                counts[table] = int(
                    con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                )
    except Exception as e:  # noqa: BLE001
        integrity = f"error: {e}"[:200]
    finally:
        if con is not None:
            try:
                con.close()
            except Exception:
                pass
    return {
        "size": size,
        "sha256_16": sha,
        "integrity_check": integrity,
        "schema_version": schema_version,
        "counts": counts,
    }


def write_meta(snapshot_path: str | Path, meta: dict[str, Any]) -> None:
    path = _meta_path(snapshot_path)
    tmp = Path(str(path) + ".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def _read_meta(snapshot_path: str | Path) -> dict[str, Any]:
    path = _meta_path(snapshot_path)
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def create_snapshot(
    db_path: str | Path,
    backups_dir: str | Path,
    prefix: str = AUTO_PREFIX,
    now: int | float | None = None,
    *,
    source_conn: sqlite3.Connection | None = None,
) -> dict[str, Any]:
    """用 SQLite 在线备份 API 生成一致性快照 + 元数据；失败清理半成品并抛错。"""
    if prefix not in ALLOWED_PREFIXES:
        raise BackupError(f"未知快照前缀: {prefix}")
    bdir = Path(backups_dir)
    bdir.mkdir(parents=True, exist_ok=True)
    ts = _ts(now)
    dest_path = _unique_snapshot_path(bdir, prefix, ts)
    src = source_conn
    own_src = src is None
    if own_src:
        src_path = Path(db_path)
        if not src_path.is_file():
            raise BackupError(f"数据库文件不存在: {src_path.name}")
        src = sqlite3.connect(str(src_path), timeout=5)
    dest: sqlite3.Connection | None = None
    try:
        dest = sqlite3.connect(str(dest_path))
        assert src is not None
        src.backup(dest)
    except Exception as e:  # noqa: BLE001
        try:
            if dest is not None:
                dest.close()
                dest = None
        except Exception:
            pass
        try:
            for f in (dest_path, _meta_path(dest_path)):
                if f.exists():
                    f.unlink()
        except Exception:
            pass
        raise BackupError(f"创建快照失败: {e}") from e
    finally:
        if dest is not None:
            try:
                dest.close()
            except Exception:
                pass
        if own_src and src is not None:
            try:
                src.close()
            except Exception:
                pass

    # 对副本做完整性检查（打开只读副本）
    try:
        info = inspect_snapshot(dest_path)
    except Exception as e:  # noqa: BLE001
        try:
            dest_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise BackupError(f"快照校验失败: {e}") from e
    if info.get("integrity_check") != "ok" or int(info.get("size") or 0) <= 0:
        try:
            dest_path.unlink(missing_ok=True)
            _meta_path(dest_path).unlink(missing_ok=True)
        except Exception:
            pass
        raise BackupError(f"快照完整性校验未通过: {info.get('integrity_check')}")
    meta: dict[str, Any] = {
        "file": dest_path.name,
        "created_at": ts,
        "prefix": prefix,
        **info,
    }
    try:
        write_meta(dest_path, meta)
    except Exception as e:  # noqa: BLE001
        try:
            dest_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise BackupError(f"写入快照元数据失败: {e}") from e
    meta["path"] = str(dest_path)
    return meta


def list_backups(
    backups_dir: str | Path, limit: int = DEFAULT_LIST_LIMIT
) -> list[dict[str, Any]]:
    """列出快照（新→旧），返回元数据汇总；不触碰、不移除任何文件。"""
    bdir = Path(backups_dir)
    if not bdir.is_dir():
        return []
    try:
        limit_n = max(1, min(MAX_LIST_LIMIT, int(limit)))
    except (TypeError, ValueError):
        limit_n = DEFAULT_LIST_LIMIT
    files = [p for p in bdir.iterdir() if p.is_file() and parse_snapshot_name(p.name)]
    files.sort(key=_sort_key, reverse=True)
    result: list[dict[str, Any]] = []
    for p in files[:limit_n]:
        meta = _read_meta(p)
        parsed = parse_snapshot_name(p.name)
        entry: dict[str, Any] = {
            "file": p.name,
            "prefix": parsed[0] if parsed else "",
            "created_at": meta.get("created_at"),
            "size": meta.get("size", p.stat().st_size),
            "integrity_check": meta.get("integrity_check", "unknown"),
            "schema_version": meta.get("schema_version"),
            "counts": meta.get("counts", {}),
            "sha256_16": meta.get("sha256_16", ""),
            "restorable": bool(parsed and parsed[0] == RESTORABLE_PREFIX),
        }
        if not meta:
            try:
                info = inspect_snapshot(p)
                entry.update(
                    integrity_check=info["integrity_check"],
                    schema_version=info["schema_version"],
                    counts=info["counts"],
                    size=info["size"],
                    sha256_16=info["sha256_16"],
                )
            except Exception:
                entry["integrity_check"] = "unreadable"
        result.append(entry)
    return result


def prune_backups(
    backups_dir: str | Path,
    keep_auto: int | None = 7,
    protected_keep: int = PROTECTED_KEEP,
) -> list[str]:
    """按策略删旧快照：bond-* 保留最近 keep_auto（None=不裁）；pre-v2/pre-restore 各保留最近 protected_keep。"""
    bdir = Path(backups_dir)
    if not bdir.is_dir():
        return []
    files = [p for p in bdir.iterdir() if p.is_file() and parse_snapshot_name(p.name)]
    by_prefix: dict[str, list[Path]] = {}
    for p in files:
        parsed = parse_snapshot_name(p.name)
        if parsed:
            by_prefix.setdefault(parsed[0], []).append(p)
    removed: list[str] = []
    for prefix, paths in by_prefix.items():
        paths.sort(key=_sort_key, reverse=True)
        if prefix == AUTO_PREFIX:
            if keep_auto is None:
                continue
            keep_n = max(1, int(keep_auto))
        else:
            keep_n = max(1, int(protected_keep))
        for old in paths[keep_n:]:
            try:
                old.unlink(missing_ok=True)
                _meta_path(old).unlink(missing_ok=True)
                removed.append(old.name)
            except Exception:
                # 单个清理失败不阻断其余清理
                continue
    return removed


def validate_restore_name(filename: str) -> str:
    """只接受 bond-*.db 的裸基名；拒绝路径穿越/其它前缀。"""
    name = str(filename or "").strip()
    if not name or "/" in name or "\\" in name or "\x00" in name:
        raise BackupError("备份文件名非法")
    if Path(name).name != name or name in (".", ".."):
        raise BackupError("备份文件名非法")
    parsed = parse_snapshot_name(name)
    if not parsed or parsed[0] != RESTORABLE_PREFIX:
        raise BackupError("只允许恢复 bond-*.db 快照")
    return name
