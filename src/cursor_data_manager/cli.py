"""Command-line interface for Cursor Data Manager."""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

from cursor_data_manager.db import (
    delete_conversations,
    edit_conversation,
    list_conversations,
    vacuum_db,
)
from cursor_data_manager.media import delete_media_files, list_project_images
from cursor_data_manager.paths import CursorPaths, get_cursor_paths, load_workspaces
from cursor_data_manager.safety import (
    EXIT_OK,
    EXIT_USER_CANCELLED,
    CursorRunningError,
    DiskSpaceError,
    SchemaMismatchError,
    assert_cursor_not_running,
    backup_state_db,
    format_bytes,
    run_doctor,
)
from cursor_data_manager.scan import scan_projects, scan_storage_overview
from cursor_data_manager.transfer import export_bundle, import_bundle


def _parse_date_ms(date_str: str | None) -> int | None:
    if not date_str:
        return None
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    return int(dt.timestamp() * 1000)


def _confirm(prompt: str, auto_yes: bool) -> bool:
    if auto_yes:
        return True
    ans = input(f"{prompt} [y/N]: ").strip().lower()
    return ans in ("y", "yes")


def _maybe_backup(paths: CursorPaths, backup_dir: str | None, no_backup: bool) -> Path | None:
    if no_backup:
        return None
    target = Path(backup_dir) if backup_dir else (Path.cwd() / "backups")
    print(f"正在备份 state.vscdb 到 {target} ...")
    dest = backup_state_db(paths.state_db, target)
    print(f"备份完成: {dest}")
    return dest


def cmd_doctor(args: argparse.Namespace, paths: CursorPaths) -> int:
    rep = run_doctor(paths.state_db)
    print("=== Cursor Data Manager 体检报告 ===")
    print(f"state.vscdb 路径 : {paths.state_db}")
    print(f"数据库存在       : {'是' if rep.state_db_exists else '否'}")
    print(f"数据库大小       : {format_bytes(rep.state_db_size)}")
    print(f"同盘可用空间     : {format_bytes(rep.free_space_bytes)}")
    print(f"够执行 VACUUM    : {'是' if rep.enough_for_vacuum else '否 (建议先清理或腾出空间)'}")
    print(f"Schema 检查      : {'通过' if rep.schema_ok else '失败 - ' + rep.schema_message}")
    print(
        f"Cursor 运行中    : {'是 (PIDs: ' + ', '.join(map(str, rep.cursor_pids[:8])) + ')' if rep.cursor_running else '否'}"
    )
    if not rep.schema_ok:
        return SchemaMismatchError.exit_code
    if rep.cursor_running:
        return CursorRunningError.exit_code
    return EXIT_OK


def cmd_scan(args: argparse.Namespace, paths: CursorPaths) -> int:
    overview = scan_storage_overview(paths)
    if args.json:
        print(json.dumps(overview, ensure_ascii=False, indent=2))
        return EXIT_OK
    s = overview["sizes"]
    c = overview["dbCounts"]
    print("=== Cursor 存储占用扫描 ===")
    print(f"state.vscdb       : {format_bytes(s['stateDb'])}")
    print(f"conversation-search: {format_bytes(s['searchDb'])}")
    print(f"%APPDATA%\\Cursor  : {format_bytes(s['roamingCursor'])}")
    print(f".cursor\\projects  : {format_bytes(s['projectsDir'])}")
    print(f"workspaceStorage  : {format_bytes(s['workspaceStorage'])}")
    print(f"History           : {format_bytes(s['historyDir'])}")
    if c:
        print(f"对话数 (composerHeaders): {c.get('composerHeaders', 0):,}")
        print(f"KV 行数 (cursorDiskKV)  : {c.get('cursorDiskKV', 0):,}")
    return EXIT_OK


def cmd_projects(args: argparse.Namespace, paths: CursorPaths) -> int:
    projects = scan_projects(paths)
    if args.json:
        print(json.dumps([p.to_dict() for p in projects], ensure_ascii=False, indent=2))
        return EXIT_OK
    print(f"{'WorkspaceId':<34} {'对话':>6} {'记录':>5} {'图片':>5} {'图片体积':>10}  项目名 / 路径")
    print("-" * 105)
    for p in projects:
        label = p.folder_path or p.display_name
        print(
            f"{p.workspace_id:<34} {p.conversation_count:>6} {p.transcript_count:>5} "
            f"{p.image_count:>5} {format_bytes(p.image_bytes):>10}  {label}"
        )
    print(f"\n共 {len(projects)} 个项目")
    return EXIT_OK


def cmd_list(args: argparse.Namespace, paths: CursorPaths) -> int:
    before_ms = _parse_date_ms(args.before)
    convs = list_conversations(
        paths.state_db,
        workspace_id=args.workspace,
        before_ms=before_ms,
        search=args.search,
        include_subagents=not args.no_subagents,
        limit=args.limit,
    )
    if args.json:
        print(json.dumps([c.to_dict() for c in convs], ensure_ascii=False, indent=2))
        return EXIT_OK
    print(f"{'ComposerId':<38} {'更新时间':<20} {'归档':<4} {'标题'}")
    print("-" * 95)
    for c in convs:
        d = c.to_dict()
        ts = d["lastUpdatedAtIso"] or d["createdAtIso"] or "-"
        arch = "是" if c.is_archived else "否"
        print(f"{c.composer_id:<38} {ts:<20} {arch:<4} {c.name[:50]}")
    print(f"\n共 {len(convs)} 条对话")
    return EXIT_OK


def cmd_images(args: argparse.Namespace, paths: CursorPaths) -> int:
    imgs = list_project_images(paths, workspace_id=args.workspace)
    if args.json:
        print(json.dumps([m.to_dict() for m in imgs], ensure_ascii=False, indent=2))
        return EXIT_OK
    total = sum(m.size_bytes for m in imgs)
    for m in imgs[: args.limit]:
        print(f"[{m.source:<16}] {format_bytes(m.size_bytes):>10}  {m.project_name}  {m.path.name}")
    print(f"\n共 {len(imgs)} 张图片，合计 {format_bytes(total)}")
    return EXIT_OK


def cmd_edit(args: argparse.Namespace, paths: CursorPaths) -> int:
    assert_cursor_not_running(allow_running=args.force)
    is_archived = True if args.archive else False if args.unarchive else None
    if args.name is None and is_archived is None and args.workspace is None:
        print("请至少指定一项修改：--name / --archive / --unarchive / --workspace")
        return 1
    _maybe_backup(paths, args.backup_dir, args.no_backup)
    ok = edit_conversation(
        paths.state_db,
        args.id,
        name=args.name,
        is_archived=is_archived,
        workspace_id=args.workspace,
    )
    if not ok:
        print(f"未找到对话: {args.id}")
        return 1
    print(f"已更新对话: {args.id}")
    return EXIT_OK


def cmd_export(args: argparse.Namespace, paths: CursorPaths) -> int:
    if not args.workspace and not args.id:
        print("请指定 --workspace <workspaceId> 或 --id <composerId>")
        return 1
    out = Path(args.output)
    res = export_bundle(
        paths,
        out,
        workspace_id=args.workspace,
        composer_ids=args.id,
        include_images=not args.no_images,
        include_transcripts=not args.no_transcripts,
        include_markdown=not args.no_markdown,
    )
    print(
        f"导出完成: {res['output']}\n"
        f"  对话: {res['conversations']}, KV: {res['kvRows']}, "
        f"Transcript文件: {res['transcriptFiles']}, 图片: {res['images']}"
    )
    return EXIT_OK


def cmd_import(args: argparse.Namespace, paths: CursorPaths) -> int:
    assert_cursor_not_running(allow_running=args.force)
    _maybe_backup(paths, args.backup_dir, args.no_backup)
    res = import_bundle(
        paths,
        Path(args.input),
        target_workspace_id=args.workspace,
        conflict=args.conflict,
        restore_images=not args.no_images,
        restore_transcripts=not args.no_transcripts,
    )
    print(
        f"导入完成:\n"
        f"  导入对话: {res['imported_headers']} (跳过: {res['skipped_headers']})\n"
        f"  导入KV  : {res['imported_kv']}\n"
        f"  恢复记录: {res['restored_transcripts']}, 恢复图片: {res['restored_images']}"
    )
    return EXIT_OK


def cmd_delete(args: argparse.Namespace, paths: CursorPaths) -> int:
    ids = list(args.id or [])
    before_ms = _parse_date_ms(args.before)
    if not ids and (args.workspace or before_ms is not None):
        convs = list_conversations(
            paths.state_db,
            workspace_id=args.workspace,
            before_ms=before_ms,
        )
        ids = [c.composer_id for c in convs]

    if not ids:
        print("没有匹配到需要删除的对话。")
        return EXIT_OK

    if args.dry_run:
        stat = delete_conversations(paths.state_db, ids, dry_run=True)
        print(f"[Dry-run] 将删除 {stat['headers']} 条对话、{stat['kv']} 行 KV。")
        if args.also_images and args.workspace:
            imgs = list_project_images(paths, workspace_id=args.workspace)
            print(f"[Dry-run] 将删除 {len(imgs)} 张项目图片 ({format_bytes(sum(i.size_bytes for i in imgs))})。")
        return EXIT_OK

    assert_cursor_not_running(allow_running=args.force)
    if not _confirm(f"确认删除 {len(ids)} 条对话及其关联数据？", args.yes):
        print("已取消。")
        return EXIT_USER_CANCELLED

    _maybe_backup(paths, args.backup_dir, args.no_backup)
    stat = delete_conversations(paths.state_db, ids, dry_run=False)
    print(f"已删除 {stat['headers']} 条对话、{stat['kv']} 行 KV。")

    if args.also_transcripts and args.workspace:
        ws = load_workspaces(paths).get(args.workspace)
        if ws and ws.project_dir:
            t_dir = ws.project_dir / "agent-transcripts"
            removed = 0
            for cid in ids:
                target = t_dir / cid
                if target.exists():
                    shutil.rmtree(target, ignore_errors=True)
                    removed += 1
            print(f"已删除 {removed} 个 transcript 目录。")

    if args.also_images and args.workspace:
        imgs = list_project_images(paths, workspace_id=args.workspace)
        res = delete_media_files([m.path for m in imgs], dry_run=False)
        print(f"已删除 {res['deleted_files']} 张图片，释放 {format_bytes(res['freed_bytes'])}。")

    print("提示：如需真正缩小 state.vscdb 文件体积，请运行 `cursor-data-manager vacuum`。")
    return EXIT_OK


def cmd_delete_images(args: argparse.Namespace, paths: CursorPaths) -> int:
    imgs = list_project_images(paths, workspace_id=args.workspace)
    if not imgs:
        print("没有匹配到图片。")
        return EXIT_OK
    total = sum(m.size_bytes for m in imgs)
    if args.dry_run:
        print(f"[Dry-run] 将删除 {len(imgs)} 张图片，释放 {format_bytes(total)}。")
        return EXIT_OK
    if not _confirm(f"确认删除 {len(imgs)} 张图片 ({format_bytes(total)})？", args.yes):
        print("已取消。")
        return EXIT_USER_CANCELLED
    res = delete_media_files([m.path for m in imgs], dry_run=False)
    print(f"已删除 {res['deleted_files']} 张图片，释放 {format_bytes(res['freed_bytes'])}。")
    return EXIT_OK


def cmd_vacuum(args: argparse.Namespace, paths: CursorPaths) -> int:
    assert_cursor_not_running(allow_running=args.force)
    if not _confirm("VACUUM 会重写整个 state.vscdb 且不可安全中断，确认继续？", args.yes):
        print("已取消。")
        return EXIT_USER_CANCELLED
    _maybe_backup(paths, args.backup_dir, args.no_backup)
    print("正在执行 VACUUM，请勿关闭窗口...")
    res = vacuum_db(paths.state_db)
    print(
        f"VACUUM 完成：\n"
        f"  压缩前: {format_bytes(res['before_bytes'])}\n"
        f"  压缩后: {format_bytes(res['after_bytes'])}\n"
        f"  已回收: {format_bytes(res['reclaimed_bytes'])}"
    )
    return EXIT_OK


def _show_fatal_error(message: str) -> None:
    """无控制台（pythonw）时写日志并弹出错误框。"""
    log_dir = Path(__file__).resolve().parents[2] / "logs"
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        with open(log_dir / "error.log", "a", encoding="utf-8") as fp:
            fp.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}\n")
    except OSError:
        pass
    if sys.platform == "win32":
        try:
            import ctypes

            ctypes.windll.user32.MessageBoxW(0, message, "Cursor Data Manager", 0x10)
        except Exception:
            pass


def cmd_ui(args: argparse.Namespace, paths: CursorPaths) -> int:
    from cursor_data_manager.web_ui import run_browser, run_desktop

    try:
        if args.browser:
            run_browser(paths)
        else:
            run_desktop(paths)
    except Exception as exc:
        _show_fatal_error(f"启动失败：{type(exc).__name__}: {exc}")
        return 1
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cursor-data-manager",
        description="按项目管理 Cursor 聊天数据、图片资源（扫描/导出/导入/编辑/删除/VACUUM）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", help="检查路径、Cursor进程、磁盘空间与数据库结构")

    p_scan = sub.add_parser("scan", help="扫描 Cursor 各路径占用")
    p_scan.add_argument("--json", action="store_true", help="输出 JSON")

    p_proj = sub.add_parser("projects", help="按项目汇总对话、Transcript 与图片")
    p_proj.add_argument("--json", action="store_true", help="输出 JSON")

    p_list = sub.add_parser("list", help="列出对话")
    p_list.add_argument("--workspace", help="按 workspaceId 过滤")
    p_list.add_argument("--before", help="筛选早于指定日期 (YYYY-MM-DD)")
    p_list.add_argument("--search", help="按标题或 ID 搜索")
    p_list.add_argument("--no-subagents", action="store_true", help="排除 subagent 对话")
    p_list.add_argument("--limit", type=int, default=50, help="最多显示条数")
    p_list.add_argument("--json", action="store_true", help="输出 JSON")

    p_img = sub.add_parser("images", help="列出项目图片资源")
    p_img.add_argument("--workspace", help="按 workspaceId 过滤")
    p_img.add_argument("--limit", type=int, default=100, help="最多显示条数")
    p_img.add_argument("--json", action="store_true", help="输出 JSON")

    p_edit = sub.add_parser("edit", help="编辑对话标题、归档状态或所属项目")
    p_edit.add_argument("--id", required=True, help="composerId")
    p_edit.add_argument("--name", help="新标题")
    p_edit.add_argument("--archive", action="store_true", help="设为归档")
    p_edit.add_argument("--unarchive", action="store_true", help="取消归档")
    p_edit.add_argument("--workspace", help="迁移到新的 workspaceId")
    p_edit.add_argument("--backup-dir", help="备份目录")
    p_edit.add_argument("--no-backup", action="store_true", help="跳过备份")
    p_edit.add_argument("--force", action="store_true", help="忽略 Cursor 运行检测（危险）")

    p_exp = sub.add_parser("export", help="按项目或对话导出 ZIP 数据包")
    p_exp.add_argument("--workspace", help="按 workspaceId 导出整个项目")
    p_exp.add_argument("--id", action="append", help="指定 composerId（可多次传入）")
    p_exp.add_argument("--output", "-o", required=True, help="输出 ZIP 路径")
    p_exp.add_argument("--no-images", action="store_true", help="不包含图片")
    p_exp.add_argument("--no-transcripts", action="store_true", help="不包含 agent-transcripts")
    p_exp.add_argument("--no-markdown", action="store_true", help="不生成可读 Markdown")

    p_imp = sub.add_parser("import", help="从 ZIP 数据包导入对话与图片")
    p_imp.add_argument("--input", "-i", required=True, help="输入 ZIP 路径")
    p_imp.add_argument("--workspace", help="导入到指定 workspaceId（留空则保持原项目）")
    p_imp.add_argument("--conflict", choices=["skip", "overwrite"], default="skip", help="ID 冲突策略")
    p_imp.add_argument("--no-images", action="store_true", help="不恢复图片")
    p_imp.add_argument("--no-transcripts", action="store_true", help="不恢复 transcript")
    p_imp.add_argument("--backup-dir", help="备份目录")
    p_imp.add_argument("--no-backup", action="store_true", help="跳过备份")
    p_imp.add_argument("--force", action="store_true", help="忽略 Cursor 运行检测（危险）")

    p_del = sub.add_parser("delete", help="删除对话及关联 KV/图片/Transcript")
    p_del.add_argument("--id", action="append", help="指定 composerId（可多次传入）")
    p_del.add_argument("--workspace", help="按 workspaceId 批量删除")
    p_del.add_argument("--before", help="删除早于指定日期 (YYYY-MM-DD)")
    p_del.add_argument("--also-images", action="store_true", help="同时删除该项目图片")
    p_del.add_argument("--also-transcripts", action="store_true", help="同时删除关联 transcript")
    p_del.add_argument("--dry-run", action="store_true", help="仅预览，不修改数据")
    p_del.add_argument("--yes", "-y", action="store_true", help="跳过确认")
    p_del.add_argument("--backup-dir", help="备份目录")
    p_del.add_argument("--no-backup", action="store_true", help="跳过备份")
    p_del.add_argument("--force", action="store_true", help="忽略 Cursor 运行检测（危险）")

    p_dimg = sub.add_parser("delete-images", help="按项目删除聊天图片")
    p_dimg.add_argument("--workspace", required=True, help="项目 workspaceId")
    p_dimg.add_argument("--dry-run", action="store_true", help="仅预览")
    p_dimg.add_argument("--yes", "-y", action="store_true", help="跳过确认")

    p_vac = sub.add_parser("vacuum", help="执行 SQLite VACUUM 回收磁盘空间")
    p_vac.add_argument("--yes", "-y", action="store_true", help="跳过确认")
    p_vac.add_argument("--backup-dir", help="备份目录")
    p_vac.add_argument("--no-backup", action="store_true", help="跳过备份")
    p_vac.add_argument("--force", action="store_true", help="忽略 Cursor 运行检测（危险）")

    p_ui = sub.add_parser("ui", help="启动桌面窗口版管理界面")
    p_ui.add_argument("--browser", action="store_true", help="改用默认浏览器打开（调试用）")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    paths = get_cursor_paths()

    handlers = {
        "doctor": cmd_doctor,
        "scan": cmd_scan,
        "projects": cmd_projects,
        "list": cmd_list,
        "images": cmd_images,
        "edit": cmd_edit,
        "export": cmd_export,
        "import": cmd_import,
        "delete": cmd_delete,
        "delete-images": cmd_delete_images,
        "vacuum": cmd_vacuum,
        "ui": cmd_ui,
    }
    try:
        return handlers[args.command](args, paths)
    except (CursorRunningError, DiskSpaceError, SchemaMismatchError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        return exc.exit_code
    except KeyboardInterrupt:
        print("\n已中断。", file=sys.stderr)
        return EXIT_USER_CANCELLED
