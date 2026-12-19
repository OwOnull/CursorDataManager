"""Export and import Cursor project/conversation bundles (ZIP) with optional Markdown."""

from __future__ import annotations

import json
import shutil
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Any

from cursor_data_manager.db import (
    ensure_schema,
    fetch_conversation_kv_rows,
    import_conversations_db,
    list_conversations,
    open_db,
    serialize_kv_value,
)
from cursor_data_manager.media import list_project_images
from cursor_data_manager.paths import CursorPaths, load_workspaces


BUNDLE_VERSION = 1


def _render_conversation_markdown(header: dict[str, Any], kv_rows: list[tuple[str, Any]]) -> str:
    meta = {}
    val = header.get("value")
    if isinstance(val, (bytes, bytearray)):
        val = val.decode("utf-8", errors="replace")
    if isinstance(val, str):
        try:
            meta = json.loads(val)
        except Exception:
            meta = {}

    title = meta.get("name") or header.get("composerId")
    lines = [
        f"# {title}",
        "",
        f"- **Composer ID**: `{header.get('composerId')}`",
        f"- **Workspace ID**: `{header.get('workspaceId')}`",
        f"- **Mode**: `{meta.get('unifiedMode', '')}`",
        "",
        "---",
        "",
    ]

    for key, raw_val in kv_rows:
        if not key.startswith("bubbleId:"):
            continue
        text = raw_val.decode("utf-8", errors="replace") if isinstance(raw_val, (bytes, bytearray)) else str(raw_val or "")
        try:
            bubble = json.loads(text)
        except Exception:
            continue
        b_type = bubble.get("type")
        role = "User" if b_type == 1 else "Assistant" if b_type == 2 else f"Type-{b_type}"
        body = bubble.get("text") or bubble.get("rawText") or ""
        if body.strip():
            lines.append(f"## {role}")
            lines.append("")
            lines.append(body)
            lines.append("")

    return "\n".join(lines)


def export_bundle(
    paths: CursorPaths,
    output_zip: Path,
    *,
    workspace_id: str | None = None,
    composer_ids: list[str] | None = None,
    include_images: bool = True,
    include_transcripts: bool = True,
    include_markdown: bool = True,
) -> dict[str, Any]:
    """Export selected workspace or conversations into a portable ZIP archive."""
    ensure_schema(paths.state_db)
    workspaces = load_workspaces(paths)

    if composer_ids:
        all_convs = list_conversations(paths.state_db, workspace_id=workspace_id)
        wanted = set(composer_ids)
        convs = [c for c in all_convs if c.composer_id in wanted]
    else:
        convs = list_conversations(paths.state_db, workspace_id=workspace_id)

    output_zip.parent.mkdir(parents=True, exist_ok=True)
    ws_info = workspaces.get(workspace_id) if workspace_id else None

    headers_payload: list[dict[str, Any]] = []
    kv_payload: list[dict[str, Any]] = []
    exported_transcripts = 0
    exported_images = 0

    conn = open_db(paths.state_db, readonly=True)
    try:
        with zipfile.ZipFile(output_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for conv in convs:
                headers_payload.append(conv.raw_row)
                kv_rows = fetch_conversation_kv_rows(conn, conv.composer_id)
                for k, v in kv_rows:
                    kv_payload.append(
                        {
                            "composerId": conv.composer_id,
                            "key": k,
                            "value": serialize_kv_value(v),
                        }
                    )
                if include_markdown:
                    md = _render_conversation_markdown(conv.raw_row, kv_rows)
                    zf.writestr(f"markdown/{conv.composer_id}.md", md)

                # Export matching agent-transcripts if present
                if include_transcripts:
                    c_ws = workspaces.get(conv.workspace_id)
                    if c_ws and c_ws.project_dir:
                        t_path = c_ws.project_dir / "agent-transcripts" / conv.composer_id
                        if t_path.exists() and t_path.is_dir():
                            for f in t_path.rglob("*"):
                                if f.is_file():
                                    rel = f.relative_to(c_ws.project_dir / "agent-transcripts")
                                    zf.write(f, f"transcripts/{c_ws.project_slug}/{rel.as_posix()}")
                                    exported_transcripts += 1

            # Export project images
            if include_images and workspace_id:
                for media in list_project_images(paths, workspace_id=workspace_id, workspaces=workspaces):
                    arcname = f"images/{media.source}/{media.path.name}"
                    zf.write(media.path, arcname)
                    exported_images += 1

            manifest = {
                "bundleVersion": BUNDLE_VERSION,
                "exportedAt": datetime.now().isoformat(timespec="seconds"),
                "workspaceId": workspace_id,
                "projectName": ws_info.display_name if ws_info else None,
                "folderPath": ws_info.folder_path if ws_info else None,
                "projectSlug": ws_info.project_slug if ws_info else None,
                "conversationCount": len(headers_payload),
                "kvCount": len(kv_payload),
                "transcriptFileCount": exported_transcripts,
                "imageCount": exported_images,
            }
            zf.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=2))
            zf.writestr("db/composer_headers.json", json.dumps(headers_payload, ensure_ascii=False))
            zf.writestr("db/cursor_disk_kv.json", json.dumps(kv_payload, ensure_ascii=False))
    finally:
        conn.close()

    return {
        "output": str(output_zip),
        "conversations": len(headers_payload),
        "kvRows": len(kv_payload),
        "transcriptFiles": exported_transcripts,
        "images": exported_images,
    }


def read_bundle_manifest(bundle_zip: Path) -> dict[str, Any]:
    """读取导出包的 manifest.json（不解压、不写库），用于导入前预览。"""
    with zipfile.ZipFile(bundle_zip, "r") as zf:
        try:
            raw = zf.read("manifest.json")
        except KeyError as exc:
            raise ValueError("不是有效的导出数据包（缺少 manifest.json）") from exc
    return json.loads(raw.decode("utf-8"))


def import_bundle(
    paths: CursorPaths,
    bundle_zip: Path,
    *,
    target_workspace_id: str | None = None,
    conflict: str = "skip",
    restore_images: bool = True,
    restore_transcripts: bool = True,
) -> dict[str, Any]:
    """Import a previously exported ZIP bundle back into Cursor."""
    if not bundle_zip.exists():
        raise FileNotFoundError(f"导出包不存在: {bundle_zip}")

    workspaces = load_workspaces(paths)
    restored_images = 0
    restored_transcripts = 0

    with zipfile.ZipFile(bundle_zip, "r") as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        headers = json.loads(zf.read("db/composer_headers.json").decode("utf-8"))
        kv_items = json.loads(zf.read("db/cursor_disk_kv.json").decode("utf-8"))

        effective_ws_id = target_workspace_id or manifest.get("workspaceId")
        db_res = import_conversations_db(
            paths.state_db,
            headers,
            kv_items,
            target_workspace_id=target_workspace_id,
            conflict=conflict,
        )

        target_ws = workspaces.get(effective_ws_id) if effective_ws_id else None

        if restore_transcripts:
            for name in zf.namelist():
                if not name.startswith("transcripts/") or name.endswith("/"):
                    continue
                parts = name.split("/", 2)
                if len(parts) < 3:
                    continue
                orig_slug, rel_path = parts[1], parts[2]
                slug = (target_ws.project_slug if target_ws and target_ws.project_slug else orig_slug)
                dest = paths.projects_dir / slug / "agent-transcripts" / rel_path
                if dest.exists() and conflict == "skip":
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(name) as src, open(dest, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                restored_transcripts += 1

        if restore_images and effective_ws_id:
            for name in zf.namelist():
                if not name.startswith("images/") or name.endswith("/"):
                    continue
                parts = name.split("/", 2)
                if len(parts) < 3:
                    continue
                source, filename = parts[1], parts[2]
                if source == "project_assets":
                    slug = (
                        target_ws.project_slug
                        if target_ws and target_ws.project_slug
                        else manifest.get("projectSlug")
                    )
                    if not slug:
                        continue
                    dest = paths.projects_dir / slug / "assets" / filename
                else:
                    dest = paths.workspace_storage / effective_ws_id / "images" / filename
                if dest.exists() and conflict == "skip":
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(name) as src, open(dest, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                restored_images += 1

    return {
        **db_res,
        "restored_transcripts": restored_transcripts,
        "restored_images": restored_images,
    }
