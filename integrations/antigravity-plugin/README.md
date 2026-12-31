# WorkBuddy Desktop Antigravity Plugin

This plugin exposes the local `workbuddy-desktop` loopback CDP + `window.wb` SDK MCP server to Antigravity and Codex.

## Installation

Install automatically from the repository root:

```powershell
python scripts/install_integrations.py --target all
```

## Quick Start

1. Start (or smoothly restart) WorkBuddy Desktop minimized with loopback CDP enabled:
   ```powershell
   python -m workbuddy_desktop ensure-cdp --restart
   ```
2. Verify readiness via `workbuddy_health` and inspect available models via `workbuddy_models`.
3. Delegate read-only Q&A/reviews with `workbuddy_ask` or persistent desktop/office tasks with `workbuddy_run`.

## License

Licensed under **MIT + No Capture License (MITNC-1.1)** (`LicenseRef-MITNC-1.1`). See the repository root `LICENSE`.
