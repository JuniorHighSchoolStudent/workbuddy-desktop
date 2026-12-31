"""Tests for scripts/install_integrations.py idempotency and preservation of existing configs."""

from __future__ import annotations

import json
import subprocess
import sys
import tomllib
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

    # Verify Antigravity plugin layout & UTF-8 env injection
    plugin_dir = fake_home / ".gemini" / "config" / "plugins" / "workbuddy-desktop"
    assert (plugin_dir / "plugin.json").is_file()
    assert (plugin_dir / "skills" / "workbuddy-desktop" / "SKILL.md").is_file()
    mcp_cfg = json.loads((plugin_dir / "mcp_config.json").read_text(encoding="utf-8"))
    srv = mcp_cfg["mcpServers"]["workbuddy-desktop"]
    assert "9233" in srv["args"]
    assert srv["env"]["PYTHONUTF8"] == "1"
    assert srv["env"]["PYTHONIOENCODING"] == "utf-8"
    assert srv["env"]["PYTHONUNBUFFERED"] == "1"
    assert srv["env"]["WORKBUDDY_DESKTOP_DATA_DIR"] == str(fake_data.resolve())

    # Verify Codex config preserved existing sections, is valid TOML, and injected UTF-8 env
    updated_toml = codex_toml.read_text(encoding="utf-8")
    assert updated_toml.count("[mcp_servers.workbuddy_desktop]") == 1
    assert "[mcp_servers.gemini_desktop]" in updated_toml
    assert "[hooks.state]" in updated_toml
    parsed = tomllib.loads(updated_toml)
    wb_env = parsed["mcp_servers"]["workbuddy_desktop"]["env"]
    assert wb_env["PYTHONUTF8"] == "1"
    assert wb_env["PYTHONIOENCODING"] == "utf-8"
    assert wb_env["PYTHONUNBUFFERED"] == "1"
    assert wb_env["WORKBUDDY_DESKTOP_DATA_DIR"] == str(fake_data.resolve())
    assert (codex_dir / "skills" / "workbuddy-desktop" / "SKILL.md").is_file()


def test_installer_rejects_missing_python_and_handles_quotes_and_bom(tmp_path: Path) -> None:
    fake_home = tmp_path / "O'Brien_home"
    codex_dir = fake_home / ".codex"
    codex_dir.mkdir(parents=True)
    codex_toml = codex_dir / "config.toml"
    original = "\ufeff[mcp_servers.other]\ncommand = 'python'\n"
    codex_toml.write_text(original, encoding="utf-8")

    # Missing python path must fail closed without touching config.toml
    bad = subprocess.run(
        [
            sys.executable,
            str(INSTALLER),
            "--target",
            "codex",
            "--python",
            str(tmp_path / "does_not_exist_python.exe"),
            "--target-home",
            str(fake_home),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert bad.returncode != 0
    assert codex_toml.read_text(encoding="utf-8") == original

    # Valid run with single-quote in data-dir and BOM in existing config.toml must produce valid TOML
    quoted_data = fake_home / "data's dir"
    ok = subprocess.run(
        [
            sys.executable,
            str(INSTALLER),
            "--target",
            "codex",
            "--target-home",
            str(fake_home),
            "--data-dir",
            str(quoted_data),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    summary = json.loads(ok.stdout)
    assert summary["python_exists"] is True
    raw_written = codex_toml.read_bytes()
    assert not raw_written.startswith(b"\xef\xbb\xbf")
    parsed = tomllib.loads(raw_written.decode("utf-8"))
    assert parsed["mcp_servers"]["workbuddy_desktop"]["env"]["WORKBUDDY_DESKTOP_DATA_DIR"] == str(quoted_data.resolve())
