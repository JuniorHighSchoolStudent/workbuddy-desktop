# WorkBuddy Desktop 工作入口

本文件适用于所有参与 `workbuddy-desktop` 仓的 agent。说明与交付记录默认使用中文，代码标识、CLI 参数与协议字段保留英文。

## 项目定位与核心边界

- 本仓提供面向本机 **WorkBuddy Desktop** 的**零第三方依赖、零抢焦、零剪贴板、多会话并发后台 CLI 与 MCP 委托服务**，基于 WorkBuddy 原生内置的 `WORKBUDDY_REMOTE_DEBUGGING_PORT` 回环 CDP 与渲染进程 `window.wb` 宿主 SDK。
- **回环与目标页铁律**：所有 CDP 连接仅允许 `127.0.0.1` / `localhost` 回环，建连后强制校验 `socket.getpeername()` 回环地址，且仅允许附着至 WorkBuddy 本地渲染页（`file:///.../resources/app.asar/renderer/index.html`）。
- **不擅自中断桌面实例**：当 WorkBuddy 已在运行但未开启 CDP 时，默认 fail-closed 返回 `cdp_not_enabled`，仅在用户显式执行 `ensure-cdp --restart` 或配置 `WORKBUDDY_AUTO_RESTART_FOR_CDP=1` 时最小化重启。
- **敏感凭据硬拦截（`egress_guard`）**：读取本地附件前硬拦截 `.env`、`*.pem`、`*.key`、`id_rsa`、`.git/config`、`.workbuddy/auth/`、`workbuddy-desktop.info`、`models.json`、`endpoint.json` 与浏览器凭据目录。
- **无硬编码个人路径**：所有入库文件严禁出现硬编码个人用户目录路径或个人邮箱（由 `tests/test_repo_hygiene.py` 强制门禁检查）；Antigravity 插件与 Codex MCP 配置统一由 `scripts/install_integrations.py` 动态渲染安装。

## 路径分工

| 路径 | 职责 |
|---|---|
| `src/workbuddy_desktop/` | 核心 Host 发现、RFC 6455 回环 CDP 客户端、`window.wb` SDK 驱动、SQLite WAL 队列、CLI 与 stdio MCP Server |
| `integrations/antigravity-plugin/` | Antigravity 插件与 Skill 模板 |
| `scripts/install_integrations.py` | 一键幂等安装 Antigravity 插件与 Codex `config.toml`/Skill |
| `tests/` | 全量单元测试与仓库卫生门禁 |
