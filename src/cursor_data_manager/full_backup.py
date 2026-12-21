"""整机全量备份与还原：state.vscdb 原样分块复制 + 其余目录打包为 others.zip。"""

from __future__ import annotations

import json
import os
import shutil
import time
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Callable

from cursor_data_manager.media import IMAGE_EXTENSIONS
from cursor_data_manager.paths import CursorPaths
from cursor_data_manager.safety import DiskSpaceError, check_disk_space, format_bytes

ProgressFn = Callable[[str, str, float | None], None]
FULL_BACKUP_VERSION = 1


def list_db_backups(backup_root: Path) -> list[dict]:
    """列出单库写前备份（state.vscdb.*.bak，不含 -wal/-shm 辅助文件）。"""
    if not backup_root.is_dir():
        return []
    out: list[dict] = []
    for f in sorted(backup_root.glob("state.vscdb.*.bak"), reverse=True):
        if not f.is_file():
            continue
        st = f.stat()
        out.append(
            {
                "name": f.name,
                "path": str(f),
                "bytes": st.st_size,
                "human": format_bytes(st.st_size),
                "modifiedAt": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            }
        )
    return out


def restore_db_backup(
    paths: CursorPaths,
    bak_file: Path,
    on_progress: ProgressFn | None = None,
) -> dict:
    """用单库写前备份（state.vscdb.*.bak）直接覆盖还原当前的 state.vscdb。"""
    if not bak_file.is_file():
        raise FileNotFoundError(f"单库备份文件不存在: {bak_file}")
    paths.global_storage.mkdir(parents=True, exist_ok=True)

    # 先清理当前库可能残留的 -wal / -shm，避免 SQLite 把旧 WAL 重放到还原后的库上
    for suffix in ("-wal", "-shm"):
        Path(str(paths.state_db) + suffix).unlink(missing_ok=True)

    def on_db_chunk(copied: int, total: int) -> None:
        if not on_progress:
            return
        pct = round((copied / total * 100.0), 1) if total > 0 else 100.0
        on_progress(
            f"正在还原 state.vscdb（{pct:.1f}%）",
            f"已复制 {format_bytes(copied)} / {format_bytes(total)}",
            pct,
        )

    restored_bytes = _copy_file_chunked(bak_file, paths.state_db, on_chunk=on_db_chunk)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(bak_file) + suffix)
        if sidecar.is_file():
            shutil.copy2(sidecar, Path(str(paths.state_db) + suffix))

    if on_progress:
        on_progress("还原完成", f"已还原 {format_bytes(restored_bytes)}", 100.0)
    return {"restoredDbBytes": restored_bytes, "name": bak_file.name}


def list_export_backups(backup_root: Path) -> list[dict]:
    """列出备份目录中的项目/对话导出包（export_*.zip），按修改时间倒序。"""
    if not backup_root.is_dir():
        return []
    files = [f for f in backup_root.glob("export_*.zip") if f.is_file()]
    files.sort(key=lambda f: f.stat().st_mtime, reverse=True)
    out: list[dict] = []
    for f in files:
        st = f.stat()
        out.append(
            {
                "name": f.name,
                "path": str(f),
                "bytes": st.st_size,
                "human": format_bytes(st.st_size),
                "modifiedAt": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
            }
        )
    return out


def collect_backup_items(backup_root: Path) -> list[Path]:
    """需要随目录迁移的备份项：整机备份 full_*、单库备份 state.vscdb.*.bak、对话导出 export_*.zip。"""
    if not backup_root.is_dir():
        return []
    items: list[Path] = []
    for child in backup_root.iterdir():
        if child.is_dir() and child.name.startswith("full_"):
            items.append(child)
        elif child.is_file() and child.name.startswith("state.vscdb.") and child.name.endswith(".bak"):
            items.append(child)
        elif child.is_file() and child.name.startswith("export_") and child.name.endswith(".zip"):
            items.append(child)
    return sorted(items)


def _size_of(path: Path) -> int:
    if path.is_file():
        return path.stat().st_size
    return sum(f.stat().st_size for f in path.rglob("*") if f.is_file())


def _same_drive(a: Path, b: Path) -> bool:
    return a.resolve().drive.lower() == b.resolve().drive.lower()


def migrate_backups(
    old_root: Path,
    new_root: Path,
    on_progress: ProgressFn | None = None,
) -> dict:
    """把旧备份目录里的整机备份与单库备份迁移到新目录。同盘用重命名（瞬时），跨盘逐块复制后删除源。"""
    items = collect_backup_items(old_root)
    new_root.mkdir(parents=True, exist_ok=True)
    total_bytes = sum(_size_of(p) for p in items) or 1
    done_bytes = 0
    live_extra = 0  # 当前正在跨盘复制的文件已复制字节数
    moved = 0
    skipped: list[str] = []
    last_t = 0.0

    def report(stage: str, force: bool = False) -> None:
        nonlocal last_t
        now = time.monotonic()
        if on_progress and (force or now - last_t >= 0.2):
            last_t = now
            cur = done_bytes + live_extra
            pct = round(min(cur, total_bytes) / total_bytes * 100.0, 1)
            on_progress(stage, f"已迁移 {format_bytes(min(cur, total_bytes))} / {format_bytes(total_bytes)}", pct)

    def chunk_cb(stage: str):
        def cb(copied: int, _total: int) -> None:
            nonlocal live_extra
            live_extra = copied
            report(stage)
        return cb

    for src in items:
        dst = new_root / src.name
        size = _size_of(src)
        if dst.exists():
            skipped.append(src.name)
            done_bytes += size
            continue
        if _same_drive(src, new_root):
            os.rename(src, dst)
            done_bytes += size
            report(f"正在迁移 {src.name}")
        elif src.is_dir():
            for f in src.rglob("*"):
                if not f.is_file():
                    continue
                rel = f.relative_to(src)
                fsize = f.stat().st_size
                live_extra = 0
                _copy_file_chunked(f, dst / rel, on_chunk=chunk_cb(f"正在跨盘复制 {src.name}"))
                done_bytes += fsize
                live_extra = 0
            shutil.rmtree(src)
        else:
            live_extra = 0
            _copy_file_chunked(src, dst, on_chunk=chunk_cb(f"正在跨盘复制 {src.name}"))
            done_bytes += size
            live_extra = 0
            report(f"正在跨盘复制 {src.name}", force=True)
            src.unlink()
        moved += 1
        # 单库备份的 -wal/-shm 辅助文件跟随主文件迁移
        for suffix in ("-wal", "-shm"):
            side = Path(str(src) + suffix)
            side_dst = Path(str(dst) + suffix)
            if side.is_file() and not side_dst.exists():
                if _same_drive(side, new_root):
                    os.rename(side, side_dst)
                else:
                    shutil.copy2(side, side_dst)
                    side.unlink()

    if on_progress:
        on_progress("迁移完成", f"已迁移 {moved} 项" + (f"，跳过 {len(skipped)} 个同名项" if skipped else ""), 100.0)
    return {"moved": moved, "skipped": skipped, "totalBytes": total_bytes}


def _copy_file_chunked(
    src: Path,
    dst: Path,
    on_chunk: Callable[[int, int], None] | None = None,
    buf_size: int = 16 * 1024 * 1024,
) -> int:
    total = src.stat().st_size
    copied = 0
    last_t = 0.0
    dst.parent.mkdir(parents=True, exist_ok=True)
    if on_chunk:
        on_chunk(0, total)
    with src.open("rb") as sf, dst.open("wb") as df:
        while True:
            chunk = sf.read(buf_size)
            if not chunk:
                break
            df.write(chunk)
            copied += len(chunk)
            now = time.monotonic()
            if on_chunk and (copied >= total or now - last_t >= 0.2):
                last_t = now
                on_chunk(copied, total)
    try:
        shutil.copystat(src, dst)
    except OSError:
        pass
    return copied


def _collect_other_files(paths: CursorPaths) -> list[tuple[Path, str]]:
    """收集除 state.vscdb* 之外需要备份的文件，返回 (本地路径, zip 内相对路径)。"""
    items: list[tuple[Path, str]] = []
    roots: list[tuple[Path, str, bool]] = [
        (paths.workspace_storage, "workspaceStorage", False),
        (paths.projects_dir, "projects", False),
        (paths.global_storage, "globalStorage", True),
    ]
    for root, prefix, skip_state_db in roots:
        if not root.exists():
            continue
        for f in root.rglob("*"):
            if not f.is_file():
                continue
            if skip_state_db and f.name.startswith("state.vscdb"):
                continue
            rel = f.relative_to(root).as_posix()
            items.append((f, f"{prefix}/{rel}"))
    return items


def create_full_backup(
    paths: CursorPaths,
    backup_root: Path,
    on_progress: ProgressFn | None = None,
    cursor_running: bool = False,
) -> dict:
    """创建一次整机全量备份，保存在 backup_root/full_YYYYMMDD_HHMMSS/。"""
    if not paths.state_db.exists():
        raise FileNotFoundError(f"未找到数据库文件: {paths.state_db}")

    backup_root.mkdir(parents=True, exist_ok=True)
    db_size = paths.state_db.stat().st_size
    if on_progress:
        on_progress("正在扫描待备份文件...", "统计 workspaceStorage、projects 与 globalStorage", None)
    other_files = _collect_other_files(paths)
    others_raw_bytes = 0
    for f, _ in other_files:
        try:
            others_raw_bytes += f.stat().st_size
        except OSError:
            pass

    need_bytes = db_size + others_raw_bytes + 100 * 1024 * 1024
    ok, free = check_disk_space(backup_root, need_bytes)
    if not ok:
        raise DiskSpaceError(
            f"备份目录所在磁盘空间不足：需要约 {format_bytes(need_bytes)}，当前可用 {format_bytes(free)}"
        )

    ts = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_id = f"full_{ts}"
    dest_dir = backup_root / backup_id
    suffix_idx = 2
    while dest_dir.exists():
        backup_id = f"full_{ts}_{suffix_idx}"
        dest_dir = backup_root / backup_id
        suffix_idx += 1
    dest_dir.mkdir(parents=True, exist_ok=False)

    try:
        # 第 1 步：原样分块复制 state.vscdb（及 -wal / -shm）
        db_dst = dest_dir / "state.vscdb"

        def on_db_chunk(copied: int, total: int) -> None:
            if not on_progress:
                return
            pct = round((copied / total * 100.0), 1) if total > 0 else 100.0
            on_progress(
                f"第 1/2 步：正在复制 state.vscdb（{pct:.1f}%）",
                f"已复制 {format_bytes(copied)} / {format_bytes(total)}",
                pct,
            )

        _copy_file_chunked(paths.state_db, db_dst, on_chunk=on_db_chunk)
        sidecar_skipped: list[str] = []
        for suffix in ("-wal", "-shm"):
            sidecar = Path(str(paths.state_db) + suffix)
            if sidecar.exists():
                try:
                    shutil.copy2(sidecar, Path(str(db_dst) + suffix))
                except OSError:
                    sidecar_skipped.append(sidecar.name)

        # 第 2 步：把其余文件打包为 others.zip
        others_zip = dest_dir / "others.zip"
        total_files = len(other_files)
        last_t = 0.0
        packed = 0
        skipped_files = 0
        skipped_samples: list[str] = []
        with zipfile.ZipFile(others_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for idx, (src_file, arcname) in enumerate(other_files, start=1):
                try:
                    # 图片已是压缩格式，直接存储；文本类文件（JSON/JSONL/SQLite 等）仍然压缩
                    ctype = zipfile.ZIP_STORED if src_file.suffix.lower() in IMAGE_EXTENSIONS else zipfile.ZIP_DEFLATED
                    zf.write(src_file, arcname, compress_type=ctype)
                    packed += 1
                except OSError:
                    skipped_files += 1
                    if len(skipped_samples) < 20:
                        skipped_samples.append(arcname)
                    continue
                now = time.monotonic()
                if on_progress and (idx == total_files or now - last_t >= 0.2):
                    last_t = now
                    pct = round((idx / total_files * 100.0), 1) if total_files else 100.0
                    on_progress(
                        f"第 2/2 步：正在打包 others.zip（{pct:.1f}%）",
                        f"已处理 {idx:,} / {total_files:,} 个文件",
                        pct,
                    )

        others_zip_size = others_zip.stat().st_size if others_zip.exists() else 0
        manifest = {
            "version": FULL_BACKUP_VERSION,
            "id": backup_id,
            "createdAt": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "dbBytes": db_size,
            "othersZipBytes": others_zip_size,
            "othersFiles": packed,
            "skippedFiles": skipped_files,
            "skippedSamples": skipped_samples,
            "sidecarSkipped": sidecar_skipped,
            "totalBytes": db_size + others_zip_size,
            "cursorRunning": cursor_running,
            "source": {
                "globalStorage": str(paths.global_storage),
                "workspaceStorage": str(paths.workspace_storage),
                "projectsDir": str(paths.projects_dir),
            },
        }
        (dest_dir / "manifest.json").write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        return {**manifest, "path": str(dest_dir)}
    except Exception:
        shutil.rmtree(dest_dir, ignore_errors=True)
        raise


def list_full_backups(backup_root: Path) -> list[dict]:
    """列出 backup_root 下所有整机备份（按时间倒序）。"""
    if not backup_root.exists():
        return []
    out: list[dict] = []
    for child in sorted(backup_root.iterdir(), reverse=True):
        if not child.is_dir() or not child.name.startswith("full_"):
            continue
        mf = child / "manifest.json"
        if not mf.is_file():
            continue
        try:
            data = json.loads(mf.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        db_file = child / "state.vscdb"
        zip_file = child / "others.zip"
        db_bytes = db_file.stat().st_size if db_file.is_file() else 0
        zip_bytes = zip_file.stat().st_size if zip_file.is_file() else 0
        out.append(
            {
                "id": child.name,
                "path": str(child),
                "createdAt": data.get("createdAt", ""),
                "dbBytes": db_bytes,
                "dbHuman": format_bytes(db_bytes),
                "othersZipBytes": zip_bytes,
                "othersZipHuman": format_bytes(zip_bytes),
                "othersFiles": int(data.get("othersFiles", 0)),
                "skippedFiles": int(data.get("skippedFiles", 0)),
                "sidecarSkipped": list(data.get("sidecarSkipped") or []),
                "totalBytes": db_bytes + zip_bytes,
                "totalHuman": format_bytes(db_bytes + zip_bytes),
                "valid": db_file.is_file() and zip_file.is_file(),
                "cursorRunning": bool(data.get("cursorRunning", False)),
            }
        )
    return out


def restore_full_backup(
    paths: CursorPaths,
    backup_dir: Path,
    on_progress: ProgressFn | None = None,
) -> dict:
    """从整机备份目录还原 state.vscdb 与 others.zip。"""
    db_src = backup_dir / "state.vscdb"
    zip_src = backup_dir / "others.zip"
    if not db_src.is_file() or not zip_src.is_file():
        raise FileNotFoundError(f"整机备份不完整（缺少 state.vscdb 或 others.zip）: {backup_dir}")

    # 第 1 步：清理旧 -wal / -shm，原地覆写 state.vscdb（不额外占 C 盘 60 GB 空间）
    for suffix in ("-wal", "-shm"):
        Path(str(paths.state_db) + suffix).unlink(missing_ok=True)

    def on_db_chunk(copied: int, total: int) -> None:
        if not on_progress:
            return
        pct = round((copied / total * 100.0), 1) if total > 0 else 100.0
        on_progress(
            f"第 1/2 步：正在还原 state.vscdb（{pct:.1f}%）",
            f"已写入 {format_bytes(copied)} / {format_bytes(total)}",
            pct,
        )

    restored_db_bytes = _copy_file_chunked(db_src, paths.state_db, on_chunk=on_db_chunk)
    for suffix in ("-wal", "-shm"):
        sidecar = Path(str(db_src) + suffix)
        if sidecar.exists():
            shutil.copy2(sidecar, Path(str(paths.state_db) + suffix))

    # 第 2 步：解压 others.zip 到对应目录（防路径穿越，跳过 state.vscdb*）
    root_map = {
        "workspaceStorage": paths.workspace_storage.resolve(),
        "projects": paths.projects_dir.resolve(),
        "globalStorage": paths.global_storage.resolve(),
    }
    restored_files = 0
    last_t = 0.0
    with zipfile.ZipFile(zip_src, "r") as zf:
        members = [m for m in zf.namelist() if not m.endswith("/")]
        total_members = len(members)
        for idx, name in enumerate(members, start=1):
            parts = name.split("/", 1)
            if len(parts) != 2 or parts[0] not in root_map:
                continue
            prefix, rel = parts[0], parts[1]
            if prefix == "globalStorage" and Path(rel).name.startswith("state.vscdb"):
                continue
            base = root_map[prefix]
            target = (base / rel).resolve()
            if not target.is_relative_to(base):
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with zf.open(name) as sf, target.open("wb") as df:
                shutil.copyfileobj(sf, df)
            restored_files += 1
            now = time.monotonic()
            if on_progress and (idx == total_members or now - last_t >= 0.2):
                last_t = now
                pct = round((idx / total_members * 100.0), 1) if total_members else 100.0
                on_progress(
                    f"第 2/2 步：正在还原项目资源与配置（{pct:.1f}%）",
                    f"已还原 {idx:,} / {total_members:,} 个文件",
                    pct,
                )

    return {
        "restoredDbBytes": restored_db_bytes,
        "restoredFiles": restored_files,
        "backupId": backup_dir.name,
    }
