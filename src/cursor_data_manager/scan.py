"""Disk usage scanning and per-project summary for Cursor data."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from cursor_data_manager.db import count_conversations_by_workspace, get_db_counts
from cursor_data_manager.media import IMAGE_EXTENSIONS
from cursor_data_manager.paths import CursorPaths, WorkspaceInfo, load_workspaces


def dir_size_bytes(path: Path) -> int:
    if not path.exists():
        return 0
    if path.is_file():
        try:
            return path.stat().st_size
        except OSError:
            return 0
    total = 0
    stack = [path]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for entry in it:
                    try:
                        if entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                        elif entry.is_dir(follow_symlinks=False):
                            stack.append(Path(entry.path))
                    except OSError:
                        continue
        except OSError:
            continue
    return total


@dataclass
class ProjectSummary:
    workspace_id: str
    display_name: str
    folder_path: str | None
    project_slug: str | None
    conversation_count: int
    transcript_count: int
    transcript_bytes: int
    image_count: int
    image_bytes: int

    def to_dict(self) -> dict:
        return {
            "workspaceId": self.workspace_id,
            "displayName": self.display_name,
            "folderPath": self.folder_path,
            "projectSlug": self.project_slug,
            "conversationCount": self.conversation_count,
            "transcriptCount": self.transcript_count,
            "transcriptBytes": self.transcript_bytes,
            "imageCount": self.image_count,
            "imageBytes": self.image_bytes,
        }


def scan_storage_overview(paths: CursorPaths) -> dict:
    db_counts = get_db_counts(paths.state_db) if paths.state_db.exists() else {}
    return {
        "paths": {
            "stateDb": str(paths.state_db),
            "roamingCursor": str(paths.roaming_cursor),
            "projectsDir": str(paths.projects_dir),
            "workspaceStorage": str(paths.workspace_storage),
            "historyDir": str(paths.history_dir),
        },
        "sizes": {
            "stateDb": dir_size_bytes(paths.state_db),
            "searchDb": dir_size_bytes(paths.search_db),
            "roamingCursor": dir_size_bytes(paths.roaming_cursor),
            "projectsDir": dir_size_bytes(paths.projects_dir),
            "workspaceStorage": dir_size_bytes(paths.workspace_storage),
            "historyDir": dir_size_bytes(paths.history_dir),
        },
        "dbCounts": db_counts,
    }


def _count_transcripts(project_dir: Path | None) -> tuple[int, int]:
    if not project_dir:
        return 0, 0
    t_dir = project_dir / "agent-transcripts"
    if not t_dir.exists():
        return 0, 0
    count = 0
    size = 0
    for entry in t_dir.iterdir():
        count += 1
        size += dir_size_bytes(entry)
    return count, size


def _count_images(ws: WorkspaceInfo) -> tuple[int, int]:
    count = 0
    size = 0
    dirs = []
    if ws.project_dir:
        dirs.append(ws.project_dir / "assets")
    if ws.workspace_storage_dir:
        dirs.append(ws.workspace_storage_dir / "images")
    for d in dirs:
        if not d.exists():
            continue
        for f in d.iterdir():
            if f.is_file() and f.suffix.lower() in IMAGE_EXTENSIONS:
                count += 1
                try:
                    size += f.stat().st_size
                except OSError:
                    pass
    return count, size


def scan_projects(paths: CursorPaths) -> list[ProjectSummary]:
    workspaces = load_workspaces(paths)
    conv_counts = (
        count_conversations_by_workspace(paths.state_db) if paths.state_db.exists() else {}
    )

    all_ws_ids = set(workspaces.keys()) | set(conv_counts.keys())
    summaries: list[ProjectSummary] = []

    for ws_id in all_ws_ids:
        ws = workspaces.get(ws_id)
        if ws is None:
            ws = WorkspaceInfo(
                workspace_id=ws_id,
                folder_path=None,
                display_name=ws_id,
                workspace_storage_dir=None,
                project_slug=None,
                project_dir=None,
            )
        t_cnt, t_bytes = _count_transcripts(ws.project_dir)
        i_cnt, i_bytes = _count_images(ws)
        c_cnt = conv_counts.get(ws_id, 0)
        if c_cnt == 0 and t_cnt == 0 and i_cnt == 0:
            continue
        summaries.append(
            ProjectSummary(
                workspace_id=ws_id,
                display_name=ws.display_name,
                folder_path=ws.folder_path,
                project_slug=ws.project_slug,
                conversation_count=c_cnt,
                transcript_count=t_cnt,
                transcript_bytes=t_bytes,
                image_count=i_cnt,
                image_bytes=i_bytes,
            )
        )

    summaries.sort(
        key=lambda p: (p.conversation_count, p.image_bytes + p.transcript_bytes),
        reverse=True,
    )
    return summaries
