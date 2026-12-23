"""本地桌面窗口管理界面（IDEA 风格欢迎页 + 分方向清理，基于 pywebview / 标准库 HTTP）。"""

from __future__ import annotations

import json
import mimetypes
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from cursor_data_manager.cleanup import build_cleanup_categories, clean_categories
from cursor_data_manager.db import (
    composers_with_content,
    delete_conversations,
    edit_conversation,
    last_updated_by_workspace,
    list_conversations,
    vacuum_db,
)
from cursor_data_manager.full_backup import (
    collect_backup_items,
    create_full_backup,
    list_db_backups,
    list_export_backups,
    list_full_backups,
    migrate_backups,
    restore_db_backup,
    restore_full_backup,
)
from cursor_data_manager.media import delete_media_files, list_project_images
from cursor_data_manager.paths import CursorPaths, load_workspaces
from cursor_data_manager.safety import (
    CursorRunningError,
    DiskSpaceError,
    SchemaMismatchError,
    assert_cursor_not_running,
    backup_state_db,
    check_disk_space,
    detect_cursor_processes,
    format_bytes,
    run_doctor,
)
from cursor_data_manager.scan import dir_size_bytes, scan_projects
from cursor_data_manager.usage import (
    analyze_state_db,
    clean_checkpoints,
    clean_orphans,
    load_analysis,
    save_analysis,
)
from cursor_data_manager.grok_migrate import (
    assert_grok_store_idle,
    list_grok_workspaces,
    migrate_workspace,
    preview_workspace_migration,
)
from cursor_data_manager.transfer import export_bundle, import_bundle, read_bundle_manifest


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BACKUP_DIR = PROJECT_ROOT / "backups"
DEFAULT_EXPORT_DIR = PROJECT_ROOT / "exports"
SETTINGS_FILE = PROJECT_ROOT / "logs" / "settings.json"


def get_backup_dir() -> Path:
    """读取用户自定义的备份目录；未设置时回退到默认 backups 目录。"""
    if SETTINGS_FILE.is_file():
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            raw = str(data.get("backupDir") or "").strip()
            if raw:
                return Path(raw)
        except (OSError, ValueError):
            pass
    return DEFAULT_BACKUP_DIR


def set_backup_dir(raw_path: str) -> Path:
    p = Path(raw_path.strip())
    if not str(p) or not p.is_absolute():
        raise ValueError("请输入有效的绝对目录路径（例如 E:\\CursorBackups）")
    p.mkdir(parents=True, exist_ok=True)
    SETTINGS_FILE.parent.mkdir(parents=True, exist_ok=True)
    data = {}
    if SETTINGS_FILE.is_file():
        try:
            data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = {}
    data["backupDir"] = str(p)
    SETTINGS_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def _export_zip_name(paths: CursorPaths, ws: str | None, composer_ids: list[str] | None, ts: str = "") -> str:
    """按项目名生成可读的导出文件名，自动过滤 Windows 非法字符。"""
    base = "all"
    if ws:
        ws_info = load_workspaces(paths).get(ws)
        base = (ws_info.display_name if ws_info else ws) or ws
    safe = "".join("_" if ch in '<>:"/\\|?*' or ord(ch) < 32 else ch for ch in base).strip(" .")
    safe = (safe or "project")[:60]
    parts = [safe]
    if composer_ids:
        parts.append(f"{len(composer_ids)}chats")
    if ts:
        parts.append(ts)
    return "export_" + "-".join(parts) + ".zip"


HTML_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Cursor Data Manager</title>
<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 64 64'%3E%3Crect width='64' height='64' rx='14' fill='%230284c7'/%3E%3Cpath d='M16 22a4 4 0 0 1 4-4h10l4 4h10a4 4 0 0 1 4 4v18a4 4 0 0 1-4 4H20a4 4 0 0 1-4-4V22z' fill='%23fff' fill-opacity='.95'/%3E%3Crect x='23' y='31' width='18' height='3.5' rx='1.75' fill='%230284c7'/%3E%3Crect x='23' y='38' width='12' height='3.5' rx='1.75' fill='%230284c7'/%3E%3C/svg%3E" />
<style>
  :root {
    --bg:#ffffff; --panel:#f8fafc; --panel2:#f1f5f9; --border:#e2e8f0;
    --text:#0f172a; --muted:#64748b; --accent:#0284c7; --accent-soft:#e0f2fe;
    --ok-bg:#dcfce7; --ok-fg:#166534; --warn-bg:#fee2e2; --warn-fg:#991b1b;
    --amber-bg:#fef3c7; --amber-fg:#92400e;
  }
  * { box-sizing:border-box; }
  ::-webkit-scrollbar { width:6px; height:6px; }
  ::-webkit-scrollbar-track { background:transparent; }
  ::-webkit-scrollbar-thumb { background:rgba(100,116,139,.28); border-radius:999px; }
  ::-webkit-scrollbar-thumb:hover { background:rgba(100,116,139,.5); }
  ::-webkit-scrollbar-corner { background:transparent; }
  body { margin:0; font-family:"Microsoft YaHei",system-ui,sans-serif; background:var(--bg); color:var(--text); font-size:14px; border:1px solid var(--border); height:100vh; overflow:hidden; display:flex; flex-direction:column; }

  /* IDEA 风格 46px 自定义标题栏 */
  header.titlebar { display:flex; align-items:center; height:46px; padding:0 0 0 12px; background:var(--panel); border-bottom:1px solid var(--border); user-select:none; gap:10px; flex-shrink:0; }
  header.titlebar h1 { margin:0; font-size:15px; font-weight:700; white-space:nowrap; }
  .titlebar h1 { cursor:pointer; }
  .titlebar h1:hover { color:var(--accent); }
  .drag-spacer { flex:1; height:100%; min-width:20px; }
  .hdr-right { display:flex; gap:4px; align-items:center; }
  .hdr-right button { padding:5px 10px; font-size:12px; white-space:nowrap; background:transparent; border:none; border-radius:6px; color:var(--text); }
  .hdr-right button:hover { background:#e2e8f0; border:none; }
  .win-controls { display:none; height:100%; align-items:stretch; margin-left:4px; }
  .win-controls.show { display:flex; }
  .win-btn { width:46px; height:100%; border:none; border-radius:0; background:transparent; color:var(--text); display:flex; align-items:center; justify-content:center; padding:0; }
  .win-btn svg { width:12px; height:12px; stroke:currentColor; stroke-width:1.4; fill:none; shape-rendering:crispEdges; }
  .win-btn:hover { background:#e2e8f0; border:none; }
  .win-btn.close:hover { background:#ef4444; color:#fff; }

  /* 通用控件 */
  .badge { padding:3px 9px; border-radius:999px; font-size:12px; font-weight:600; white-space:nowrap; }
  .badge.ok { background:var(--ok-bg); color:var(--ok-fg); }
  .badge.warn { background:var(--warn-bg); color:var(--warn-fg); }
  .badge.amber { background:var(--amber-bg); color:var(--amber-fg); }
  .badge.neutral { background:var(--panel2); color:var(--muted); }
  .muted { color:var(--muted); font-size:12px; }
  button, .btn { background:#fff; color:var(--text); border:1px solid var(--border); height:32px; padding:0 12px; border-radius:7px; cursor:pointer; font-size:13px; text-decoration:none; display:inline-flex; align-items:center; justify-content:center; gap:5px; line-height:1; transition:background .12s,border-color .12s; }
  button:hover, .btn:hover { border-color:var(--accent); background:#f8fafc; }
  button.primary { background:var(--accent); border-color:var(--accent); color:#fff; }
  button.primary:hover { background:#0369a1; border-color:#0369a1; }
  button.danger { background:#fff; border-color:#fecaca; color:#dc2626; }
  button.danger:hover { background:#dc2626; border-color:#dc2626; color:#fff; }
  button:disabled { opacity:.45; cursor:not-allowed; }
  input[type=text], input[type=search], select { background:#fff; color:var(--text); border:1px solid var(--border); height:32px; padding:0 10px; border-radius:7px; font-size:13px; line-height:1; outline:none; }
  input[type=text]:focus, input[type=search]:focus, select:focus, select:hover { border-color:var(--accent); }
  select { cursor:pointer; appearance:none; -webkit-appearance:none; padding-right:28px; background:#fff url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='12' height='12' viewBox='0 0 12 12'%3E%3Cpath fill='none' stroke='%2364748b' stroke-width='1.5' stroke-linecap='round' stroke-linejoin='round' d='M3 4.5l3 3 3-3'/%3E%3C/svg%3E") no-repeat right 10px center; }

  /* 页面视图切换 */
  .view { display:none; flex:1; overflow:hidden; }
  .view.active { display:flex; flex-direction:column; }

  /* 1. 欢迎 / 方向选择页（IDEA Welcome 风格） */
  .welcome-wrap { max-width:1040px; width:100%; margin:0 auto; padding:28px 28px 36px; overflow-y:auto; flex:1; }
  .hero { display:flex; align-items:flex-end; justify-content:space-between; gap:16px; flex-wrap:wrap; margin-bottom:18px; }
  .hero h2 { margin:0 0 6px; font-size:22px; font-weight:700; }
  .stats-row { display:grid; grid-template-columns:repeat(4,1fr); gap:12px; margin-bottom:16px; }
  .stat-box { background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:14px 16px; }
  .stat-val { font-size:20px; font-weight:700; margin-top:4px; }
  .bar-wrap { background:var(--panel); border:1px solid var(--border); border-radius:10px; padding:14px 16px; margin-bottom:22px; }
  .bar-track { height:12px; border-radius:999px; background:var(--panel2); overflow:hidden; display:flex; margin:8px 0 10px; }
  .bar-legend { display:flex; flex-wrap:wrap; gap:16px; font-size:12px; color:var(--muted); }
  .dot { display:inline-block; width:9px; height:9px; border-radius:50%; margin-right:5px; vertical-align:middle; }

  .dir-grid { display:grid; grid-template-columns:repeat(3,1fr); gap:16px; }
  .dir-card { background:#fff; border:1px solid var(--border); border-radius:12px; padding:20px; cursor:pointer; display:flex; flex-direction:column; justify-content:space-between; box-shadow:0 1px 3px rgba(15,23,42,.04); transition:border-color .15s,transform .15s,box-shadow .15s; }
  .dir-card:hover { border-color:var(--accent); transform:translateY(-2px); box-shadow:0 6px 18px rgba(2,132,199,.08); }
  .dir-card h3 { margin:0 0 8px; font-size:16px; }
  .dir-card p { margin:0 0 16px; font-size:13px; color:var(--muted); line-height:1.55; }
  .dir-foot { display:flex; align-items:center; justify-content:space-between; border-top:1px solid var(--border); padding-top:12px; }
  .dir-size { font-size:16px; font-weight:700; color:var(--accent); }

  /* 2. 项目与聊天管理页 */
  .subbar { display:none; }
  .statusbar { display:flex; align-items:center; justify-content:space-between; gap:12px; height:32px; padding:0 16px; background:var(--panel); border-top:1px solid var(--border); flex-shrink:0; font-size:12px; color:var(--muted); }
  .chk-label { display:inline-flex; align-items:center; gap:5px; cursor:pointer; user-select:none; line-height:1; }
  .chk-label input[type=checkbox] { margin:0; width:14px; height:14px; accent-color:var(--accent); }
  .proj-only { display:none; }
  .proj-only.show { display:inline-flex; }
  .layout { display:grid; grid-template-columns:260px 1fr; flex:1; overflow:hidden; }
  aside { border-right:1px solid var(--border); display:flex; flex-direction:column; overflow:hidden; background:var(--panel); }
  .aside-search { padding:10px; border-bottom:1px solid var(--border); flex-shrink:0; }
  #projectList { flex:1; overflow-y:auto; padding:6px; }
  .list-loading { display:flex; align-items:center; justify-content:center; height:200px; color:var(--muted); font-size:13px; }
  main { overflow-y:auto; padding:14px 18px; }
  .proj { padding:9px 10px; border-radius:8px; margin-bottom:2px; cursor:pointer; background:transparent; transition:background .12s; }
  .proj:hover { background:#e2e8f0; }
  .proj.active { background:var(--accent-soft); }
  .proj-name { font-weight:600; font-size:13px; color:var(--text); white-space:nowrap; overflow:hidden; text-overflow:ellipsis; margin-bottom:3px; }
  .proj-meta { font-size:12px; color:var(--muted); line-height:1.5; }
  .proj-bottom { display:flex; justify-content:space-between; align-items:baseline; gap:8px; font-size:12px; color:var(--muted); line-height:1.5; }
  .proj-time { font-size:11px; color:var(--muted); flex-shrink:0; font-variant-numeric:tabular-nums; }
  .tabs-bar { display:flex; align-items:flex-end; justify-content:space-between; gap:10px; border-bottom:1px solid var(--border); margin-top:10px; min-height:42px; }
  .tabs-left { display:flex; gap:2px; flex-shrink:0; }
  .tabs-right { display:flex; gap:8px; padding-bottom:6px; align-items:center; min-height:38px; }
  .tabs-right.hidden { visibility:hidden; pointer-events:none; }
  .tab-btn { height:36px; padding:0 16px; border:1px solid transparent; border-bottom:none; border-radius:8px 8px 0 0; background:transparent; color:var(--muted); font-weight:500; margin-bottom:-1px; }
  .tab-btn:hover { color:var(--text); background:#f8fafc; border-color:transparent; }
  .tab-btn.active { background:#fff; color:var(--accent); font-weight:600; border-color:var(--border); border-bottom:1px solid #fff; }
  .tab-panel { background:#fff; border:none; padding:10px 0 0; }
  .nowrap { white-space:nowrap; }
  .diff-add { color:#16a34a; font-weight:600; }
  .diff-del { color:#dc2626; font-weight:600; }
  .ctx-menu { position:fixed; display:none; min-width:170px; background:#fff; border:1px solid var(--border); border-radius:8px; box-shadow:0 8px 24px rgba(15,23,42,.15); padding:5px; z-index:50; }
  .ctx-item { width:100%; height:30px; padding:0 10px; border:none; border-radius:5px; background:transparent; color:var(--text); justify-content:flex-start; font-size:13px; }
  .ctx-item:hover:not(:disabled) { background:var(--panel2); border:none; }
  .ctx-item.danger { color:#dc2626; }
  .ctx-item.danger:hover:not(:disabled) { background:#fee2e2; color:#b91c1c; }
  .ctx-sep { height:1px; background:var(--border); margin:4px 0; }
  table { width:100%; border-collapse:collapse; font-size:13px; background:#fff; }
  th, td { text-align:left; padding:10px 14px; border-bottom:1px solid var(--border); vertical-align:middle; }
  tbody td { height:44px; }
  th { color:var(--muted); font-weight:600; background:var(--panel); }
  tbody tr:hover { background:#f8fafc; }
  .grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(190px,1fr)); gap:12px; }
  .card { background:#fff; border:1px solid var(--border); border-radius:8px; padding:8px; }
  .card img { width:100%; height:130px; object-fit:cover; border-radius:4px; background:var(--panel2); }
  .fname { font-size:12px; margin-top:6px; word-break:break-all; }

  /* 3 & 4. 缓存清理 / 深度概览页 */
  .page-scroll { flex:1; overflow-y:auto; padding:18px 24px; max-width:1040px; width:100%; margin:0 auto; }
  .bk-head { display:flex; justify-content:space-between; align-items:flex-end; gap:12px; margin-bottom:14px; flex-wrap:wrap; }
  .bk-head h2 { margin:0 0 4px; font-size:18px; }
  .bk-card { background:#fff; border:1px solid var(--border); border-radius:10px; padding:14px 16px; margin-bottom:14px; }
  .bk-card-head { display:flex; justify-content:space-between; align-items:center; gap:8px; }
  .bk-card-title { font-size:14px; font-weight:600; color:var(--text); }
  .bk-count { display:inline-block; min-width:20px; padding:0 7px; margin-left:6px; border-radius:999px; background:var(--panel2); color:var(--muted); font-size:12px; font-weight:500; text-align:center; line-height:20px; vertical-align:1px; }
  .bk-desc { font-size:12px; color:var(--muted); margin:2px 0 10px; }
  .bk-row { display:flex; justify-content:space-between; align-items:center; gap:12px; padding:10px 0; border-top:1px solid var(--border); }
  .bk-row-main { min-width:0; flex:1; }
  .bk-row-name { font-size:13px; font-weight:500; color:var(--text); word-break:break-all; }
  .bk-row-sub { font-size:12px; color:var(--muted); margin-top:2px; }
  .bk-row-actions { display:flex; gap:4px; flex-shrink:0; }
  .bk-row-actions button { display:inline-flex; align-items:center; justify-content:center; height:28px; padding:0 10px; line-height:1; border-radius:6px; background:transparent; border:none; color:var(--muted); font-weight:500; box-shadow:none; }
  .bk-row-actions button:hover:not(:disabled) { background:var(--panel2); color:var(--text); }
  .bk-row-actions button.primary { background:transparent; color:var(--accent); }
  .bk-row-actions button.primary:hover:not(:disabled) { background:#eff6ff; color:#0369a1; }
  .bk-row-actions button.danger { background:transparent; color:#dc2626; }
  .bk-row-actions button.danger:hover:not(:disabled) { background:#fef2f2; color:#b91c1c; }
  .bk-row-actions button:disabled { opacity:.45; background:transparent; }
  .bk-tag { display:inline-block; margin-left:6px; padding:0 6px; border-radius:4px; background:#fef3c7; color:#92400e; font-size:11px; font-weight:500; line-height:18px; vertical-align:1px; }
  .bk-empty { padding:16px 0 6px; border-top:1px solid var(--border); color:var(--muted); font-size:12px; text-align:center; }
  .bk-dir { display:flex; align-items:center; gap:12px; }
  .bk-dir-path { font-family:Consolas,monospace; font-size:14px; font-weight:600; color:var(--text); word-break:break-all; }
  .bk-space { display:flex; gap:20px; flex-wrap:wrap; margin-top:10px; padding-top:10px; border-top:1px dashed var(--border); font-size:12px; color:var(--muted); }
  .bk-space b { color:var(--text); }
  .cat-list { display:flex; flex-direction:column; gap:10px; }
  .cat-item { display:flex; align-items:center; justify-content:space-between; gap:14px; padding:14px 16px; background:#fff; border:1px solid var(--border); border-radius:10px; }
  .cat-left { display:flex; align-items:flex-start; gap:12px; flex:1; }
  .cat-title { font-weight:600; margin-bottom:4px; display:flex; align-items:center; gap:8px; flex-wrap:wrap; }
  .cat-right { display:flex; align-items:center; gap:12px; flex-shrink:0; }
  .cat-size { font-weight:700; min-width:86px; text-align:right; }

  .warnbox { background:var(--warn-bg); color:var(--warn-fg); padding:8px 12px; border-radius:7px; margin-bottom:12px; display:none; font-size:13px; }
  .toast { position:fixed; right:20px; bottom:20px; background:#0284c7; color:#fff; padding:10px 14px; border-radius:8px; display:none; max-width:440px; z-index:20; box-shadow:0 4px 14px rgba(0,0,0,.15); }
  .modal-mask { position:fixed; inset:0; background:rgba(15,23,42,.35); display:none; align-items:center; justify-content:center; z-index:30; }
  .modal { background:#fff; width:480px; max-width:92vw; border-radius:12px; box-shadow:0 12px 36px rgba(15,23,42,.2); overflow:hidden; }
  .modal-head { display:flex; align-items:center; justify-content:space-between; padding:14px 18px; border-bottom:1px solid var(--border); font-weight:700; font-size:15px; }
  .modal-body { padding:16px 18px; display:flex; flex-direction:column; gap:14px; }
  .modal-body .field { display:flex; flex-direction:column; gap:6px; font-size:13px; }
  .modal-body select, .modal-body input[type=file] { font-size:13px; padding:6px 8px; border:1px solid var(--border); border-radius:7px; background:#fff; }
  .modal-foot { display:flex; justify-content:flex-end; gap:8px; padding:12px 18px; border-top:1px solid var(--border); background:var(--panel); }
  .info-box { background:var(--panel2); border:1px solid var(--border); border-radius:8px; padding:10px 12px; font-size:12px; color:var(--muted); line-height:1.7; overflow-wrap:anywhere; }
  .usage-panel { margin:18px 0 16px; }
  .usage-head { display:flex; justify-content:space-between; align-items:center; gap:12px; }
  .busy-mask { position:fixed; inset:0; background:rgba(15,23,42,.42); display:none; align-items:center; justify-content:center; z-index:60; }
  .busy-box { background:#fff; border-radius:12px; padding:22px 26px; width:480px; max-width:92vw; box-shadow:0 16px 40px rgba(15,23,42,.24); font-size:13px; line-height:1.6; display:flex; flex-direction:column; gap:12px; }
  .busy-head { display:flex; align-items:flex-start; gap:12px; }
  .busy-head-text { flex:1; min-width:0; }
  .busy-title { font-size:15px; font-weight:600; color:var(--text); }
  .busy-stage { font-size:12px; color:var(--muted); margin-top:2px; }
  .busy-elapsed { flex-shrink:0; white-space:nowrap; font-size:12px; color:var(--muted); font-variant-numeric:tabular-nums; padding-top:2px; }
  .busy-bar { width:100%; height:8px; background:#e2e8f0; border-radius:999px; overflow:hidden; position:relative; }
  .busy-bar-fill { height:100%; width:0%; background:var(--accent); border-radius:999px; transition:width .25s ease; }
  .busy-bar.indeterminate .busy-bar-fill { width:38%; position:absolute; animation:busySlide 1.2s ease-in-out infinite; }
  @keyframes busySlide { 0% { left:-40%; } 100% { left:100%; } }
  .busy-meta { font-size:12px; color:var(--muted); line-height:1.5; word-break:break-all; }
  .busy-warn { background:#fffbeb; border:1px solid #fde68a; color:#92400e; border-radius:8px; padding:8px 10px; font-size:12px; line-height:1.5; }
  .spinner { width:22px; height:22px; flex-shrink:0; border:3px solid var(--border); border-top-color:var(--accent); border-radius:50%; animation:spin .8s linear infinite; }
  @keyframes spin { to { transform:rotate(360deg); } }
</style>
</head>
<body>
<header class="titlebar">
  <h1 onclick="goBack()" title="返回上一页">Cursor Data Manager</h1>
  <span id="statusBadge" class="badge neutral">检测中...</span>
  <div class="drag-spacer pywebview-drag-region" ondblclick="winToggleMax()"></div>
  <div class="hdr-right">
    <button class="proj-only" id="btnCleanEmpty" onclick="deleteEmptyProjects()" title="一键清理所有仅有无标题记录、且无图片和 Transcript 的空项目">清理空项目</button>
    <button class="proj-only" id="btnTopImport" onclick="openImport()">导入 ZIP</button>
    <button class="proj-only" id="btnTopVacuum" onclick="doVacuum()" title="重建 state.vscdb 以真正回收删除对话后释放的磁盘空间">VACUUM 压缩</button>
    <button onclick="openFullBackup()">备份管理</button>
    <button onclick="openFolder('global_storage')">数据目录</button>
  </div>
  <div class="win-controls" id="winControls">
    <button class="win-btn" title="最小化" onclick="winMinimize()">
      <svg viewBox="0 0 12 12"><line x1="1" y1="6" x2="11" y2="6"/></svg>
    </button>
    <button class="win-btn" id="btnWinMax" title="最大化" onclick="winToggleMax()">
      <svg viewBox="0 0 12 12"><rect x="1.5" y="1.5" width="9" height="9" rx="1"/></svg>
    </button>
    <button class="win-btn close" title="关闭" onclick="winClose()">
      <svg viewBox="0 0 12 12"><line x1="2" y1="2" x2="10" y2="10"/><line x1="10" y1="2" x2="2" y2="10"/></svg>
    </button>
  </div>
</header>

<!-- 视图 1：欢迎 / 清理方向选择页 -->
<section class="view active" id="view-welcome">
  <div class="welcome-wrap">
    <div id="warnBoxHome" class="warnbox">检测到 Cursor 正在运行：当前仅支持只读扫描与导出。执行删除、清理、导入或 VACUUM 前请先完全退出 Cursor。</div>
    <div class="hero">
      <div>
        <h2 style="margin:0 0 4px;font-size:17px;font-weight:700;">Cursor 数据概览</h2>
        <div class="muted" id="homeScanMeta">正在扫描 Cursor 各目录与文件占用...</div>
      </div>
      <button onclick="loadHome(true)">重新扫描</button>
    </div>

    <div class="stats-row">
      <div class="stat-box"><div class="muted">已扫描总占用</div><div class="stat-val" id="statTotal">扫描中...</div></div>
      <div class="stat-box"><div class="muted">聊天主库 (state.vscdb)</div><div class="stat-val" id="statDb">-</div></div>
      <div class="stat-box"><div class="muted">可安全清理缓存/日志</div><div class="stat-val" id="statCache" style="color:#0284c7">-</div></div>
      <div class="stat-box"><div class="muted">同盘可用空间</div><div class="stat-val" id="statFree">-</div></div>
    </div>

    <div class="bar-wrap">
      <div style="display:flex;justify-content:space-between;align-items:center;">
        <span style="font-weight:600;font-size:13px;">空间占比分布</span>
        <span class="muted" id="barHint">正在统计各目录大小...</span>
      </div>
      <div class="bar-track" id="barTrack"></div>
      <div class="bar-legend" id="barLegend"></div>
    </div>

    <div class="usage-panel">
      <div class="usage-head">
        <div>
          <h3 style="margin:0 0 4px;font-size:17px;font-weight:700;">state.vscdb 内部占比</h3>
          <div class="muted" id="homeUsageMeta">尚未分析 · 只读全库扫描（约 6 分钟），结果为缓存</div>
        </div>
        <button id="btnUsageStart" onclick="startUsageAnalysis()">开始分析</button>
      </div>
      <div id="usageProgress" class="info-box" style="display:none;margin:10px 0;"></div>
      <div id="usageSummary" style="margin-top:10px;"></div>
    </div>

    <div class="dir-grid">
      <div class="dir-card" onclick="goView('projects')">
        <div>
          <h3>项目与聊天管理</h3>
          <p>按项目查看对话记录、Agent Transcript 与聊天图片；支持重命名、归档、导出/导入 ZIP、删除及 VACUUM 压缩。</p>
        </div>
        <div class="dir-foot">
          <span class="dir-size" id="cardProjSize">-</span>
          <span class="muted">进入管理</span>
        </div>
      </div>

      <div class="dir-card" onclick="goView('cache')">
        <div>
          <h3>缓存与日志清理</h3>
          <p>清理 V8 代码缓存、Electron/GPU 缓存、运行日志、崩溃报告、%TEMP% 残留及可重建索引（支持先预览再清理）。</p>
        </div>
        <div class="dir-foot">
          <span class="dir-size" id="cardCacheSize">-</span>
          <span class="muted">进入清理</span>
        </div>
      </div>

      <div class="dir-card" onclick="goView('inspect')">
        <div>
          <h3>深度占用概览（手动排查）</h3>
          <p>查看 snapshots（快照）、内置浏览器 Partitions、已安装扩展、本地文件历史等大户，不提供误删按钮，可直接打开目录排查。</p>
        </div>
        <div class="dir-foot">
          <span class="dir-size" id="cardInspectSize">-</span>
          <span class="muted">进入查看</span>
        </div>
      </div>
    </div>
    <div class="muted" style="font-size:12px;line-height:1.5;margin-top:20px;padding:0 2px;">注意：state.vscdb 包含账号登录态，请勿发给他人或上传公开网盘。</div>
  </div>
</section>

<!-- 视图 2：项目与聊天管理 -->
<section class="view" id="view-projects">
  <div class="layout">
    <aside>
      <div class="aside-search">
        <input type="search" id="projFilter" placeholder="筛选项目..." style="width:100%" oninput="renderProjects()" />
        <select id="projSort" onchange="renderProjects()" style="width:100%;margin-top:6px;">
          <option value="db">按占用从大到小</option>
          <option value="updated_desc">按更新时间从新到旧</option>
          <option value="updated_asc">按更新时间从旧到新</option>
          <option value="name_asc">按名称顺序 (A→Z)</option>
          <option value="name_desc">按名称倒序 (Z→A)</option>
          <option value="chats">按对话数从多到少</option>
        </select>
      </div>
      <div id="projectList"><div class="list-loading">加载中...</div></div>
    </aside>
    <main>
      <div id="warnBoxProj" class="warnbox">检测到 Cursor 正在运行：当前为只读模式，请先完全退出 Cursor 再执行写操作。</div>
      <div id="projectHeader" style="font-size:15px;font-weight:600;">请选择左侧项目</div>
      <div class="tabs-bar">
        <div class="tabs-left">
          <button id="tabChats" class="tab-btn active" onclick="switchTab('chats')">聊天记录</button>
          <button id="tabImages" class="tab-btn" onclick="switchTab('images')">图片资源</button>
        </div>
        <div class="tabs-right" id="chatToolbar">
          <input type="search" id="chatSearch" placeholder="搜索标题 / ID..." style="width:190px" oninput="loadChats()" />
          <button id="btnToggleSelect" onclick="toggleSelectAll()">全选</button>
          <button class="primary" onclick="exportSelectedOrProject()">导出</button>
        </div>
      </div>
      <div class="tab-panel">
        <div id="contentArea"></div>
      </div>
    </main>
  </div>
  <footer class="statusbar">
    <span id="dbInfoSub"></span>
  </footer>
</section>

<!-- 视图 3：缓存与日志清理 -->
<section class="view" id="view-cache">
  <div class="page-scroll">
    <div id="warnBoxCache" class="warnbox">检测到 Cursor 正在运行：清理缓存与日志前请先完全退出 Cursor（可先点击“预览释放”）。</div>
    <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;margin-bottom:14px;flex-wrap:wrap;">
      <div>
        <h2 style="margin:0 0 4px;font-size:18px;">缓存与日志清理</h2>
        <div class="muted">默认勾选安全项，删除后 Cursor 会在下次启动时按需重建</div>
      </div>
      <div style="display:flex;gap:8px;">
        <button onclick="runCleanup(true)">预览释放 (Dry-run)</button>
        <button class="danger" id="btnRunClean" onclick="runCleanup(false)">清理选中项</button>
      </div>
    </div>
    <div class="cat-list" id="cacheList">加载中...</div>
  </div>
</section>

<!-- 视图 4：深度占用概览 -->
<section class="view" id="view-inspect">
  <div class="page-scroll">
    <div style="margin-bottom:14px;">
      <h2 style="margin:0 0 4px;font-size:18px;">深度占用概览（只读 / 手动排查）</h2>
      <div class="muted">以下目录可能包含快照、登录态、扩展或本地历史，工具不提供一键删除，可点击“打开目录”自行查看</div>
    </div>
    <div class="cat-list" id="inspectList">加载中...</div>
  </div>
</section>

<div class="modal-mask" id="importModal" onclick="if(event.target===this) closeImport()">
  <div class="modal">
    <div class="modal-head">
      <span>导入数据包</span>
    </div>
    <div class="modal-body">
      <div class="field">
        <span>1. 选择 ZIP 数据包</span>
        <input type="file" id="importFile" accept=".zip" onchange="inspectImport(this)" style="display:none;" />
        <div style="display:flex;align-items:center;gap:8px;padding:4px 4px 4px 10px;border:1px solid var(--border);border-radius:7px;background:#fff;">
          <span id="importFileName" class="muted" style="flex:1;min-width:0;font-size:13px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">未选择文件</span>
          <button type="button" onclick="$('importFile').click()">选择文件</button>
        </div>
      </div>
      <div class="info-box" id="importInfo">请先选择 .zip 数据包，将显示其中包含的项目与内容。</div>
      <label class="field">
        <span>2. 导入到哪个项目</span>
        <select id="importTarget"></select>
      </label>
      <label class="field">
        <span>3. 对话 ID 冲突时</span>
        <select id="importConflict">
          <option value="skip">跳过已存在的对话（推荐）</option>
          <option value="overwrite">用数据包覆盖已存在的对话</option>
        </select>
      </label>
      <div style="display:flex;gap:16px;font-size:13px;">
        <label><input type="checkbox" id="importImages" checked /> 恢复图片</label>
        <label><input type="checkbox" id="importTranscripts" checked /> 恢复 Agent Transcript</label>
      </div>
    </div>
    <div class="modal-foot">
      <button onclick="closeImport()">取消</button>
      <button class="primary" id="btnDoImport" onclick="doImport()" disabled>开始导入</button>
    </div>
  </div>
</div>

<div class="modal-mask" id="migrateModal" onclick="if(event.target===this) closeMigrate()">
  <div class="modal">
    <div class="modal-head">
      <span>迁移工作区</span>
    </div>
    <div class="modal-body">
      <label class="field">
        <span>1. 当前工作区</span>
        <select id="migrateSource" onchange="refreshMigratePreview()"></select>
      </label>
      <div class="field">
        <span>2. 目标目录</span>
        <div style="display:flex;align-items:center;gap:8px;">
          <input type="text" id="migrateTargetInput" placeholder="可直接输入，例如 E:\\Work\\MyApp；不存在会自动创建" style="flex:1;min-width:0;" oninput="onMigrateTargetTyped()" />
          <button type="button" onclick="pickMigrateTarget()" style="flex-shrink:0;">选择文件夹</button>
        </div>
      </div>
      <div class="info-box" id="migrateInfo">请选择要迁移的工作区和新目录。新目录没有数据时可以复制旧目录数据；新目录已有数据时可以覆盖。复制或覆盖都不会决定是否删除旧目录。</div>
      <label id="migrateCopyRow" style="display:none;gap:8px;align-items:center;font-size:13px;">
        <input type="checkbox" id="migrateCopyData" checked /> 复制数据到新目录
      </label>
      <label id="migrateOverwriteRow" style="display:none;gap:8px;align-items:center;font-size:13px;">
        <input type="checkbox" id="migrateOverwrite" /> 覆盖新目录数据（新目录现有数据会被删除）
      </label>
      <label id="migrateDeleteRow" style="display:none;gap:8px;align-items:center;font-size:13px;">
        <input type="checkbox" id="migrateDeleteOld" /> 迁移后删除旧目录
      </label>
    </div>
    <div class="modal-foot">
      <button onclick="closeMigrate()">取消</button>
      <button class="primary" id="btnDoMigrate" onclick="doMigrateWorkspace()" disabled>开始迁移</button>
    </div>
  </div>
</div>

<div class="modal-mask" id="pathModal" onclick="if(event.target===this) closePathAsk(null)">
  <div class="modal" style="width:520px;">
    <div class="modal-head">
      <span id="pathAskTitle">选择目录</span>
    </div>
    <div class="modal-body">
      <div class="field">
        <span>目录路径</span>
        <div style="display:flex;align-items:center;gap:8px;">
          <input type="text" id="pathAskInput" placeholder="可直接输入绝对路径；不存在会自动创建" style="flex:1;min-width:0;" />
          <button type="button" onclick="browsePathAsk()" style="flex-shrink:0;">选择文件夹</button>
        </div>
      </div>
      <div class="muted" style="font-size:12px;line-height:1.5;">可以手动输入，也可以点“选择文件夹”。目录不存在时会自动创建。</div>
    </div>
    <div class="modal-foot">
      <button onclick="closePathAsk(null)">取消</button>
      <button class="primary" onclick="submitPathAsk()">确定</button>
    </div>
  </div>
</div>

<div class="modal-mask" id="dialogModal" onclick="if(event.target===this) closeDialog(null)">
  <div class="modal" style="width:440px;">
    <div class="modal-head">
      <span id="dlgTitle">提示</span>
    </div>
    <div class="modal-body">
      <div id="dlgMsg" style="font-size:13px;line-height:1.65;color:var(--text);white-space:pre-line;"></div>
      <input type="text" id="dlgInput" style="display:none;width:100%;" />
    </div>
    <div class="modal-foot">
      <button id="dlgCancel" onclick="closeDialog(null)">取消</button>
      <button id="dlgOk" class="primary" onclick="submitDialog()">确认</button>
    </div>
  </div>
</div>

<section class="view" id="view-backups">
  <div class="welcome-wrap">
    <div id="warnBoxBackups" class="warnbox">检测到 Cursor 正在运行：还原备份或导入数据包前请先完全退出 Cursor；创建整机备份也建议先退出 Cursor 以获得更完整副本。</div>
    <div class="bk-head">
      <div>
        <h2>备份管理</h2>
        <div class="muted" style="font-size:12px;">统一管理整机备份、单库写前备份与项目/对话导出包，所有文件都保存在下方的备份目录中</div>
      </div>
    </div>

    <div class="bk-card">
      <div class="bk-dir">
        <div style="min-width:0;flex:1;">
          <div class="muted" style="font-size:11px;margin-bottom:3px;">当前备份目录</div>
          <div class="bk-dir-path" id="fbDirPath">正在读取...</div>
        </div>
        <div style="display:flex;gap:6px;flex-shrink:0;">
          <button onclick="loadFullBackupList()">刷新</button>
          <button onclick="openFolder('backup_dir')">打开目录</button>
          <button onclick="chooseBackupDir(loadFullBackupList)">更改目录</button>
        </div>
      </div>
      <div class="bk-space" id="fbMeta">正在读取空间信息...</div>
    </div>

    <div class="bk-card">
      <div class="bk-card-head">
        <span class="bk-card-title">整机备份<span class="bk-count" id="fbCount">0</span></span>
        <button class="primary" id="btnCreateFullBackup" onclick="doCreateFullBackup()">立即创建</button>
      </div>
      <div class="bk-desc">state.vscdb 原样复制 + workspaceStorage / projects / globalStorage 其余文件打包为 others.zip；还原会覆盖全部 Cursor 数据。</div>
      <div id="fbList"></div>
    </div>

    <div class="bk-card">
      <div class="bk-card-head">
        <span class="bk-card-title">单库写前备份<span class="bk-count" id="dbBakCount">0</span></span>
      </div>
      <div class="bk-desc">写操作前选择「先备份再执行」时生成（state.vscdb.*.bak），还原会直接覆盖当前 state.vscdb。注意：state.vscdb 包含账号登录态，请勿发给他人或上传公开网盘。</div>
      <div id="dbBakList"></div>
    </div>

    <div class="bk-card">
      <div class="bk-card-head">
        <span class="bk-card-title">项目 / 对话导出<span class="bk-count" id="exportBakCount">0</span></span>
      </div>
      <div class="bk-desc">在聊天管理中导出的 export_*.zip，导入为增量合并，不影响其他项目。</div>
      <div id="exportBakList"></div>
    </div>

    <div class="muted" style="font-size:12px;line-height:1.5;padding:0 2px 8px;">注意：state.vscdb 包含账号登录态，请勿发给他人或上传公开网盘。</div>
  </div>
</section>

<div class="modal-mask" id="exportModal" onclick="if(event.target===this) closeExportAsk(false)">
  <div class="modal">
    <div class="modal-head"><span>导出备份包 (ZIP)</span></div>
    <div class="modal-body" style="font-size:13px;">
      <div id="exportScope"></div>
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:8px 10px;border:1px solid var(--border);border-radius:7px;background:var(--panel);">
        <div style="min-width:0;flex:1;">
          <div class="muted" style="font-size:11px;line-height:1.3;">保存目录（与备份目录共用）</div>
          <div id="exportDirPath" style="font-family:Consolas,monospace;font-size:12px;word-break:break-all;">-</div>
        </div>
        <button style="flex-shrink:0;" onclick="chooseBackupDir(() => { $('exportDirPath').textContent = (statusData && statusData.backupDir) || ''; })">更改目录</button>
      </div>
      <div style="display:flex;flex-direction:column;gap:8px;">
        <b>图片处理方式</b>
        <label style="display:flex;gap:8px;align-items:flex-start;cursor:pointer;line-height:1.5;">
          <input type="radio" name="exportImg" value="referenced" style="margin-top:4px;">
          <span>只带对话里引用到的图片<span id="recRef">（推荐）</span><br><span class="muted" style="font-size:12px;">按消息记录查找，体积小；未被消息引用的图片可能不会带上</span></span>
        </label>
        <label style="display:flex;gap:8px;align-items:flex-start;cursor:pointer;line-height:1.5;">
          <input type="radio" name="exportImg" value="all" style="margin-top:4px;">
          <span>带上整个项目的全部图片<span id="recAll" style="display:none;">（推荐）</span><br><span class="muted" style="font-size:12px;">最完整，图片直接存储不额外压缩</span></span>
        </label>
        <label style="display:flex;gap:8px;align-items:flex-start;cursor:pointer;line-height:1.5;">
          <input type="radio" name="exportImg" value="none" style="margin-top:4px;">
          <span>不带图片<br><span class="muted" style="font-size:12px;">只导出对话数据与 Transcript，最快</span></span>
        </label>
      </div>
      <div class="muted" style="font-size:12px;">导出是只读操作，不会修改 Cursor 数据，Cursor 运行中也可以导出。</div>
    </div>
    <div class="modal-foot">
      <button onclick="closeExportAsk(false)">取消</button>
      <button class="primary" onclick="closeExportAsk(true)">开始导出</button>
    </div>
  </div>
</div>

<!-- 切换备份目录时：是否迁移旧目录里的备份 -->
<div class="modal-mask" id="migrateModal">
  <div class="modal" style="width:480px;">
    <div class="modal-head"><span>切换备份目录</span></div>
    <div class="modal-body">
      <div id="migrateMsg" style="font-size:13px;line-height:1.7;"></div>
    </div>
    <div class="modal-foot">
      <button onclick="closeMigrateAsk(null)">取消切换</button>
      <button onclick="closeMigrateAsk('keep')">不迁移，仅切换</button>
      <button class="primary" onclick="closeMigrateAsk('move')">迁移到新目录</button>
    </div>
  </div>
</div>

<div class="modal-mask" id="backupModal">
  <div class="modal" style="width:480px;">
    <div class="modal-head">
      <span id="bkTitle">是否先备份？</span>
    </div>
    <div class="modal-body">
      <div id="bkInfo" class="info-box" style="line-height:1.8;"></div>
      <div class="muted" style="font-size:12px;margin-top:10px;line-height:1.6;">备份是完整复制整个 state.vscdb（所有项目的数据），只在你选择时才做；“不备份”将直接执行，无法通过备份还原。</div>
    </div>
    <div class="modal-foot">
      <button onclick="chooseBackupDir(refreshBackupAsk)">更改目录</button>
      <div style="flex:1"></div>
      <button onclick="closeBackupAsk(null)">取消</button>
      <button onclick="closeBackupAsk(false)">不备份，直接执行</button>
      <button id="bkBackupBtn" class="primary" onclick="closeBackupAsk(true)">先备份再执行</button>
    </div>
  </div>
</div>

<div class="busy-mask" id="busyMask">
  <div class="busy-box">
    <div class="busy-head">
      <div class="spinner"></div>
      <div class="busy-head-text">
        <div class="busy-title" id="busyTitle">正在处理...</div>
        <div class="busy-stage" id="busyStage">请稍候</div>
      </div>
      <span class="busy-elapsed" id="busyElapsed">已用时 0 秒</span>
    </div>
    <div class="busy-bar indeterminate" id="busyBar"><div class="busy-bar-fill" id="busyBarFill"></div></div>
    <div class="busy-meta" id="busyDetail">准备中...</div>
    <div class="busy-warn" id="busyWarn"></div>
  </div>
</div>

<div class="ctx-menu" id="ctxMenu"></div>
<div class="toast" id="toast"></div>
<script>
const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmtKB = n => n >= 1073741824 ? (n/1073741824).toFixed(2)+' GB' : n >= 1048576 ? (n/1048576).toFixed(2)+' MB' : (n/1024).toFixed(1)+' KB';

let statusData = null;
let cleanupData = null;
let projects = [];
let projectsLoaded = false;
let currentWs = null;
let currentTab = 'chats';
let chats = [];
let cursorRunning = false;

function toast(msg, err=false) {
  const t = $('toast');
  t.textContent = msg;
  t.style.background = err ? '#991b1b' : '#0284c7';
  t.style.display = 'block';
  clearTimeout(t._h);
  t._h = setTimeout(() => t.style.display = 'none', 4500);
}

const WRITE_PREFIXES = ['/api/chats/', '/api/projects/', '/api/import?', '/api/export-save', '/api/vacuum', '/api/cleanup/run', '/api/images/delete', '/api/usage/clean', '/api/full-backup/', '/api/settings/', '/api/db-backup/', '/api/export-backup/'];
let busyActive = false;
let busyPollTimer = null;
let busyStartMs = 0;

function fmtElapsed(sec) {
  sec = Math.max(0, Math.floor(sec));
  if (sec < 60) return `已用时 ${sec} 秒`;
  return `已用时 ${Math.floor(sec / 60)} 分 ${sec % 60} 秒`;
}

async function pollTaskStatus() {
  if (!busyActive) return;
  $('busyElapsed').textContent = fmtElapsed((Date.now() - busyStartMs) / 1000);
  try {
    const res = await fetch('/api/task/status');
    if (!res.ok) return;
    const st = await res.json();
    if (!st.running) return;
    if (st.title) $('busyTitle').textContent = st.title;
    if (st.stage) $('busyStage').textContent = st.stage;
    if (st.detail) $('busyDetail').textContent = st.detail;
    if (typeof st.percent === 'number') {
      $('busyBar').classList.remove('indeterminate');
      $('busyBarFill').style.width = `${Math.min(100, Math.max(0, st.percent))}%`;
    } else {
      $('busyBar').classList.add('indeterminate');
      $('busyBarFill').style.width = '';
    }
  } catch {}
}

const READONLY_PREFIXES = ['/api/export-save'];

function showBusy(readOnly = false) {
  busyActive = true;
  busyStartMs = Date.now();
  $('busyTitle').textContent = readOnly ? '正在处理...' : '正在执行写操作...';
  $('busyStage').textContent = '准备执行...';
  $('busyDetail').textContent = readOnly ? '只读操作，不会修改 Cursor 数据' : '请勿关闭窗口或打开 Cursor';
  $('busyWarn').innerHTML = readOnly
    ? '只读操作：<b>不会修改 Cursor 数据</b>，Cursor 可以照常运行。请勿关闭本窗口，等待完成即可。'
    : '操作进行中：<b>请勿关闭本窗口</b>，也<b>不要在此期间打开 Cursor</b>（正在写入 Cursor 数据，等待完成即可）。';
  $('busyElapsed').textContent = '已用时 0 秒';
  $('busyBar').classList.add('indeterminate');
  $('busyBarFill').style.width = '';
  $('busyMask').style.display = 'flex';
  clearInterval(busyPollTimer);
  busyPollTimer = setInterval(pollTaskStatus, 500);
  pollTaskStatus();
}

function hideBusy() {
  busyActive = false;
  clearInterval(busyPollTimer);
  busyPollTimer = null;
  $('busyMask').style.display = 'none';
}

window.addEventListener('beforeunload', e => {
  if (busyActive) {
    e.preventDefault();
    e.returnValue = '';
  }
});

async function api(url, opts = {}) {
  const isWrite = opts.method === 'POST' && (url === '/api/grok/migrate' || WRITE_PREFIXES.some(p => url.startsWith(p)));
  if (isWrite) showBusy(READONLY_PREFIXES.some(p => url.startsWith(p)));
  try {
    const res = await fetch(url, opts);
    const isJson = (res.headers.get('content-type') || '').includes('application/json');
    const data = isJson ? await res.json() : null;
    if (!res.ok) throw new Error((data && data.error) || res.statusText);
    return data;
  } finally {
    if (isWrite) hideBusy();
  }
}
const post = (url, body) => api(url, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body || {})});
let viewHistory = ['welcome'];
function goView(name, push = true) {
  if (push && viewHistory[viewHistory.length - 1] !== name) {
    viewHistory.push(name);
  }
  document.querySelectorAll('.view').forEach(v => v.classList.remove('active'));
  $('view-' + name).classList.add('active');
  $('btnTopImport').classList.toggle('show', name === 'projects');
  $('btnTopVacuum').classList.toggle('show', name === 'projects');
  $('btnCleanEmpty').classList.toggle('show', name === 'projects');
  if (name === 'projects' && !projectsLoaded) loadProjectsList();
  if (name === 'welcome') loadUsageStatus();
  if (name === 'cache' || name === 'inspect') renderCleanupLists();
  if (name === 'backups') loadFullBackupList();
}

function goBack() {
  if (viewHistory.length > 1) {
    viewHistory.pop();
    goView(viewHistory[viewHistory.length - 1], false);
  } else {
    goView('welcome', false);
  }
}

let dlgResolver = null;
let dlgMode = 'confirm';

function uiConfirm(title, message, okText='确认', isDanger=false) {
  return new Promise(resolve => {
    dlgResolver = resolve;
    dlgMode = 'confirm';
    $('dlgTitle').textContent = title;
    $('dlgMsg').textContent = message;
    $('dlgInput').style.display = 'none';
    const okBtn = $('dlgOk');
    okBtn.textContent = okText;
    okBtn.className = isDanger ? 'danger' : 'primary';
    $('dialogModal').style.display = 'flex';
  });
}

function uiPrompt(title, defaultValue='') {
  return new Promise(resolve => {
    dlgResolver = resolve;
    dlgMode = 'prompt';
    $('dlgTitle').textContent = title;
    $('dlgMsg').textContent = '';
    const inp = $('dlgInput');
    inp.style.display = 'block';
    inp.value = defaultValue;
    $('dlgOk').textContent = '保存';
    $('dlgOk').className = 'primary';
    $('dialogModal').style.display = 'flex';
    setTimeout(() => { inp.focus(); inp.select(); }, 20);
  });
}

function closeDialog(val) {
  $('dialogModal').style.display = 'none';
  if (dlgResolver) { const r = dlgResolver; dlgResolver = null; r(val); }
}

function submitDialog() {
  if (dlgMode === 'prompt') closeDialog($('dlgInput').value);
  else closeDialog(true);
}

let bkResolver = null;
let bkCurrentOp = '';

let pathAskResolver = null;

function askPath(title, initial) {
  return new Promise(resolve => {
    pathAskResolver = resolve;
    $('pathAskTitle').textContent = title;
    $('pathAskInput').value = initial || '';
    $('pathModal').style.display = 'flex';
    setTimeout(() => { $('pathAskInput').focus(); $('pathAskInput').select(); }, 20);
  });
}

function closePathAsk(val) {
  $('pathModal').style.display = 'none';
  if (pathAskResolver) { const r = pathAskResolver; pathAskResolver = null; r(val); }
}

function submitPathAsk() {
  const val = ($('pathAskInput').value || '').trim();
  if (!val) return toast('请输入或选择目录', true);
  closePathAsk(val);
}

async function browseFolder(initial) {
  if (window.pywebview && window.pywebview.api && window.pywebview.api.pick_folder) {
    try {
      const chosen = await window.pywebview.api.pick_folder(initial || '');
      if (chosen) return chosen;
      return '';
    } catch {}
  }
  const r = await post('/api/pick-folder', {initial: initial || ''});
  return (r && r.path) || '';
}

async function browsePathAsk() {
  try {
    const chosen = await browseFolder($('pathAskInput').value.trim());
    if (chosen) $('pathAskInput').value = chosen;
  } catch (err) {
    toast(err.message, true);
  }
}

async function chooseBackupDir(onUpdated) {
  const cur = (statusData && statusData.backupDir) || '';
  const chosen = await askPath('设置备份目录', cur);
  if (!chosen) return;
  try {
    let r = await post('/api/settings/backup-dir', {path: chosen});
    if (r.needsChoice) {
      const choice = await askMigrate(r);
      if (!choice) return;
      r = await post('/api/settings/backup-dir', {path: chosen, migrate: choice});
    }
    if (statusData) Object.assign(statusData, r);
    const migMsg = r.migrated ? `，已迁移 ${r.migrated.moved} 项` : '';
    toast('备份目录已切换为：' + r.backupDir + migMsg);
    if (onUpdated) await onUpdated();
  } catch (err) {
    toast(err.message, true);
  }
}

let migrateResolver = null;
function askMigrate(info) {
  $('migrateMsg').innerHTML =
    `旧目录 <code>${esc(info.oldDir)}</code> 中有 <b>${info.count}</b> 项备份（共 ${esc(info.sizeHuman)}）。<br><br>` +
    `新目录：<code>${esc(info.newDir)}</code><br><br>` +
    `<b>迁移到新目录</b>：把旧备份移动过去（同一磁盘几乎瞬时，跨磁盘会复制后删除源文件，耗时较长）。<br>` +
    `<b>不迁移，仅切换</b>：旧备份留在原处，不会出现在新目录的列表中。`;
  $('migrateModal').style.display = 'flex';
  return new Promise(resolve => { migrateResolver = resolve; });
}

function closeMigrateAsk(choice) {
  $('migrateModal').style.display = 'none';
  if (migrateResolver) {
    const r = migrateResolver;
    migrateResolver = null;
    r(choice);
  }
}


async function refreshBackupAsk() {
  const st = await api('/api/status');
  statusData = st;
  const canBackup = st.backupEnough || !!st.sessionBackup;
  $('bkTitle').textContent = `${bkCurrentOp}：是否先备份 state.vscdb？`;
  let html =
    `备份目录：${esc(st.backupDir)}<br>` +
    `所需空间：约 ${esc(st.backupNeedHuman)}（与数据库同等大小）<br>` +
    `备份目录所在磁盘可用：${esc(st.backupFreeHuman)}`;
  if (st.sessionBackup) {
    html += `<br><span style="color:#0369a1">本次启动已备份过，选择“先备份”将直接复用：${esc(st.sessionBackup)}</span>`;
  } else if (!st.backupEnough) {
    html += `<br><span style="color:#b91c1c">磁盘空间不足，无法完整备份</span>`;
  }
  $('bkInfo').innerHTML = html;
  $('bkBackupBtn').disabled = !canBackup;
}

// 写操作前询问是否备份。返回 null=取消，否则 {backup: true|false}
async function askBackup(opName) {
  bkCurrentOp = opName;
  await refreshBackupAsk();
  return new Promise(resolve => {
    bkResolver = resolve;
    $('backupModal').style.display = 'flex';
  });
}

function closeBackupAsk(choice) {
  $('backupModal').style.display = 'none';
  if (bkResolver) {
    const r = bkResolver;
    bkResolver = null;
    r(choice === null ? null : {backup: choice});
  }
}

async function loadStatus() {
  const st = await api('/api/status');
  statusData = st;
  cursorRunning = st.cursorRunning;
  const badge = $('statusBadge');
  badge.textContent = st.cursorRunning ? 'Cursor 运行中（只读）' : 'Cursor 已退出（可写）';
  badge.className = 'badge ' + (st.cursorRunning ? 'warn' : 'ok');
  ['warnBoxHome','warnBoxProj','warnBoxCache','warnBoxBackups'].forEach(id => $(id).style.display = st.cursorRunning ? 'block' : 'none');
  $('statDb').textContent = st.stateDbSizeHuman;
  $('statFree').textContent = st.freeSpaceHuman;
  $('dbInfoSub').textContent = `state.vscdb ${st.stateDbSizeHuman} · 同盘可用 ${st.freeSpaceHuman}`;
}

async function loadHome(force=false) {
  await loadStatus();
  if (!cleanupData || force) {
    $('barHint').textContent = '正在扫描各目录大小...';
    cleanupData = await api('/api/cleanup/scan');
  }
  const d = cleanupData;
  $('statTotal').textContent = d.totalHuman;
  $('statCache').textContent = d.cacheTotalHuman;
  $('cardProjSize').textContent = fmtKB(d.stateDbBytes + d.projectsBytes);
  $('cardCacheSize').textContent = d.cacheTotalHuman;
  $('cardInspectSize').textContent = d.inspectTotalHuman;
  $('barHint').textContent = `合计 ${d.totalHuman}`;
  const now = new Date();
  const pad = n => String(n).padStart(2, '0');
  const ts = `${now.getFullYear()}-${pad(now.getMonth()+1)}-${pad(now.getDate())} ${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`;
  $('homeScanMeta').textContent = `扫描于 ${ts} · 合计 ${d.totalHuman}（统计 Cursor 各目录与文件大小，秒级完成）`;

  const segs = [
    {label:'聊天主库 state.vscdb', bytes:d.stateDbBytes, color:'#0284c7'},
    {label:'snapshots 快照', bytes:d.snapshotsBytes, color:'#f59e0b'},
    {label:'扩展本体', bytes:d.extensionsBytes, color:'#8b5cf6'},
    {label:'可清理缓存与日志', bytes:d.cacheTotalBytes, color:'#10b981'},
    {label:'其他（Partitions/项目/历史）', bytes:Math.max(0, d.totalBytes - d.stateDbBytes - d.snapshotsBytes - d.extensionsBytes - d.cacheTotalBytes), color:'#94a3b8'},
  ];
  const total = Math.max(1, d.totalBytes);
  $('barTrack').innerHTML = segs.filter(s => s.bytes > 0).map(s =>
    `<div style="width:${Math.max(0.8, s.bytes/total*100).toFixed(2)}%;background:${s.color}" title="${s.label}: ${fmtKB(s.bytes)}"></div>`
  ).join('');
  $('barLegend').innerHTML = segs.map(s =>
    `<span><i class="dot" style="background:${s.color}"></i>${s.label} (${fmtKB(s.bytes)})</span>`
  ).join('');
  renderCleanupLists();
}

function riskBadge(risk) {
  if (risk === 'safe') return '<span class="badge ok">安全</span>';
  if (risk === 'low') return '<span class="badge amber">低风险（会重建）</span>';
  if (risk === 'caution') return '<span class="badge warn">谨慎（不建议误删）</span>';
  return '<span class="badge neutral">只读概览</span>';
}

function renderCleanupLists() {
  if (!cleanupData) {
    $('cacheList').innerHTML = '<div class="muted">正在扫描各目录占用，请稍候...</div>';
    $('inspectList').innerHTML = '<div class="muted">正在扫描各目录占用，请稍候...</div>';
    return;
  }
  const cacheItems = cleanupData.categories.filter(c => c.group === 'cache');
  const inspectItems = cleanupData.categories.filter(c => c.group === 'inspect');

  $('cacheList').innerHTML = cacheItems.map(c => `<div class="cat-item">
    <div class="cat-left">
      <input type="checkbox" class="cleanChk" value="${esc(c.id)}" ${c.risk === 'safe' && c.sizeBytes > 0 ? 'checked' : ''} style="margin-top:4px" />
      <div>
        <div class="cat-title">${esc(c.name)} ${riskBadge(c.risk)}</div>
        <div class="muted">${esc(c.description)}</div>
      </div>
    </div>
    <div class="cat-right">
      <div class="cat-size">${esc(c.sizeHuman)}</div>
      <button data-cat-open="${esc(c.primaryPath)}" ${c.primaryPath ? '' : 'disabled'}>打开目录</button>
    </div>
  </div>`).join('');

  $('inspectList').innerHTML = inspectItems.map(c => `<div class="cat-item">
    <div class="cat-left">
      <div>
        <div class="cat-title">${esc(c.name)} ${riskBadge(c.risk)}</div>
        <div class="muted">${esc(c.description)}</div>
      </div>
    </div>
    <div class="cat-right">
      <div class="cat-size">${esc(c.sizeHuman)}</div>
      <button data-cat-open="${esc(c.primaryPath)}" ${c.primaryPath ? '' : 'disabled'}>打开目录</button>
    </div>
  </div>`).join('');
}

document.addEventListener('click', e => {
  const btn = e.target.closest('button[data-cat-open]');
  if (btn && btn.dataset.catOpen) {
    openFolder('category_path', btn.dataset.catOpen);
  }
});

async function runCleanup(dryRun) {
  const ids = [...document.querySelectorAll('.cleanChk:checked')].map(x => x.value);
  if (!ids.length) return toast('请先勾选要清理的类别', true);
  if (!dryRun && cursorRunning) return toast('检测到 Cursor 正在运行，请先完全退出 Cursor 再执行清理（可先点“预览释放”）', true);
  if (!dryRun && !(await uiConfirm('确认清理缓存', `确认清理选中的 ${ids.length} 个缓存/日志类别？\\n\\n删除后 Cursor 会在下次启动时按需重建。`, '开始清理', true))) return;
  try {
    const r = await post('/api/cleanup/run', {ids, dryRun});
    if (dryRun) {
      toast(`[预览] 预计释放 ${r.freedHuman}（共 ${r.removedItems} 项）`);
    } else {
      const errMsg = r.errors.length ? `，${r.errors.length} 项失败` : '';
      toast(`清理完成：释放 ${r.freedHuman}${errMsg}`);
      await loadHome(true);
    }
  } catch (err) {
    toast(err.message, true);
  }
}

async function loadProjectsList() {
  $('projectList').innerHTML = '<div class="list-loading">加载中...</div>';
  projects = await api('/api/projects');
  projectsLoaded = true;
  renderProjects();
  if (!currentWs && projects.length) selectProject(projects[0].workspaceId);
}

function renderProjects() {
  const q = $('projFilter').value.trim().toLowerCase();
  const list = $('projectList');
  list.innerHTML = '';
  const mode = $('projSort').value;
  const ordered = [...projects];
  if (mode === 'db') {
    ordered.sort((a, b) => (b.dbBytes || 0) - (a.dbBytes || 0));
  } else if (mode === 'updated_desc') {
    ordered.sort((a, b) => (b.lastUpdatedAt || 0) - (a.lastUpdatedAt || 0));
  } else if (mode === 'updated_asc') {
    ordered.sort((a, b) => (a.lastUpdatedAt || 0) - (b.lastUpdatedAt || 0));
  } else if (mode === 'name_asc') {
    ordered.sort((a, b) => (a.displayName || '').localeCompare(b.displayName || '', 'zh-CN'));
  } else if (mode === 'name_desc') {
    ordered.sort((a, b) => (b.displayName || '').localeCompare(a.displayName || '', 'zh-CN'));
  } else if (mode === 'chats') {
    ordered.sort((a, b) => (b.conversationCount || 0) - (a.conversationCount || 0));
  }
  const thisYear = String(new Date().getFullYear()) + '-';
  for (const p of ordered) {
    const label = p.folderPath || p.displayName || p.workspaceId;
    if (q && !(label + ' ' + p.workspaceId).toLowerCase().includes(q)) continue;
    const div = document.createElement('div');
    div.className = 'proj' + (p.workspaceId === currentWs ? ' active' : '');
    div.title = label;
    div.onclick = () => selectProject(p.workspaceId);
    div.oncontextmenu = e => {
      e.preventDefault();
      showProjectContextMenu(e, p);
    };
    const dbText = p.dbAnalyzedAt ? fmtKB(p.dbBytes) : '-';
    const dbTip = p.dbAnalyzedAt ? `占用统计于 ${p.dbAnalyzedAt}（缓存）` : '占用未统计，请到首页开始分析';
    const rawDate = p.lastUpdatedStr ? p.lastUpdatedStr.slice(0, 10) : '';
    const shortDate = rawDate ? (rawDate.startsWith(thisYear) ? rawDate.slice(5) : rawDate) : '';
    const timeHtml = shortDate ? `<span class="proj-time" title="最后更新：${esc(p.lastUpdatedStr)}">${esc(shortDate)}</span>` : '';
    div.innerHTML = `<div class="proj-name">${esc(p.displayName)}</div>
      <div class="proj-meta" title="${esc(dbTip)}">对话 ${p.conversationCount} · 记录 ${p.transcriptCount} · 占用 <span style="color:var(--accent);font-weight:500;">${esc(dbText)}</span></div>
      <div class="proj-bottom"><span>图片 ${p.imageCount} (${fmtKB(p.imageBytes)})</span>${timeHtml}</div>`;
    list.appendChild(div);
  }
}

function selectProject(wsId) {
  currentWs = wsId;
  const p = projects.find(x => x.workspaceId === wsId);
  const title = p ? `${p.displayName}（${p.folderPath || wsId}）` : wsId;
  const meta = (p && p.dbAnalyzedAt)
    ? ` <span class="muted" style="font-size:12px;font-weight:400;">· 数据库占用 ${esc(fmtKB(p.dbBytes))} · 统计于 ${esc(p.dbAnalyzedAt)}（缓存）</span>`
    : (p ? ' <span class="muted" style="font-size:12px;font-weight:400;">· 占用未统计，请到首页开始分析</span>' : '');
  $('projectHeader').innerHTML = esc(title) + meta;
  renderProjects();
  refreshCurrent();
}

async function openFolder(kind, path='', wsOverride=null) {
  try {
    const r = await post('/api/open-folder', {kind, workspaceId: wsOverride || currentWs, path});
    toast('已打开：' + r.opened);
  } catch (err) {
    toast(err.message, true);
  }
}

function hideCtxMenu() { $('ctxMenu').style.display = 'none'; }
document.addEventListener('click', hideCtxMenu);
document.addEventListener('scroll', hideCtxMenu, true);

function showCtxMenu(e, items) {
  const menu = $('ctxMenu');
  menu.innerHTML = '';
  for (const it of items) {
    if (it.sep) {
      const sep = document.createElement('div');
      sep.className = 'ctx-sep';
      menu.appendChild(sep);
      continue;
    }
    const btn = document.createElement('button');
    btn.className = 'ctx-item' + (it.danger ? ' danger' : '');
    btn.textContent = it.label;
    btn.disabled = !!it.disabled;
    btn.onclick = () => { hideCtxMenu(); it.action(); };
    menu.appendChild(btn);
  }
  menu.style.display = 'block';
  const mw = menu.offsetWidth, mh = menu.offsetHeight;
  const x = Math.min(e.clientX, window.innerWidth - mw - 8);
  const y = Math.min(e.clientY, window.innerHeight - mh - 8);
  menu.style.left = Math.max(6, x) + 'px';
  menu.style.top = Math.max(6, y) + 'px';
}

function showProjectContextMenu(e, p) {
  showCtxMenu(e, [
    {label: '打开项目目录', disabled: !p.folderPath, action: () => openFolder('project_folder', '', p.workspaceId)},
    {label: '迁移工作区', disabled: !p.folderPath || cursorRunning, action: () => openMigrateWorkspace(p.folderPath)},
    {label: '打开 Cursor 存储目录', action: () => openFolder('cursor_project_dir', '', p.workspaceId)},
    {sep: true},
    {label: '导出整个项目', action: () => exportChats(null, p.workspaceId)},
    {sep: true},
    {label: '删除无标题记录', danger: true, disabled: cursorRunning, action: () => deleteProjectUntitled(p)},
    {label: '删除整个项目数据', danger: true, disabled: cursorRunning, action: () => deleteWholeProject(p)},
  ]);
}

// ---------- 对话空间分析（首页占比 + 项目/对话缓存占用） ----------
let usageTimer = null;
const usageNum = n => (n || 0).toLocaleString();

async function loadUsageStatus() {
  const st = await (await fetch('/api/usage/status')).json();
  renderUsage(st);
  if (st.running) startUsagePoll();
}

function startUsagePoll() {
  clearInterval(usageTimer);
  usageTimer = setInterval(async () => {
    const st = await (await fetch('/api/usage/status')).json();
    renderUsage(st);
    if (!st.running) {
      clearInterval(usageTimer);
      usageTimer = null;
      if (projectsLoaded) loadProjectsList().catch(() => {});
    }
  }, 1000);
}

async function startUsageAnalysis() {
  try {
    const r = await post('/api/usage/start', {});
    if (!r.started) toast(r.reason || '无法开始分析', true);
  } catch (err) { toast(err.message, true); }
  loadUsageStatus();
}

function renderUsage(st) {
  $('btnUsageStart').disabled = !!st.running;
  $('btnUsageStart').textContent = st.running ? '分析中...' : (st.result ? '重新分析' : '开始分析');
  const prog = $('usageProgress');
  if (st.running) {
    prog.style.display = 'block';
    const sec = Math.max(0, Math.round(Date.now() / 1000 - st.startedAt));
    prog.textContent = `分析中：${st.stage}（已用时 ${Math.floor(sec / 60)} 分 ${sec % 60} 秒）。可以先去做别的事，完成后会自动刷新。`;
  } else if (st.error) {
    prog.style.display = 'block';
    prog.textContent = '分析失败：' + st.error;
  } else {
    prog.style.display = 'none';
  }

  const r = st.result;
  if (!r) {
    $('homeUsageMeta').textContent = st.running ? '正在只读分析整个数据库，请稍候...' : '尚未分析 · 只读全库扫描（约 6 分钟），结果为缓存';
    $('usageSummary').innerHTML = '';
    return;
  }
  $('homeUsageMeta').textContent = `缓存于 ${r.analyzedAt} · 共 ${usageNum(r.totalRows)} 行 · 约 ${fmtKB(r.totalBytes)}（只读分析约 6 分钟，清理后请重新分析）`;

  const cats = Object.entries(r.categories).map(([name, v]) => {
    const pct = r.totalBytes ? (v.bytes / r.totalBytes * 100) : 0;
    return `<tr>
      <td>${esc(name)}</td>
      <td style="text-align:right">${usageNum(v.count)}</td>
      <td style="text-align:right">${fmtKB(v.bytes)}</td>
      <td style="width:38%"><div class="bar-track" style="height:8px;"><div style="height:100%;width:${pct.toFixed(1)}%;background:var(--accent);border-radius:999px;"></div></div></td>
    </tr>`;
  }).join('');

  const orphan = r.orphanOwnerCount
    ? `<div style="display:flex;justify-content:space-between;align-items:center;gap:12px;margin-top:10px;">
         <span class="muted">孤儿残留：${r.orphanOwnerCount} 个已不存在对话的遗留数据，共 ${fmtKB(r.orphanBytes)}（不影响正常对话）</span>
         <button class="danger" onclick="cleanUsageOrphans()">清理孤儿数据</button>
       </div>`
    : `<div class="muted" style="margin-top:10px;">未发现孤儿残留。</div>`;

  $('usageSummary').innerHTML = `
    <table>
      <thead><tr><th>数据类别</th><th style="text-align:right">行数</th><th style="text-align:right">大小</th><th>占比</th></tr></thead>
      <tbody>${cats}</tbody>
    </table>
    ${orphan}`;
}

async function cleanUsageOrphans() {
  if (cursorRunning) return toast('请先完全退出 Cursor 再清理', true);
  const ok = await uiConfirm(
    '清理孤儿数据',
    '删除所属对话已不存在的残留数据（bubbleId / checkpointId / composerData 等）。\\n\\n不会影响任何仍然存在的对话。',
    '清理孤儿数据',
    true
  );
  if (!ok) return;
  const bk = await askBackup('清理孤儿数据');
  if (!bk) return;
  try {
    const r = await post('/api/usage/clean-orphans', {dryRun: false, backup: bk.backup});
    toast(`已清理 ${usageNum(r.composerCount)} 个孤儿对话的 ${usageNum(r.rows)} 行数据。占用统计仍为旧数据，请重新分析`);
    loadUsageStatus();
  } catch (err) { toast(err.message, true); }
}

async function cleanChatCheckpoints(ids) {
  if (!ids.length) return toast('请先勾选对话', true);
  if (cursorRunning) return toast('请先完全退出 Cursor 再清理快照', true);
  const bytes = ids.reduce((s, id) => s + ((chats.find(c => c.composerId === id) || {}).dbCheckpointBytes || 0), 0);
  const ok = await uiConfirm(
    '清理代码快照',
    `将删除 ${ids.length} 个对话的代码快照（检查点），约 ${fmtKB(bytes)}。\\n\\n聊天消息会保留；但这些对话里“回滚到某个检查点”的功能将不可用。`,
    '清理快照',
    true
  );
  if (!ok) return;
  const bk = await askBackup('清理代码快照');
  if (!bk) return;
  try {
    const r = await post('/api/usage/clean-checkpoints', {composerIds: ids, dryRun: false, backup: bk.backup});
    toast(`已删除 ${usageNum(r.rows)} 条快照。占用统计仍为旧数据，请到首页重新分析`);
    loadChats();
  } catch (err) { toast(err.message, true); }
}

// ---------- 整机全量备份 / 还原 ----------
function openFullBackup() {
  goView('backups');
}

function closeFullBackup() {}

async function loadFullBackupList() {
  try {
    const d = await api('/api/full-backup/list');
    $('fbDirPath').textContent = d.backupRoot || '';
    $('fbMeta').innerHTML =
      `<span>当前磁盘可用：<b>${esc(d.backupFreeHuman)}</b></span>` +
      `<span>整机备份预计需要：<b>约 ${esc(d.backupNeedHuman)}</b>（+ others.zip 约 1 GB）</span>` +
      (d.backupEnough ? '' : '<span style="color:#b91c1c;">空间不足，无法创建整机备份</span>');
    $('btnCreateFullBackup').disabled = !d.backupEnough;
    $('fbCount').textContent = d.items ? d.items.length : 0;
    $('dbBakCount').textContent = d.dbBackups ? d.dbBackups.length : 0;
    $('exportBakCount').textContent = d.exports ? d.exports.length : 0;
    $('exportBakList').innerHTML = (d.exports && d.exports.length)
      ? d.exports.map(b => `
        <div class="bk-row">
          <div class="bk-row-main">
            <div class="bk-row-name">${esc(b.name)}</div>
            <div class="bk-row-sub">${esc(b.modifiedAt)} · ${esc(b.human)}</div>
          </div>
          <div class="bk-row-actions">
            <button data-exp-open="${esc(b.path)}">打开</button>
            <button class="primary" data-exp-import="${esc(b.name)}">导入</button>
            <button class="danger" data-exp-del="${esc(b.name)}">删除</button>
          </div>
        </div>`).join('')
      : '<div class="bk-empty">暂无导出包，可在「项目与聊天管理」中导出</div>';
    $('dbBakList').innerHTML = (d.dbBackups && d.dbBackups.length)
      ? d.dbBackups.map(b => `
        <div class="bk-row">
          <div class="bk-row-main">
            <div class="bk-row-name">${esc(b.name)}</div>
            <div class="bk-row-sub">${esc(b.modifiedAt)} · ${esc(b.human)}</div>
          </div>
          <div class="bk-row-actions">
            <button data-db-open="${esc(b.path)}">打开</button>
            <button class="primary" data-db-restore="${esc(b.name)}">还原</button>
            <button class="danger" data-db-del="${esc(b.name)}">删除</button>
          </div>
        </div>`).join('')
      : '<div class="bk-empty">暂无单库备份</div>';
    const list = $('fbList');
    if (!d.items.length) {
      list.innerHTML = '<div class="bk-empty">暂无整机备份，点击右上角「立即创建」</div>';
      return;
    }
    list.innerHTML = d.items.map(it => `
      <div class="bk-row">
        <div class="bk-row-main">
          <div class="bk-row-name">${esc(it.id)}${it.cursorRunning ? '<span class="bk-tag">Cursor 运行中创建，可能不完整</span>' : ''}${it.skippedFiles ? `<span class="bk-tag">跳过 ${it.skippedFiles} 个文件</span>` : ''}${(it.sidecarSkipped && it.sidecarSkipped.length) ? '<span class="bk-tag">WAL/SHM 未复制</span>' : ''}</div>
          <div class="bk-row-sub">${esc(it.createdAt)} · 共 ${esc(it.totalHuman)}（库 ${esc(it.dbHuman)} + others.zip ${esc(it.othersZipHuman)}，${usageNum(it.othersFiles)} 个文件）</div>
        </div>
        <div class="bk-row-actions">
          <button data-fb-open="${esc(it.path)}">打开</button>
          <button class="primary" ${cursorRunning || !it.valid ? 'disabled' : ''} data-fb-restore="${esc(it.id)}">还原</button>
          <button class="danger" data-fb-del="${esc(it.id)}">删除</button>
        </div>
      </div>`).join('');
  } catch (err) {
    toast(err.message, true);
  }
}

$('exportBakList').addEventListener('click', async e => {
  const bOpen = e.target.closest('[data-exp-open]');
  if (bOpen) return openFolder('file', bOpen.dataset.expOpen);
  const bImp = e.target.closest('[data-exp-import]');
  if (bImp) return openImportFromBackup(bImp.dataset.expImport);
  const bDel = e.target.closest('[data-exp-del]');
  if (bDel) {
    const ok = await uiConfirm('删除导出包', `确认永久删除导出包「${bDel.dataset.expDel}」？`, '删除', true);
    if (!ok) return;
    try {
      await post('/api/export-backup/delete', {name: bDel.dataset.expDel});
      toast('已删除导出包');
      await loadFullBackupList();
    } catch (err) { toast(err.message, true); }
  }
});

$('dbBakList').addEventListener('click', async e => {
  const bOpen = e.target.closest('[data-db-open]');
  if (bOpen) return openFolder('category_path', bOpen.dataset.dbOpen);
  const bRes = e.target.closest('[data-db-restore]');
  if (bRes) return doRestoreDbBackup(bRes.dataset.dbRestore);
  const bDel = e.target.closest('[data-db-del]');
  if (bDel) {
    const ok = await uiConfirm('删除单库备份', `确认删除备份「${bDel.dataset.dbDel}」以释放磁盘空间？`, '删除', true);
    if (!ok) return;
    try {
      await post('/api/db-backup/delete', {name: bDel.dataset.dbDel});
      toast('已删除单库备份');
      await loadFullBackupList();
    } catch (err) { toast(err.message, true); }
  }
});

$('fbList').addEventListener('click', e => {
  const bOpen = e.target.closest('[data-fb-open]');
  if (bOpen) return openFolder('category_path', bOpen.dataset.fbOpen);
  const bRes = e.target.closest('[data-fb-restore]');
  if (bRes) return doRestoreFullBackup(bRes.dataset.fbRestore);
  const bDel = e.target.closest('[data-fb-del]');
  if (bDel) return doDeleteFullBackup(bDel.dataset.fbDel);
});

function uiAlertRunning(opName) {
  return uiConfirm(
    '请先关闭 Cursor',
    `${opName}会写入 Cursor 的数据文件，Cursor 运行中执行可能导致数据损坏或被 Cursor 覆盖。\\n\\n请完全退出 Cursor（包括托盘中的进程）后再试。`,
    '知道了',
    false
  );
}

async function doCreateFullBackup() {
  try { await loadStatus(); } catch {}
  const runningTip = cursorRunning
    ? '⚠ 检测到 Cursor 正在运行：运行中复制的数据库可能缺少最新写入，甚至处于不一致状态。建议先完全退出 Cursor 再备份，以获得更完整的备份。\\n\\n'
    : '';
  const ok = await uiConfirm(
    '创建整机全量备份',
    runningTip + '将完整复制 state.vscdb，并将 workspaceStorage、projects 与 globalStorage 其余文件打包为 others.zip。\\n\\n注意：state.vscdb 包含账号登录态，请勿发给他人或上传公开网盘。\\n\\n耗时视数据库大小而定，期间请勿关闭窗口。',
    cursorRunning ? '仍然备份' : '开始备份',
    false
  );
  if (!ok) return;
  try {
    const r = await post('/api/full-backup/create', {});
    const warns = [];
    if (r.skippedFiles) warns.push(`跳过 ${r.skippedFiles} 个无法读取的文件`);
    if (r.sidecarSkipped && r.sidecarSkipped.length) warns.push(`未复制 ${r.sidecarSkipped.join('/')}`);
    toast(`整机备份完成：${r.id}（共 ${fmtKB(r.totalBytes)}${warns.length ? '，' + warns.join('、') : ''}）`);
    await loadFullBackupList();
  } catch (err) {
    toast(err.message, true);
  }
}

async function doRestoreDbBackup(name) {
  try { await loadStatus(); } catch {}
  if (cursorRunning) return uiAlertRunning('单库还原');
  const ok = await uiConfirm(
    '确认还原单库备份',
    `将用备份「${name}」直接覆盖当前的 state.vscdb。\\n\\n注意：当前 state.vscdb 不会被另存，备份之后新产生的聊天记录会被覆盖，无法撤销！`,
    '确认还原',
    true
  );
  if (!ok) return;
  try {
    const r = await post('/api/db-backup/restore', {name});
    toast(`单库还原完成：已恢复 ${fmtKB(r.restoredDbBytes)}`);
    await loadHome(true);
    if (projectsLoaded) await loadProjectsList();
  } catch (err) {
    toast(err.message, true);
  }
}

async function doRestoreFullBackup(id) {
  try { await loadStatus(); } catch {}
  if (cursorRunning) return uiAlertRunning('整机还原');
  const ok = await uiConfirm(
    '确认还原整机备份',
    `将用备份「${id}」覆盖当前的 state.vscdb、workspaceStorage、projects 与 globalStorage。\\n\\n注意：备份之后新产生的聊天记录和图片会被覆盖，无法撤销！`,
    '确认还原',
    true
  );
  if (!ok) return;
  try {
    const r = await post('/api/full-backup/restore', {id});
    toast(`整机还原完成：已恢复 ${fmtKB(r.restoredDbBytes)} 数据库与 ${usageNum(r.restoredFiles)} 个文件`);
    await loadHome(true);
    if (projectsLoaded) await loadProjectsList();
  } catch (err) {
    toast(err.message, true);
  }
}

async function doDeleteFullBackup(id) {
  const ok = await uiConfirm('删除整机备份', `确认永久删除整机备份「${id}」以释放磁盘空间？`, '删除', true);
  if (!ok) return;
  try {
    await post('/api/full-backup/delete', {id});
    toast(`已删除整机备份：${id}`);
    await loadFullBackupList();
  } catch (err) {
    toast(err.message, true);
  }
}

async function deleteEmptyProjects() {
  if (cursorRunning) return toast('请先完全退出 Cursor 再执行清理', true);
  try {
    const preview = await post('/api/projects/delete-empty', {dryRun: true});
    if (!preview.projectCount) return toast('没有发现可清理的空项目');
    const ok = await uiConfirm(
      '一键清理空项目',
      `扫描到 ${preview.projectCount} 个空项目（共 ${preview.conversationCount} 条“(无标题)”空记录，均不含任何有标题对话、图片或 Transcript）。\\n\\n确认一键全部删除？不会影响任何正常项目。`,
      '一键清理',
      true
    );
    if (!ok) return;
    const bk = await askBackup('一键清理空项目');
    if (!bk) return;
    const r = await post('/api/projects/delete-empty', {dryRun: false, backup: bk.backup});
    toast(`已清理 ${r.projectCount} 个空项目（删除 ${r.headers} 条记录、${r.kv} 行 KV）`);
    await loadProjectsList();
    await loadHome(true);
  } catch (err) { toast(err.message, true); }
}

async function deleteProjectUntitled(p) {
  let preview;
  try {
    preview = await post('/api/projects/delete-untitled', {workspaceId: p.workspaceId, dryRun: true});
  } catch (err) { return toast(err.message, true); }
  if (!preview.deletable) {
    return preview.kept
      ? toast(`该项目下的 ${preview.kept} 条无标题对话含有消息或代码快照，已保留，不会自动删除`)
      : toast('该项目下没有无标题记录');
  }
  const keptHint = preview.kept
    ? `\\n\\n另有 ${preview.kept} 条无标题对话含有消息或代码快照，将保留不删，请在对话列表中查看并手动处理。`
    : '';
  const ok = await uiConfirm(
    '删除无标题记录',
    `确认删除项目「${p.displayName}」下 ${preview.deletable} 条空的“(无标题)”记录？\\n\\n不会影响有标题的正常对话。${keptHint}`,
    '确认删除',
    true
  );
  if (!ok) return;
  const bk = await askBackup('删除无标题记录');
  if (!bk) return;
  try {
    const r = await post('/api/projects/delete-untitled', {workspaceId: p.workspaceId, backup: bk.backup});
    if (r.headers === 0) {
      toast('该项目下没有可删除的无标题记录');
    } else {
      const keptNote = r.kept ? `，保留 ${r.kept} 条含内容的无标题对话` : '';
      toast(`已删除 ${r.headers} 条无标题记录、${r.kv} 行 KV${keptNote}`);
      await loadProjectsList();
      if (currentWs === p.workspaceId) loadChats();
      await loadHome(true);
    }
  } catch (err) { toast(err.message, true); }
}

async function deleteWholeProject(p) {
  const ok = await uiConfirm(
    '删除整个项目数据',
    `确认删除项目「${p.displayName}」在 Cursor 中的全部数据？\\n\\n` +
    `• 对话记录：${p.conversationCount} 条（含全部关联 KV）\\n` +
    `• Agent Transcript：${p.transcriptCount} 项\\n` +
    `• 项目图片：${p.imageCount} 张 (${fmtKB(p.imageBytes)})\\n\\n` +
    `注意：不会删除你本地的代码文件夹。删除后如需缩小 state.vscdb 体积，请执行顶部的“VACUUM 压缩”。`,
    '彻底删除',
    true
  );
  if (!ok) return;
  const bk = await askBackup('删除整个项目数据');
  if (!bk) return;
  try {
    const r = await post('/api/projects/delete', {workspaceId: p.workspaceId, backup: bk.backup, alsoImages: true, alsoTranscripts: true});
    toast(`已删除项目数据：对话 ${r.headers} 条、KV ${r.kv} 行、图片 ${r.deletedImages} 张`);
    if (currentWs === p.workspaceId) {
      currentWs = null;
      $('projectHeader').textContent = '请选择左侧项目';
      $('contentArea').innerHTML = '';
    }
    await loadProjectsList();
    await loadHome(true);
  } catch (err) { toast(err.message, true); }
}

function refreshCurrent() { if (currentTab === 'chats') loadChats(); else loadImages(); }
function switchTab(tab) {
  currentTab = tab;
  $('tabChats').className = 'tab-btn' + (tab === 'chats' ? ' active' : '');
  $('tabImages').className = 'tab-btn' + (tab === 'images' ? ' active' : '');
  // 用 visibility 隐藏，避免 display:none 导致 Tab 行高度跳动
  $('chatToolbar').classList.toggle('hidden', tab !== 'chats');
  refreshCurrent();
}

function getSelectedChatIds() {
  return [...document.querySelectorAll('.chatChk:checked')].map(x => x.value);
}

function updateSelectToggleBtn() {
  const all = [...document.querySelectorAll('.chatChk')];
  const allChecked = all.length > 0 && all.every(x => x.checked);
  $('btnToggleSelect').textContent = allChecked ? '全免' : '全选';
  const hdrChk = $('chkHeaderAll');
  if (hdrChk) hdrChk.checked = allChecked;
}

function toggleSelectAll() {
  const all = [...document.querySelectorAll('.chatChk')];
  const allChecked = all.length > 0 && all.every(x => x.checked);
  all.forEach(x => x.checked = !allChecked);
  updateSelectToggleBtn();
}

function fmtDiff(c) {
  if (!c.filesChanged && !c.linesAdded && !c.linesRemoved) return '<span class="muted">-</span>';
  const parts = [];
  if (c.filesChanged) parts.push(`${c.filesChanged} 文件`);
  if (c.linesAdded) parts.push(`<span class="diff-add">+${c.linesAdded}</span>`);
  if (c.linesRemoved) parts.push(`<span class="diff-del">-${c.linesRemoved}</span>`);
  return parts.join(' ');
}

async function loadChats() {
  if (!currentWs) return;
  const q = encodeURIComponent($('chatSearch').value || '');
  chats = await api(`/api/chats?workspace=${encodeURIComponent(currentWs)}&search=${q}`);
  const rows = chats.map(c => `<tr data-chat-id="${esc(c.composerId)}">
    <td><input type="checkbox" class="chatChk" value="${esc(c.composerId)}" onchange="updateSelectToggleBtn()" /></td>
    <td>${esc(c.name)}</td>
    <td class="muted nowrap">${esc(c.unifiedMode || '-')}</td>
    <td class="nowrap" style="font-size:12px;">${fmtDiff(c)}</td>
    <td class="nowrap" style="font-size:12px;">${c.dbBytes ? fmtKB(c.dbBytes) : '<span class="muted">-</span>'}${c.dbMessageCount > 50000 ? ' <span class="badge warn" title="消息条数异常偏多，可能是 Agent 循环产生的垃圾数据">消息异常多</span>' : ''}</td>
    <td class="nowrap">${c.isArchived ? '<span class="badge neutral">已归档</span>' : '<span class="badge ok">正常</span>'}</td>
    <td class="muted nowrap">${esc(c.lastUpdatedAtIso || c.createdAtIso || '-')}</td>
  </tr>`).join('');
  const stamp = chats.length ? chats[0].dbAnalyzedAt : null;
  $('contentArea').innerHTML = `<table>
    <thead><tr>
      <th style="width:36px"><input type="checkbox" id="chkHeaderAll" onclick="toggleSelectAll()" /></th>
      <th>标题</th>
      <th class="nowrap" style="min-width:76px">模式</th>
      <th class="nowrap" style="min-width:120px">改动</th>
      <th class="nowrap" style="min-width:90px" title="数据库中该对话的消息与代码快照大小（缓存数据）">占用</th>
      <th class="nowrap">状态</th>
      <th class="nowrap">更新时间</th>
    </tr></thead>
    <tbody>${rows || '<tr><td colspan="7" class="muted">暂无对话</td></tr>'}</tbody></table>
    <p class="muted" style="margin-top:8px;">最多显示 200 条 · 右键任意对话可进行重命名、导出、归档、清理快照或删除 · ${stamp ? `占用数据统计于 ${esc(stamp)}（缓存，清理后请到首页重新分析）` : '占用未统计，请到首页开始分析'}</p>`;
  updateSelectToggleBtn();
}

async function loadImages() {
  if (!currentWs) return;
  const images = await api(`/api/images?workspace=${encodeURIComponent(currentWs)}`);
  const cards = images.map(m => `<div class="card">
    <img src="/api/image-file?path=${encodeURIComponent(m.path)}" loading="lazy" />
    <div class="fname">${esc(m.name)}</div>
    <div class="muted">${fmtKB(m.sizeBytes)} · ${esc(m.source)}</div>
    <div style="display:flex;gap:6px;margin-top:6px;">
      <button style="flex:1" data-act="openimg" data-path="${esc(m.path)}">定位文件</button>
      <button class="danger" style="flex:1" data-act="delimg" data-path="${esc(m.path)}">删除</button>
    </div>
  </div>`).join('');
  $('contentArea').innerHTML = `<p class="muted">共 ${images.length} 张</p><div class="grid">${cards || '<span class="muted">暂无图片</span>'}</div>`;
}

$('contentArea').addEventListener('contextmenu', e => {
  const tr = e.target.closest('tr[data-chat-id]');
  if (!tr) return;
  e.preventDefault();
  const id = tr.dataset.chatId;
  const c = chats.find(x => x.composerId === id);
  if (!c) return;
  const selIds = getSelectedChatIds();
  const hasSel = selIds.length > 0;
  showCtxMenu(e, [
    {label: '重命名', disabled: cursorRunning, action: () => renameChat(c)},
    {sep: true},
    {label: '导出当前项', action: () => exportChats([c.composerId])},
    {label: hasSel ? `导出选中项 (${selIds.length})` : '导出选中项', disabled: !hasSel, action: () => exportChats(selIds)},
    {sep: true},
    {label: c.isArchived ? '取消归档当前项' : '归档当前项', disabled: cursorRunning, action: () => batchArchive([c.composerId], !c.isArchived)},
    {label: hasSel ? `归档选中项 (${selIds.length})` : '归档选中项', disabled: cursorRunning || !hasSel, action: () => batchArchive(selIds, true)},
    {label: hasSel ? `取消归档选中项 (${selIds.length})` : '取消归档选中项', disabled: cursorRunning || !hasSel, action: () => batchArchive(selIds, false)},
    {sep: true},
    {label: '清理代码快照（当前项）', danger: true, disabled: cursorRunning || !c.dbCheckpointBytes, action: () => cleanChatCheckpoints([c.composerId])},
    {label: hasSel ? `清理代码快照（选中 ${selIds.length}）` : '清理代码快照（选中项）', danger: true, disabled: cursorRunning || !hasSel, action: () => cleanChatCheckpoints(selIds)},
    {sep: true},
    {label: '删除当前项', danger: true, disabled: cursorRunning, action: () => deleteChatIds([c.composerId])},
    {label: hasSel ? `删除选中项 (${selIds.length})` : '删除选中项', danger: true, disabled: cursorRunning || !hasSel, action: () => deleteChatIds(selIds)},
  ]);
});

$('contentArea').addEventListener('click', async e => {
  const btn = e.target.closest('button[data-act]');
  if (!btn) return;
  const act = btn.dataset.act;
  try {
    if (act === 'openimg') { await openFolder('file', btn.dataset.path); return; }
    if (act === 'delimg') {
      if (!(await uiConfirm('确认删除图片', '确认永久删除这张图片？删除后无法恢复。', '删除', true))) return;
      await post('/api/images/delete', {paths:[btn.dataset.path]});
      toast('图片已删除'); loadImages(); return;
    }
  } catch (err) { toast(err.message, true); }
});

async function renameChat(c) {
  try {
    const name = await uiPrompt('重命名对话', c.name);
    if (!name || !name.trim()) return;
    await post('/api/chats/edit', {id: c.composerId, name: name.trim()});
    toast('已重命名');
    loadChats();
  } catch (err) { toast(err.message, true); }
}

async function batchArchive(ids, isArchived) {
  try {
    const r = await post('/api/chats/batch-archive', {ids, isArchived});
    toast(`${isArchived ? '已归档' : '已取消归档'} ${r.updated} 条对话`);
    loadChats();
  } catch (err) { toast(err.message, true); }
}

async function deleteChatIds(ids) {
  if (!ids.length) return toast('请先勾选要删除的对话', true);
  if (!(await uiConfirm('确认删除对话', `确认删除选中的 ${ids.length} 条对话及其关联数据？\\n\\n删除后如需真正缩小 state.vscdb 文件体积，请执行顶部的“VACUUM 压缩”。`, '确认删除', true))) return;
  const bk = await askBackup('删除对话');
  if (!bk) return;
  try {
    const r = await post('/api/chats/delete', {ids, backup: bk.backup});
    toast(`已删除 ${r.headers} 条对话、${r.kv} 行 KV`);
    loadChats(); loadHome(true);
  } catch (err) { toast(err.message, true); }
}

let exportResolver = null;
function askExportImages(count) {
  const whole = !count;
  $('exportScope').textContent = whole ? '将导出整个项目的全部对话。' : `将导出选中的 ${count} 条对话。`;
  $('exportDirPath').textContent = (statusData && statusData.backupDir) || '';
  $('recRef').style.display = whole ? 'none' : '';
  $('recAll').style.display = whole ? '' : 'none';
  document.querySelector(`input[name="exportImg"][value="${whole ? 'all' : 'referenced'}"]`).checked = true;
  $('exportModal').style.display = 'flex';
  return new Promise(resolve => { exportResolver = resolve; });
}

function closeExportAsk(ok) {
  $('exportModal').style.display = 'none';
  const mode = (document.querySelector('input[name="exportImg"]:checked') || {}).value || 'referenced';
  if (exportResolver) {
    const r = exportResolver;
    exportResolver = null;
    r(ok ? mode : null);
  }
}

async function exportChats(ids, wsOverride=null) {
  const ws = wsOverride || currentWs;
  if (!ws) return;
  const sel = (ids && ids.length) ? ids : null;
  const imageMode = await askExportImages(sel ? sel.length : 0);
  if (!imageMode) return;
  try {
    const r = await post('/api/export-save', {workspaceId: ws, ids: sel, imageMode});
    toast(`导出完成：${r.filename}（${r.sizeHuman}，图片 ${r.images} 张）`);
    await openFolder('file', r.path);
  } catch (err) {
    toast(err.message, true);
  }
}

function exportSelectedOrProject() {
  if (!currentWs) return;
  const sel = getSelectedChatIds();
  exportChats(sel.length ? sel : null);
}

let importBuf = null;

function openImport() {
  importBuf = null;
  $('importFile').value = '';
  $('importFileName').textContent = '未选择文件';
  $('importFileName').classList.add('muted');
  $('importInfo').textContent = '请先选择 .zip 数据包，将显示其中包含的项目与内容。';
  $('btnDoImport').disabled = true;
  const sel = $('importTarget');
  sel.innerHTML = '<option value="">保持原项目（ZIP 内记录的项目）</option>' +
    projects.map(p => {
      const label = p.folderPath ? `${p.displayName}（${p.folderPath}）` : p.displayName;
      return `<option value="${esc(p.workspaceId)}">${esc(label)}</option>`;
    }).join('');
  $('importModal').style.display = 'flex';
}

function closeImport() {
  $('importModal').style.display = 'none';
}

async function inspectImportBuf(buf, filename='') {
  importBuf = null;
  $('btnDoImport').disabled = true;
  if (filename) {
    $('importFileName').textContent = filename;
    $('importFileName').classList.remove('muted');
  }
  try {
    const m = await api('/api/import/inspect', {method:'POST', body:buf});
    importBuf = buf;
    const names = Array.isArray(m.conversationNames) ? m.conversationNames : [];
    let namesHtml = '';
    if (names.length === 1) {
      namesHtml = `对话标题：<span>${esc(names[0])}</span><br>`;
    } else if (names.length > 1) {
      const items = names.map(n => `<div>• ${esc(n)}</div>`).join('');
      namesHtml = `包含对话（共 ${names.length} 条）：<div style="margin:2px 0 4px 6px;max-height:105px;overflow-y:auto;color:var(--text);line-height:1.55;">${items}</div>`;
    }
    $('importInfo').innerHTML =
      (filename ? `当前文件：<code>${esc(filename)}</code><br>` : '') +
      `来源项目：${esc(m.projectName || '无工作区 / 未知')}<br>` +
      namesHtml +
      `对话：${m.conversationCount} 条 · KV：${m.kvCount} 行<br>` +
      `图片：${m.imageCount} 张 · Transcript 文件：${m.transcriptFileCount} 个<br>` +
      `导出时间：${esc(m.exportedAt || '-')}`;
    $('btnDoImport').disabled = false;
  } catch (err) {
    $('importInfo').textContent = err.message;
    toast(err.message, true);
  }
}

async function inspectImport(input) {
  const file = input.files[0];
  if (!file) {
    importBuf = null;
    $('btnDoImport').disabled = true;
    $('importFileName').textContent = '未选择文件';
    $('importFileName').classList.add('muted');
    return;
  }
  await inspectImportBuf(await file.arrayBuffer(), file.name);
}

async function openImportFromBackup(name) {
  closeFullBackup();
  if (!projectsLoaded) {
    try { await loadProjectsList(); } catch {}
  }
  openImport();
  $('importInfo').textContent = `正在加载 ${name}...`;
  try {
    const res = await fetch('/api/export-backup/file?name=' + encodeURIComponent(name));
    if (!res.ok) throw new Error('读取导出包失败');
    await inspectImportBuf(await res.arrayBuffer(), name);
  } catch (err) {
    $('importInfo').textContent = err.message;
    toast(err.message, true);
  }
}

async function doImport() {
  if (!importBuf) return toast('请先选择有效的数据包', true);
  try { await loadStatus(); } catch {}
  if (cursorRunning) return uiAlertRunning('导入');
  const bk = await askBackup('导入备份包');
  if (!bk) return;
  const target = $('importTarget').value;
  const params = new URLSearchParams({
    conflict: $('importConflict').value,
    backup: bk.backup ? '1' : '0',
    images: $('importImages').checked ? '1' : '0',
    transcripts: $('importTranscripts').checked ? '1' : '0',
  });
  if (target) params.set('workspace', target);
  try {
    const r = await api('/api/import?' + params.toString(), {method:'POST', body:importBuf});
    toast(`导入完成：对话 ${r.imported_headers}（跳过 ${r.skipped_headers}），图片 ${r.restored_images}，Transcript ${r.restored_transcripts}`);
    closeImport();
    await loadProjectsList();
    if (target) selectProject(target);
    await loadHome(true);
  } catch (err) {
    toast(err.message, true);
  }
}

async function doVacuum() {
  const ok = await uiConfirm(
    'VACUUM 数据库压缩',
    '什么是 VACUUM 压缩？\\n' +
    '删除聊天记录后，SQLite 只会标记内部空闲页，state.vscdb 文件体积并不会自动变小。\\n' +
    'VACUUM 会重建整个数据库文件，真正把已删除数据占用的磁盘空间释放回系统。\\n\\n' +
    '注意事项：\\n' +
    '• 执行期间需要同盘约 1.1 倍数据库大小的空闲空间\\n' +
    '• 数据库较大时耗时较长，请勿中途关闭窗口\\n' +
    '• 执行前请确保已完全退出 Cursor',
    '开始压缩',
    false
  );
  if (!ok) return;
  const bk = await askBackup('VACUUM 压缩');
  if (!bk) return;
  try {
    const r = await post('/api/vacuum', {backup: bk.backup});
    toast(`VACUUM 完成，回收 ${fmtKB(r.reclaimed_bytes)}`);
    await loadHome(true);
  } catch (err) { toast(err.message, true); }
}

const ICON_MAX = '<svg viewBox="0 0 12 12"><rect x="1.5" y="1.5" width="9" height="9" rx="1"/></svg>';
const ICON_RESTORE = '<svg viewBox="0 0 12 12"><path d="M3.5 3.5V1.8c0-.2.1-.3.3-.3h6.4c.2 0 .3.1.3.3v6.4c0 .2-.1.3-.3.3H8.5"/><rect x="1.5" y="3.5" width="7" height="7" rx="0.8"/></svg>';
function setupWindowControls() {
  if (window.pywebview && window.pywebview.api) $('winControls').classList.add('show');
}
window.addEventListener('pywebviewready', setupWindowControls);
setupWindowControls();
function winMinimize() { if (window.pywebview && window.pywebview.api) window.pywebview.api.minimize(); }
async function winToggleMax() {
  if (window.pywebview && window.pywebview.api) {
    const maxed = await window.pywebview.api.toggle_maximize();
    $('btnWinMax').innerHTML = maxed ? ICON_RESTORE : ICON_MAX;
    $('btnWinMax').title = maxed ? '还原' : '最大化';
  }
}
function winClose() {
  if (busyActive) {
    toast('正在写入数据库，请等待当前操作完成后再关闭窗口', true);
    return;
  }
  if (window.pywebview && window.pywebview.api) window.pywebview.api.close();
}

let migrateTarget = '';
let migratePreview = null;

async function openMigrateWorkspace(preferredPath) {
  migrateTarget = '';
  migratePreview = null;
  $('migrateTargetInput').value = '';
  $('migrateCopyData').checked = true;
  $('migrateOverwrite').checked = false;
  $('migrateDeleteOld').checked = false;
  $('migrateCopyRow').style.display = 'none';
  $('migrateOverwriteRow').style.display = 'none';
  $('migrateDeleteRow').style.display = 'none';
  $('btnDoMigrate').disabled = true;
  $('migrateInfo').textContent = '请选择要迁移的工作区和新目录。新目录没有数据时可以复制旧目录数据；新目录已有数据时可以覆盖。复制或覆盖都不会决定是否删除旧目录。';
  try {
    const items = await (await fetch('/api/grok/workspaces')).json();
    if (items.error) throw new Error(items.error);
    const sel = $('migrateSource');
    if (!items.length) {
      sel.innerHTML = '<option value="">没有找到带路径的 Grok Build 工作区</option>';
    } else {
      sel.innerHTML = items.map(it => {
        const flag = it.folderExists ? '' : '（目录已不存在）';
        return `<option value="${esc(it.path)}">${esc(it.name)} · ${it.sessionCount} 个对话${flag}</option>`;
      }).join('');
      if (preferredPath) {
        const hit = items.find(it => it.path.toLowerCase() === String(preferredPath).toLowerCase());
        if (hit) sel.value = hit.path;
      }
    }
    $('migrateModal').style.display = 'flex';
  } catch (err) {
    toast(err.message, true);
  }
}

function closeMigrate() {
  $('migrateModal').style.display = 'none';
}

let migrateTypeTimer = null;
function onMigrateTargetTyped() {
  migrateTarget = ($('migrateTargetInput').value || '').trim();
  clearTimeout(migrateTypeTimer);
  migrateTypeTimer = setTimeout(() => refreshMigratePreview(), 250);
}

async function pickMigrateTarget() {
  try {
    const chosen = await browseFolder(migrateTarget || $('migrateSource').value || '');
    if (!chosen) return;
    migrateTarget = chosen;
    $('migrateTargetInput').value = chosen;
    await refreshMigratePreview();
  } catch (err) {
    toast(err.message, true);
  }
}

let migratePreviewSeq = 0;

async function refreshMigratePreview() {
  const seq = ++migratePreviewSeq;
  const prev = migratePreview;
  migratePreview = null;
  $('btnDoMigrate').disabled = true;
  const oldPath = $('migrateSource').value;
  if (!oldPath || !migrateTarget) {
    $('migrateCopyRow').style.display = 'none';
    $('migrateOverwriteRow').style.display = 'none';
    $('migrateDeleteRow').style.display = 'none';
    $('migrateCopyData').checked = true;
    $('migrateOverwrite').checked = false;
    $('migrateDeleteOld').checked = false;
    return;
  }
  try {
    const p = await post('/api/grok/migrate-preview', {oldPath, newPath: migrateTarget});
    if (seq !== migratePreviewSeq) return;
    migratePreview = p;
    const modeText = p.newHasData
      ? '新目录已有数据。可选择覆盖新目录数据，覆盖后新目录现有数据会被删除。'
      : (p.canCopy
        ? '新目录没有数据。可选择把旧目录数据复制到新目录。'
        : '新目录没有可复制的旧目录数据，将改写工作区记录，并在目标不存在时自动创建目录。');
    const delText = p.canDeleteOld ? '\\n旧目录仍在，可选择迁移后是否删除。删除旧目录与复制或覆盖互不影响。' : '';
    const conflict = p.projectConflict ? '\\n新路径的项目数据目录已存在，需要先处理后再迁移。' : '';
    $('migrateInfo').style.whiteSpace = 'pre-line';
    $('migrateInfo').textContent =
      `${modeText}\\n对话 ${p.sessionCount} 个\\n原目录：${p.oldPath}\\n新目录：${p.newPath}${delText}${conflict}`;
    $('migrateCopyRow').style.display = p.canCopy ? 'flex' : 'none';
    $('migrateOverwriteRow').style.display = p.canOverwrite ? 'flex' : 'none';
    $('migrateDeleteRow').style.display = p.canDeleteOld ? 'flex' : 'none';
    if (!prev || prev.canCopy !== p.canCopy) $('migrateCopyData').checked = true;
    if (!prev || prev.canOverwrite !== p.canOverwrite) $('migrateOverwrite').checked = false;
    if (!prev || prev.canDeleteOld !== p.canDeleteOld) $('migrateDeleteOld').checked = false;
    $('btnDoMigrate').disabled = !!p.projectConflict;
  } catch (err) {
    if (seq !== migratePreviewSeq) return;
    $('migrateCopyRow').style.display = 'none';
    $('migrateOverwriteRow').style.display = 'none';
    $('migrateDeleteRow').style.display = 'none';
    $('migrateInfo').textContent = err.message;
  }
}

async function doMigrateWorkspace() {
  if (!migratePreview) return;
  if (cursorRunning) return toast('请先完全退出 Grok Build 再迁移工作区', true);
  const del = !!$('migrateDeleteOld').checked && migratePreview.canDeleteOld;
  const copyData = !!$('migrateCopyData').checked && migratePreview.canCopy;
  const overwriteNew = !!$('migrateOverwrite').checked && migratePreview.canOverwrite;
  const ok = await uiConfirm(
    '确认迁移工作区',
    `将把工作区从\\n${migratePreview.oldPath}\\n迁移到\\n${migratePreview.newPath}\\n\\n` +
    (overwriteNew ? '将删除新目录现有数据，并用旧目录数据覆盖。\\n' : '') +
    (copyData ? '将把旧目录数据复制到新目录。\\n' : '') +
    (!copyData && !overwriteNew ? '代码目录不会复制或覆盖，只改写工作区记录。\\n' : '') +
    (del ? '迁移成功后会删除旧目录。\\n' : '迁移后会保留旧目录。\\n') +
    (del && !copyData && !overwriteNew && !migratePreview.newHasData ? '新目录目前没有这份代码数据，删除旧目录后旧目录中的代码会被删除。\\n' : '') +
    '对话正文不会改写。请确认 Grok Build 已完全退出。',
    '开始迁移',
    true
  );
  if (!ok) return;
  closeMigrate();
  try {
    const r = await post('/api/grok/migrate', {
      oldPath: migratePreview.oldPath,
      newPath: migratePreview.newPath,
      deleteOld: del,
      copyData,
      overwriteNew,
    });
    const extra = (r.overwroteNew ? '，已覆盖新目录数据' : (r.copiedFolder ? '，已复制代码到新目录' : ''))
      + (r.deletedOld ? '，已删除旧目录' : '');
    if (r.deleteError) {
      toast(`已迁移 ${r.updatedSessions} 个对话，但旧目录没有删干净：${r.deleteError}`, true);
    } else {
      toast(`已迁移 ${r.updatedSessions} 个对话到新目录${extra}`);
    }
  } catch (err) {
    toast(err.message, true);
  }
}

loadHome(false).catch(err => toast(err.message, true));
loadUsageStatus().catch(() => {});
</script>
</body>
</html>
"""


def create_server(paths: CursorPaths, host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
    """创建本地 HTTP 服务（未启动）。port=0 表示由系统分配空闲端口。"""
    allowed_media_roots = [paths.projects_dir.resolve(), paths.workspace_storage.resolve()]
    allowed_open_roots = [
        paths.roaming_cursor.resolve(),
        paths.dot_cursor.resolve(),
        Path(tempfile.gettempdir()).resolve(),
        DEFAULT_BACKUP_DIR.resolve(),
        DEFAULT_EXPORT_DIR.resolve(),
    ]

    def is_allowed_media(p: Path) -> bool:
        resolved = p.resolve()
        return any(resolved.is_relative_to(root) for root in allowed_media_roots)

    def is_allowed_open(p: Path) -> bool:
        resolved = p.resolve()
        roots = [*allowed_open_roots, get_backup_dir().resolve()]
        return any(resolved.is_relative_to(root) for root in roots)

    # state.vscdb 可能有几十 GB，同一次启动只做一次完整备份
    session_backup: dict[str, str | None] = {"path": None}
    write_lock = threading.Lock()
    write_titles: dict[str, str] = {
        "/api/chats/edit": "正在更新对话信息",
        "/api/chats/batch-archive": "正在批量更新归档状态",
        "/api/chats/delete": "正在删除选中的对话",
        "/api/projects/delete-untitled": "正在删除无标题记录",
        "/api/projects/delete-empty": "正在一键清理空项目",
        "/api/projects/delete": "正在删除整个项目数据",
        "/api/images/delete": "正在删除图片资源",
        "/api/import": "正在导入备份包",
        "/api/export-save": "正在导出备份包 (ZIP)",
        "/api/vacuum": "正在压缩数据库 (VACUUM)",
        "/api/cleanup/run": "正在清理缓存与日志",
    }
    write_titles["/api/usage/clean-orphans"] = "正在清理孤儿数据"
    write_titles["/api/usage/clean-checkpoints"] = "正在清理对话代码快照"
    write_titles["/api/full-backup/create"] = "正在创建整机全量备份"
    write_titles["/api/full-backup/restore"] = "正在还原整机全量备份"
    write_titles["/api/full-backup/delete"] = "正在删除整机备份"
    write_titles["/api/settings/backup-dir"] = "正在切换备份目录"
    write_titles["/api/db-backup/delete"] = "正在删除单库备份"
    write_titles["/api/db-backup/restore"] = "正在还原单库备份"
    write_titles["/api/export-backup/delete"] = "正在删除导出包"
    write_titles["/api/grok/migrate"] = "正在迁移工作区"
    usage_path = PROJECT_ROOT / "logs" / "usage_last.json"
    usage_state: dict[str, object] = {"running": False, "stage": "", "error": None, "startedAt": 0.0}

    def run_usage_analysis() -> None:
        usage_state.update(running=True, stage="准备中...", error=None, startedAt=time.time())

        def prog(n: int, msg: str) -> None:
            usage_state["stage"] = msg

        try:
            res = analyze_state_db(paths.state_db, progress=prog)
            save_analysis(res, usage_path)
        except Exception as exc:  # noqa: BLE001 - 将错误展示给界面
            usage_state["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            usage_state["running"] = False

    task_state: dict[str, object] = {
        "running": False,
        "title": "",
        "stage": "",
        "percent": None,
        "detail": "",
        "startedAt": 0.0,
    }

    def set_task(stage: str, detail: str = "", percent: float | None = None) -> None:
        task_state["stage"] = stage
        task_state["detail"] = detail
        task_state["percent"] = percent

    def backup_status() -> dict:
        """供前端“是否备份”弹窗使用：备份目录、所需空间、所在盘剩余空间、本次启动已有的备份。"""
        db_size = paths.state_db.stat().st_size if paths.state_db.exists() else 0
        need = db_size + 50 * 1024 * 1024
        bdir = get_backup_dir()
        enough, free = check_disk_space(bdir, need)
        existing = session_backup["path"]
        if existing and not Path(existing).exists():
            existing = None
            session_backup["path"] = None
        return {
            "backupNeedHuman": format_bytes(need),
            "backupFreeHuman": format_bytes(free),
            "backupEnough": enough,
            "sessionBackup": existing,
        }

    def backup_if_needed(flag: bool) -> str | None:
        if not flag:
            set_task("正在写入数据库...", "SQLite 正在执行写入，请勿关闭窗口或打开 Cursor", None)
            return None
        existing = session_backup["path"]
        if existing and Path(existing).exists():
            set_task("已复用本次启动的备份，正在写入数据库...", "SQLite 正在执行写入，请勿关闭窗口或打开 Cursor", None)
            return existing
        last_report = [0.0]

        def on_prog(copied: int, total: int) -> None:
            now = time.monotonic()
            if copied < total and (now - last_report[0]) < 0.2:
                return
            last_report[0] = now
            pct = round((copied / total * 100.0), 1) if total > 0 else 100.0
            set_task(
                f"第 1/2 步：正在备份 state.vscdb（{pct:.1f}%）",
                f"已复制 {format_bytes(copied)} / {format_bytes(total)}",
                pct,
            )

        dest = str(backup_state_db(paths.state_db, get_backup_dir(), on_progress=on_prog))
        session_backup["path"] = dest
        set_task("第 2/2 步：备份完成，正在写入数据库...", "SQLite 正在执行写入，请勿关闭窗口或打开 Cursor", None)
        return dest

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args) -> None:
            return

        def _send(self, status: int, body: bytes, content_type: str, extra: dict | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, status: int = HTTPStatus.OK) -> None:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self._send(status, body, "application/json; charset=utf-8")

        def _request_allowed(self) -> bool:
            # 拒绝其他网页的跨站请求与 DNS 重绑定：Host / Origin 必须指向本服务自身
            port = self.server.server_address[1]
            hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
            if (self.headers.get("Host") or "") not in hosts:
                return False
            origin = self.headers.get("Origin")
            return origin is None or origin in {f"http://{h}" for h in hosts}

        def _read_body(self) -> bytes:
            length = int(self.headers.get("Content-Length", "0") or 0)
            return self.rfile.read(length) if length > 0 else b""

        def _read_json(self) -> dict:
            raw = self._read_body()
            return json.loads(raw.decode("utf-8")) if raw else {}

        def _handle_error(self, exc: Exception) -> None:
            if isinstance(exc, CursorRunningError):
                self._json({"error": str(exc)}, HTTPStatus.CONFLICT)
            elif isinstance(exc, (DiskSpaceError, SchemaMismatchError, FileNotFoundError, ValueError, KeyError)):
                self._json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            else:
                self._json({"error": f"{type(exc).__name__}: {exc}"}, HTTPStatus.INTERNAL_SERVER_ERROR)

        def do_GET(self) -> None:
            if not self._request_allowed():
                self._json({"error": "拒绝来自非本机页面的请求"}, HTTPStatus.FORBIDDEN)
                return
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            try:
                if parsed.path == "/":
                    self._send(HTTPStatus.OK, HTML_PAGE.encode("utf-8"), "text/html; charset=utf-8")
                elif parsed.path == "/api/grok/workspaces":
                    self._json(list_grok_workspaces())
                elif parsed.path == "/api/full-backup/list":
                    bdir = get_backup_dir()
                    self._json(
                        {
                            "backupRoot": str(bdir),
                            **backup_status(),
                            "items": list_full_backups(bdir),
                            "dbBackups": list_db_backups(bdir),
                            "exports": list_export_backups(bdir),
                        }
                    )
                elif parsed.path == "/api/export-backup/file":
                    name = (qs.get("name") or [""])[0]
                    bdir = get_backup_dir().resolve()
                    target = (bdir / name).resolve()
                    if not name.startswith("export_") or not name.endswith(".zip") or target.parent != bdir or not target.is_file():
                        self._json({"error": "无效的导出包文件"}, HTTPStatus.BAD_REQUEST)
                        return
                    data = target.read_bytes()
                    self.send_response(HTTPStatus.OK)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                elif parsed.path == "/api/usage/status":
                    self._json(
                        {
                            "running": bool(usage_state["running"]),
                            "stage": usage_state["stage"],
                            "error": usage_state["error"],
                            "startedAt": usage_state["startedAt"],
                            "result": load_analysis(usage_path),
                        }
                    )
                elif parsed.path == "/api/task/status":
                    started = float(task_state["startedAt"] or 0.0)
                    self._json(
                        {
                            "running": bool(task_state["running"]),
                            "title": task_state["title"],
                            "stage": task_state["stage"],
                            "percent": task_state["percent"],
                            "detail": task_state["detail"],
                            "elapsedSec": round(time.time() - started, 1) if task_state["running"] and started else 0,
                        }
                    )
                elif parsed.path == "/api/status":
                    rep = run_doctor(paths.state_db)
                    self._json(
                        {
                            "cursorRunning": rep.cursor_running,
                            "cursorPids": rep.cursor_pids,
                            "stateDbSize": rep.state_db_size,
                            "stateDbSizeHuman": format_bytes(rep.state_db_size),
                            "freeSpaceHuman": format_bytes(rep.free_space_bytes),
                            "enoughForVacuum": rep.enough_for_vacuum,
                            "schemaOk": rep.schema_ok,
                            "schemaMessage": rep.schema_message,
                            "backupDir": str(get_backup_dir()),
                            **backup_status(),
                        }
                    )
                elif parsed.path == "/api/cleanup/scan":
                    cats = build_cleanup_categories(paths)
                    cache_bytes = sum(c.size_bytes for c in cats if c.group == "cache")
                    inspect_bytes = sum(c.size_bytes for c in cats if c.group == "inspect")
                    state_db_bytes = dir_size_bytes(paths.state_db)
                    projects_bytes = dir_size_bytes(paths.projects_dir)
                    ws_bytes = dir_size_bytes(paths.workspace_storage)
                    snap_bytes = next((c.size_bytes for c in cats if c.id == "snapshots"), 0)
                    ext_bytes = next((c.size_bytes for c in cats if c.id == "extensions"), 0)
                    total_bytes = state_db_bytes + projects_bytes + ws_bytes + cache_bytes + inspect_bytes
                    self._json(
                        {
                            "categories": [c.to_dict() for c in cats],
                            "stateDbBytes": state_db_bytes,
                            "stateDbHuman": format_bytes(state_db_bytes),
                            "projectsBytes": projects_bytes + ws_bytes,
                            "projectsHuman": format_bytes(projects_bytes + ws_bytes),
                            "snapshotsBytes": snap_bytes,
                            "extensionsBytes": ext_bytes,
                            "cacheTotalBytes": cache_bytes,
                            "cacheTotalHuman": format_bytes(cache_bytes),
                            "inspectTotalBytes": inspect_bytes,
                            "inspectTotalHuman": format_bytes(inspect_bytes),
                            "totalBytes": total_bytes,
                            "totalHuman": format_bytes(total_bytes),
                        }
                    )
                elif parsed.path == "/api/projects":
                    # 占用数据来自缓存（logs/usage_last.json），会附带统计日期
                    usage = load_analysis(usage_path) or {}
                    ws_map = usage.get("workspaces", {})
                    stamp = usage.get("analyzedAt")
                    ts_map = last_updated_by_workspace(paths.state_db)
                    out = []
                    for p in scan_projects(paths):
                        d = p.to_dict()
                        d["dbBytes"] = ws_map.get(p.workspace_id, {}).get("bytes", 0)
                        d["dbAnalyzedAt"] = stamp
                        ts_ms = ts_map.get(p.workspace_id, 0)
                        d["lastUpdatedAt"] = ts_ms
                        d["lastUpdatedStr"] = (
                            time.strftime("%Y-%m-%d %H:%M", time.localtime(ts_ms / 1000))
                            if ts_ms > 0
                            else ""
                        )
                        out.append(d)
                    self._json(out)
                elif parsed.path == "/api/chats":
                    ws = qs.get("workspace", [None])[0] or None
                    search = qs.get("search", [None])[0] or None
                    convs = list_conversations(paths.state_db, workspace_id=ws, search=search, limit=200)
                    usage = load_analysis(usage_path) or {}
                    comp_map = {c["composerId"]: c for c in usage.get("composers", [])}
                    stamp = usage.get("analyzedAt")
                    rows = []
                    for c in convs:
                        d = c.to_dict()
                        u = comp_map.get(c.composer_id, {})
                        d["dbBytes"] = u.get("totalBytes", 0)
                        d["dbMessageCount"] = u.get("messageCount", 0)
                        d["dbCheckpointBytes"] = u.get("checkpointBytes", 0)
                        d["dbAnalyzedAt"] = stamp
                        rows.append(d)
                    self._json(rows)
                elif parsed.path == "/api/images":
                    ws = qs.get("workspace", [None])[0] or None
                    self._json([m.to_dict() for m in list_project_images(paths, workspace_id=ws)])
                elif parsed.path == "/api/image-file":
                    img = Path(qs.get("path", [""])[0])
                    if not img.is_file() or not is_allowed_media(img):
                        self._json({"error": "图片不存在或不在允许范围内"}, HTTPStatus.FORBIDDEN)
                        return
                    mime, _ = mimetypes.guess_type(str(img))
                    self._send(HTTPStatus.OK, img.read_bytes(), mime or "application/octet-stream")
                elif parsed.path == "/api/export":
                    ws = qs.get("workspace", [None])[0] or None
                    ids_raw = qs.get("ids", [""])[0].strip()
                    composer_ids = [x for x in ids_raw.split(",") if x] if ids_raw else None
                    name = _export_zip_name(paths, ws, composer_ids)
                    with tempfile.TemporaryDirectory() as tmp:
                        out_zip = Path(tmp) / name
                        export_bundle(paths, out_zip, workspace_id=ws, composer_ids=composer_ids)
                        data = out_zip.read_bytes()
                    self._send(
                        HTTPStatus.OK,
                        data,
                        "application/zip",
                        {"Content-Disposition": f'attachment; filename="{name}"'},
                    )
                else:
                    self._json({"error": "Not Found"}, HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._handle_error(exc)

        def do_POST(self) -> None:
            if not self._request_allowed():
                self._json({"error": "拒绝来自非本机页面的请求"}, HTTPStatus.FORBIDDEN)
                return
            path = urlparse(self.path).path
            if path not in write_titles:
                self._do_post()
                return
            if not write_lock.acquire(blocking=False):
                self._json(
                    {"error": "已有写操作正在进行（可能正在备份数据库），请等它完成后再试"},
                    HTTPStatus.CONFLICT,
                )
                return
            task_state["running"] = True
            task_state["title"] = write_titles[path]
            task_state["stage"] = "准备执行..."
            task_state["percent"] = None
            task_state["detail"] = "请勿关闭窗口或打开 Cursor"
            task_state["startedAt"] = time.time()
            try:
                self._do_post()
            finally:
                task_state["running"] = False
                task_state["percent"] = None
                write_lock.release()

        def _do_post(self) -> None:
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            try:
                if parsed.path == "/api/cleanup/run":
                    body = self._read_json()
                    dry_run = bool(body.get("dryRun", False))
                    if not dry_run:
                        assert_cursor_not_running()
                    res = clean_categories(paths, list(body.get("ids", [])), dry_run=dry_run)
                    self._json(res)
                elif parsed.path == "/api/chats/edit":
                    assert_cursor_not_running()
                    body = self._read_json()
                    ok = edit_conversation(
                        paths.state_db,
                        body["id"],
                        name=body.get("name"),
                        is_archived=body.get("isArchived"),
                        workspace_id=body.get("workspaceId"),
                    )
                    self._json({"ok": ok})
                elif parsed.path == "/api/chats/batch-archive":
                    assert_cursor_not_running()
                    body = self._read_json()
                    is_archived = bool(body.get("isArchived", True))
                    updated = 0
                    for cid in list(body.get("ids", [])):
                        if edit_conversation(paths.state_db, cid, is_archived=is_archived):
                            updated += 1
                    self._json({"updated": updated, "isArchived": is_archived})
                elif parsed.path == "/api/chats/delete":
                    assert_cursor_not_running()
                    body = self._read_json()
                    backup = backup_if_needed(bool(body.get("backup", False)))
                    res = delete_conversations(paths.state_db, list(body.get("ids", [])), dry_run=False)
                    self._json({**res, "backup": backup})
                elif parsed.path == "/api/settings/backup-dir":
                    body = self._read_json()
                    raw = str(body.get("path") or "").strip()
                    new_dir = Path(raw)
                    if not raw or not new_dir.is_absolute():
                        raise ValueError("请输入有效的绝对目录路径（例如 E:\\CursorBackups）")
                    old_dir = get_backup_dir()
                    migrate = body.get("migrate")  # None / "move" / "keep"
                    items = collect_backup_items(old_dir) if old_dir.resolve() != new_dir.resolve() else []
                    if items and migrate not in ("move", "keep"):
                        total = sum(
                            (p.stat().st_size if p.is_file() else sum(f.stat().st_size for f in p.rglob("*") if f.is_file()))
                            for p in items
                        )
                        self._json(
                            {
                                "needsChoice": True,
                                "oldDir": str(old_dir),
                                "newDir": str(new_dir),
                                "count": len(items),
                                "sizeHuman": format_bytes(total),
                            }
                        )
                        return
                    migrated = None
                    if items and migrate == "move":
                        total_bytes = sum(
                            (p.stat().st_size if p.is_file() else sum(f.stat().st_size for f in p.rglob("*") if f.is_file()))
                            for p in items
                        )
                        new_dir.mkdir(parents=True, exist_ok=True)
                        ok, free = check_disk_space(new_dir, total_bytes + 50 * 1024 * 1024)
                        if not ok:
                            raise DiskSpaceError(
                                f"新目录所在磁盘空间不足：需要约 {format_bytes(total_bytes)}，当前可用 {format_bytes(free)}"
                            )
                        migrated = migrate_backups(old_dir, new_dir, on_progress=set_task)
                    saved = set_backup_dir(str(new_dir))
                    session_backup["path"] = None
                    self._json({"needsChoice": False, "backupDir": str(saved), "migrated": migrated, **backup_status()})
                elif parsed.path == "/api/db-backup/delete":
                    body = self._read_json()
                    name = str(body.get("name") or "")
                    bdir = get_backup_dir().resolve()
                    target = (bdir / name).resolve()
                    if not name.startswith("state.vscdb.") or not name.endswith(".bak") or target.parent != bdir or not target.is_file():
                        raise ValueError("无效的单库备份文件")
                    target.unlink()
                    for suffix in ("-wal", "-shm"):
                        Path(str(target) + suffix).unlink(missing_ok=True)
                    if session_backup["path"] == str(target):
                        session_backup["path"] = None
                    self._json({"deleted": name})
                elif parsed.path == "/api/db-backup/restore":
                    assert_cursor_not_running()
                    body = self._read_json()
                    name = str(body.get("name") or "")
                    bdir = get_backup_dir().resolve()
                    target = (bdir / name).resolve()
                    if not name.startswith("state.vscdb.") or not name.endswith(".bak") or target.parent != bdir or not target.is_file():
                        raise ValueError("无效的单库备份文件")
                    res = restore_db_backup(paths, target, on_progress=set_task)
                    self._json(res)
                elif parsed.path == "/api/export-backup/delete":
                    body = self._read_json()
                    name = str(body.get("name") or "")
                    bdir = get_backup_dir().resolve()
                    target = (bdir / name).resolve()
                    if not name.startswith("export_") or not name.endswith(".zip") or target.parent != bdir or not target.is_file():
                        raise ValueError("无效的导出包文件")
                    target.unlink()
                    self._json({"deleted": name})
                elif parsed.path == "/api/full-backup/create":
                    running = bool(detect_cursor_processes())
                    res = create_full_backup(
                        paths, get_backup_dir(), on_progress=set_task, cursor_running=running
                    )
                    self._json(res)
                elif parsed.path == "/api/full-backup/restore":
                    assert_cursor_not_running()
                    body = self._read_json()
                    bid = str(body.get("id") or "")
                    bdir = get_backup_dir().resolve()
                    target_dir = (bdir / bid).resolve()
                    if not bid.startswith("full_") or target_dir.parent != bdir or not target_dir.is_dir():
                        raise ValueError("无效的整机备份 ID")
                    res = restore_full_backup(paths, target_dir, on_progress=set_task)
                    self._json(res)
                elif parsed.path == "/api/full-backup/delete":
                    body = self._read_json()
                    bid = str(body.get("id") or "")
                    bdir = get_backup_dir().resolve()
                    target_dir = (bdir / bid).resolve()
                    if not bid.startswith("full_") or target_dir.parent != bdir or not target_dir.is_dir():
                        raise ValueError("无效的整机备份 ID")
                    set_task("正在删除整机备份目录...", str(target_dir), None)
                    shutil.rmtree(target_dir)
                    self._json({"deleted": bid})
                elif parsed.path == "/api/usage/start":
                    if usage_state["running"]:
                        self._json({"started": False, "reason": "分析已在进行中"})
                    else:
                        threading.Thread(target=run_usage_analysis, daemon=True).start()
                        self._json({"started": True})
                elif parsed.path == "/api/usage/clean-orphans":
                    body = self._read_json()
                    dry_run = bool(body.get("dryRun", False))
                    cached = load_analysis(usage_path)
                    if not cached:
                        raise ValueError("请先运行一次“开始分析”，再清理孤儿数据")
                    if not dry_run:
                        assert_cursor_not_running()
                    owner_ids = list(cached.get("orphanOwnerIds", []))
                    if dry_run:
                        self._json(clean_orphans(paths.state_db, owner_ids, dry_run=True))
                        return
                    backup = backup_if_needed(bool(body.get("backup", False)))
                    self._json({**clean_orphans(paths.state_db, owner_ids, dry_run=False), "backup": backup})
                elif parsed.path == "/api/usage/clean-checkpoints":
                    body = self._read_json()
                    ids = [str(x) for x in (body.get("composerIds") or [])]
                    if body.get("composerId"):
                        ids.append(str(body["composerId"]))
                    if not ids:
                        raise ValueError("未指定对话")
                    dry_run = bool(body.get("dryRun", False))
                    if dry_run:
                        results = [clean_checkpoints(paths.state_db, cid, dry_run=True) for cid in ids]
                        self._json({"dryRun": True, "conversationCount": len(ids), "rows": sum(r["rows"] for r in results)})
                        return
                    assert_cursor_not_running()
                    backup = backup_if_needed(bool(body.get("backup", False)))
                    results = [clean_checkpoints(paths.state_db, cid, dry_run=False) for cid in ids]
                    self._json(
                        {
                            "dryRun": False,
                            "conversationCount": len(ids),
                            "rows": sum(r["rows"] for r in results),
                            "backup": backup,
                        }
                    )
                elif parsed.path == "/api/projects/delete-empty":
                    body = self._read_json()
                    dry_run = bool(body.get("dryRun", False))
                    if not dry_run:
                        assert_cursor_not_running()
                    projs = scan_projects(paths)
                    all_convs = list_conversations(paths.state_db)
                    by_ws: dict[str, list] = {}
                    for c in all_convs:
                        by_ws.setdefault(c.workspace_id or "", []).append(c)
                    # 含消息或代码快照的无标题对话不算空记录，不参与一键清理
                    content_ids = composers_with_content(
                        paths.state_db,
                        [c.composer_id for c in all_convs if c.name == "(无标题)"],
                    )
                    target_ws: list[str] = []
                    target_ids: list[str] = []
                    for p in projs:
                        ws_convs = by_ws.get(p.workspace_id, [])
                        if (
                            ws_convs
                            and p.image_count == 0
                            and p.transcript_count == 0
                            and all(c.name == "(无标题)" and c.composer_id not in content_ids for c in ws_convs)
                        ):
                            target_ws.append(p.workspace_id)
                            target_ids.extend(c.composer_id for c in ws_convs)
                    if dry_run:
                        self._json({"projectCount": len(target_ws), "conversationCount": len(target_ids)})
                        return
                    backup = backup_if_needed(bool(body.get("backup", False))) if target_ids else None
                    res = delete_conversations(paths.state_db, target_ids, dry_run=False) if target_ids else {"headers": 0, "kv": 0}
                    self._json({"projectCount": len(target_ws), **res, "backup": backup})
                elif parsed.path == "/api/projects/delete-untitled":
                    body = self._read_json()
                    dry_run = bool(body.get("dryRun", False))
                    if not dry_run:
                        assert_cursor_not_running()
                    ws_id = str(body.get("workspaceId") or "")
                    if not ws_id:
                        raise ValueError("缺少 workspaceId")
                    convs = list_conversations(paths.state_db, workspace_id=ws_id)
                    untitled_ids = [c.composer_id for c in convs if c.name == "(无标题)"]
                    # 只删空的无标题记录；含消息或代码快照的保留，并在结果里报告数量
                    kept_ids = composers_with_content(paths.state_db, untitled_ids)
                    deletable_ids = [cid for cid in untitled_ids if cid not in kept_ids]
                    if dry_run:
                        self._json({"deletable": len(deletable_ids), "kept": len(kept_ids)})
                        return
                    if not deletable_ids:
                        self._json({"headers": 0, "kv": 0, "backup": None, "kept": len(kept_ids)})
                        return
                    backup = backup_if_needed(bool(body.get("backup", False)))
                    res = delete_conversations(paths.state_db, deletable_ids, dry_run=False)
                    self._json({**res, "backup": backup, "kept": len(kept_ids)})
                elif parsed.path == "/api/projects/delete":
                    assert_cursor_not_running()
                    body = self._read_json()
                    ws_id = str(body.get("workspaceId") or "")
                    if not ws_id:
                        raise ValueError("缺少 workspaceId")
                    convs = list_conversations(paths.state_db, workspace_id=ws_id)
                    all_ids = [c.composer_id for c in convs]
                    backup = backup_if_needed(bool(body.get("backup", False))) if all_ids else None
                    db_res = delete_conversations(paths.state_db, all_ids, dry_run=False) if all_ids else {"headers": 0, "kv": 0}
                    deleted_transcripts = 0
                    if body.get("alsoTranscripts", True):
                        ws_info = load_workspaces(paths).get(ws_id)
                        if ws_info and ws_info.project_dir:
                            t_dir = ws_info.project_dir / "agent-transcripts"
                            if t_dir.exists() and t_dir.is_dir():
                                for child in list(t_dir.iterdir()):
                                    if child.is_dir():
                                        shutil.rmtree(child, ignore_errors=True)
                                    else:
                                        child.unlink(missing_ok=True)
                                    deleted_transcripts += 1
                    img_res = {"deleted_files": 0, "freed_bytes": 0}
                    if body.get("alsoImages", True):
                        imgs = list_project_images(paths, workspace_id=ws_id)
                        img_res = delete_media_files([m.path for m in imgs], dry_run=False)
                    self._json(
                        {
                            "headers": db_res["headers"],
                            "kv": db_res["kv"],
                            "deletedTranscripts": deleted_transcripts,
                            "deletedImages": img_res["deleted_files"],
                            "freedImageBytes": img_res["freed_bytes"],
                            "backup": backup,
                        }
                    )
                elif parsed.path == "/api/images/delete":
                    body = self._read_json()
                    targets = [Path(p) for p in body.get("paths", [])]
                    safe = [p for p in targets if is_allowed_media(p)]
                    if len(safe) != len(targets):
                        raise ValueError("包含不在允许范围内的路径，已拒绝删除")
                    self._json(delete_media_files(safe, dry_run=False))
                elif parsed.path == "/api/import/inspect":
                    raw = self._read_body()
                    with tempfile.TemporaryDirectory() as tmp:
                        bundle = Path(tmp) / "upload.zip"
                        bundle.write_bytes(raw)
                        m = read_bundle_manifest(bundle)
                    self._json(
                        {
                            "projectName": m.get("projectName"),
                            "folderPath": m.get("folderPath"),
                            "workspaceId": m.get("workspaceId"),
                            "conversationCount": m.get("conversationCount", 0),
                            "conversationNames": m.get("conversationNames", []),
                            "kvCount": m.get("kvCount", 0),
                            "imageCount": m.get("imageCount", 0),
                            "transcriptFileCount": m.get("transcriptFileCount", 0),
                            "exportedAt": m.get("exportedAt"),
                        }
                    )
                elif parsed.path == "/api/export-save":
                    body = self._read_json()
                    ws = body.get("workspaceId") or None
                    ids_raw = body.get("ids")
                    composer_ids = [str(x) for x in ids_raw if x] if ids_raw else None
                    ts = time.strftime("%Y%m%d_%H%M%S")
                    name = _export_zip_name(paths, ws, composer_ids, ts=ts)
                    export_dir = get_backup_dir()
                    export_dir.mkdir(parents=True, exist_ok=True)
                    out_zip = export_dir / name
                    image_mode = str(body.get("imageMode") or "referenced")
                    set_task("正在打包对话、图片与 Transcript...", f"目标文件：{out_zip}", None)
                    res = export_bundle(
                        paths, out_zip, workspace_id=ws, composer_ids=composer_ids, image_mode=image_mode
                    )
                    self._json(
                        {
                            "path": str(out_zip),
                            "filename": name,
                            "images": res["images"],
                            "sizeBytes": out_zip.stat().st_size,
                            "sizeHuman": format_bytes(out_zip.stat().st_size),
                        }
                    )
                elif parsed.path == "/api/import":
                    assert_cursor_not_running()
                    ws = qs.get("workspace", [None])[0] or None
                    if ws and ws not in load_workspaces(paths):
                        raise ValueError("目标项目不存在，请重新选择")
                    conflict = qs.get("conflict", ["skip"])[0]
                    if conflict not in ("skip", "overwrite"):
                        raise ValueError("冲突策略只能是 skip 或 overwrite")
                    restore_images = qs.get("images", ["1"])[0] == "1"
                    restore_transcripts = qs.get("transcripts", ["1"])[0] == "1"
                    backup = backup_if_needed(qs.get("backup", ["0"])[0] == "1")
                    raw = self._read_body()
                    with tempfile.TemporaryDirectory() as tmp:
                        bundle = Path(tmp) / "upload.zip"
                        bundle.write_bytes(raw)
                        res = import_bundle(
                            paths,
                            bundle,
                            target_workspace_id=ws,
                            conflict=conflict,
                            restore_images=restore_images,
                            restore_transcripts=restore_transcripts,
                        )
                    self._json({**res, "backup": backup, "targetWorkspaceId": ws})
                elif parsed.path == "/api/vacuum":
                    assert_cursor_not_running()
                    body = self._read_json()
                    backup = backup_if_needed(bool(body.get("backup", False)))
                    db_size = paths.state_db.stat().st_size if paths.state_db.exists() else 0
                    set_task(
                        "正在执行 SQLite VACUUM 压缩（无百分比进度，请耐心等待）",
                        f"数据库约 {format_bytes(db_size)}，临时文件位于备份目录，几十 GB 通常需要数分钟至十几分钟",
                        None,
                    )
                    self._json({**vacuum_db(paths.state_db, temp_dir=get_backup_dir()), "backup": backup})
                elif parsed.path == "/api/pick-folder":
                    body = self._read_json()
                    chosen = pick_folder_dialog(str(body.get("initial") or ""))
                    self._json({"path": chosen})
                elif parsed.path == "/api/grok/migrate-preview":
                    body = self._read_json()
                    self._json(
                        preview_workspace_migration(
                            str(body.get("oldPath") or ""),
                            str(body.get("newPath") or ""),
                            workspace_storage=paths.workspace_storage,
                        )
                    )
                elif parsed.path == "/api/grok/migrate":
                    assert_cursor_not_running()
                    try:
                        assert_grok_store_idle()
                    except RuntimeError as exc:
                        raise ValueError(str(exc)) from exc
                    body = self._read_json()
                    res = migrate_workspace(
                        str(body.get("oldPath") or ""),
                        str(body.get("newPath") or ""),
                        delete_old=bool(body.get("deleteOld", False)),
                        copy_data=bool(body.get("copyData", True)),
                        overwrite_new=bool(body.get("overwriteNew", False)),
                        workspace_storage=paths.workspace_storage,
                        backup_root=get_backup_dir(),
                        on_progress=set_task,
                    )
                    self._json(res)
                elif parsed.path == "/api/open-folder":
                    body = self._read_json()
                    target = _resolve_open_target(
                        paths,
                        kind=str(body.get("kind") or ""),
                        workspace_id=body.get("workspaceId"),
                        raw_path=body.get("path"),
                        is_allowed_media=is_allowed_media,
                        is_allowed_open=is_allowed_open,
                    )
                    _open_in_explorer(target)
                    self._json({"opened": str(target)})
                else:
                    self._json({"error": "Not Found"}, HTTPStatus.NOT_FOUND)
            except Exception as exc:
                self._handle_error(exc)

    server = ThreadingHTTPServer((host, port), Handler)
    server.is_busy = lambda: bool(task_state["running"])  # type: ignore[attr-defined]
    return server


def _resolve_open_target(
    paths: CursorPaths,
    *,
    kind: str,
    workspace_id: str | None,
    raw_path: str | None,
    is_allowed_media,
    is_allowed_open,
) -> Path:
    if kind == "global_storage":
        target = paths.global_storage
    elif kind == "backup_dir":
        bdir = get_backup_dir()
        bdir.mkdir(parents=True, exist_ok=True)
        target = bdir
    elif kind == "project_folder":
        ws = load_workspaces(paths).get(workspace_id or "")
        if not ws or not ws.folder_path:
            raise FileNotFoundError("该项目没有对应的本地目录")
        target = Path(ws.folder_path)
    elif kind == "cursor_project_dir":
        ws = load_workspaces(paths).get(workspace_id or "")
        if not ws:
            raise FileNotFoundError("未找到项目存储目录")
        target = ws.project_dir or ws.workspace_storage_dir
        if not target:
            raise FileNotFoundError("该项目暂无 Cursor 本地存储目录")
    elif kind == "file":
        target = Path(raw_path or "")
        if not target.exists() or not (is_allowed_media(target) or is_allowed_open(target)):
            raise ValueError("文件不存在或不在允许范围内")
    elif kind == "category_path":
        target = Path(raw_path or "")
        if not target.exists() or not is_allowed_open(target):
            raise ValueError("目录不存在或不在允许范围内")
    else:
        raise ValueError(f"不支持的打开类型: {kind}")

    if not target.exists():
        raise FileNotFoundError(f"目录不存在: {target}")
    return target


def pick_folder_dialog(initial_dir: str = "") -> str:
    """弹出系统文件夹选择框。独立进程运行，避免卡住本地服务线程。"""
    script = (
        "import ctypes, sys\n"
        "if sys.platform == 'win32':\n"
        "    try:\n"
        "        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))\n"
        "    except Exception:\n"
        "        try:\n"
        "            ctypes.windll.shcore.SetProcessDpiAwareness(2)\n"
        "        except Exception:\n"
        "            try:\n"
        "                ctypes.windll.user32.SetProcessDPIAware()\n"
        "            except Exception:\n"
        "                pass\n"
        "from tkinter import PhotoImage, Tk, filedialog\n"
        "root = Tk()\n"
        "root.withdraw()\n"
        "root.attributes('-topmost', True)\n"
        "try:\n"
        "    icon = PhotoImage(width=32, height=32)\n"
        "    icon.put('#0284c7', to=(2, 2, 30, 30))\n"
        "    icon.put('#ffffff', to=(7, 9, 15, 12))\n"
        "    icon.put('#ffffff', to=(7, 11, 25, 24))\n"
        "    icon.put('#0284c7', to=(10, 16, 22, 18))\n"
        "    icon.put('#0284c7', to=(10, 20, 18, 22))\n"
        "    root.iconphoto(True, icon)\n"
        "except Exception:\n"
        "    pass\n"
        "chosen = filedialog.askdirectory(initialdir=sys.argv[1] if len(sys.argv) > 1 else '')\n"
        "sys.stdout.write(chosen or '')\n"
    )
    initial = initial_dir.strip()
    if initial and not Path(initial).is_dir():
        parent = str(Path(initial).parent)
        initial = parent if Path(parent).is_dir() else ""
    proc = subprocess.run(
        [sys.executable, "-c", script, initial],
        capture_output=True,
        text=True,
        timeout=600,
    )
    if proc.returncode != 0:
        err = (proc.stderr or "").strip() or "无法打开文件夹选择框"
        raise RuntimeError(err)
    return (proc.stdout or "").strip()


def _open_in_explorer(target: Path) -> None:
    if sys.platform == "win32":
        if target.is_file():
            # 不能用列表传参：路径含空格/括号时 Python 会把整个 "/select,..." 加引号，Explorer 解析失败会回退打开「文档」
            subprocess.Popen(f'explorer /select,"{target}"')
        else:
            os.startfile(str(target))
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(target)] if target.is_file() else ["open", str(target)])
    else:
        subprocess.Popen(["xdg-open", str(target.parent if target.is_file() else target)])


def _find_edge_or_chrome() -> str | None:
    """查找 Edge / Chrome 可执行文件，用于无额外依赖的应用窗口模式。"""
    candidates = [
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / r"Microsoft\Edge\Application\msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / r"Microsoft\Edge\Application\msedge.exe",
        Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / r"Google\Chrome\Application\chrome.exe",
        Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / r"Google\Chrome\Application\chrome.exe",
    ]
    for c in candidates:
        if c.is_file():
            return str(c)
    return None


def run_desktop(paths: CursorPaths) -> None:
    """以独立桌面窗口运行：优先 pywebview（WebView2），其次 Edge/Chrome 应用模式。关闭窗口即退出。"""
    server = create_server(paths)
    port = server.server_address[1]
    url = f"http://127.0.0.1:{port}/"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        try:
            import webview  # type: ignore
        except ImportError:
            webview = None

        if webview is not None:
            win_ref: dict[str, object] = {"win": None, "maximized": False}

            class WindowApi:
                def minimize(self) -> None:
                    win = win_ref["win"]
                    if win is not None:
                        win.minimize()

                def toggle_maximize(self) -> bool:
                    win = win_ref["win"]
                    if win is None:
                        return False
                    if win_ref["maximized"]:
                        win.restore()
                        win_ref["maximized"] = False
                    else:
                        win.maximize()
                        win_ref["maximized"] = True
                    return bool(win_ref["maximized"])

                def close(self) -> bool:
                    if getattr(server, "is_busy", lambda: False)():
                        return False
                    win = win_ref["win"]
                    if win is not None:
                        win.destroy()
                    return True

                def pick_folder(self, initial_dir: str = "") -> str:
                    win = win_ref["win"]
                    if win is None:
                        return ""
                    dlg_type = getattr(getattr(webview, "FileDialog", None), "FOLDER", None) or webview.FOLDER_DIALOG
                    res = win.create_file_dialog(dlg_type, directory=initial_dir or str(get_backup_dir()))
                    if res and len(res) > 0:
                        return str(res[0])
                    return ""

            win = webview.create_window(
                "Cursor Data Manager",
                url,
                width=1060,
                height=740,
                min_size=(860, 600),
                frameless=True,
                easy_drag=False,
                js_api=WindowApi(),
            )
            win_ref["win"] = win
            webview.start()
            return

        browser = _find_edge_or_chrome()
        if browser:
            profile = Path(tempfile.gettempdir()) / "cursor-data-manager-profile"
            proc = subprocess.Popen(
                [browser, f"--app={url}", f"--user-data-dir={profile}", "--window-size=1060,740"]
            )
            proc.wait()
            return

        webbrowser.open(url)
        print(f"未找到独立窗口组件，已在默认浏览器中打开：{url}")
        print("按 Ctrl+C 退出。")
        thread.join()
    finally:
        server.shutdown()
        server.server_close()


def run_browser(paths: CursorPaths) -> None:
    """在默认浏览器中打开（调试用），按 Ctrl+C 退出。"""
    server = create_server(paths, port=8765)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    print(f"Cursor Data Manager Web UI 已启动: {url}")
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nWeb UI 已停止。")
    finally:
        server.server_close()
