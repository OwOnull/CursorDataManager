"""Workspace path migration against a temporary Grok Build store."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from cursor_data_manager.grok_migrate import (
    _restore_migration_backup,
    migrate_workspace,
    preview_workspace_migration,
    project_slug,
)


def _write_session(root: Path, sid: str, workspace: str) -> None:
    session = root / "sessions" / sid
    session.mkdir(parents=True)
    (session / "meta.json").write_text(
        json.dumps({"sessionId": sid, "title": "demo", "workspacePaths": [workspace]}, ensure_ascii=False),
        encoding="utf-8",
    )
    conn = sqlite3.connect(session / "session.sqlite")
    conn.execute("CREATE TABLE ItemTable (key TEXT UNIQUE, value BLOB)")
    conn.execute(
        "INSERT INTO ItemTable(key, value) VALUES (?, ?)",
        ("agentHost:legacyMigration", json.dumps({"workspacePaths": [workspace]})),
    )
    conn.commit()
    conn.close()


class GrokMigrateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.grok = self.base / "grok"
        self.storage = self.base / "workspaceStorage"
        self.backup = self.base / "backup"
        (self.grok / "sessions").mkdir(parents=True)
        (self.grok / "projects").mkdir()
        self.storage.mkdir()
        conn = sqlite3.connect(self.grok / "data.sqlite")
        conn.execute("CREATE TABLE ItemTable (key TEXT UNIQUE, value BLOB)")
        conn.commit()
        conn.close()

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _add_exec(self, sid: str, workspace: str, project_dir: Path) -> None:
        conn = sqlite3.connect(self.grok / "data.sqlite")
        conn.execute(
            "INSERT INTO ItemTable(key, value) VALUES (?, ?)",
            (
                f"agentHostDaemon:execConfig:{sid}",
                json.dumps({"workspacePaths": [workspace], "projectDir": str(project_dir)}),
            ),
        )
        conn.commit()
        conn.close()

    def test_slug_replaces_underscore(self) -> None:
        self.assertEqual(project_slug(r"d:\Workpace\MySpace\Cocos_261009"), "d-Workpace-MySpace-Cocos-261009")

    def test_move_when_target_missing(self) -> None:
        old = self.base / "old_app"
        new = self.base / "moved" / "old_app"
        old.mkdir()
        (old / "readme.txt").write_text("code", encoding="utf-8")
        sid = "sess-move"
        _write_session(self.grok, sid, str(old))
        slug_dir = self.grok / "projects" / project_slug(str(old))
        slug_dir.mkdir()
        (slug_dir / "note.txt").write_text("transcript", encoding="utf-8")
        self._add_exec(sid, str(old), slug_dir)

        preview = preview_workspace_migration(str(old), str(new), grok_root=self.grok, workspace_storage=self.storage)
        self.assertFalse(preview["newHasData"])
        self.assertTrue(preview["canCopy"])
        self.assertFalse(preview["canOverwrite"])
        self.assertTrue(preview["canDeleteOld"])

        result = migrate_workspace(
            str(old),
            str(new),
            grok_root=self.grok,
            workspace_storage=self.storage,
            backup_root=self.backup,
        )
        self.assertTrue(result["copiedFolder"])
        self.assertTrue(old.is_dir())
        self.assertTrue((new / "readme.txt").is_file())
        meta = json.loads((self.grok / "sessions" / sid / "meta.json").read_text(encoding="utf-8"))
        expected = str(new)[0].lower() + str(new)[1:]
        self.assertEqual(meta["workspacePaths"], [expected])
        new_proj = self.grok / "projects" / project_slug(expected)
        self.assertTrue((new_proj / "note.txt").is_file())
        self.assertFalse(slug_dir.exists())

    def test_retarget_and_optional_delete(self) -> None:
        old = self.base / "old_keep"
        new = self.base / "new_keep"
        old.mkdir()
        new.mkdir()
        (old / "old.txt").write_text("old", encoding="utf-8")
        (new / "new.txt").write_text("new", encoding="utf-8")
        sid = "sess-keep"
        _write_session(self.grok, sid, str(old))

        preview = preview_workspace_migration(str(old), str(new), grok_root=self.grok)
        self.assertTrue(preview["newHasData"])
        self.assertFalse(preview["canCopy"])
        self.assertTrue(preview["canOverwrite"])
        self.assertTrue(preview["canDeleteOld"])

        migrate_workspace(str(old), str(new), delete_old=False, grok_root=self.grok, backup_root=self.backup)
        self.assertTrue(old.is_dir())
        self.assertTrue((new / "new.txt").is_file())
        meta = json.loads((self.grok / "sessions" / sid / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(Path(meta["workspacePaths"][0]), new)

        # second workspace for delete path; empty new dir still allows copy and delete independently
        old2 = self.base / "old_drop"
        new2 = self.base / "new_drop"
        old2.mkdir()
        new2.mkdir()
        (old2 / "keep.txt").write_text("keep", encoding="utf-8")
        sid2 = "sess-drop"
        _write_session(self.grok, sid2, str(old2))
        preview2 = preview_workspace_migration(str(old2), str(new2), grok_root=self.grok)
        self.assertTrue(preview2["canCopy"])
        self.assertTrue(preview2["canDeleteOld"])
        migrate_workspace(
            str(old2),
            str(new2),
            copy_data=True,
            delete_old=True,
            grok_root=self.grok,
            backup_root=self.backup,
        )
        self.assertFalse(old2.exists())
        self.assertTrue((new2 / "keep.txt").is_file())

    def test_missing_old_folder_does_not_delete(self) -> None:
        old = self.base / "gone"
        new = self.base / "already_there"
        new.mkdir()
        sid = "sess-gone"
        _write_session(self.grok, sid, str(old))
        preview = preview_workspace_migration(str(old), str(new), grok_root=self.grok)
        self.assertFalse(preview["canDeleteOld"])
        self.assertFalse(preview["canCopy"])
        self.assertFalse(preview["canOverwrite"])
        result = migrate_workspace(
            str(old),
            str(new),
            delete_old=True,
            grok_root=self.grok,
            backup_root=self.backup,
        )
        self.assertFalse(result["deletedOld"])
        self.assertTrue(new.is_dir())
        self.assertTrue(Path(result["backupDir"]).is_dir())

    def test_creates_missing_target_when_old_is_gone(self) -> None:
        old = self.base / "gone_old"
        new = self.base / "brand_new" / "app"
        sid = "sess-create"
        _write_session(self.grok, sid, str(old))
        preview = preview_workspace_migration(str(old), str(new), grok_root=self.grok)
        self.assertEqual(preview["mode"], "retarget")
        self.assertTrue(preview["createTarget"])
        migrate_workspace(str(old), str(new), grok_root=self.grok, backup_root=self.backup)
        self.assertTrue(new.is_dir())
        meta = json.loads((self.grok / "sessions" / sid / "meta.json").read_text(encoding="utf-8"))
        self.assertEqual(Path(meta["workspacePaths"][0]), new)

    def test_overwrite_replaces_new_data_and_can_keep_old(self) -> None:
        old = self.base / "old_over"
        new = self.base / "new_over"
        old.mkdir()
        new.mkdir()
        (old / "from_old.txt").write_text("old", encoding="utf-8")
        (new / "from_new.txt").write_text("new", encoding="utf-8")
        sid = "sess-over"
        _write_session(self.grok, sid, str(old))
        migrate_workspace(
            str(old),
            str(new),
            overwrite_new=True,
            delete_old=False,
            grok_root=self.grok,
            backup_root=self.backup,
        )
        self.assertTrue((new / "from_old.txt").is_file())
        self.assertFalse((new / "from_new.txt").exists())
        self.assertTrue((old / "from_old.txt").is_file())
        self.assertFalse((new.parent / (new.name + ".__migrate_overwrite__")).exists())

    def test_skip_copy_still_allows_delete_old(self) -> None:
        old = self.base / "old_skip"
        new = self.base / "new_skip"
        old.mkdir()
        (old / "code.txt").write_text("code", encoding="utf-8")
        sid = "sess-skip"
        _write_session(self.grok, sid, str(old))
        preview = preview_workspace_migration(str(old), str(new), grok_root=self.grok)
        self.assertTrue(preview["canCopy"])
        self.assertTrue(preview["canDeleteOld"])
        migrate_workspace(
            str(old),
            str(new),
            copy_data=False,
            delete_old=True,
            grok_root=self.grok,
            backup_root=self.backup,
        )
        self.assertTrue(new.is_dir())
        self.assertFalse((new / "code.txt").exists())
        self.assertFalse(old.exists())

    def test_target_drive_letter_is_lowercased(self) -> None:
        old = self.base / "old_case"
        old.mkdir()
        sid = "sess-case"
        _write_session(self.grok, sid, str(old))
        target = str(self.base / "new_case")
        upper = target[0].upper() + target[1:]
        preview = preview_workspace_migration(str(old), upper, grok_root=self.grok)
        self.assertEqual(preview["newPath"][0], target[0].lower())
        self.assertTrue(preview["newSlug"].startswith(target[0].lower()))

    def test_restore_drops_stale_wal(self) -> None:
        session = self.grok / "sessions" / "sess-wal"
        session.mkdir(parents=True)
        (session / "meta.json").write_text("{}", encoding="utf-8")
        (session / "session.sqlite").write_bytes(b"new-db")
        (session / "session.sqlite-wal").write_bytes(b"stale-wal")
        backup = self.backup / "workspace_migrate_test" / "sessions" / "sess-wal"
        backup.mkdir(parents=True)
        (backup / "meta.json").write_text('{"ok":true}', encoding="utf-8")
        (backup / "session.sqlite").write_bytes(b"old-db")
        _restore_migration_backup(self.backup / "workspace_migrate_test", [session], self.grok)
        self.assertEqual((session / "session.sqlite").read_bytes(), b"old-db")
        self.assertFalse((session / "session.sqlite-wal").exists())
        self.assertEqual((session / "meta.json").read_text(encoding="utf-8"), '{"ok":true}')


if __name__ == "__main__":
    unittest.main()
