"""Scan and safely clean Cursor caches, logs, temp files, and rebuildable indexes."""

from __future__ import annotations

import os
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path

from cursor_data_manager.paths import CursorPaths
from cursor_data_manager.safety import format_bytes
from cursor_data_manager.scan import dir_size_bytes


@dataclass
class CleanupCategory:
    id: str
    name: str
    description: str
    group: str  # "cache" | "inspect"
    risk: str   # "safe" | "low" | "caution" | "readonly"
    cleanable: bool
    paths: list[Path]
    size_bytes: int = 0

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "group": self.group,
            "risk": self.risk,
            "cleanable": self.cleanable,
            "sizeBytes": self.size_bytes,
            "sizeHuman": format_bytes(self.size_bytes),
            "paths": [str(p) for p in self.paths if p.exists()],
            "primaryPath": str(next((p for p in self.paths if p.exists()), self.paths[0])) if self.paths else "",
        }


def _find_temp_cursor_paths() -> list[Path]:
    tmp = Path(tempfile.gettempdir())
    if not tmp.exists():
        return []
    prefixes = (
        "vscode-stable-",
        "cursor-agent-logs-",
        "cursor-sandbox-cache",
        "electron-download-",
    )
    matched: list[Path] = []
    try:
        for entry in tmp.iterdir():
            name_lower = entry.name.lower()
            if name_lower == "cursor" or name_lower.startswith(prefixes):
                matched.append(entry)
    except OSError:
        pass
    return matched


def build_cleanup_categories(paths: CursorPaths) -> list[CleanupCategory]:
    roam = paths.roaming_cursor
    gs = paths.global_storage
    dot = paths.dot_cursor

    categories = [
        CleanupCategory(
            id="cached_data",
            name="V8 启动代码缓存 (CachedData)",
            description="Cursor 启动加速用的字节码缓存，删除后会自动重建。",
            group="cache",
            risk="safe",
            cleanable=True,
            paths=[roam / "CachedData"],
        ),
        CleanupCategory(
            id="electron_cache",
            name="Electron / GPU 渲染缓存",
            description="cache、GPUCache、Code Cache、DawnWebGPUCache、Service Worker 等渲染缓存。",
            group="cache",
            risk="safe",
            cleanable=True,
            paths=[
                roam / "cache",
                roam / "GPUCache",
                roam / "Code Cache",
                roam / "DawnWebGPUCache",
                roam / "DawnGraphiteCache",
                roam / "Service Worker",
            ],
        ),
        CleanupCategory(
            id="logs",
            name="运行与监控日志",
            description="Cursor 运行日志、process-monitor 日志与内置浏览器日志。",
            group="cache",
            risk="safe",
            cleanable=True,
            paths=[
                roam / "logs",
                roam / "process-monitor",
                dot / "browser-logs",
            ],
        ),
        CleanupCategory(
            id="crash_reports",
            name="崩溃报告 (Crashpad / sentry)",
            description="崩溃转储与错误上报队列。",
            group="cache",
            risk="safe",
            cleanable=True,
            paths=[roam / "Crashpad", roam / "sentry"],
        ),
        CleanupCategory(
            id="temp_files",
            name="系统临时目录残留 (%TEMP%)",
            description="升级或运行遗留的 vscode-stable-*、cursor-sandbox-cache、electron-download-* 临时目录。",
            group="cache",
            risk="safe",
            cleanable=True,
            paths=_find_temp_cursor_paths(),
        ),
        CleanupCategory(
            id="rebuildable_indexes",
            name="可重建索引与语言服务缓存",
            description="conversation-search.db、cursor-retrieval、redhat.java 等，删除后重启会自动重建。",
            group="cache",
            risk="low",
            cleanable=True,
            paths=[
                gs / "conversation-search.db",
                gs / "conversation-search.db-wal",
                gs / "conversation-search.db-shm",
                gs / "anysphere.cursor-retrieval",
                gs / "redhat.java",
            ],
        ),
        CleanupCategory(
            id="agent_worker_logs",
            name="Agent 工作进程缓存与日志",
            description="globalStorage/anysphere.cursor-agent-worker 下的日志与工作数据。",
            group="cache",
            risk="low",
            cleanable=True,
            paths=[gs / "anysphere.cursor-agent-worker"],
        ),
        # --- Inspect-only / high-caution categories ---
        CleanupCategory(
            id="snapshots",
            name="工作区与代码库快照 (snapshots)",
            description="包含 roots 与 codebases，可能与 Agent 检查点/回滚有关，不提供一键删除，可打开目录查看。",
            group="inspect",
            risk="caution",
            cleanable=False,
            paths=[roam / "snapshots"],
        ),
        CleanupCategory(
            id="partitions",
            name="内置浏览器分区与网页存储",
            description="Partitions、WebStorage、IndexedDB，可能保存内置浏览器登录态与 Cookie，建议手动排查。",
            group="inspect",
            risk="caution",
            cleanable=False,
            paths=[roam / "Partitions", roam / "WebStorage", roam / "IndexedDB"],
        ),
        CleanupCategory(
            id="extensions",
            name="已安装扩展本体 (.cursor/extensions)",
            description="所有已安装扩展的程序文件，删除后需重新安装。",
            group="inspect",
            risk="readonly",
            cleanable=False,
            paths=[dot / "extensions"],
        ),
        CleanupCategory(
            id="history_and_tracking",
            name="本地文件历史与 AI 代码追踪",
            description="User/History（本地文件修改历史）与 .cursor/ai-tracking，保留有价值，不建议删除。",
            group="inspect",
            risk="readonly",
            cleanable=False,
            paths=[paths.history_dir, dot / "ai-tracking"],
        ),
    ]

    for cat in categories:
        cat.size_bytes = sum(dir_size_bytes(p) for p in cat.paths if p.exists())
    return categories


def clean_categories(
    paths: CursorPaths,
    category_ids: list[str],
    *,
    dry_run: bool = False,
) -> dict:
    """Clean selected safe/low-risk categories. Refuses non-cleanable categories."""
    all_cats = {c.id: c for c in build_cleanup_categories(paths)}
    wanted = [cid for cid in category_ids if cid in all_cats]

    freed_bytes = 0
    removed_items = 0
    skipped: list[str] = []
    errors: list[str] = []

    for cid in wanted:
        cat = all_cats[cid]
        if not cat.cleanable:
            skipped.append(cat.name)
            continue

        for target in cat.paths:
            if not target.exists():
                continue
            size = dir_size_bytes(target)
            if dry_run:
                freed_bytes += size
                removed_items += 1
                continue
            try:
                if target.is_file() or target.is_symlink():
                    target.unlink(missing_ok=True)
                    freed_bytes += size
                    removed_items += 1
                elif target.is_dir():
                    # Remove contents of the directory (or temp dirs themselves)
                    if cid == "temp_files":
                        shutil.rmtree(target, ignore_errors=False)
                        freed_bytes += size
                        removed_items += 1
                    else:
                        for child in list(target.iterdir()):
                            c_size = dir_size_bytes(child)
                            if child.is_file() or child.is_symlink():
                                child.unlink(missing_ok=True)
                            else:
                                shutil.rmtree(child, ignore_errors=False)
                            freed_bytes += c_size
                            removed_items += 1
            except Exception as exc:
                errors.append(f"{target.name}: {exc}")

    return {
        "dryRun": dry_run,
        "freedBytes": freed_bytes,
        "freedHuman": format_bytes(freed_bytes),
        "removedItems": removed_items,
        "skipped": skipped,
        "errors": errors,
    }
