"""SQLite operations on Cursor's globalStorage/state.vscdb."""

from __future__ import annotations

import base64
import json
import sqlite3
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from cursor_data_manager.safety import (
    DiskSpaceError,
    SchemaMismatchError,
    check_disk_space,
    format_bytes,
    verify_schema,
)


@dataclass
class ConversationHeader:
    composer_id: str
    workspace_id: str
    name: str
    subtitle: str
    unified_mode: str
    created_at: int | None
    last_updated_at: int | None
    is_archived: bool
    is_subagent: bool
    raw_row: dict[str, Any]
    files_changed: int = 0
    lines_added: int = 0
    lines_removed: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "composerId": self.composer_id,
            "workspaceId": self.workspace_id,
            "name": self.name,
            "subtitle": self.subtitle,
            "unifiedMode": self.unified_mode,
            "createdAt": self.created_at,
            "lastUpdatedAt": self.last_updated_at,
            "createdAtIso": _ms_to_iso(self.created_at),
            "lastUpdatedAtIso": _ms_to_iso(self.last_updated_at),
            "isArchived": self.is_archived,
            "isSubagent": self.is_subagent,
            "filesChanged": self.files_changed,
            "linesAdded": self.lines_added,
            "linesRemoved": self.lines_removed,
        }


def _ms_to_iso(ms: int | None) -> str | None:
    if not ms:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000.0).strftime("%Y-%m-%d %H:%M:%S")
    except Exception:
        return None


def _prefix_range(prefix: str) -> tuple[str, str]:
    """Return (low, high) bounds so SQLite uses the B-tree index on TEXT key."""
    return prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1)


def open_db(state_db: Path, readonly: bool = True) -> sqlite3.Connection:
    if readonly:
        uri = "file:" + str(state_db).replace("\\", "/") + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=30.0)
    else:
        conn = sqlite3.connect(str(state_db), timeout=30.0)
    conn.row_factory = sqlite3.Row
    return conn


def ensure_schema(state_db: Path) -> None:
    ok, msg = verify_schema(state_db)
    if not ok:
        raise SchemaMismatchError(msg)


def get_db_counts(state_db: Path) -> dict[str, int]:
    """Lightweight counts of composerHeaders and cursorDiskKV."""
    ensure_schema(state_db)
    conn = open_db(state_db, readonly=True)
    try:
        headers_count = conn.execute("SELECT COUNT(*) FROM composerHeaders").fetchone()[0]
        kv_count = conn.execute("SELECT COUNT(*) FROM cursorDiskKV").fetchone()[0]
        return {
            "composerHeaders": headers_count,
            "cursorDiskKV": kv_count,
        }
    finally:
        conn.close()


def count_conversations_by_workspace(state_db: Path) -> dict[str, int]:
    ensure_schema(state_db)
    conn = open_db(state_db, readonly=True)
    try:
        rows = conn.execute(
            "SELECT COALESCE(workspaceId, 'unknown') AS ws, COUNT(*) AS cnt "
            "FROM composerHeaders GROUP BY ws"
        ).fetchall()
        return {row["ws"]: row["cnt"] for row in rows}
    finally:
        conn.close()


def last_updated_by_workspace(state_db: Path) -> dict[str, int]:
    """返回每个工作区最近一次对话更新时间（毫秒时间戳）。"""
    ensure_schema(state_db)
    conn = open_db(state_db, readonly=True)
    try:
        rows = conn.execute(
            "SELECT COALESCE(workspaceId, 'unknown') AS ws, MAX(COALESCE(lastUpdatedAt, createdAt, 0)) AS ts "
            "FROM composerHeaders GROUP BY ws"
        ).fetchall()
        return {row["ws"]: int(row["ts"] or 0) for row in rows}
    finally:
        conn.close()


def list_conversations(
    state_db: Path,
    workspace_id: str | None = None,
    before_ms: int | None = None,
    search: str | None = None,
    include_subagents: bool = True,
    limit: int | None = None,
) -> list[ConversationHeader]:
    ensure_schema(state_db)
    conn = open_db(state_db, readonly=True)
    try:
        clauses: list[str] = []
        params: list[Any] = []
        if workspace_id:
            clauses.append("workspaceId = ?")
            params.append(workspace_id)
        if before_ms is not None:
            clauses.append("COALESCE(lastUpdatedAt, createdAt, 0) < ?")
            params.append(before_ms)
        if not include_subagents:
            clauses.append("COALESCE(isSubagent, 0) = 0")

        sql = "SELECT * FROM composerHeaders"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY COALESCE(lastUpdatedAt, createdAt, 0) DESC"
        if limit is not None and not search:
            sql += " LIMIT ?"
            params.append(limit)

        results: list[ConversationHeader] = []
        search_lower = search.lower() if search else None

        for row in conn.execute(sql, params):
            raw = dict(row)
            meta: dict[str, Any] = {}
            val = raw.get("value")
            if isinstance(val, (bytes, bytearray)):
                val = val.decode("utf-8", errors="replace")
            if isinstance(val, str) and val:
                try:
                    meta = json.loads(val)
                except Exception:
                    meta = {}

            name = str(meta.get("name") or "")
            subtitle = str(meta.get("subtitle") or "")
            unified_mode = str(meta.get("unifiedMode") or "")

            if search_lower:
                haystack = f"{raw['composerId']} {name} {subtitle}".lower()
                if search_lower not in haystack:
                    continue

            results.append(
                ConversationHeader(
                    composer_id=raw["composerId"],
                    workspace_id=raw.get("workspaceId") or "",
                    name=name or "(无标题)",
                    subtitle=subtitle,
                    unified_mode=unified_mode,
                    created_at=raw.get("createdAt"),
                    last_updated_at=raw.get("lastUpdatedAt"),
                    is_archived=bool(raw.get("isArchived")),
                    is_subagent=bool(raw.get("isSubagent")),
                    raw_row=raw,
                    files_changed=int(meta.get("filesChangedCount") or 0),
                    lines_added=int(meta.get("totalLinesAdded") or 0),
                    lines_removed=int(meta.get("totalLinesRemoved") or 0),
                )
            )
            if limit is not None and len(results) >= limit:
                break
        return results
    finally:
        conn.close()


def _kv_prefixes_for_composer(composer_id: str) -> list[str]:
    return [
        f"bubbleId:{composer_id}:",
        f"checkpointId:{composer_id}:",
        f"codeBlockDiff:{composer_id}:",
        f"messageRequestContext:{composer_id}:",
    ]


def fetch_conversation_kv_rows(
    conn: sqlite3.Connection,
    composer_id: str,
) -> list[tuple[str, bytes | str | None]]:
    """Fetch all cursorDiskKV rows belonging to a composerId using indexed range scans."""
    rows: list[tuple[str, bytes | str | None]] = []

    exact_key = f"composerData:{composer_id}"
    row = conn.execute(
        "SELECT key, value FROM cursorDiskKV WHERE key = ?",
        (exact_key,),
    ).fetchone()
    if row is not None:
        rows.append((row["key"], row["value"]))

    for prefix in _kv_prefixes_for_composer(composer_id):
        low, high = _prefix_range(prefix)
        for r in conn.execute(
            "SELECT key, value FROM cursorDiskKV WHERE key >= ? AND key < ?",
            (low, high),
        ):
            rows.append((r["key"], r["value"]))

    return rows


def count_conversation_kv_rows(conn: sqlite3.Connection, composer_id: str) -> int:
    total = conn.execute(
        "SELECT COUNT(*) FROM cursorDiskKV WHERE key = ?",
        (f"composerData:{composer_id}",),
    ).fetchone()[0]
    for prefix in _kv_prefixes_for_composer(composer_id):
        low, high = _prefix_range(prefix)
        total += conn.execute(
            "SELECT COUNT(*) FROM cursorDiskKV WHERE key >= ? AND key < ?",
            (low, high),
        ).fetchone()[0]
    return total


def composers_with_content(state_db: Path, composer_ids: list[str]) -> set[str]:
    """返回其中仍含消息、代码快照等内容 KV 的 composerId（只读检查，逐个做前缀查询）。"""
    ids = list(dict.fromkeys(cid for cid in composer_ids if cid))
    if not ids:
        return set()
    conn = open_db(state_db, readonly=True)
    try:
        found: set[str] = set()
        for cid in ids:
            for prefix in _kv_prefixes_for_composer(cid):
                low, high = _prefix_range(prefix)
                hit = conn.execute(
                    "SELECT 1 FROM cursorDiskKV WHERE key >= ? AND key < ? LIMIT 1",
                    (low, high),
                ).fetchone()
                if hit is not None:
                    found.add(cid)
                    break
        return found
    finally:
        conn.close()


def edit_conversation(
    state_db: Path,
    composer_id: str,
    *,
    name: str | None = None,
    is_archived: bool | None = None,
    workspace_id: str | None = None,
) -> bool:
    """Edit conversation metadata in composerHeaders and composerData:{id}."""
    ensure_schema(state_db)
    conn = open_db(state_db, readonly=False)
    try:
        row = conn.execute(
            "SELECT * FROM composerHeaders WHERE composerId = ?",
            (composer_id,),
        ).fetchone()
        if row is None:
            return False

        raw = dict(row)
        val_str = raw.get("value") or "{}"
        if isinstance(val_str, (bytes, bytearray)):
            val_str = val_str.decode("utf-8", errors="replace")
        try:
            meta = json.loads(val_str)
        except Exception:
            meta = {}

        new_ws = workspace_id if workspace_id is not None else raw.get("workspaceId")
        new_archived = int(is_archived) if is_archived is not None else raw.get("isArchived", 0)
        if name is not None:
            meta["name"] = name
        if is_archived is not None:
            meta["isArchived"] = bool(is_archived)

        with conn:
            conn.execute(
                "UPDATE composerHeaders SET workspaceId = ?, isArchived = ?, value = ? "
                "WHERE composerId = ?",
                (new_ws, new_archived, json.dumps(meta, ensure_ascii=False), composer_id),
            )

            # Also update composerData:{id} if it exists and is JSON
            kv_key = f"composerData:{composer_id}"
            kv_row = conn.execute(
                "SELECT value FROM cursorDiskKV WHERE key = ?",
                (kv_key,),
            ).fetchone()
            if kv_row is not None and kv_row["value"] is not None:
                kv_val = kv_row["value"]
                is_bytes = isinstance(kv_val, (bytes, bytearray))
                try:
                    kv_text = kv_val.decode("utf-8") if is_bytes else str(kv_val)
                    kv_json = json.loads(kv_text)
                    if isinstance(kv_json, dict):
                        if name is not None:
                            kv_json["name"] = name
                        if is_archived is not None:
                            kv_json["isArchived"] = bool(is_archived)
                        encoded = json.dumps(kv_json, ensure_ascii=False)
                        conn.execute(
                            "UPDATE cursorDiskKV SET value = ? WHERE key = ?",
                            (encoded.encode("utf-8") if is_bytes else encoded, kv_key),
                        )
                except Exception:
                    pass
        return True
    finally:
        conn.close()


def delete_conversations(
    state_db: Path,
    composer_ids: list[str],
    *,
    dry_run: bool = False,
) -> dict[str, int]:
    """Delete selected conversations from composerHeaders and cursorDiskKV."""
    ensure_schema(state_db)
    unique_ids = list(dict.fromkeys(cid for cid in composer_ids if cid))
    if not unique_ids:
        return {"headers": 0, "kv": 0}

    conn = open_db(state_db, readonly=dry_run)
    try:
        if dry_run:
            placeholders = ",".join("?" for _ in unique_ids)
            h_cnt = conn.execute(
                f"SELECT COUNT(*) FROM composerHeaders WHERE composerId IN ({placeholders})",
                unique_ids,
            ).fetchone()[0]
            kv_cnt = sum(count_conversation_kv_rows(conn, cid) for cid in unique_ids)
            return {"headers": h_cnt, "kv": kv_cnt}

        deleted_headers = 0
        deleted_kv = 0
        with conn:
            for cid in unique_ids:
                cur = conn.execute(
                    "DELETE FROM composerHeaders WHERE composerId = ?",
                    (cid,),
                )
                deleted_headers += cur.rowcount

                cur = conn.execute(
                    "DELETE FROM cursorDiskKV WHERE key = ?",
                    (f"composerData:{cid}",),
                )
                deleted_kv += cur.rowcount

                for prefix in _kv_prefixes_for_composer(cid):
                    low, high = _prefix_range(prefix)
                    cur = conn.execute(
                        "DELETE FROM cursorDiskKV WHERE key >= ? AND key < ?",
                        (low, high),
                    )
                    deleted_kv += cur.rowcount
        return {"headers": deleted_headers, "kv": deleted_kv}
    finally:
        conn.close()


def serialize_kv_value(val: bytes | str | None) -> dict[str, Any]:
    if val is None:
        return {"type": "null", "data": None}
    if isinstance(val, (bytes, bytearray)):
        try:
            return {"type": "utf8_bytes", "data": val.decode("utf-8")}
        except UnicodeDecodeError:
            return {"type": "base64", "data": base64.b64encode(val).decode("ascii")}
    return {"type": "str", "data": str(val)}


def deserialize_kv_value(obj: dict[str, Any]) -> bytes | str | None:
    kind = obj.get("type")
    data = obj.get("data")
    if kind == "null":
        return None
    if kind == "utf8_bytes":
        return str(data).encode("utf-8")
    if kind == "base64":
        return base64.b64decode(str(data))
    return str(data)


def import_conversations_db(
    state_db: Path,
    headers: list[dict[str, Any]],
    kv_items: list[dict[str, Any]],
    *,
    target_workspace_id: str | None = None,
    conflict: str = "skip",
) -> dict[str, int]:
    """Import composerHeaders and cursorDiskKV records into state.vscdb."""
    ensure_schema(state_db)
    conn = open_db(state_db, readonly=False)
    try:
        cols_info = conn.execute("PRAGMA table_info(composerHeaders)").fetchall()
        valid_cols = [c["name"] for c in cols_info]

        imported_headers = 0
        skipped_headers = 0
        imported_kv = 0

        with conn:
            accepted_ids: set[str] = set()
            for h in headers:
                cid = h.get("composerId")
                if not cid:
                    continue
                exists = conn.execute(
                    "SELECT 1 FROM composerHeaders WHERE composerId = ?",
                    (cid,),
                ).fetchone()
                if exists and conflict == "skip":
                    skipped_headers += 1
                    continue

                row_copy = dict(h)
                if target_workspace_id is not None:
                    row_copy["workspaceId"] = target_workspace_id

                insert_cols = [c for c in valid_cols if c in row_copy]
                placeholders = ",".join("?" for _ in insert_cols)
                col_list = ",".join(insert_cols)
                verb = "INSERT OR REPLACE" if conflict == "overwrite" else "INSERT OR IGNORE"
                conn.execute(
                    f"{verb} INTO composerHeaders ({col_list}) VALUES ({placeholders})",
                    [row_copy[c] for c in insert_cols],
                )
                imported_headers += 1
                accepted_ids.add(cid)

            verb_kv = "INSERT OR REPLACE" if conflict == "overwrite" else "INSERT OR IGNORE"
            for item in kv_items:
                key = item.get("key")
                if not key:
                    continue
                # Only import KV belonging to accepted composerIds (if composerId tagged)
                owner = item.get("composerId")
                if owner and accepted_ids and owner not in accepted_ids and conflict == "skip":
                    continue
                val = deserialize_kv_value(item.get("value", {"type": "null", "data": None}))
                cur = conn.execute(
                    f"{verb_kv} INTO cursorDiskKV (key, value) VALUES (?, ?)",
                    (key, val),
                )
                imported_kv += cur.rowcount

        return {
            "imported_headers": imported_headers,
            "skipped_headers": skipped_headers,
            "imported_kv": imported_kv,
        }
    finally:
        conn.close()


def vacuum_db(state_db: Path, temp_dir: Path | None = None) -> dict[str, int]:
    """Run SQLite VACUUM to reclaim disk space.

    When temp_dir is provided (e.g. backups dir on another drive), uses
    `VACUUM INTO` to build the compacted DB on temp_dir first, then overwrites
    state_db in-place so the source drive does not need 1.1x free space.
    """
    ensure_schema(state_db)
    before = state_db.stat().st_size
    if temp_dir is not None:
        temp_dir.mkdir(parents=True, exist_ok=True)
        ok, free = check_disk_space(temp_dir, int(before * 1.1))
        if not ok:
            raise DiskSpaceError(
                f"临时目录（{temp_dir}）所在磁盘空间不足以执行 VACUUM：数据库 {format_bytes(before)}，"
                f"需要约 {format_bytes(int(before * 1.1))}，当前可用 {format_bytes(free)}"
            )
        tmp_db = temp_dir / f".vacuum_tmp_{int(time.time())}.vscdb"
        conn = sqlite3.connect(str(state_db), isolation_level=None, timeout=60.0)
        try:
            escaped = str(tmp_db).replace("'", "''")
            conn.execute(f"VACUUM INTO '{escaped}'")
        except Exception:
            tmp_db.unlink(missing_ok=True)
            raise
        finally:
            conn.close()
        # 清理原库的 -wal / -shm，再用压缩后的文件原地覆写 state_db（不额外占 C 盘空间）
        for suffix in ("-wal", "-shm"):
            Path(str(state_db) + suffix).unlink(missing_ok=True)
        buf_size = 16 * 1024 * 1024
        with tmp_db.open("rb") as src_f, state_db.open("wb") as dst_f:
            while True:
                chunk = src_f.read(buf_size)
                if not chunk:
                    break
                dst_f.write(chunk)
        tmp_db.unlink(missing_ok=True)
    else:
        ok, free = check_disk_space(state_db, int(before * 1.1))
        if not ok:
            raise DiskSpaceError(
                f"磁盘剩余空间不足以执行 VACUUM：数据库 {format_bytes(before)}，"
                f"需要约 {format_bytes(int(before * 1.1))}，当前可用 {format_bytes(free)}"
            )
        conn = sqlite3.connect(str(state_db), isolation_level=None, timeout=60.0)
        try:
            conn.execute("VACUUM")
        finally:
            conn.close()
    after = state_db.stat().st_size
    return {
        "before_bytes": before,
        "after_bytes": after,
        "reclaimed_bytes": max(0, before - after),
    }
