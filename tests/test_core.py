"""Unit tests for Cursor Data Manager using an isolated temporary SQLite database."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from cursor_data_manager.db import (
    delete_conversations,
    edit_conversation,
    list_conversations,
    vacuum_db,
)
from cursor_data_manager.media import delete_media_files, list_project_images
from cursor_data_manager.paths import get_cursor_paths
from cursor_data_manager.scan import scan_projects
from cursor_data_manager.transfer import export_bundle, import_bundle, read_bundle_manifest


def _create_mock_env(root: Path):
    roaming = root / "RoamingCursor"
    dot_cursor = root / "DotCursor"
    paths = get_cursor_paths(roaming_cursor=roaming, dot_cursor=dot_cursor)
    paths.global_storage.mkdir(parents=True, exist_ok=True)
    ws_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    ws_dir = paths.workspace_storage / ws_id
    ws_dir.mkdir(parents=True, exist_ok=True)
    (ws_dir / "workspace.json").write_text(
        json.dumps({"folder": "file:///d%3A/Demo/MyProject"}),
        encoding="utf-8",
    )
    (ws_dir / "images").mkdir(parents=True, exist_ok=True)
    (ws_dir / "images" / "shot1.png").write_bytes(b"\x89PNG\r\n\x1a\nfake")

    proj_dir = paths.projects_dir / "d-Demo-MyProject"
    (proj_dir / "assets").mkdir(parents=True, exist_ok=True)
    (proj_dir / "assets" / "asset1.png").write_bytes(b"\x89PNG\r\n\x1a\nfake2")
    t_dir = proj_dir / "agent-transcripts" / "chat-1"
    t_dir.mkdir(parents=True, exist_ok=True)
    (t_dir / "chat-1.jsonl").write_text('{"role":"user","text":"hi"}\n', encoding="utf-8")

    conn = sqlite3.connect(str(paths.state_db))
    conn.execute(
        "CREATE TABLE composerHeaders ("
        "composerId TEXT PRIMARY KEY, workspaceId TEXT, createdAt INTEGER, "
        "lastUpdatedAt INTEGER, isArchived INTEGER, isSubagent INTEGER, "
        "recency INTEGER, checkpointAt INTEGER, value TEXT, subagentTypeName TEXT)"
    )
    conn.execute("CREATE TABLE cursorDiskKV (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
    conn.execute(
        "INSERT INTO composerHeaders VALUES (?, ?, ?, ?, 0, 0, ?, NULL, ?, '')",
        (
            "chat-1",
            ws_id,
            1700000000000,
            1700000001000,
            1700000001000,
            json.dumps({"composerId": "chat-1", "name": "Old Title", "unifiedMode": "agent"}),
        ),
    )
    conn.execute(
        "INSERT INTO cursorDiskKV VALUES (?, ?)",
        ("composerData:chat-1", json.dumps({"name": "Old Title"}).encode("utf-8")),
    )
    conn.execute(
        "INSERT INTO cursorDiskKV VALUES (?, ?)",
        ("bubbleId:chat-1:b1", json.dumps({"type": 1, "text": "Hello Cursor"}).encode("utf-8")),
    )
    conn.commit()
    conn.close()
    return paths, ws_id


class TestCursorDataManager(unittest.TestCase):
    def test_scan_edit_export_delete_import_vacuum(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths, ws_id = _create_mock_env(root)

            # Scan projects
            projs = scan_projects(paths)
            self.assertEqual(len(projs), 1)
            self.assertEqual(projs[0].conversation_count, 1)
            self.assertEqual(projs[0].image_count, 2)

            # Edit conversation
            ok = edit_conversation(paths.state_db, "chat-1", name="New Title", is_archived=True)
            self.assertTrue(ok)
            convs = list_conversations(paths.state_db, workspace_id=ws_id)
            self.assertEqual(convs[0].name, "New Title")
            self.assertTrue(convs[0].is_archived)

            # Export bundle
            bundle = root / "export.zip"
            exp = export_bundle(paths, bundle, workspace_id=ws_id)
            self.assertEqual(exp["conversations"], 1)
            self.assertEqual(exp["kvRows"], 2)
            self.assertEqual(exp["images"], 2)
            self.assertEqual(exp["transcriptFiles"], 1)

            # Delete conversation & images
            dry = delete_conversations(paths.state_db, ["chat-1"], dry_run=True)
            self.assertEqual(dry, {"headers": 1, "kv": 2})
            deleted = delete_conversations(paths.state_db, ["chat-1"], dry_run=False)
            self.assertEqual(deleted, {"headers": 1, "kv": 2})
            self.assertEqual(len(list_conversations(paths.state_db, workspace_id=ws_id)), 0)

            imgs = list_project_images(paths, workspace_id=ws_id)
            del_img = delete_media_files([m.path for m in imgs])
            self.assertEqual(del_img["deleted_files"], 2)
            self.assertEqual(len(list_project_images(paths, workspace_id=ws_id)), 0)

            # Vacuum
            vac = vacuum_db(paths.state_db)
            self.assertGreater(vac["after_bytes"], 0)

            # Import back
            imp = import_bundle(paths, bundle)
            self.assertEqual(imp["imported_headers"], 1)
            self.assertEqual(imp["imported_kv"], 2)
            self.assertEqual(imp["restored_images"], 2)
            self.assertEqual(len(list_conversations(paths.state_db, workspace_id=ws_id)), 1)
            self.assertEqual(len(list_project_images(paths, workspace_id=ws_id)), 2)

    def test_import_into_different_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            paths, ws_id = _create_mock_env(root)

            # Second target project
            other_ws = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
            other_dir = paths.workspace_storage / other_ws
            other_dir.mkdir(parents=True, exist_ok=True)
            (other_dir / "workspace.json").write_text(
                json.dumps({"folder": "file:///d%3A/Demo/OtherProject"}), encoding="utf-8"
            )

            bundle = root / "export.zip"
            export_bundle(paths, bundle, workspace_id=ws_id)

            # Remove original so target is the only place it could land
            delete_conversations(paths.state_db, ["chat-1"], dry_run=False)
            for m in list_project_images(paths, workspace_id=ws_id):
                m.path.unlink()

            imp = import_bundle(paths, bundle, target_workspace_id=other_ws, conflict="skip")
            self.assertEqual(imp["imported_headers"], 1)
            self.assertEqual(len(list_conversations(paths.state_db, workspace_id=other_ws)), 1)
            self.assertEqual(len(list_conversations(paths.state_db, workspace_id=ws_id)), 0)
            self.assertEqual(imp["restored_images"], 2)
            self.assertEqual(len(list_project_images(paths, workspace_id=other_ws)), 2)
            self.assertEqual(len(list_project_images(paths, workspace_id=ws_id)), 0)


if __name__ == "__main__":
    unittest.main()
