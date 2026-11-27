"""本地 Web 管理界面（仅依赖标准库，监听 127.0.0.1）。"""

from __future__ import annotations

import json
import mimetypes
import os
import subprocess
import sys
import tempfile
import threading
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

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
from cursor_data_manager.scan import scan_projects
from cursor_data_manager.transfer import export_bundle, import_bundle


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BACKUP_DIR = PROJECT_ROOT / "backups"


HTML_PAGE = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Cursor Data Manager</title>
<style>
  :root { --bg:#ffffff; --panel:#f8fafc; --panel2:#f1f5f9; --border:#e2e8f0; --text:#0f172a; --muted:#64748b; --accent:#0284c7; }
  * { box-sizing:border-box; }
  body { margin:0; font-family:"Microsoft YaHei",system-ui,sans-serif; background:var(--bg); color:var(--text); font-size:14px; }
  header { display:flex; align-items:center; justify-content:space-between; gap:12px; padding:10px 18px; background:var(--panel); border-bottom:1px solid var(--border); flex-wrap:wrap; }
  header h1 { margin:0; font-size:17px; }
  .hdr-right { display:flex; gap:10px; align-items:center; flex-wrap:wrap; }
  .badge { padding:4px 10px; border-radius:999px; font-size:12px; font-weight:600; }
  .badge.ok { background:#dcfce7; color:#166534; }
  .badge.warn { background:#fee2e2; color:#991b1b; }
  .muted { color:var(--muted); font-size:12px; }
  .layout { display:grid; grid-template-columns:300px 1fr; height:calc(100vh - 56px); }
  aside { border-right:1px solid var(--border); overflow-y:auto; padding:12px; background:var(--panel2); }
  main { overflow-y:auto; padding:14px 18px; }
  .proj { padding:9px; border:1px solid var(--border); border-radius:8px; margin-bottom:8px; cursor:pointer; background:var(--panel); }
  .proj:hover { border-color:var(--accent); }
  .proj.active { border-color:var(--accent); background:#e0f2fe; }
  .proj-name { font-weight:600; word-break:break-all; }
  .toolbar { display:flex; flex-wrap:wrap; gap:8px; align-items:center; margin:10px 0 14px; }
  button, .btn { background:var(--panel); color:var(--text); border:1px solid var(--border); padding:6px 12px; border-radius:6px; cursor:pointer; font-size:13px; text-decoration:none; display:inline-block; }
  button:hover, .btn:hover { border-color:var(--accent); }
  button.primary { background:#0284c7; border-color:#0284c7; color:#fff; }
  button.danger { background:#dc2626; border-color:#dc2626; color:#fff; }
  button:disabled { opacity:.45; cursor:not-allowed; }
  input[type=text], input[type=search] { background:var(--panel); color:var(--text); border:1px solid var(--border); padding:6px 10px; border-radius:6px; font-size:13px; }
  .tabs { display:flex; gap:8px; border-bottom:1px solid var(--border); padding-bottom:8px; }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  th, td { text-align:left; padding:8px; border-bottom:1px solid var(--border); vertical-align:middle; }
  th { color:var(--muted); font-weight:600; }
  .grid { display:grid; grid-template-columns:repeat(auto-fill,minmax(190px,1fr)); gap:12px; }
  .card { background:var(--panel); border:1px solid var(--border); border-radius:8px; padding:8px; }
  .card img { width:100%; height:130px; object-fit:cover; border-radius:4px; background:#f1f5f9; }
  .fname { font-size:12px; margin-top:6px; word-break:break-all; }
  .toast { position:fixed; right:20px; bottom:20px; background:#0284c7; color:#fff; padding:10px 14px; border-radius:8px; display:none; max-width:440px; z-index:9; }
  .warnbox { background:#fee2e2; color:#991b1b; padding:8px 12px; border-radius:6px; margin-bottom:10px; display:none; }
</style>
</head>
<body>
<header>
  <h1>Cursor Data Manager</h1>
  <div class="hdr-right">
    <span id="statusBadge" class="badge">检测中...</span>
    <span id="dbInfo" class="muted"></span>
    <label class="muted"><input type="checkbox" id="backup" checked /> 写操作前备份 state.vscdb</label>
    <button onclick="openFolder('global_storage')">打开数据目录</button>
    <button onclick="openFolder('backup_dir')">打开备份目录</button>
    <button onclick="doVacuum()">VACUUM 压缩</button>
    <label class="btn">导入 ZIP
      <input id="importFile" type="file" accept=".zip" style="display:none" onchange="doImport(this)" />
    </label>
  </div>
</header>
<div class="layout">
  <aside>
    <input type="search" id="projFilter" placeholder="筛选项目..." style="width:100%;margin-bottom:10px" oninput="renderProjects()" />
    <div id="projectList">加载中...</div>
  </aside>
  <main>
    <div id="warnBox" class="warnbox">检测到 Cursor 正在运行：当前为只读模式。请先完全退出 Cursor 再进行编辑、删除、导入或压缩。</div>
    <div style="display:flex;align-items:center;justify-content:space-between;gap:10px;flex-wrap:wrap;">
      <div id="projectHeader" style="font-size:15px;font-weight:600;">请选择左侧项目</div>
      <div id="projectActions" style="display:flex;gap:8px;">
        <button id="btnOpenProj" onclick="openFolder('project_folder')" disabled>打开项目目录</button>
        <button id="btnOpenCursorDir" onclick="openFolder('cursor_project_dir')" disabled>打开 Cursor 存储目录</button>
      </div>
    </div>
    <div class="tabs" style="margin-top:10px;">
      <button id="tabChats" class="primary" onclick="switchTab('chats')">聊天记录</button>
      <button id="tabImages" onclick="switchTab('images')">图片资源</button>
    </div>
    <div class="toolbar" id="chatToolbar">
      <input type="search" id="chatSearch" placeholder="搜索标题 / ID..." oninput="loadChats()" />
      <button onclick="selectAll(true)">全选</button>
      <button onclick="selectAll(false)">取消全选</button>
      <button class="primary" onclick="exportProject()">导出当前项目 ZIP</button>
      <button class="danger" id="btnDelChats" onclick="deleteSelectedChats()">删除选中对话</button>
    </div>
    <div id="contentArea"></div>
  </main>
</div>
<div class="toast" id="toast"></div>
<script>
const $ = id => document.getElementById(id);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const fmtKB = n => n >= 1048576 ? (n/1048576).toFixed(2)+' MB' : (n/1024).toFixed(1)+' KB';

let projects = [];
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

function post(url, body) {
  return api(url, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body || {})});
}

function backupFlag() { return $('backup').checked; }

async function init() {
  const st = await api('/api/status');
  cursorRunning = st.cursorRunning;
  const badge = $('statusBadge');
  badge.textContent = st.cursorRunning ? 'Cursor 运行中（只读）' : 'Cursor 已退出（可写）';
  badge.className = 'badge ' + (st.cursorRunning ? 'warn' : 'ok');
  $('warnBox').style.display = st.cursorRunning ? 'block' : 'none';
  $('dbInfo').textContent = `state.vscdb ${st.stateDbSizeHuman} · 同盘可用 ${st.freeSpaceHuman}`;
  $('btnDelChats').disabled = st.cursorRunning;
  projects = await api('/api/projects');
  renderProjects();
  if (!currentWs && projects.length) selectProject(projects[0].workspaceId);
  else if (currentWs) refreshCurrent();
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
    div.onclick = () => selectProject(p.workspaceId);
    div.innerHTML = `<div class="proj-name">${esc(p.displayName)}</div>
      <div class="muted">对话 ${p.conversationCount} · Transcript ${p.transcriptCount} · 图片 ${p.imageCount} (${fmtKB(p.imageBytes)})</div>`;
    list.appendChild(div);
  }
}

function selectProject(wsId) {
  currentWs = wsId;
  const p = projects.find(x => x.workspaceId === wsId);
  $('projectHeader').textContent = p ? `${p.displayName}（${p.folderPath || wsId}）` : wsId;
  $('btnOpenProj').disabled = !(p && p.folderPath);
  $('btnOpenCursorDir').disabled = !p;
  renderProjects();
  refreshCurrent();
}

async function openFolder(kind, path='') {
  try {
    const r = await post('/api/open-folder', {kind, workspaceId: currentWs, path});
    toast('已打开：' + r.opened);
  } catch (err) {
    toast(err.message, true);
  }
}

function refreshCurrent() {
  if (currentTab === 'chats') loadChats(); else loadImages();
}

function switchTab(tab) {
  currentTab = tab;
  $('tabChats').className = tab === 'chats' ? 'primary' : '';
  $('tabImages').className = tab === 'images' ? 'primary' : '';
  $('chatToolbar').style.display = tab === 'chats' ? 'flex' : 'none';
  refreshCurrent();
}

function selectAll(on) {
  document.querySelectorAll('.chatChk').forEach(x => x.checked = on);
}

async function loadChats() {
  if (!currentWs) return;
  const q = encodeURIComponent($('chatSearch').value || '');
  chats = await api(`/api/chats?workspace=${encodeURIComponent(currentWs)}&search=${q}`);
  const rows = chats.map(c => `<tr>
    <td><input type="checkbox" class="chatChk" value="${esc(c.composerId)}" /></td>
    <td>${esc(c.name)}</td>
    <td class="muted">${esc(c.lastUpdatedAtIso || c.createdAtIso || '-')}</td>
    <td>${c.isArchived ? '已归档' : '正常'}</td>
    <td>
      <button data-act="rename" data-id="${esc(c.composerId)}" ${cursorRunning ? 'disabled' : ''}>重命名</button>
      <button data-act="archive" data-id="${esc(c.composerId)}" ${cursorRunning ? 'disabled' : ''}>${c.isArchived ? '取消归档' : '归档'}</button>
    </td>
  </tr>`).join('');
  $('contentArea').innerHTML = `<table>
    <thead><tr><th><input type="checkbox" onclick="selectAll(this.checked)" /></th>
    <th>标题</th><th>更新时间</th><th>状态</th><th>操作</th></tr></thead>
    <tbody>${rows || '<tr><td colspan="5" class="muted">暂无对话</td></tr>'}</tbody></table>
    <p class="muted">最多显示 200 条，可用搜索框缩小范围。</p>`;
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

$('contentArea').addEventListener('click', async e => {
  const btn = e.target.closest('button[data-act]');
  if (!btn) return;
  const act = btn.dataset.act;
  try {
    if (act === 'openimg') {
      await openFolder('file', btn.dataset.path);
      return;
    }
    if (act === 'delimg') {
      if (!confirm('确认删除这张图片？')) return;
      await post('/api/images/delete', {paths:[btn.dataset.path]});
      toast('图片已删除');
      loadImages();
      return;
    }
    const id = btn.dataset.id;
    if (act === 'rename') {
      const c = chats.find(x => x.composerId === id);
      const name = prompt('输入新标题:', c ? c.name : '');
      if (!name) return;
      await post('/api/chats/edit', {id, name});
      toast('已重命名');
    } else if (act === 'archive') {
      const c = chats.find(x => x.composerId === id);
      await post('/api/chats/edit', {id, isArchived: !(c && c.isArchived)});
      toast('已更新归档状态');
    }
    loadChats();
  } catch (err) {
    toast(err.message, true);
  }
});

async function deleteSelectedChats() {
  const ids = [...document.querySelectorAll('.chatChk:checked')].map(x => x.value);
  if (!ids.length) return toast('请先勾选要删除的对话', true);
  if (!confirm(`确认删除选中的 ${ids.length} 条对话及其关联数据？此操作不可撤销（已勾选备份时会先备份）。`)) return;
  try {
    const r = await post('/api/chats/delete', {ids, backup: backupFlag()});
    toast(`已删除 ${r.headers} 条对话、${r.kv} 行 KV`);
    loadChats();
    init();
  } catch (err) {
    toast(err.message, true);
  }
}

function exportProject() {
  if (!currentWs) return;
  window.location.href = `/api/export?workspace=${encodeURIComponent(currentWs)}`;
}

async function doImport(input) {
  const file = input.files[0];
  if (!file) return;
  try {
    const buf = await file.arrayBuffer();
    const q = `?backup=${backupFlag() ? 1 : 0}`;
    const r = await api('/api/import' + q, {method:'POST', body:buf});
    toast(`导入完成：对话 ${r.imported_headers}（跳过 ${r.skipped_headers}），图片 ${r.restored_images}`);
    await init();
  } catch (err) {
    toast(err.message, true);
  }
  input.value = '';
}

async function doVacuum() {
  if (!confirm('VACUUM 会重写整个 state.vscdb，耗时较长且不建议中途关闭，确认继续？')) return;
  try {
    const r = await post('/api/vacuum', {backup: backupFlag()});
    toast(`VACUUM 完成，回收 ${fmtKB(r.reclaimed_bytes)}`);
    await init();
  } catch (err) {
    toast(err.message, true);
  }
}

init().catch(err => toast(err.message, true));
</script>
</body>
</html>
"""


def create_server(paths: CursorPaths, host: str = "127.0.0.1", port: int = 0) -> ThreadingHTTPServer:
    """创建本地 HTTP 服务（未启动）。port=0 表示由系统分配空闲端口。"""
    allowed_roots = [paths.projects_dir.resolve(), paths.workspace_storage.resolve()]

    def is_allowed(p: Path) -> bool:
        resolved = p.resolve()
        return any(resolved.is_relative_to(root) for root in allowed_roots)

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
                    if not img.is_file() or not is_allowed(img):
                        self._json({"error": "图片不存在或不在允许范围内"}, HTTPStatus.FORBIDDEN)
                        return
                    mime, _ = mimetypes.guess_type(str(img))
                    self._send(HTTPStatus.OK, img.read_bytes(), mime or "application/octet-stream")
                elif parsed.path == "/api/export":
                    ws = qs.get("workspace", [None])[0] or None
                    name = f"cursor-export-{ws or 'all'}.zip"
                    with tempfile.TemporaryDirectory() as tmp:
                        out_zip = Path(tmp) / name
                        export_bundle(paths, out_zip, workspace_id=ws)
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
                if parsed.path == "/api/chats/edit":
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
                elif parsed.path == "/api/chats/delete":
                    assert_cursor_not_running()
                    body = self._read_json()
                    backup = backup_if_needed(bool(body.get("backup", True)))
                    res = delete_conversations(paths.state_db, list(body.get("ids", [])), dry_run=False)
                    self._json({**res, "backup": backup})
                elif parsed.path == "/api/images/delete":
                    body = self._read_json()
                    targets = [Path(p) for p in body.get("paths", [])]
                    safe = [p for p in targets if is_allowed(p)]
                    if len(safe) != len(targets):
                        raise ValueError("包含不在允许范围内的路径，已拒绝删除")
                    self._json(delete_media_files(safe, dry_run=False))
                elif parsed.path == "/api/import":
                    assert_cursor_not_running()
                    ws = qs.get("workspace", [None])[0] or None
                    backup = backup_if_needed(qs.get("backup", ["1"])[0] == "1")
                    raw = self._read_body()
                    with tempfile.TemporaryDirectory() as tmp:
                        bundle = Path(tmp) / "upload.zip"
                        bundle.write_bytes(raw)
                        res = import_bundle(paths, bundle, target_workspace_id=ws)
                    self._json({**res, "backup": backup})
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
                        is_allowed=is_allowed,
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
    is_allowed,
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
        if not target.exists() or not is_allowed(target):
            raise ValueError("文件不存在或不在允许范围内")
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
            webview.create_window(
                "Cursor Data Manager",
                url,
                width=1280,
                height=820,
                min_size=(960, 640),
            )
            webview.start()
            return

        browser = _find_edge_or_chrome()
        if browser:
            profile = Path(tempfile.gettempdir()) / "cursor-data-manager-profile"
            proc = subprocess.Popen(
                [browser, f"--app={url}", f"--user-data-dir={profile}", "--window-size=1280,820"]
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
