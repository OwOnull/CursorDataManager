"""Grok Build workspace path migration.

Sessions are bound to an absolute folder path. Moving the code folder is not
enough: meta.json, session records, execConfig, the project slug directory,
and workspaceStorage/workspace.json all keep the old path.
Conversation blobs are content-addressed and are left unchanged.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote

from cursor_data_manager.paths import uri_to_local_path
from cursor_data_manager.safety import check_disk_space, format_bytes

ProgressFn = Callable[[str, str, float | None], None]


def default_grok_root() -> Path:
    return Path.home() / ".grok" / "agent-host-daemon"


def norm_path(path: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def project_slug(folder_path: str) -> str:
    """Match Grok Build project folders: non [A-Za-z0-9-] characters become '-'."""
    cleaned = folder_path.replace("\\", "/").strip("/").replace(":", "")
    return re.sub(r"[^A-Za-z0-9-]+", "-", cleaned).strip("-")


def local_path_to_folder_uri(path: str) -> str:
    posix = os.path.normpath(path).replace("\\", "/")
    if len(posix) >= 2 and posix[1] == ":":
        posix = posix[0].lower() + posix[1:]
    return "file:///" + quote(posix, safe="/")


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, data: Any) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def detect_agent_host_pids() -> list[int]:
    """Return PIDs of the Grok Build agent-host daemon, which can outlive the main window."""
    pids: list[int] = []
    try:
        if sys.platform == "win32":
            out = subprocess.check_output(
                [
                    "powershell",
                    "-NoProfile",
                    "-Command",
                    "Get-CimInstance Win32_Process | Where-Object { $_.Name -eq 'node.exe' -and $_.CommandLine -like '*agent-host-daemon*' } | Select-Object -ExpandProperty ProcessId",
                ],
                text=True,
                stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            for line in out.splitlines():
                if line.strip().isdigit():
                    pids.append(int(line.strip()))
        else:
            out = subprocess.check_output(["pgrep", "-f", "agent-host-daemon"], text=True, stderr=subprocess.DEVNULL)
            for line in out.splitlines():
                if line.strip().isdigit():
                    pids.append(int(line.strip()))
    except Exception as exc:
        raise RuntimeError("无法确认 Grok Build 后台进程是否已退出，已停止迁移") from exc
    return pids


def assert_grok_store_idle() -> None:
    pids = detect_agent_host_pids()
    if pids:
        raise RuntimeError(
            "Grok Build 后台进程仍在运行 (PIDs: "
            + ", ".join(str(p) for p in pids[:8])
            + ")。请完全退出后再迁移，否则会话数据库可能损坏。"
        )


def _same_path(left: str, right: str) -> bool:
    return bool(left) and bool(right) and norm_path(left) == norm_path(right)


def _dir_has_data(path: Path) -> bool:
    if not path.is_dir():
        return False
    try:
        next(path.iterdir())
        return True
    except StopIteration:
        return False
    except OSError:
        return True


def _dir_size(path: Path) -> int:
    total = 0
    if not path.is_dir():
        return 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for name in filenames:
            try:
                total += (Path(dirpath) / name).stat().st_size
            except OSError:
                pass
    return total


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except (OSError, ValueError):
        return False


def list_grok_workspaces(grok_root: Path | None = None) -> list[dict[str, Any]]:
    root = grok_root or default_grok_root()
    sessions = root / "sessions"
    grouped: dict[str, dict[str, Any]] = {}
    if not sessions.is_dir():
        return []
    for session_dir in sessions.iterdir():
        meta_path = session_dir / "meta.json"
        if not meta_path.is_file():
            continue
        try:
            meta = _read_json(meta_path)
        except (OSError, ValueError):
            continue
        paths = meta.get("workspacePaths") or []
        if not paths:
            continue
        raw = str(paths[0])
        key = norm_path(raw)
        item = grouped.get(key)
        if item is None:
            folder = Path(raw)
            slug = project_slug(raw)
            proj = root / "projects" / slug
            item = {
                "path": raw,
                "name": folder.name or raw,
                "sessionCount": 0,
                "folderExists": folder.is_dir(),
                "projectDirExists": proj.is_dir(),
                "projectSlug": slug,
            }
            grouped[key] = item
        item["sessionCount"] += 1
    items = list(grouped.values())
    items.sort(key=lambda x: (-int(x["sessionCount"]), str(x["name"]).lower()))
    return items


def _matching_sessions(grok_root: Path, old_path: str) -> list[Path]:
    sessions = grok_root / "sessions"
    found: list[Path] = []
    if not sessions.is_dir():
        return found
    for session_dir in sessions.iterdir():
        meta_path = session_dir / "meta.json"
        if not meta_path.is_file():
            continue
        try:
            meta = _read_json(meta_path)
        except (OSError, ValueError):
            continue
        paths = [str(p) for p in (meta.get("workspacePaths") or [])]
        if any(_same_path(p, old_path) for p in paths):
            found.append(session_dir)
    return found


def _workspace_storage_hits(workspace_storage: Path, old_path: str) -> list[Path]:
    hits: list[Path] = []
    if not workspace_storage.is_dir():
        return hits
    for entry in workspace_storage.iterdir():
        wj = entry / "workspace.json"
        if not wj.is_file():
            continue
        try:
            data = _read_json(wj)
        except (OSError, ValueError):
            continue
        folder = uri_to_local_path(str(data.get("folder") or ""))
        if folder and _same_path(folder, old_path):
            hits.append(wj)
    return hits


def preview_workspace_migration(
    old_path: str,
    new_path: str,
    *,
    grok_root: Path | None = None,
    workspace_storage: Path | None = None,
) -> dict[str, Any]:
    root = grok_root or default_grok_root()
    old_path = os.path.normpath(old_path.strip())
    new_path = os.path.normpath(new_path.strip())
    if re.match(r"^[A-Za-z]:", new_path):
        # Grok Build 记录路径时盘符用小写（与 VS Code 文件 URI 一致），项目目录名也随之变化。
        new_path = new_path[0].lower() + new_path[1:]
    if not old_path or not new_path:
        raise ValueError("请选择原工作区和目标目录")
    if not Path(new_path).is_absolute() or not Path(old_path).is_absolute():
        raise ValueError("路径必须是绝对路径")
    if _same_path(old_path, new_path):
        raise ValueError("目标目录与当前工作区相同")

    old_dir = Path(old_path)
    new_dir = Path(new_path)
    if old_dir.exists() and new_dir.exists() and (_is_within(new_dir, old_dir) or _is_within(old_dir, new_dir)):
        raise ValueError("目标目录不能位于原工作区内部，原工作区也不能位于目标目录内部")

    sessions = _matching_sessions(root, old_path)
    if not sessions:
        raise ValueError("没有找到属于该路径的 Grok Build 对话")

    if new_dir.exists() and not new_dir.is_dir():
        raise ValueError("目标路径已存在，但不是文件夹")
    if old_dir.exists() and not old_dir.is_dir():
        raise ValueError("原工作区路径已存在，但不是文件夹")

    old_exists = old_dir.is_dir()
    new_exists = new_dir.is_dir()
    new_has_data = _dir_has_data(new_dir)
    create_target = not new_exists
    mode = "retarget"

    old_slug = project_slug(old_path)
    new_slug = project_slug(new_path)
    old_proj = root / "projects" / old_slug
    new_proj = root / "projects" / new_slug
    project_conflict = (
        old_proj.is_dir()
        and new_proj.exists()
        and norm_path(old_proj) != norm_path(new_proj)
    )
    storage_hits = _workspace_storage_hits(workspace_storage, old_path) if workspace_storage else []
    return {
        "oldPath": old_path,
        "newPath": new_path,
        "mode": mode,
        "sessionCount": len(sessions),
        "oldFolderExists": old_exists,
        "newFolderExists": new_exists,
        "newHasData": new_has_data,
        "canCopy": (not new_has_data) and old_exists,
        "canOverwrite": new_has_data and old_exists,
        "canDeleteOld": old_exists,
        "createTarget": create_target,
        "oldProjectExists": old_proj.is_dir(),
        "newProjectExists": new_proj.exists(),
        "projectConflict": project_conflict,
        "oldSlug": old_slug,
        "newSlug": new_slug,
        "workspaceStorageCount": len(storage_hits),
    }


def _replace_path_list(paths: list[Any], old_path: str, new_path: str) -> tuple[list[str], bool]:
    changed = False
    out: list[str] = []
    for item in paths:
        text = str(item)
        if _same_path(text, old_path):
            out.append(new_path)
            changed = True
        else:
            out.append(text)
    return out, changed


def _update_session_records(session_dir: Path, old_path: str, new_path: str) -> None:
    meta_path = session_dir / "meta.json"
    meta = _read_json(meta_path)
    paths, changed = _replace_path_list(list(meta.get("workspacePaths") or []), old_path, new_path)
    if changed:
        meta["workspacePaths"] = paths
        _write_json(meta_path, meta)

    db_path = session_dir / "session.sqlite"
    if not db_path.is_file():
        return
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    try:
        row = conn.execute(
            "SELECT value FROM ItemTable WHERE key = ?",
            ("agentHost:legacyMigration",),
        ).fetchone()
        if row is None or row[0] is None:
            return
        raw = row[0]
        text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else str(raw)
        data = json.loads(text)
        paths, changed = _replace_path_list(list(data.get("workspacePaths") or []), old_path, new_path)
        if not changed:
            return
        data["workspacePaths"] = paths
        encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
        with conn:
            conn.execute(
                "UPDATE ItemTable SET value = ? WHERE key = ?",
                (encoded, "agentHost:legacyMigration"),
            )
    finally:
        conn.close()


def _update_exec_configs(grok_root: Path, session_ids: set[str], old_path: str, new_path: str, old_proj: Path, new_proj: Path) -> int:
    db_path = grok_root / "data.sqlite"
    if not db_path.is_file():
        return 0
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    updated = 0
    try:
        rows = conn.execute(
            "SELECT key, value FROM ItemTable WHERE key LIKE 'agentHostDaemon:execConfig:%'"
        ).fetchall()
        with conn:
            for key, value in rows:
                sid = str(key).rsplit(":", 1)[-1]
                if sid not in session_ids:
                    continue
                text = value.decode("utf-8") if isinstance(value, (bytes, bytearray)) else str(value)
                data = json.loads(text)
                paths, changed = _replace_path_list(list(data.get("workspacePaths") or []), old_path, new_path)
                project_dir = str(data.get("projectDir") or "")
                proj_changed = bool(project_dir) and _same_path(project_dir, str(old_proj))
                if not changed and not proj_changed:
                    continue
                if changed:
                    data["workspacePaths"] = paths
                if proj_changed:
                    data["projectDir"] = str(new_proj)
                encoded = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                conn.execute("UPDATE ItemTable SET value = ? WHERE key = ?", (encoded, key))
                updated += 1
    finally:
        conn.close()
    return updated


def _sqlite_backup(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(f"file:{src.as_posix()}?mode=ro", uri=True, timeout=30.0)
    target = sqlite3.connect(str(dest), timeout=30.0)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()


def _remove_sidecars(db_path: Path) -> None:
    for suffix in ("-wal", "-shm"):
        Path(str(db_path) + suffix).unlink(missing_ok=True)


def _backup_migration_files(
    backup_dir: Path,
    session_dirs: list[Path],
    grok_root: Path,
) -> None:
    backup_dir.mkdir(parents=True, exist_ok=True)
    for session_dir in session_dirs:
        dest = backup_dir / "sessions" / session_dir.name
        dest.mkdir(parents=True, exist_ok=True)
        meta = session_dir / "meta.json"
        if meta.is_file():
            shutil.copy2(meta, dest / "meta.json")
        db_path = session_dir / "session.sqlite"
        if db_path.is_file():
            _sqlite_backup(db_path, dest / "session.sqlite")
    data_db = grok_root / "data.sqlite"
    if data_db.is_file():
        _sqlite_backup(data_db, backup_dir / "data.sqlite")


def _move_tree(src: Path, dest: Path) -> None:
    """Move a directory. Cross-drive moves copy first, and only remove the source after the copy is in place."""
    if dest.exists():
        raise ValueError(f"目标已存在，未移动：{dest}")
    staging = dest.with_name(dest.name + ".__migrating__")
    if staging.exists():
        raise ValueError(f"发现未完成的迁移临时目录：{staging}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        src.replace(dest)
        return
    except OSError:
        pass
    try:
        shutil.copytree(src, staging)
        staging.replace(dest)
    except Exception:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        raise
    try:
        shutil.rmtree(src)
    except OSError as exc:
        raise RuntimeError(
            f"新目录已复制完成，但旧目录未能删除：{src}（{exc}）。工作区记录尚未改写，请先确认两份目录后再重试。"
        ) from exc


def _copy_tree(src: Path, dest: Path) -> None:
    if dest.exists() and _dir_has_data(dest):
        raise ValueError(f"目标目录已有数据，未复制：{dest}")
    staging = dest.with_name(dest.name + ".__migrating__")
    if staging.exists():
        raise ValueError(f"发现未完成的迁移临时目录：{staging}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    try:
        shutil.copytree(src, staging)
        if dest.exists():
            dest.rmdir()
        staging.replace(dest)
    except Exception:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)
        raise


def migrate_workspace(
    old_path: str,
    new_path: str,
    *,
    delete_old: bool = False,
    copy_data: bool = True,
    overwrite_new: bool = False,
    grok_root: Path | None = None,
    workspace_storage: Path | None = None,
    backup_root: Path | None = None,
    on_progress: ProgressFn | None = None,
) -> dict[str, Any]:
    root = grok_root or default_grok_root()
    preview = preview_workspace_migration(
        old_path,
        new_path,
        grok_root=root,
        workspace_storage=workspace_storage,
    )
    if preview["projectConflict"]:
        raise ValueError(
            f"新路径对应的项目目录已存在：{preview['newSlug']}。请先处理该目录，避免和旧项目数据混在一起。"
        )
    if overwrite_new and copy_data and preview["newHasData"]:
        copy_data = False
    if overwrite_new and not preview["canOverwrite"]:
        raise ValueError("新目录没有可覆盖的数据")
    if copy_data and not preview["canCopy"]:
        copy_data = False
    if overwrite_new and not Path(preview["oldPath"]).is_dir():
        raise ValueError("原目录不存在，无法用原目录数据覆盖新目录")

    old_dir = Path(preview["oldPath"])
    new_dir = Path(preview["newPath"])
    sessions = _matching_sessions(root, preview["oldPath"])
    if backup_root is None:
        raise ValueError("迁移前必须指定备份目录")

    def prog(stage: str, detail: str = "", percent: float | None = None) -> None:
        if on_progress:
            on_progress(stage, detail, percent)

    if copy_data or overwrite_new:
        size = _dir_size(old_dir)
        ok, free = check_disk_space(new_dir.parent if new_dir.parent.exists() else Path(new_dir.anchor), size)
        if not ok:
            raise ValueError(f"目标磁盘空间不足，需要约 {format_bytes(size)}，可用 {format_bytes(free)}")

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = backup_root / f"workspace_migrate_{stamp}"
    prog("正在备份工作区记录...", str(backup_dir), 5)
    _backup_migration_files(backup_dir, sessions, root)

    copied_folder = False
    overwrite_stash: Path | None = None
    moved_project = False
    old_proj = root / "projects" / preview["oldSlug"]
    new_proj = root / "projects" / preview["newSlug"]
    try:
        if overwrite_new:
            prog("正在覆盖新目录数据...", str(new_dir), 12)
            overwrite_stash = new_dir.with_name(new_dir.name + ".__migrate_overwrite__")
            if overwrite_stash.exists():
                raise ValueError(f"覆盖暂存目录已存在：{overwrite_stash}")
            new_dir.replace(overwrite_stash)
            _copy_tree(old_dir, new_dir)
            copied_folder = True
        elif copy_data:
            prog("正在复制代码到新目录...", f"{old_dir} → {new_dir}", 15)
            _copy_tree(old_dir, new_dir)
            copied_folder = True
        elif not new_dir.exists():
            prog("正在创建目标目录...", str(new_dir), 12)
            new_dir.mkdir(parents=True, exist_ok=True)

        if old_proj.is_dir() and norm_path(old_proj) != norm_path(new_proj):
            prog("正在迁移项目数据目录...", f"{preview['oldSlug']} → {preview['newSlug']}", 35)
            _move_tree(old_proj, new_proj)
            moved_project = True

        prog("正在改写对话的工作区路径...", f"{len(sessions)} 个会话", 55)
        for session_dir in sessions:
            _update_session_records(session_dir, preview["oldPath"], preview["newPath"])

        updated_exec = _update_exec_configs(
            root,
            {s.name for s in sessions},
            preview["oldPath"],
            preview["newPath"],
            old_proj,
            new_proj,
        )
    except Exception:
        _restore_migration_backup(backup_dir, sessions, root)
        if moved_project and new_proj.exists() and not old_proj.exists():
            _move_tree(new_proj, old_proj)
        if copied_folder and new_dir.exists() and old_dir.exists():
            shutil.rmtree(new_dir, ignore_errors=True)
        if overwrite_stash is not None and overwrite_stash.exists() and not new_dir.exists():
            overwrite_stash.replace(new_dir)
        raise

    if overwrite_stash is not None and overwrite_stash.exists():
        shutil.rmtree(overwrite_stash, ignore_errors=True)

    deleted_old = False
    delete_error = None
    kept_old_copy = None
    if delete_old and old_dir.is_dir():
        prog("正在删除旧目录...", str(old_dir), 85)
        trash = old_dir.with_name(old_dir.name + ".__migrate_old__")
        try:
            if trash.exists():
                raise OSError(f"临时旧目录已存在：{trash}")
            old_dir.replace(trash)
            shutil.rmtree(trash)
            deleted_old = True
        except OSError as exc:
            delete_error = str(exc)
            if trash.exists():
                kept_old_copy = str(trash)
            elif old_dir.exists():
                kept_old_copy = str(old_dir)

    prog("迁移完成", preview["newPath"], 100)
    return {
        **preview,
        "updatedSessions": len(sessions),
        "updatedExecConfigs": updated_exec,
        "updatedWorkspaceStorage": 0,
        "movedFolder": False,
        "copiedFolder": copied_folder,
        "overwroteNew": overwrite_new,
        "movedProjectDir": moved_project,
        "deletedOld": deleted_old,
        "deleteError": delete_error,
        "keptOldCopy": kept_old_copy,
        "backupDir": str(backup_dir),
    }


def _restore_migration_backup(
    backup_dir: Path,
    session_dirs: list[Path],
    grok_root: Path,
) -> None:
    for session_dir in session_dirs:
        src_dir = backup_dir / "sessions" / session_dir.name
        if not src_dir.is_dir():
            continue
        meta = src_dir / "meta.json"
        if meta.is_file():
            shutil.copy2(meta, session_dir / "meta.json")
        db_backup = src_dir / "session.sqlite"
        db_path = session_dir / "session.sqlite"
        if db_backup.is_file():
            _remove_sidecars(db_path)
            shutil.copy2(db_backup, db_path)
    data_backup = backup_dir / "data.sqlite"
    data_db = grok_root / "data.sqlite"
    if data_backup.is_file():
        _remove_sidecars(data_db)
        shutil.copy2(data_backup, data_db)
