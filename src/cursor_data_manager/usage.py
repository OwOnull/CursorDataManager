"""state.vscdb 空间占用分析与清理：统计各类数据，找出孤儿数据，并提供按对话清理代码快照。"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from collections import defaultdict
from pathlib import Path
from typing import Callable

# 形如 prefix:<uuid>[:...]，其中 uuid 为对话 composerId
OWNED_RE = re.compile(
    r"^(bubbleId|checkpointId|codeBlockDiff|messageRequestContext|composerData):"
    r"([0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12})"
)
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
BLOB_PREFIX = "agentKv:blob:"
# 与某个对话绑定的前缀型 key（composerData 是精确 key，单独处理）
OWNED_PREFIX_KINDS = ("bubbleId", "checkpointId", "codeBlockDiff", "messageRequestContext")
BLOB_LABEL = "agentKv:blob（内容哈希块，归属不明）"


def _connect_ro(state_db: Path) -> sqlite3.Connection:
    uri = "file:" + str(state_db).replace("\\", "/") + "?mode=ro"
    return sqlite3.connect(uri, uri=True, timeout=60.0)


def _connect_rw(state_db: Path) -> sqlite3.Connection:
    return sqlite3.connect(str(state_db), isolation_level=None, timeout=60.0)


def _range(prefix: str) -> tuple[str, str]:
    return prefix, prefix[:-1] + chr(ord(prefix[-1]) + 1)


def _extract_name(value: str | None) -> str:
    if not value:
        return ""
    m = re.search(r'"name"\s*:\s*"((?:[^"\\]|\\.)*)"', value)
    return m.group(1) if m else ""


def analyze_state_db(
    state_db: Path,
    progress: Callable[[int, str], None] | None = None,
    top_n: int = 30,
) -> dict:
    """全表统计 cursorDiskKV（只读，mode=ro）。耗时与数据库大小成正比，几十 GB 约需数分钟。"""
    con = _connect_ro(state_db)
    try:
        headers: dict[str, tuple[str, str]] = {}
        for cid, ws, value in con.execute("SELECT composerId, workspaceId, value FROM composerHeaders"):
            headers[cid] = (ws or "", _extract_name(value))
        valid_ids = set(headers)

        category: dict[str, list[int]] = defaultdict(lambda: [0, 0])  # [行数, 字节]
        owner_kind: dict[str, dict[str, list[int]]] = defaultdict(lambda: defaultdict(lambda: [0, 0]))
        total_rows = 0
        total_bytes = 0

        cur = con.execute("SELECT key, length(CAST(value AS BLOB)) FROM cursorDiskKV")
        for n, (key, size) in enumerate(cur, start=1):
            size = size or 0
            total_rows += 1
            total_bytes += size
            m = OWNED_RE.match(key)
            if m:
                kind, owner = m.group(1), m.group(2)
                cat = kind
                cell = owner_kind[owner][kind]
                cell[0] += 1
                cell[1] += size
            elif key.startswith(BLOB_PREFIX):
                cat = BLOB_LABEL
            else:
                cat = "其它"
            c = category[cat]
            c[0] += 1
            c[1] += size
            if progress and n % 200000 == 0:
                progress(n, f"已扫描 {n:,} 行")

        def owner_total(o: str) -> int:
            return sum(cell[1] for cell in owner_kind[o].values())

        orphan_ids = [o for o in owner_kind if o not in valid_ids]
        orphan_kinds: dict[str, list[int]] = defaultdict(lambda: [0, 0])
        for o in orphan_ids:
            for k, cell in owner_kind[o].items():
                orphan_kinds[k][0] += cell[0]
                orphan_kinds[k][1] += cell[1]

        composers: list[dict] = []
        for o in sorted((o for o in owner_kind if o in valid_ids), key=owner_total, reverse=True):
            kinds = owner_kind[o]
            ws, name = headers[o]
            composers.append(
                {
                    "composerId": o,
                    "name": name,
                    "workspaceId": ws,
                    "totalBytes": owner_total(o),
                    "messageCount": kinds["bubbleId"][0] if "bubbleId" in kinds else 0,
                    "messageBytes": kinds["bubbleId"][1] if "bubbleId" in kinds else 0,
                    "checkpointCount": kinds["checkpointId"][0] if "checkpointId" in kinds else 0,
                    "checkpointBytes": kinds["checkpointId"][1] if "checkpointId" in kinds else 0,
                }
            )
        top = composers[:top_n]

        # 按项目（workspaceId）汇总，供项目列表显示占用
        workspaces: dict[str, dict[str, int]] = defaultdict(lambda: {"bytes": 0, "conversations": 0})
        for row in composers:
            ws_info = workspaces[row["workspaceId"]]
            ws_info["bytes"] += row["totalBytes"]
            ws_info["conversations"] += 1

        return {
            "analyzedAt": time.strftime("%Y-%m-%d %H:%M:%S"),
            "composers": composers,
            "workspaces": dict(workspaces),
            "totalRows": total_rows,
            "totalBytes": total_bytes,
            "categories": {
                k: {"count": v[0], "bytes": v[1]}
                for k, v in sorted(category.items(), key=lambda kv: -kv[1][1])
            },
            "composerCount": len(valid_ids),
            "ownedComposerCount": len(owner_kind),
            "orphanOwnerCount": len(orphan_ids),
            "orphanBytes": sum(v[1] for v in orphan_kinds.values()),
            "orphanKinds": {k: {"count": v[0], "bytes": v[1]} for k, v in orphan_kinds.items()},
            "orphanOwnerIds": orphan_ids,
            "topComposers": top,
        }
    finally:
        con.close()


def save_analysis(result: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")


def load_analysis(path: Path) -> dict | None:
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _rows_for(con: sqlite3.Connection, prefix: str | None = None, exact: str | None = None) -> tuple[int, int]:
    if exact is not None:
        row = con.execute(
            "SELECT count(*), coalesce(sum(length(CAST(value AS BLOB))),0) FROM cursorDiskKV WHERE key = ?",
            (exact,),
        ).fetchone()
    else:
        lo, hi = _range(prefix or "")
        row = con.execute(
            "SELECT count(*), coalesce(sum(length(CAST(value AS BLOB))),0) FROM cursorDiskKV WHERE key >= ? AND key < ?",
            (lo, hi),
        ).fetchone()
    return int(row[0]), int(row[1])


def _delete_for(con: sqlite3.Connection, prefix: str | None = None, exact: str | None = None) -> int:
    if exact is not None:
        return con.execute("DELETE FROM cursorDiskKV WHERE key = ?", (exact,)).rowcount
    lo, hi = _range(prefix or "")
    return con.execute("DELETE FROM cursorDiskKV WHERE key >= ? AND key < ?", (lo, hi)).rowcount


def clean_orphans(state_db: Path, owner_ids: list[str], dry_run: bool = True) -> dict:
    """删除孤儿数据：所属对话已不在 composerHeaders 中的 bubbleId/checkpointId/composerData 等。

    执行前会重新确认：若某个 ID 现在又出现在 composerHeaders 里，则跳过。
    """
    con = _connect_ro(state_db) if dry_run else _connect_rw(state_db)
    try:
        valid = {r[0] for r in con.execute("SELECT composerId FROM composerHeaders")}
        targets = [o for o in owner_ids if UUID_RE.match(o) and o not in valid]
        rows = 0
        size = 0
        if not dry_run:
            con.execute("BEGIN IMMEDIATE")
        try:
            for cid in targets:
                for kind in OWNED_PREFIX_KINDS:
                    prefix = f"{kind}:{cid}:"
                    if dry_run:
                        r, s = _rows_for(con, prefix=prefix)
                    else:
                        r = _delete_for(con, prefix=prefix)
                        s = 0
                    rows += r
                    size += s
                exact = f"composerData:{cid}"
                if dry_run:
                    r, s = _rows_for(con, exact=exact)
                else:
                    r = _delete_for(con, exact=exact)
                    s = 0
                rows += r
                size += s
            if not dry_run:
                con.execute("COMMIT")
        except Exception:
            if not dry_run:
                con.execute("ROLLBACK")
            raise
        return {"dryRun": dry_run, "composerCount": len(targets), "rows": rows, "bytes": size}
    finally:
        con.close()


def clean_checkpoints(state_db: Path, composer_id: str, dry_run: bool = True) -> dict:
    """只删除某个对话的代码快照（checkpointId:*），保留消息记录。"""
    if not UUID_RE.match(composer_id):
        raise ValueError("无效的对话 ID")
    con = _connect_ro(state_db) if dry_run else _connect_rw(state_db)
    try:
        prefix = f"checkpointId:{composer_id}:"
        if dry_run:
            rows, size = _rows_for(con, prefix=prefix)
        else:
            con.execute("BEGIN IMMEDIATE")
            try:
                rows = _delete_for(con, prefix=prefix)
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
            size = 0
        return {"dryRun": dry_run, "composerId": composer_id, "rows": rows, "bytes": size}
    finally:
        con.close()
