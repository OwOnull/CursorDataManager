"""Safety checks: Cursor process detection, disk space validation, backup, and schema verification."""

from __future__ import annotations

import os
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Callable


EXIT_OK = 0
EXIT_CURSOR_RUNNING = 2
EXIT_DISK_SPACE = 3
EXIT_SCHEMA_MISMATCH = 4
EXIT_USER_CANCELLED = 5


class CursorRunningError(RuntimeError):
    exit_code = EXIT_CURSOR_RUNNING


class DiskSpaceError(RuntimeError):
    exit_code = EXIT_DISK_SPACE


class SchemaMismatchError(RuntimeError):
    exit_code = EXIT_SCHEMA_MISMATCH


@dataclass
class SafetyReport:
    cursor_running: bool
    cursor_pids: list[int]
    state_db_exists: bool
    state_db_size: int
    free_space_bytes: int
    enough_for_vacuum: bool
    schema_ok: bool
    schema_message: str


def detect_cursor_processes() -> list[int]:
    """Return PIDs of running Cursor.exe (Windows) or Cursor (POSIX) processes."""
    pids: list[int] = []
    try:
        if sys.platform == "win32":
            out = subprocess.check_output(
                ["tasklist", "/FI", "IMAGENAME eq Cursor.exe", "/FO", "CSV", "/NH"],
                text=True,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            for line in out.splitlines():
                line = line.strip()
                if not line or "Cursor.exe" not in line:
                    continue
                parts = [p.strip('"') for p in line.split(",")]
                if len(parts) >= 2 and parts[1].isdigit():
                    pids.append(int(parts[1]))
        else:
            out = subprocess.check_output(["pgrep", "-x", "Cursor"], text=True, stderr=subprocess.DEVNULL)
            for line in out.splitlines():
                if line.strip().isdigit():
                    pids.append(int(line.strip()))
    except Exception:
        return []
    return pids


def assert_cursor_not_running(allow_running: bool = False) -> None:
    if allow_running:
        return
    pids = detect_cursor_processes()
    if pids:
        raise CursorRunningError(
            f"检测到 Cursor 正在运行 (PIDs: {', '.join(map(str, pids[:10]))})。"
            "为防止数据库损坏，请先完全退出 Cursor 再执行写操作。"
        )


def check_disk_space(target_path: Path, required_bytes: int) -> tuple[bool, int]:
    anchor = target_path if target_path.exists() else target_path.parent
    while not anchor.exists() and anchor != anchor.parent:
        anchor = anchor.parent
    usage = shutil.disk_usage(anchor)
    return usage.free >= required_bytes, usage.free


def verify_schema(state_db: Path) -> tuple[bool, str]:
    if not state_db.exists():
        return False, f"数据库不存在: {state_db}"
    try:
        uri = "file:" + str(state_db).replace("\\", "/") + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True)
        try:
            tables = {
                row[0]
                for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
            }
            required = {"composerHeaders", "cursorDiskKV"}
            missing = required - tables
            if missing:
                return False, f"缺少必要表: {', '.join(sorted(missing))}"
            return True, "OK"
        finally:
            conn.close()
    except Exception as exc:
        return False, f"无法读取数据库: {exc}"


def run_doctor(state_db: Path) -> SafetyReport:
    pids = detect_cursor_processes()
    exists = state_db.exists()
    db_size = state_db.stat().st_size if exists else 0
    # VACUUM typically requires ~1.1x the database size in free space
    enough, free_bytes = check_disk_space(state_db, int(db_size * 1.1))
    schema_ok, schema_msg = verify_schema(state_db)
    return SafetyReport(
        cursor_running=bool(pids),
        cursor_pids=pids,
        state_db_exists=exists,
        state_db_size=db_size,
        free_space_bytes=free_bytes,
        enough_for_vacuum=enough,
        schema_ok=schema_ok,
        schema_message=schema_msg,
    )


def backup_state_db(
    state_db: Path,
    backup_dir: Path,
    on_progress: Callable[[int, int], None] | None = None,
) -> Path:
    """Copy state.vscdb (and -wal/-shm if present) to backup_dir with timestamp."""
    if not state_db.exists():
        raise FileNotFoundError(f"未找到数据库文件: {state_db}")
    backup_dir.mkdir(parents=True, exist_ok=True)
    db_size = state_db.stat().st_size
    ok, free = check_disk_space(backup_dir, db_size + 50 * 1024 * 1024)
    if not ok:
        old_backups = [p for p in backup_dir.glob("state.vscdb.*.bak") if p.is_file()]
        old_bytes = sum(p.stat().st_size for p in old_backups)
        hint = (
            f"；备份目录中已有 {len(old_backups)} 个旧备份，共 {format_bytes(old_bytes)}，"
            "可删除不需要的旧备份后重试"
            if old_backups
            else ""
        )
        raise DiskSpaceError(
            f"备份目录所在磁盘空间不足: 需要 {format_bytes(db_size)}，可用 {format_bytes(free)}{hint}，"
            "无法完成备份（写入操作可选择“不备份，直接执行”）"
        )
    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    dest = backup_dir / f"state.vscdb.{ts}.bak"
    buf_size = 16 * 1024 * 1024  # 16 MB 分块复制，便于实时汇报进度
    copied = 0
    try:
        if on_progress:
            on_progress(0, db_size)
        with state_db.open("rb") as src_f, dest.open("wb") as dst_f:
            while True:
                chunk = src_f.read(buf_size)
                if not chunk:
                    break
                dst_f.write(chunk)
                copied += len(chunk)
                if on_progress:
                    on_progress(copied, db_size)
        shutil.copystat(state_db, dest)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(state_db) + suffix)
        if sidecar.exists():
            shutil.copy2(sidecar, Path(str(dest) + suffix))
    return dest


def format_bytes(num_bytes: int | float) -> str:
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(value) < 1024.0:
            return f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{value:.2f} PB"
