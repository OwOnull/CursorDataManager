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
    delete_conversations,
    edit_conversation,
    list_conversations,
    vacuum_db,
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
from cursor_data_manager.transfer import export_bundle, import_bundle, read_bundle_manifest


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BACKUP_DIR = PROJECT_ROOT / "backups"


HTML_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Cursor Data Manager</title>
<style>
  :root {
    --bg:#ffffff; --panel:#f8fafc; --panel2:#f1f5f9; --border:#e2e8f0;
    --text:#0f172a; --muted:#64748b; --accent:#0284c7; --accent-soft:#e0f2fe;
    --ok-bg:#dcfce7; --ok-fg:#166534; --warn-bg:#fee2e2; --warn-fg:#991b1b;
    --amber-bg:#fef3c7; --amber-fg:#92400e;
  }
  * { box-sizing:border-box; }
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
  #projectList { flex:1; overflow-y:auto; }
  .list-loading { display:flex; align-items:center; justify-content:center; height:200px; color:var(--muted); font-size:13px; }
  main { overflow-y:auto; padding:14px 18px; }
  .proj { padding:10px 12px; border-bottom:1px solid var(--border); cursor:pointer; background:transparent; transition:background .1s; }
  .proj:hover { background:#e2e8f0; }
  .proj.active { background:var(--accent-soft); box-shadow:inset 3px 0 0 var(--accent); }
  .proj-name { font-weight:600; font-size:13px; white-space:nowrap; overflow:hidden; text-overflow:ellipsis; }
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
  .modal-body label.field { display:flex; flex-direction:column; gap:6px; font-size:13px; }
  .modal-body select, .modal-body input[type=file] { font-size:13px; padding:6px 8px; border:1px solid var(--border); border-radius:7px; background:#fff; }
  .modal-foot { display:flex; justify-content:flex-end; gap:8px; padding:12px 18px; border-top:1px solid var(--border); background:var(--panel); }
  .info-box { background:var(--panel2); border:1px solid var(--border); border-radius:8px; padding:10px 12px; font-size:12px; color:var(--muted); line-height:1.7; }
  .usage-panel { margin:18px 0 16px; }
  .usage-head { display:flex; justify-content:space-between; align-items:center; gap:12px; }
  .busy-mask { position:fixed; inset:0; background:rgba(15,23,42,.42); display:none; align-items:center; justify-content:center; z-index:60; }
  .busy-box { background:#fff; border-radius:12px; padding:22px 26px; width:460px; max-width:92vw; box-shadow:0 16px 40px rgba(15,23,42,.24); font-size:13px; line-height:1.6; display:flex; flex-direction:column; gap:12px; }
  .busy-head { display:flex; align-items:center; gap:12px; }
  .busy-title { font-size:15px; font-weight:600; color:var(--text); }
  .busy-stage { font-size:12px; color:var(--muted); }
  .busy-bar { width:100%; height:8px; background:#e2e8f0; border-radius:999px; overflow:hidden; position:relative; }
  .busy-bar-fill { height:100%; width:0%; background:var(--accent); border-radius:999px; transition:width .25s ease; }
  .busy-bar.indeterminate .busy-bar-fill { width:38%; position:absolute; animation:busySlide 1.2s ease-in-out infinite; }
  @keyframes busySlide { 0% { left:-40%; } 100% { left:100%; } }
  .busy-meta { display:flex; justify-content:space-between; font-size:12px; color:var(--muted); font-variant-numeric:tabular-nums; }
  .busy-warn { background:#fffbeb; border:1px solid #fde68a; color:#92400e; border-radius:8px; padding:8px 10px; font-size:12px; line-height:1.5; }
  .spinner { width:22px; height:22px; flex-shrink:0; border:3px solid var(--border); border-top-color:var(--accent); border-radius:50%; animation:spin .8s linear infinite; }
  @keyframes spin { to { transform:rotate(360deg); } }
</style>
</head>
<body>
<header class="titlebar">
  <h1 onclick="goView('welcome')" title="返回首页">Cursor Data Manager</h1>
  <span id="statusBadge" class="badge neutral">检测中...</span>
  <div class="drag-spacer pywebview-drag-region" ondblclick="winToggleMax()"></div>
  <div class="hdr-right">
    <button class="proj-only" id="btnCleanEmpty" onclick="deleteEmptyProjects()" title="一键清理所有仅有无标题记录、且无图片和 Transcript 的空项目">清理空项目</button>
    <button class="proj-only" id="btnTopImport" onclick="openImport()">导入 ZIP</button>
    <button class="proj-only" id="btnTopVacuum" onclick="doVacuum()" title="重建 state.vscdb 以真正回收删除对话后释放的磁盘空间">VACUUM 压缩</button>
    <button onclick="openFolder('global_storage')">数据目录</button>
    <button onclick="openFolder('backup_dir')">备份目录</button>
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
          <option value="default">默认顺序</option>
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
      <button onclick="closeImport()">关闭</button>
    </div>
    <div class="modal-body">
      <label class="field">
        <span>1. 选择 ZIP 数据包</span>
        <input type="file" id="importFile" accept=".zip" onchange="inspectImport(this)" />
      </label>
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
      <div>
        <div class="busy-title" id="busyTitle">正在处理...</div>
        <div class="busy-stage" id="busyStage">请稍候</div>
      </div>
    </div>
    <div class="busy-bar indeterminate" id="busyBar"><div class="busy-bar-fill" id="busyBarFill"></div></div>
    <div class="busy-meta">
      <span id="busyDetail">准备中...</span>
      <span id="busyElapsed">已用时 0 秒</span>
    </div>
    <div class="busy-warn">操作进行中：<b>请勿关闭本窗口</b>，也<b>不要在此期间打开 Cursor</b>（数据库已加锁，等待完成即可）。</div>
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

const WRITE_PREFIXES = ['/api/chats/', '/api/projects/', '/api/import?', '/api/vacuum', '/api/cleanup/run', '/api/images/delete', '/api/usage/clean'];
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

function showBusy() {
  busyActive = true;
  busyStartMs = Date.now();
  const dbSize = statusData ? statusData.stateDbSizeHuman : '';
  $('busyTitle').textContent = '正在执行写操作...';
  $('busyStage').textContent = '准备执行...';
  $('busyDetail').textContent = '请勿关闭窗口或打开 Cursor';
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
  const isWrite = opts.method === 'POST' && WRITE_PREFIXES.some(p => url.startsWith(p));
  if (isWrite) showBusy();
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
function goView(name) {
  document.querySelectorAll('.view').forEach(v => v.classList.remove('active'));
  $('view-' + name).classList.add('active');
  $('btnTopImport').classList.toggle('show', name === 'projects');
  $('btnTopVacuum').classList.toggle('show', name === 'projects');
  $('btnCleanEmpty').classList.toggle('show', name === 'projects');
  if (name === 'projects' && !projectsLoaded) loadProjectsList();
  if (name === 'welcome') loadUsageStatus();
  if (name === 'cache' || name === 'inspect') renderCleanupLists();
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

// 写操作前询问是否备份。返回 null=取消，否则 {backup: true|false}
async function askBackup(opName) {
  const st = await api('/api/status');
  statusData = st;
  const canBackup = st.backupEnough || !!st.sessionBackup;
  $('bkTitle').textContent = `${opName}：是否先备份 state.vscdb？`;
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
  ['warnBoxHome','warnBoxProj','warnBoxCache'].forEach(id => $(id).style.display = st.cursorRunning ? 'block' : 'none');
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
  const sortByDb = $('projSort').value === 'db';
  const ordered = sortByDb ? [...projects].sort((a, b) => (b.dbBytes || 0) - (a.dbBytes || 0)) : projects;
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
    div.innerHTML = `<div class="proj-name">${esc(p.displayName)}</div>
      <div class="muted" title="${esc(dbTip)}">对话 ${p.conversationCount} · 记录 ${p.transcriptCount} · 占用 <span style="color:var(--accent)">${esc(dbText)}</span></div>
      <div class="muted">图片 ${p.imageCount} (${fmtKB(p.imageBytes)})</div>`;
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
    {label: '打开 Cursor 存储目录', action: () => openFolder('cursor_project_dir', '', p.workspaceId)},
    {sep: true},
    {label: '导出整个项目', action: () => { window.location.href = `/api/export?workspace=${encodeURIComponent(p.workspaceId)}`; }},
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
  const ok = await uiConfirm(
    '删除无标题记录',
    `确认删除项目「${p.displayName}」下所有“(无标题)”对话记录？\\n\\n不会影响有标题的正常对话。`,
    '确认删除',
    true
  );
  if (!ok) return;
  const bk = await askBackup('删除无标题记录');
  if (!bk) return;
  try {
    const r = await post('/api/projects/delete-untitled', {workspaceId: p.workspaceId, backup: bk.backup});
    if (r.headers === 0) {
      toast('该项目下没有无标题记录');
    } else {
      toast(`已删除 ${r.headers} 条无标题记录、${r.kv} 行 KV`);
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

function exportChats(ids) {
  if (!currentWs) return;
  const params = new URLSearchParams({workspace: currentWs});
  if (ids && ids.length) params.set('ids', ids.join(','));
  window.location.href = `/api/export?${params.toString()}`;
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

async function inspectImport(input) {
  const file = input.files[0];
  importBuf = null;
  $('btnDoImport').disabled = true;
  if (!file) return;
  try {
    const buf = await file.arrayBuffer();
    const m = await api('/api/import/inspect', {method:'POST', body:buf});
    importBuf = buf;
    $('importInfo').innerHTML =
      `来源项目：${esc(m.projectName || '无工作区 / 未知')}<br>` +
      `对话：${m.conversationCount} 条 · KV：${m.kvCount} 行<br>` +
      `图片：${m.imageCount} 张 · Transcript 文件：${m.transcriptFileCount} 个<br>` +
      `导出时间：${esc(m.exportedAt || '-')}`;
    $('btnDoImport').disabled = false;
  } catch (err) {
    $('importInfo').textContent = err.message;
    toast(err.message, true);
  }
}

async function doImport() {
  if (!importBuf) return toast('请先选择有效的数据包', true);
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
    ]

    def is_allowed_media(p: Path) -> bool:
        resolved = p.resolve()
        return any(resolved.is_relative_to(root) for root in allowed_media_roots)

    def is_allowed_open(p: Path) -> bool:
        resolved = p.resolve()
        return any(resolved.is_relative_to(root) for root in allowed_open_roots)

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
        "/api/vacuum": "正在压缩数据库 (VACUUM)",
        "/api/cleanup/run": "正在清理缓存与日志",
    }
    write_titles["/api/usage/clean-orphans"] = "正在清理孤儿数据"
    write_titles["/api/usage/clean-checkpoints"] = "正在清理对话代码快照"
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
        enough, free = check_disk_space(DEFAULT_BACKUP_DIR, need)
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

        dest = str(backup_state_db(paths.state_db, DEFAULT_BACKUP_DIR, on_progress=on_prog))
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
            parsed = urlparse(self.path)
            qs = parse_qs(parsed.query)
            try:
                if parsed.path == "/":
                    self._send(HTTPStatus.OK, HTML_PAGE.encode("utf-8"), "text/html; charset=utf-8")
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
                            "backupDir": str(DEFAULT_BACKUP_DIR),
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
                    out = []
                    for p in scan_projects(paths):
                        d = p.to_dict()
                        d["dbBytes"] = ws_map.get(p.workspace_id, {}).get("bytes", 0)
                        d["dbAnalyzedAt"] = stamp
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
                    suffix = f"{len(composer_ids)}chats" if composer_ids else (ws or "all")
                    name = f"cursor-export-{suffix}.zip"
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
                    target_ws: list[str] = []
                    target_ids: list[str] = []
                    for p in projs:
                        ws_convs = by_ws.get(p.workspace_id, [])
                        if (
                            ws_convs
                            and p.image_count == 0
                            and p.transcript_count == 0
                            and all(c.name == "(无标题)" for c in ws_convs)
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
                    assert_cursor_not_running()
                    body = self._read_json()
                    ws_id = str(body.get("workspaceId") or "")
                    if not ws_id:
                        raise ValueError("缺少 workspaceId")
                    convs = list_conversations(paths.state_db, workspace_id=ws_id)
                    untitled_ids = [c.composer_id for c in convs if c.name == "(无标题)"]
                    if not untitled_ids:
                        self._json({"headers": 0, "kv": 0, "backup": None})
                        return
                    backup = backup_if_needed(bool(body.get("backup", False)))
                    res = delete_conversations(paths.state_db, untitled_ids, dry_run=False)
                    self._json({**res, "backup": backup})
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
                            "kvCount": m.get("kvCount", 0),
                            "imageCount": m.get("imageCount", 0),
                            "transcriptFileCount": m.get("transcriptFileCount", 0),
                            "exportedAt": m.get("exportedAt"),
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
                    self._json({**vacuum_db(paths.state_db, temp_dir=DEFAULT_BACKUP_DIR), "backup": backup})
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
        DEFAULT_BACKUP_DIR.mkdir(parents=True, exist_ok=True)
        target = DEFAULT_BACKUP_DIR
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
        if not target.exists() or not is_allowed_media(target):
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


def _open_in_explorer(target: Path) -> None:
    if sys.platform == "win32":
        if target.is_file():
            subprocess.Popen(["explorer", f"/select,{target}"])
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
