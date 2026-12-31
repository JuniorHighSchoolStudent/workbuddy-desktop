"""Tests for scripts/install_integrations.py idempotency and preservation of existing configs."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
INSTALLER = REPO_ROOT / "scripts" / "install_integrations.py"


def test_installer_idempotent_antigravity_and_codex(tmp_path: Path) -> None:
    fake_home = tmp_path / "home"
    fake_data = tmp_path / "data"
    codex_dir = fake_home / ".codex"
    codex_dir.mkdir(parents=True)
    codex_toml = codex_dir / "config.toml"
    codex_toml.write_text(
        "[mcp_servers.gemini_desktop]\ncommand = 'python'\n\n[hooks.state]\nenabled = true\n",
        encoding="utf-8",
    )

    for _ in range(2):
        res = subprocess.run(
            [
                sys.executable,
                str(INSTALLER),
                "--target",
                "all",
                "--cdp-port",
                "9233",
                "--target-home",
                str(fake_home),
                "--data-dir",
                str(fake_data),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        summary = json.loads(res.stdout)
        assert summary["dry_run"] is False

    # Verify Antigravity plugin layout
    plugin_dir = fake_home / ".gemini" / "config" / "plugins" / "workbuddy-desktop"
    assert (plugin_dir / "plugin.json").is_file()
    assert (plugin_dir / "skills" / "workbuddy-desktop" / "SKILL.md").is_file()
    mcp_cfg = json.loads((plugin_dir / "mcp_config.json").read_text(encoding="utf-8"))
    assert "workbuddy-desktop" in mcp_cfg["mcpServers"]
    assert "9233" in mcp_cfg["mcpServers"]["workbuddy-desktop"]["args"]

    # Verify Codex config preserved existing sections and did not duplicate workbuddy_desktop
    updated_toml = codex_toml.read_text(encoding="utf-8")
    assert updated_toml.count("[mcp_servers.workbuddy_desktop]") == 1
    assert "[mcp_servers.gemini_desktop]" in updated_toml
    assert "[hooks.state]" in updated_toml
    assert (codex_dir / "skills" / "workbuddy-desktop" / "SKILL.md").is_file()
