---
name: workbuddy-desktop
description: Delegate Q&A, code/document review, or Tencent office/connector tasks (PPTX, DOCX, SheetAgent, XMind, Tencent Docs, WeCom, Skills) to the local WorkBuddy Desktop client in the background via loopback CDP + window.wb SDK MCP tools (zero focus stealing, zero clipboard, multi-conversation concurrency).
---

# WorkBuddy Desktop Background Delegate (`workbuddy-desktop`)

The `workbuddy-desktop` plugin exposes an asynchronous, multi-conversation MCP bridge directly to the user's logged-in local WorkBuddy Desktop client via loopback CDP (`WORKBUDDY_REMOTE_DEBUGGING_PORT`, default `127.0.0.1:9233`) and WorkBuddy's renderer `window.wb` Host SDK.

## Key Capabilities & Guarantees

- **Zero Focus Stealing, Zero Clipboard, Zero DOM Fragility**: Connects strictly over loopback (`127.0.0.1`) to WorkBuddy's Electron renderer page and invokes `window.wb.conversations` directly—no UI clicking, no OS clipboard touch, and no stealing window focus.
- **Direct Reuse of Desktop Login State & Plugins**: Reuses the user's existing WorkBuddy Desktop session, spaces, office plugins (`workbuddy-pptx`, `workbuddy-docx`, `workbuddy-sheetagent`, `workbuddy-xmind`, `tencent-docs-plugin`), connectors, and all configured models (official, `x0.00` free tier, and `custom-local:*`).
- **True Multi-Conversation Concurrency**: Runs up to `max_concurrency` (default `3`) isolated WorkBuddy conversations concurrently without disturbing the conversation visible in the GUI.
- **Clean History with Active-View Guard**: `workbuddy_ask` automatically deletes its ephemeral conversation after capturing the reply—unless the user is currently viewing that conversation in the WorkBuddy Desktop UI (`window.wb.conversations.currentId`), in which case deletion is skipped (`deleted: false`) to prevent UI errors. Use `workbuddy_run` with `keep_conversation: true` when you want generated artifacts or chat history to remain in WorkBuddy Desktop.

## Typical Workflows

### 1. Check Readiness & Discover Models
1. Call `workbuddy_health()` to confirm WorkBuddy Desktop CDP (`strict_ready: true`) and logged-in state.
   - If `cdp_reachable` is `false` and WorkBuddy is already running without CDP, ask the user to run `python -m workbuddy_desktop ensure-cdp --restart` (restarts WorkBuddy minimized with `WORKBUDDY_REMOTE_DEBUGGING_PORT=9233`).
2. Call `workbuddy_models()` (or `workbuddy_models(custom_only=true)` / `workbuddy_models(free_only=true)`) to inspect exact model IDs and credits before dispatching.

### 2. Read-Only Analysis / Second Opinion (`workbuddy_ask`)
- `workbuddy_ask(prompt="...", files=["path/to/file.py"], model="deepseek-v4.1-flash", wait_sec=180)`
- For parallel fan-out, submit multiple calls with `wait_sec: 0`, poll `workbuddy_status(job_id=...)`, and fetch Markdown replies with `workbuddy_result(job_id=...)`.

### 3. Office / Connector / Persistent Agent Tasks (`workbuddy_run`)
- `workbuddy_run(prompt="...", model="...", space_id="...", keep_conversation=true, wait_sec=180)`
- Pass `conversation_id` to continue an existing WorkBuddy Desktop conversation.

### 4. Handling Quota Exhaustion (`quota_exhausted`)
- Official WorkBuddy models share the user's Tencent credit balance. If a call returns `reason_code: "quota_exhausted"`, report it honestly and retry with `workbuddy_retry(job_id=..., model="custom-local:...")` or a `x0.00` model.

### 5. Safety Guardrails
- Never attach secret/credential files (`.env`, `*.pem`, `*.key`, `id_rsa`, `auth/`, browser cookies, `models.json`); the egress guard blocks them fail-closed (`egress_denied`).
