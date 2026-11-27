# Cursor Data Manager — 项目说明 / 建项文档

> 用途：拿这份文档直接创建仓库并开工。  
> 背景机型数据（本机实测，2026-11-27）：`%APPDATA%\Cursor` ≈ **64GB**，其中 `state.vscdb` ≈ **54GB**。

---

## 1. 一句话目标

做一个**本地工具**，扫描 Cursor 占用空间，列出/删除聊天记录及相关缓存，并在删除后真正回收磁盘空间（SQLite `VACUUM`）。

建议项目名：`cursor-data-manager`  
也可叫：`cursor-cleaner` / `cursor-chat-janitor`

---

## 2. 背景与问题

Cursor 对话并非“只占一点点本地文本”：

| 路径 | 角色 | 本机大约 |
|------|------|----------|
| `%APPDATA%\Cursor\User\globalStorage\state.vscdb` | 主库（聊天气泡等） | **~54GB** |
| `%APPDATA%\Cursor` 合计 | Roaming 数据 | **~64GB** |
| `%USERPROFILE%\.cursor\projects\` | agent transcripts 等 | ~0.4GB |
| `%APPDATA%\Cursor\User\workspaceStorage\` | 工作区状态 | ~0.2GB |
| `%APPDATA%\Cursor\User\History\` | 本地文件历史 | ~0.1GB+ |

`state.vscdb`（SQLite）关键结构（实测）：

- 表 `composerHeaders`：对话索引（本机约 **2446** 条）
- 表 `cursorDiskKV`：键值存储（本机约 **600 万** 行）
  - `bubbleId:*`：消息气泡（行数主力，约 513 万）
  - `agentKv*`：Agent 相关缓存
  - `checkpoint*`：检查点
  - `composerData:*`：对话元数据
- 表 `ItemTable`：VS Code/Cursor 常规状态（相对很小，**不要误清关键设置**）
- `conversation-search.db`：对话搜索索引（约几十 MB 级，可联动清理）

**只 DELETE 不 VACUUM，文件体积几乎不会下降。**  
**VACUUM 期间通常需要大约与数据库同等的额外空闲空间。**

---

## 3. 目标用户与场景

- 个人用户：C 盘被 Cursor 聊天数据挤爆
- 需要：安全删除旧对话、按工作区清理、看清占用、一键回收空间

非目标（MVP 不做）：

- 云端同步/账号登录
- 修改 Cursor 源码或逆向协议
- 恢复已删除对话（除非另做备份功能）
- 清理扩展本身 / 卸载 Cursor

---

## 4. MVP 功能清单

### 必须有（P0）

1. **占用扫描**
   - 汇总上述路径体积
   - 标出 `state.vscdb` 大小、对话数量、KV 行数（尽量用轻量 SQL，避免全表 `ORDER BY length(value)`）
2. **安全检查**
   - 检测 Cursor 进程是否在运行；运行中禁止写库
   - 检测 C 盘剩余空间是否够做备份/`VACUUM`
3. **对话列表**
   - 从 `composerHeaders` 读取：`composerId`、工作区、创建/更新时间、是否归档等
   - 支持排序、搜索、多选
4. **删除对话**
   - 删除选中 `composerId` 在 `composerHeaders` 的行
   - 删除 `cursorDiskKV` 中关联 key（至少）：
     - `composerData:{id}`
     - `bubbleId:{id}:*`
     - 及相关 `checkpoint*` / `agentKv*`（按实际 key 规则匹配，实现时先抽样确认）
5. **回收空间**
   - 删除后执行 `VACUUM`（或提供“仅删除 / 删除并压缩”两种模式）
   - 显示压缩前后文件大小
6. **备份**
   - 删除前强制或默认备份 `state.vscdb`（可拷到 D: 用户指定目录）
   - 记录操作日志

### 建议有（P1）

7. 清理 `%USERPROFILE%\.cursor\projects\**\agent-transcripts`
8. 清理/重建 `conversation-search.db`（或提示用户重启 Cursor 后重建索引）
9. 按时间批量删（例如 30/90 天前）
10. Dry-run：只统计将删除多少行/预计释放空间，不改库
11. 简单 GUI（或 TUI）；至少要有可靠 CLI

### 以后再说（P2）

12. 导出对话为 Markdown/JSON
13. 工作区维度一键清空
14. 自动定时清理策略
15. 多版本 Cursor schema 适配层 + 单测

---

## 5. 技术建议

### 形态

推荐两阶段：

1. **先做 Python CLI**（最快验证删库 + VACUUM）  
2. 再包一层简单 GUI（可选：Tauri / Electron / 纯 Webview / PowerShell + WinForms）

语言建议：**Python 3.11+**（标准库 `sqlite3` 足够）  
Windows 优先；路径用环境变量解析。

### 核心路径解析

```text
ROAMING_CURSOR = %APPDATA%\Cursor
STATE_DB       = %APPDATA%\Cursor\User\globalStorage\state.vscdb
SEARCH_DB      = %APPDATA%\Cursor\User\globalStorage\conversation-search.db
PROJECTS       = %USERPROFILE%\.cursor\projects
WORKSPACE_ST   = %APPDATA%\Cursor\User\workspaceStorage
```

### 删除伪代码

```text
assert CursorNotRunning()
backup(state.vscdb -> D:\Backups\...)
BEGIN;
DELETE FROM composerHeaders WHERE composerId IN (...);
DELETE FROM cursorDiskKV WHERE key LIKE 'composerData:' || id;
DELETE FROM cursorDiskKV WHERE key LIKE 'bubbleId:' || id || ':%';
-- 其它前缀按探测结果补充
COMMIT;
VACUUM;   -- 单独连接执行；注意磁盘空间
```

### 性能注意

- `state.vscdb` 可能 >50GB：列表用 `composerHeaders`，不要扫全 `cursorDiskKV` 排序
- 删除可用分批 `DELETE ... WHERE key LIKE ...` + 进度回调
- `VACUUM` 可能耗时很长，需进度/取消策略说明（SQLite VACUUM 通常不可安全中断）

### 安全红线

- 默认不碰：`settings.json`、`keybindings.json`、扩展目录、账号 token
- 不删除整个 `%APPDATA%\Cursor`
- 写操作前：进程锁 + 备份 + 确认提示
- Schema 变更：启动时检查表是否存在（`composerHeaders` / `cursorDiskKV`）

---

## 6. CLI 接口草案

```bash
cursor-data-manager scan
cursor-data-manager list [--workspace <id>] [--before <date>]
cursor-data-manager delete --id <composerId> [--id ...] [--yes]
cursor-data-manager delete --before 2026-09-01 --yes
cursor-data-manager vacuum
cursor-data-manager clean-transcripts [--yes]
cursor-data-manager doctor   # 检查路径、进程、空间、schema
```

退出码：

- `0` 成功
- `2` Cursor 仍在运行
- `3` 磁盘空间不足
- `4` 数据库结构不匹配
- `5` 用户取消

---

## 7. 验收标准

1. `scan` 能准确显示本机 Cursor 主要占用（误差可接受即可）
2. `list` 能列出对话且数量与 `composerHeaders` 一致
3. 删除 1 条对话后，Cursor 重启不再显示该对话（需退出 Cursor 操作）
4. `vacuum` 后 `state.vscdb` 文件体积明显下降（在有大量删除时）
5. Cursor 运行中执行写操作会被拒绝
6. 有备份文件可手动恢复

---

## 8. 风险与对策

| 风险 | 对策 |
|------|------|
| 操作时 Cursor 写入导致库损坏 | 检测并要求退出；可选只读挂起提示 |
| VACUUM 空间不够 | 预先检查；支持备份到 D:；提示先删再压 |
| Cursor 升级改表结构 | schema 探测；版本说明；失败则中止 |
| 误删重要对话 | 默认备份；二次确认；dry-run |
| 删不干净残留 KV | 按 composerId 前缀尽量覆盖；提供“孤儿 KV 扫描”后续项 |

---

## 9. 仓库初始化建议

```text
cursor-data-manager/
  README.md                 # 可从本文精简而来
  docs/PRD.md               # 本文档
  pyproject.toml / requirements.txt
  src/cursor_data_manager/
    __init__.py
    paths.py
    scan.py
    db.py
    delete.py
    vacuum.py
    cli.py
  tests/
  .gitignore
```

README 必须醒目写明：

> **使用前请完全退出 Cursor，并自行承担数据风险；先备份。**

---

## 10. 建议实现顺序（1–2 天可出可用版）

1. `doctor` + `scan`
2. `list`
3. `delete`（单条/多选）+ 备份
4. `vacuum`
5. `clean-transcripts`
6. （可选）简单 GUI

---

## 11. 本机已确认的关键数字（便于写 README 案例）

- `composerHeaders` ≈ 2446
- `cursorDiskKV` ≈ 6,003,177
- `bubbleId:*` ≈ 5,133,992
- `agentKv*` ≈ 782,889
- `state.vscdb` ≈ 53.86 GB

（会随使用变化，工具应以实时扫描为准。）

---

## 12. 开源与合规

- 本地工具，不上传用户对话内容
- 文档注明：非 Cursor 官方产品；数据库格式非公开稳定 API
- 若开源：MIT/Apache-2.0 任选；不要在仓库里提交任何人的 `state.vscdb`

---

**文档结束。** 用这份说明创建项目后，可按第 10 节顺序实现。
