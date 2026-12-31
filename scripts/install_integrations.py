#!/usr/bin/env python3
"""Idempotent local installer for Antigravity plugin and Codex MCP/Skill."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from pathlib import Path
from typing import Optional, Sequence

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
TEMPLATE_DIR = REPO_ROOT / "integrations" / "antigravity-plugin"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from workbuddy_desktop.data_dir import default_data_dir, ensure_data_dir  # noqa: E402
from workbuddy_desktop.workbuddy_host import DEFAULT_CDP_PORT  # noqa: E402

_CODEX_SECTION_RE = re.compile(
    r"\n?\[mcp_servers\.workbuddy_desktop\]\r?\n.*?"
    r"(?=\r?\n\[(?!mcp_servers\.workbuddy_desktop(?:\.|\])).+\]|\Z)",
    re.DOTALL,
)


def _toml_single_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def build_codex_mcp_toml_block(
    *,
    python_exe: Path,
    src_dir: Path,
    cdp_port: int,
    max_concurrency: int,
    exec_timeout_sec: int,
    default_model: Optional[str] = None,
    auto_restart: bool = False,
) -> str:
    args_items = [
        '"-m"',
        '"workbuddy_desktop"',
        '"mcp"',
        '"--cdp-port"',
        json.dumps(str(int(cdp_port))),
        '"--max-concurrency"',
        json.dumps(str(int(max_concurrency))),
    ]
    if default_model:
        args_items.extend(['"--default-model"', json.dumps(default_model)])

    lines = [
        "[mcp_servers.workbuddy_desktop]",
        f"command = {_toml_single_quote(str(python_exe))}",
        f"args = [{', '.join(args_items)}]",
        "startup_timeout_sec = 60",
        "tool_timeout_sec = 330",
        "",
        "[mcp_servers.workbuddy_desktop.env]",
        f"PYTHONPATH = {_toml_single_quote(str(src_dir))}",
        f'WORKBUDDY_DESKTOP_CDP_PORT = "{int(cdp_port)}"',
        f'WORKBUDDY_DESKTOP_EXEC_TIMEOUT_SEC = "{int(exec_timeout_sec)}"',
    ]
    if auto_restart:
        lines.append('WORKBUDDY_AUTO_RESTART_FOR_CDP = "1"')
    return "\n".join(lines)


def upsert_codex_config_toml(existing_text: str, block: str) -> str:
    cleaned = _CODEX_SECTION_RE.sub("", existing_text).rstrip()
    hooks_marker = "\n[hooks.state]"
    idx = cleaned.find(hooks_marker)
    if idx != -1:
        before = cleaned[:idx].rstrip()
        after = cleaned[idx + 1 :]
        return f"{before}\n\n{block}\n\n{after}\n"
    if not cleaned:
        return f"{block}\n"
    return f"{cleaned}\n\n{block}\n"


def build_antigravity_mcp_config(
    *,
    python_exe: Path,
    src_dir: Path,
    cdp_port: int,
    max_concurrency: int,
    exec_timeout_sec: int,
    default_model: Optional[str] = None,
    auto_restart: bool = False,
) -> dict:
    args = [
        "-m",
        "workbuddy_desktop",
        "mcp",
        "--cdp-port",
        str(int(cdp_port)),
        "--max-concurrency",
        str(int(max_concurrency)),
    ]
    if default_model:
        args.extend(["--default-model", default_model])
    env = {
        "PYTHONPATH": str(src_dir),
        "WORKBUDDY_DESKTOP_CDP_PORT": str(int(cdp_port)),
        "WORKBUDDY_DESKTOP_EXEC_TIMEOUT_SEC": str(int(exec_timeout_sec)),
    }
    if auto_restart:
        env["WORKBUDDY_AUTO_RESTART_FOR_CDP"] = "1"
    return {
        "mcpServers": {
            "workbuddy-desktop": {
                "command": str(python_exe),
                "args": args,
                "env": env,
            }
        }
    }


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Install/sync workbuddy-desktop Antigravity plugin and Codex MCP+Skill."
    )
    parser.add_argument("--target", choices=("all", "antigravity", "codex"), default="all")
    parser.add_argument("--cdp-port", type=int, default=DEFAULT_CDP_PORT)
    parser.add_argument("--max-concurrency", type=int, default=3)
    parser.add_argument("--exec-timeout-sec", type=int, default=300)
    parser.add_argument("--default-model", default=None)
    parser.add_argument("--auto-restart", action="store_true")
    parser.add_argument("--python", default=sys.executable)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--target-home", default=None, help="Override home directory (for testing)")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)

    python_exe = Path(args.python).resolve()
    src_dir = SRC_DIR.resolve()
    home_dir = Path(args.target_home).resolve() if args.target_home else Path.home().resolve()
    raw_data_dir = Path(args.data_dir).resolve() if args.data_dir else default_data_dir().resolve()

    agy_plugin_dir = home_dir / ".gemini" / "config" / "plugins" / "workbuddy-desktop"
    codex_cfg_path = home_dir / ".codex" / "config.toml"
    codex_skill_path = home_dir / ".codex" / "skills" / "workbuddy-desktop" / "SKILL.md"

    mcp_cfg = build_antigravity_mcp_config(
        python_exe=python_exe,
        src_dir=src_dir,
        cdp_port=args.cdp_port,
        max_concurrency=args.max_concurrency,
        exec_timeout_sec=args.exec_timeout_sec,
        default_model=args.default_model,
        auto_restart=args.auto_restart,
    )
    toml_block = build_codex_mcp_toml_block(
        python_exe=python_exe,
        src_dir=src_dir,
        cdp_port=args.cdp_port,
        max_concurrency=args.max_concurrency,
        exec_timeout_sec=args.exec_timeout_sec,
        default_model=args.default_model,
        auto_restart=args.auto_restart,
    )

    summary = {
        "dry_run": bool(args.dry_run),
        "target": args.target,
        "data_dir": str(raw_data_dir),
        "cdp_port": int(args.cdp_port),
        "antigravity_plugin_dir": str(agy_plugin_dir) if args.target in ("all", "antigravity") else None,
        "codex_config_path": str(codex_cfg_path) if args.target in ("all", "codex") else None,
        "codex_skill_path": str(codex_skill_path) if args.target in ("all", "codex") else None,
    }
    if args.dry_run:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    ensure_data_dir(raw_data_dir)

    if args.target in ("all", "antigravity"):
        agy_plugin_dir.mkdir(parents=True, exist_ok=True)
        for rel in (
            Path("plugin.json"),
            Path("README.md"),
            Path("assets") / "logo.svg",
            Path("skills") / "workbuddy-desktop" / "SKILL.md",
        ):
            src_file = TEMPLATE_DIR / rel
            dst_file = agy_plugin_dir / rel
            dst_file.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(src_file, dst_file)
        (agy_plugin_dir / "mcp_config.json").write_text(
            json.dumps(mcp_cfg, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )

    if args.target in ("all", "codex"):
        codex_cfg_path.parent.mkdir(parents=True, exist_ok=True)
        existing = codex_cfg_path.read_text(encoding="utf-8") if codex_cfg_path.exists() else ""
        updated = upsert_codex_config_toml(existing, toml_block)
        codex_cfg_path.write_text(updated, encoding="utf-8")
        codex_skill_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(
            TEMPLATE_DIR / "skills" / "workbuddy-desktop" / "SKILL.md",
            codex_skill_path,
        )

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
