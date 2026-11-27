"""Manage Cursor project media assets (images in ~/.cursor/projects/*/assets and workspaceStorage/*/images)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from cursor_data_manager.paths import CursorPaths, WorkspaceInfo, load_workspaces


IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".svg"}


@dataclass
class MediaFile:
    workspace_id: str
    project_name: str
    source: str  # "project_assets" | "workspace_images"
    path: Path
    size_bytes: int
    mtime: float

    def to_dict(self) -> dict:
        return {
            "workspaceId": self.workspace_id,
            "projectName": self.project_name,
            "source": self.source,
            "name": self.path.name,
            "path": str(self.path),
            "sizeBytes": self.size_bytes,
            "modifiedAt": datetime.fromtimestamp(self.mtime).strftime("%Y-%m-%d %H:%M:%S"),
        }


def _collect_images_in_dir(
    directory: Path,
    workspace_id: str,
    project_name: str,
    source: str,
) -> list[MediaFile]:
    items: list[MediaFile] = []
    if not directory.exists() or not directory.is_dir():
        return items
    for entry in directory.iterdir():
        if entry.is_file() and entry.suffix.lower() in IMAGE_EXTENSIONS:
            try:
                st = entry.stat()
                items.append(
                    MediaFile(
                        workspace_id=workspace_id,
                        project_name=project_name,
                        source=source,
                        path=entry,
                        size_bytes=st.st_size,
                        mtime=st.st_mtime,
                    )
                )
            except OSError:
                continue
    return items


def list_project_images(
    paths: CursorPaths,
    workspace_id: str | None = None,
    workspaces: dict[str, WorkspaceInfo] | None = None,
) -> list[MediaFile]:
    if workspaces is None:
        workspaces = load_workspaces(paths)

    media: list[MediaFile] = []
    targets = (
        [workspaces[workspace_id]]
        if workspace_id and workspace_id in workspaces
        else list(workspaces.values())
    )

    for ws in targets:
        if ws.project_dir is not None:
            media.extend(
                _collect_images_in_dir(
                    ws.project_dir / "assets",
                    ws.workspace_id,
                    ws.display_name,
                    "project_assets",
                )
            )
        if ws.workspace_storage_dir is not None:
            media.extend(
                _collect_images_in_dir(
                    ws.workspace_storage_dir / "images",
                    ws.workspace_id,
                    ws.display_name,
                    "workspace_images",
                )
            )

    media.sort(key=lambda m: m.mtime, reverse=True)
    return media


def delete_media_files(file_paths: list[Path], *, dry_run: bool = False) -> dict[str, int]:
    deleted = 0
    freed = 0
    for p in file_paths:
        if not p.exists() or not p.is_file():
            continue
        size = p.stat().st_size
        if not dry_run:
            p.unlink(missing_ok=True)
        deleted += 1
        freed += size
    return {"deleted_files": deleted, "freed_bytes": freed}
