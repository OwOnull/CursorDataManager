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
    format_bytes,
    run_doctor,
)
from cursor_data_manager.scan import dir_size_bytes, scan_projects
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
  .back-btn { display:none; }
  .back-btn.show { display:inline-flex; align-items:center; gap:4px; }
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
  input[type=text], input[type=search] { background:#fff; color:var(--text); border:1px solid var(--border); height:32px; padding:0 10px; border-radius:7px; font-size:13px; line-height:1; outline:none; }
  input[type=search]:focus { border-color:var(--accent); }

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
</style>
</head>
<body>
<header class="titlebar">
  <h1 class="pywebview-drag-region" ondblclick="winToggleMax()">Cursor Data Manager</h1>
  <span id="statusBadge" class="badge neutral">检测中...</span>
  <div class="drag-spacer pywebview-drag-region" ondblclick="winToggleMax()"></div>
  <div class="hdr-right">
    <button class="back-btn" id="btnBack" onclick="goView('welcome')">返回首页</button>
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
        <h2>选择要管理的 Cursor 数据方向</h2>
        <div class="muted">先看清各部分占用，再进入对应模块安全清理或导出备份</div>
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
    <label class="chk-label" title="删除、导入、VACUUM 前先备份 state.vscdb 到 backups 目录">
      <input type="checkbox" id="backup" checked />
      <span>写前备份 state.vscdb</span>
    </label>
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

async function api(url, opts = {}) {
  const res = await fetch(url, opts);
  const isJson = (res.headers.get('content-type') || '').includes('application/json');
  const data = isJson ? await res.json() : null;
  if (!res.ok) throw new Error((data && data.error) || res.statusText);
  return data;
}
const post = (url, body) => api(url, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body || {})});
const backupFlag = () => $('backup').checked;

function goView(name) {
  document.querySelectorAll('.view').forEach(v => v.classList.remove('active'));
  $('view-' + name).classList.add('active');
  $('btnBack').classList.toggle('show', name !== 'welcome');
  $('btnTopImport').classList.toggle('show', name === 'projects');
  $('btnTopVacuum').classList.toggle('show', name === 'projects');
  if (name === 'projects' && !projectsLoaded) loadProjectsList();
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
  for (const p of projects) {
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
    div.innerHTML = `<div class="proj-name">${esc(p.displayName)}</div>
      <div class="muted">对话 ${p.conversationCount} · 记录 ${p.transcriptCount} · 图片 ${p.imageCount} (${fmtKB(p.imageBytes)})</div>`;
    list.appendChild(div);
  }
}

function selectProject(wsId) {
  currentWs = wsId;
  const p = projects.find(x => x.workspaceId === wsId);
  $('projectHeader').textContent = p ? `${p.displayName}（${p.folderPath || wsId}）` : wsId;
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

async function deleteProjectUntitled(p) {
  const ok = await uiConfirm(
    '删除无标题记录',
    `确认删除项目「${p.displayName}」下所有“(无标题)”对话记录？\\n\\n不会影响有标题的正常对话。`,
    '确认删除',
    true
  );
  if (!ok) return;
  try {
    const r = await post('/api/projects/delete-untitled', {workspaceId: p.workspaceId, backup: backupFlag()});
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
  try {
    const r = await post('/api/projects/delete', {workspaceId: p.workspaceId, backup: backupFlag(), alsoImages: true, alsoTranscripts: true});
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
    <td class="nowrap">${c.isArchived ? '<span class="badge neutral">已归档</span>' : '<span class="badge ok">正常</span>'}</td>
    <td class="muted nowrap">${esc(c.lastUpdatedAtIso || c.createdAtIso || '-')}</td>
  </tr>`).join('');
  $('contentArea').innerHTML = `<table>
    <thead><tr>
      <th style="width:36px"><input type="checkbox" id="chkHeaderAll" onclick="toggleSelectAll()" /></th>
      <th>标题</th>
      <th class="nowrap" style="min-width:76px">模式</th>
      <th class="nowrap" style="min-width:120px">改动</th>
      <th class="nowrap">状态</th>
      <th class="nowrap">更新时间</th>
    </tr></thead>
    <tbody>${rows || '<tr><td colspan="6" class="muted">暂无对话</td></tr>'}</tbody></table>
    <p class="muted" style="margin-top:8px;">最多显示 200 条 · 右键任意对话可进行重命名、导出、归档或删除</p>`;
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
  try {
    const r = await post('/api/chats/delete', {ids, backup: backupFlag()});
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
  const target = $('importTarget').value;
  const params = new URLSearchParams({
    conflict: $('importConflict').value,
    backup: backupFlag() ? '1' : '0',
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
  try {
    const r = await post('/api/vacuum', {backup: backupFlag()});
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
function winClose() { if (window.pywebview && window.pywebview.api) window.pywebview.api.close(); }

loadHome(false).catch(err => toast(err.message, true));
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

    def backup_if_needed(flag: bool) -> str | None:
        if not flag:
            return None
        return str(backup_state_db(paths.state_db, DEFAULT_BACKUP_DIR))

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
                    self._json([p.to_dict() for p in scan_projects(paths)])
                elif parsed.path == "/api/chats":
                    ws = qs.get("workspace", [None])[0] or None
                    search = qs.get("search", [None])[0] or None
                    convs = list_conversations(paths.state_db, workspace_id=ws, search=search, limit=200)
                    self._json([c.to_dict() for c in convs])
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
                    backup = backup_if_needed(bool(body.get("backup", True)))
                    res = delete_conversations(paths.state_db, list(body.get("ids", [])), dry_run=False)
                    self._json({**res, "backup": backup})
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
                    backup = backup_if_needed(bool(body.get("backup", True)))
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
                    backup = backup_if_needed(bool(body.get("backup", True))) if all_ids else None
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
                    backup = backup_if_needed(qs.get("backup", ["1"])[0] == "1")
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
                    backup = backup_if_needed(bool(body.get("backup", True)))
                    self._json({**vacuum_db(paths.state_db), "backup": backup})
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

    return ThreadingHTTPServer((host, port), Handler)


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

                def close(self) -> None:
                    win = win_ref["win"]
                    if win is not None:
                        win.destroy()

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
