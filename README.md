# WorkBuddy Desktop (`workbuddy-desktop`)

[![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1-blue.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/python-3.9%2B-3776AB.svg)](pyproject.toml)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-zero%20stdlib%20only-brightgreen.svg)](pyproject.toml)

面向 **Antigravity、Codex CLI** 等 Coding Agents 的 **腾讯 WorkBuddy Desktop 后台多会话并发 CLI 与 MCP 委托服务**。

通过 WorkBuddy 原生内置的 `WORKBUDDY_REMOTE_DEBUGGING_PORT` 回环 CDP 通道与渲染进程 **`window.wb` 宿主 SDK**，实现**零第三方依赖、零二次登录、零抢焦、零剪贴板、零 DOM 选择器脆弱性**的后台调度，直接复用本机 WorkBuddy Desktop 已登录账号、全部模型（官方模型、`x0.00` 免费档、`custom-local:*` 自定义模型）、办公插件（PPTX/DOCX/SheetAgent/XMind/腾讯文档）与连接器生态。

---

## 一、功能说明

### 1. 核心能力与技术原理
- **纯 Python 标准库零依赖底座**：内置轻量级 RFC 6455 回环 WebSocket CDP 客户端（`src/workbuddy_desktop/cdp_client.py`），不依赖 Playwright / Node sidecar，秒级建连；回环 HTTP 探测强制绕过系统 `HTTP_PROXY` 代理，避免代理环境阻断 `127.0.0.1:9233`。
- **直接驱动 `window.wb` 宿主 SDK（非脆性 DOM 抓取）**：
  - 通过 `window.wb.models.list()`、`window.wb.spaces.list()` 实时枚举桌面端全部可用模型（含费率与 `custom-local:*`）与分组空间。
  - 通过 `window.wb.conversations.create()` / `get()` / `configManager.setModel()` / `runPrompt()` / `requests({ resultScope: 'page' })` / `loadHistoryUntil()` / `delete()` 完成全链路结构化会话执行与结果水合，不受前端 CSS/按钮改版影响。
  - **严格正文块纯净化提取**：白名单仅提取正式回复正文块，过滤 `reasoning`/`thinking`/`thought`/`analysis`/`isThought` 及全部 `tool*`/`status`/`plan` 块，并剥离正文内联 `<think>`/`<thought>`/`<reasoning>` 标签（同时完整保留 Markdown 代码块内示例），诚实回传 `requested_model` / `observed_model` / `artifacts`。
- **多会话真并发与 MCP 双池防阻塞**：
  - 后台维护可配置并发池（默认 `max_concurrency = 3`，支持 `1..8`）与本地 SQLite WAL 任务队列，支持同时派发多个不同模型的独立会话且不干扰桌面当前查看的对话。
  - **MCP stdio 全链路 UTF-8 与双池隔离**：`mcp_server.py` 直接采用二进制 UTF-8 读写并加写锁（彻底避免 Windows 默认 GBK/cp936 管道导致的中文乱码或 `workbuddy_models` 无响应），并将控制面请求（`ping` / `workbuddy_health` / `workbuddy_models` / `workbuddy_status` / `workbuddy_result` / `workbuddy_jobs` / `workbuddy_cancel`）与长耗时业务请求（`workbuddy_ask` / `workbuddy_run` / `workbuddy_retry`）拆分为独立线程池，杜绝队头阻塞。
  - **只读分析模式（`workbuddy_ask`）**：附带只读约束，支持打包本地文本/代码文件，执行完毕自动调用 `window.wb.conversations.delete()` 清理临时会话，**零历史记录污染**；删除前自动检测 `window.wb.conversations.currentId`，若用户正巧在前台界面查看该临时会话则跳过删除（返回 `deleted: false`），避免触发桌面端 `ConversationPool conversation not found` 提示。
  - **完整 Agent / 办公插件模式（`workbuddy_run`）**：支持指定 `mode`、`permission_mode`、`space_id`、`connectors`、`expert_id`、`keep_conversation=true` 与 `conversation_id` 续聊，用于生成 PPTX/DOCX/Excel/XMind、调用腾讯文档/企微等桌面连接器与多轮协作。
- **动态版本发现**：自动读取 `~/.workbuddy/last-launch.json` 并按语义版本扫描 `WorkBuddy/versions/*/WorkBuddy-app.exe`，WorkBuddy 自动升级后无需手动改路径。

### 2. 安全边界与门禁
- **回环与目标页铁律**：仅允许连接 `127.0.0.1` / `localhost`，建连后强校验 `socket.getpeername()` 回环地址，且仅允许附着至 WorkBuddy 本地渲染页（`file:///.../resources/app.asar/renderer/index.html`）。
- **敏感凭据硬拦截（`egress_guard`）**：读取本地附件前（含符号链接解析后）fail-closed 拦截 `.env`、`.env.*`、`*.pem`、`*.key`、`*.pfx`、`*.p12`、`id_rsa` / `id_ed25519`、`.git/config`、`.workbuddy/auth/`、`workbuddy-desktop.info`、`models.json`、`endpoint.json`、浏览器 Cookie/凭据目录及二进制文件。
- **不擅自中断桌面实例**：WorkBuddy 已运行但未开启 CDP 时，默认 fail-closed 返回 `cdp_not_enabled`；仅在用户显式执行 `ensure-cdp --restart` 或设置 `WORKBUDDY_AUTO_RESTART_FOR_CDP=1` 时以 `SW_SHOWMINNOACTIVE` 最小化无抢焦方式平滑重启。
- **用户级数据目录隔离**：任务队列、输入快照、Markdown 结果与失败诊断默认落盘于 `%LOCALAPPDATA%\workbuddy-desktop-delegate`（Windows 下自动收紧至当前用户 SID NTFS ACL）。

### 3. MCP 工具清单（9 个工具）

| 工具名 | 只读标注 | 功能说明 |
|---|---|---|
| `workbuddy_health` | `readOnlyHint: true` | 只读探测安装版本、运行进程、回环 CDP 连通性、`window.wb` 就绪度、登录态与队列统计 |
| `workbuddy_models` | `readOnlyHint: true` | 实时列出桌面端全部可用模型 ID 与费率，支持 `custom_only` / `free_only` 过滤 |
| `workbuddy_ask` | `readOnlyHint: false` | 提交只读问答/代码或文档审校任务（支持 `files`、`model`、`thought_level`、`wait_sec` 0..300；完成后自动删除临时会话） |
| `workbuddy_run` | `readOnlyHint: false` | 执行完整 WorkBuddy Agent / 办公插件 / 连接器任务（支持 `mode`、`permission_mode`、`space_id`、`connectors`、`expert_id`、`conversation_id`、`keep_conversation`） |
| `workbuddy_status` | `readOnlyHint: true` | 查询单任务实时状态、耗时与元数据 |
| `workbuddy_result` | `readOnlyHint: true` | 读取已完成任务的 Markdown 正文、产物列表、`observed_model` 或失败诊断路径 |
| `workbuddy_jobs` | `readOnlyHint: true` | 查看队列各状态计数及最近任务列表 |
| `workbuddy_cancel` | `readOnlyHint: false` | 取消排队中或运行中的任务（运行中任务会同步调用 `conv.cancel()`） |
| `workbuddy_retry` | `readOnlyHint: false` | 基于原输入快照重试失败或已取消任务，支持切换 `model` 重跑 |

---

## 二、插件安装说明

### 1. 环境要求
- **操作系统**：Windows 10 / 11（已安装并登录腾讯 WorkBuddy Desktop，已在 `5.13.2` 验证）
- **Python**：Python `3.9+`（运行时零第三方依赖；运行测试需 `pytest`）

### 2. 获取源码并安装 Python 包

```powershell
git clone https://github.com/JuniorHighSchoolStudent/workbuddy-desktop.git
cd workbuddy-desktop
python -m pip install -e ".[dev]"
```

### 3. 一键安装 Antigravity 插件与 Codex MCP / Skill（推荐）

仓库提供无硬编码路径的一键幂等安装脚本 [scripts/install_integrations.py](scripts/install_integrations.py)，可自动渲染并部署：
- **Antigravity 插件**：`~/.gemini/config/plugins/workbuddy-desktop/`（含 `plugin.json`、`mcp_config.json`、`assets/logo.svg`、`skills/workbuddy-desktop/SKILL.md`）
- **Codex 集成**：幂等写入 `~/.codex/config.toml` 的 `[mcp_servers.workbuddy_desktop]`（保留原有其他 MCP 与 `[hooks.state]`）并部署 `~/.codex/skills/workbuddy-desktop/SKILL.md`

```powershell
# 预览将要写入的路径与解析后的 Python 解释器（不落盘）
python scripts/install_integrations.py --dry-run

# 同时安装到 Antigravity 与 Codex（默认 CDP 端口 9233、3 并发，自动注入 UTF-8 环境）
python scripts/install_integrations.py

# 按需定制参数示例
python scripts/install_integrations.py `
  --target all `
  --cdp-port 9233 `
  --max-concurrency 3 `
  --exec-timeout-sec 300 `
  --default-model "deepseek-v4.1-flash"
```

可选参数：
- `--target all|antigravity|codex`：仅安装指定客户端
- `--python <path>`：指定 Python 解释器路径（安装器自动校验文件存在性、规避无控制台的 `pythonw.exe` 并保留 venv 路径；坏路径会 fail-closed 拒绝写入）
- `--cdp-port <port>`：自定义 WorkBuddy 回环 CDP 端口（默认 `9233`）
- `--max-concurrency <1..8>`：后台多会话并发上限（默认 `3`）
- `--data-dir <dir>`：自定义本地队列与结果目录（自动透传 `WORKBUDDY_DESKTOP_DATA_DIR`）
- `--default-model <model_id>`：设置默认模型 ID（不设时遵循桌面端当前默认模型）
- `--auto-restart`：允许 MCP 在检测到 WorkBuddy 未开 CDP 时自动最小化重启（不传则默认 fail-closed）

安装器会自动向 Codex `config.toml` 与 Antigravity `mcp_config.json` 注入 `PYTHONUTF8="1"`、`PYTHONIOENCODING="utf-8"`、`PYTHONUNBUFFERED="1"`，写入前自动进行 TOML 语法校验（Python 3.11+）、兼容既有 UTF-8 BOM 并采用原子替换。安装完成后，**重启/重载 MCP 或新开 Antigravity / Codex 会话**即可生效。

### 4. 手动配置参考（可选）

<details>
<summary>Antigravity 手动 <code>mcp_config.json</code> 示例</summary>

```json
{
  "mcpServers": {
    "workbuddy-desktop": {
      "command": "python",
      "args": [
        "-m",
        "workbuddy_desktop",
        "mcp",
        "--cdp-port",
        "9233",
        "--max-concurrency",
        "3"
      ],
      "env": {
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUNBUFFERED": "1",
        "WORKBUDDY_DESKTOP_CDP_PORT": "9233",
        "WORKBUDDY_DESKTOP_EXEC_TIMEOUT_SEC": "300"
      }
    }
  }
}
```
</details>

<details>
<summary>Codex 手动 <code>~/.codex/config.toml</code> 示例</summary>

```toml
[mcp_servers.workbuddy_desktop]
command = 'python'
args = ["-m", "workbuddy_desktop", "mcp", "--cdp-port", "9233", "--max-concurrency", "3"]
startup_timeout_sec = 60
tool_timeout_sec = 330

[mcp_servers.workbuddy_desktop.env]
PYTHONUTF8 = "1"
PYTHONIOENCODING = "utf-8"
PYTHONUNBUFFERED = "1"
WORKBUDDY_DESKTOP_CDP_PORT = "9233"
WORKBUDDY_DESKTOP_EXEC_TIMEOUT_SEC = "300"
```
</details>

---

## 三、使用说明

### 1. 启用 WorkBuddy 回环 CDP 并验证就绪

如果 WorkBuddy Desktop 当前以普通方式运行（未注入 `WORKBUDDY_REMOTE_DEBUGGING_PORT`），执行一次最小化平滑重启即可：

```powershell
# 启动或平滑重启 WorkBuddy（最小化不抢焦，仅监听 127.0.0.1:9233；支持 --port 自定义端口）
python -m workbuddy_desktop ensure-cdp --port 9233 --restart

# 只读健康检查（确认 strict_ready: true、account_logged_in: true）
python -m workbuddy_desktop doctor
```

### 2. 查询可用模型

```powershell
# 列出全部可用模型（JSON）
python -m workbuddy_desktop models --json

# 仅查看 x0.00 官方免费档（如 deepseek-v4.1-flash、hy4.1-flash、glm-5.3-flash 等）
python -m workbuddy_desktop models --free-only

# 仅查看 ~/.workbuddy/models.json 中配置的 custom-local:* 自定义模型
python -m workbuddy_desktop models --custom-only
```

### 3. 在 Antigravity 中调用 MCP

- **健康与模型检查**：调用 `workbuddy_health()`、`workbuddy_models(free_only=true)` 或 `workbuddy_models(custom_only=true)`。
- **同步只读审校 / 问答**：
  ```json
  workbuddy_ask({
    "prompt": "检查该文件的异常处理与边界条件",
    "files": ["src/workbuddy_desktop/cdp_client.py"],
    "model": "deepseek-v4.1-flash",
    "wait_sec": 180
  })
  ```
- **多会话并发 Fan-Out**：以 `wait_sec: 0` 同时提交 2~3 个 `workbuddy_ask`，随后轮询 `workbuddy_status(job_id)` 并通过 `workbuddy_result(job_id)` 获取结果。
- **办公插件 / 持久化多轮续聊**：
  ```json
  // 第 1 轮：保留会话，返回 conversation_id 与 artifacts
  workbuddy_run({
    "prompt": "整理一份季度复盘大纲并生成 PPT 结构",
    "model": "deepseek-v4.1-flash",
    "keep_conversation": true,
    "wait_sec": 180
  })

  // 第 2 轮：传入 conversation_id 继续同一会话上下文
  workbuddy_run({
    "prompt": "把第三页补充为风险与应对矩阵",
    "conversation_id": "<turn1-conversation-id>",
    "keep_conversation": true,
    "wait_sec": 180
  })
  ```

### 4. 在 Codex CLI / Codex Desktop 中调用 MCP

- **只读工具**（`workbuddy_health`、`workbuddy_models`、`workbuddy_status`、`workbuddy_result`、`workbuddy_jobs`）已声明 `readOnlyHint: true`，可在只读非交互 `codex exec` 下直接免审批调用（Windows 非交互调用建议关闭 stdin，避免 `codex exec` 等待标准输入 EOF）：
  ```powershell
  cmd /c "codex exec --ephemeral --skip-git-repo-check -s read-only \"Call workbuddy_health and workbuddy_models, then report strict_ready and models_count.\" < NUL"
  ```
- **执行型工具**（`workbuddy_ask`、`workbuddy_run`、`workbuddy_retry`、`workbuddy_cancel`）声明为 `readOnlyHint: false`：在 Codex Desktop / 交互 TUI 中按提示确认即可调用；在非交互 `codex exec` 下即使传 `approval_policy="never"` 也会被 Codex 拒绝审批，需改用交互模式或按 Codex 版本配置 `--approvals-reviewer auto-review`。

### 5. CLI 常用命令速查

```powershell
# 只读提问（支持 --stdin 管道输入与多个 --file）
python -m workbuddy_desktop ask --model deepseek-v4.1-flash --file README.md "总结核心架构亮点"

# 执行完整 Agent 任务并保留桌面会话
python -m workbuddy_desktop run --keep-conversation --model deepseek-v4.1-flash "列出当前工作区待办"

# 任务查询 / 读取正文 / 取消 / 换模型重试
python -m workbuddy_desktop jobs --limit 20
python -m workbuddy_desktop status <job_id>
python -m workbuddy_desktop result <job_id> --raw
python -m workbuddy_desktop cancel <job_id>
python -m workbuddy_desktop retry <job_id> --model custom-local:deepseek-v4.1-flash

# 清理 7 天前的本地任务记录、快照与结果（含 SQLite WAL checkpoint + VACUUM）
python -m workbuddy_desktop cleanup --retention-days 7
```

### 6. 常见问题排查

| 现象 / 错误码 (`reason_code`) | 含义与处理方式 |
|---|---|
| `cdp_not_enabled` | WorkBuddy 已运行但未开启回环 CDP；运行 `python -m workbuddy_desktop ensure-cdp --port 9233 --restart` 平滑重启即可 |
| `quota_exhausted` | 当前腾讯账号付费积分已耗尽；切换至 `models --free-only` 中的 `x0.00` 模型（如 `deepseek-v4.1-flash`、`hy4.1-flash`）、`custom-local:*` 模型，或充值后使用 `workbuddy_retry` 重跑 |
| `egress_denied` | 附件命中敏感凭据黑名单（`.env` / 私钥 / `models.json` / `auth/` 等），已被安全门禁拦截 |
| `empty_response` | 上游返回空内容（已标记 `retryable: true`），可直接调用 `workbuddy_retry` 重试 |
| MCP 中文乱码或 `workbuddy_models` 无响应 | 旧版未注入 `PYTHONUTF8=1` 或常驻 MCP 进程仍是旧代码；重新执行 `python scripts/install_integrations.py --target all` 并重启/重载 Codex 或 Antigravity 的 MCP 进程 |
| Codex 提示 MCP 配置指向不存在的 Python 路径 | 原配置中的 venv/Python 已迁移或删除；在目标机器重跑 `python scripts/install_integrations.py --target codex` 即可自动校验并修复 |

---

## 四、开发与测试

```powershell
# 运行全量单元测试与仓库卫生门禁（零硬编码个人路径检查）
python -m pytest -q
```

---

## 五、开源许可（License）

本项目采用 **MIT + No Capture License (MITNC-1.1)**（`SPDX-License-Identifier: LicenseRef-MITNC-1.1`，Source-Available License），详见仓库根目录 [LICENSE](LICENSE)。
