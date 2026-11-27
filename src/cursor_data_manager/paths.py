"""Cursor path resolution and workspace-to-project mapping."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlparse


@dataclass(frozen=True)
class CursorPaths:
    roaming_cursor: Path
    global_storage: Path
    state_db: Path
    search_db: Path
    workspace_storage: Path
    history_dir: Path
    dot_cursor: Path
    projects_dir: Path


@dataclass
class WorkspaceInfo:
    workspace_id: str
    folder_path: str | None
    display_name: str
    workspace_storage_dir: Path | None
    project_slug: str | None
    project_dir: Path | None


def get_cursor_paths(
    roaming_cursor: Path | None = None,
    dot_cursor: Path | None = None,
) -> CursorPaths:
    if roaming_cursor is None:
        appdata = os.environ.get("APPDATA")
        if appdata:
            roaming_cursor = Path(appdata) / "Cursor"
        else:
            # macOS / Linux fallback
            home = Path.home()
            mac_path = home / "Library" / "Application Support" / "Cursor"
            roaming_cursor = mac_path if mac_path.exists() else home / ".config" / "Cursor"

    if dot_cursor is None:
        dot_cursor = Path.home() / ".cursor"

    user_dir = roaming_cursor / "User"
    global_storage = user_dir / "globalStorage"
    return CursorPaths(
        roaming_cursor=roaming_cursor,
        global_storage=global_storage,
        state_db=global_storage / "state.vscdb",
        search_db=global_storage / "conversation-search.db",
        workspace_storage=user_dir / "workspaceStorage",
        history_dir=user_dir / "History",
        dot_cursor=dot_cursor,
        projects_dir=dot_cursor / "projects",
    )


def uri_to_local_path(uri: str) -> str:
    """Convert a VS Code file:// URI into a normalized local path."""
    if not uri:
        return ""
    parsed = urlparse(uri)
    if parsed.scheme != "file":
        return uri
    path = unquote(parsed.path)
    # Windows paths in file:///d%3A/... start with /d:/...
    if len(path) >= 3 and path[0] == "/" and path[2] == ":":
        path = path[1:]
    return os.path.normpath(path)


def path_to_project_slug(folder_path: str) -> str:
    """Best-effort conversion of a local folder path to Cursor's ~/.cursor/projects/<slug> format."""
    # Example: d:\Program\Utility\CursorDataManager -> d-Program-Utility-CursorDataManager
    cleaned = folder_path.replace("\\", "/").strip("/")
    cleaned = cleaned.replace(":", "")
    slug = re.sub(r"[^A-Za-z0-9._-]+", "-", cleaned)
    return slug.strip("-")


def _find_matching_project_dir(projects_dir: Path, folder_path: str | None) -> tuple[str | None, Path | None]:
    if not folder_path or not projects_dir.exists():
        return None, None
    expected_slug = path_to_project_slug(folder_path)
    direct = projects_dir / expected_slug
    if direct.exists():
        return expected_slug, direct

    # Case-insensitive fallback on Windows
    expected_lower = expected_slug.lower()
    for entry in projects_dir.iterdir():
        if entry.is_dir() and entry.name.lower() == expected_lower:
            return entry.name, entry
    return expected_slug, None


def load_workspaces(paths: CursorPaths) -> dict[str, WorkspaceInfo]:
    """Load all known workspaces from workspaceStorage/*/workspace.json plus empty-window."""
    workspaces: dict[str, WorkspaceInfo] = {}

    empty_dir = paths.projects_dir / "empty-window"
    workspaces["empty-window"] = WorkspaceInfo(
        workspace_id="empty-window",
        folder_path=None,
        display_name="Empty Window (无工作区)",
        workspace_storage_dir=(
            paths.workspace_storage / "empty-window"
            if (paths.workspace_storage / "empty-window").exists()
            else None
        ),
        project_slug="empty-window",
        project_dir=empty_dir if empty_dir.exists() else None,
    )

    if not paths.workspace_storage.exists():
        return workspaces

    for ws_dir in paths.workspace_storage.iterdir():
        if not ws_dir.is_dir():
            continue
        ws_id = ws_dir.name
        if ws_id == "empty-window":
            continue
        ws_json = ws_dir / "workspace.json"
        folder_path: str | None = None
        if ws_json.exists():
            try:
                data = json.loads(ws_json.read_text(encoding="utf-8", errors="replace"))
                uri = data.get("folder") or data.get("workspace")
                if uri:
                    folder_path = uri_to_local_path(uri)
            except Exception:
                folder_path = None

        slug, proj_dir = _find_matching_project_dir(paths.projects_dir, folder_path)
        display_name = Path(folder_path).name if folder_path else ws_id
        workspaces[ws_id] = WorkspaceInfo(
            workspace_id=ws_id,
            folder_path=folder_path,
            display_name=display_name,
            workspace_storage_dir=ws_dir,
            project_slug=slug,
            project_dir=proj_dir,
        )

    return workspaces
