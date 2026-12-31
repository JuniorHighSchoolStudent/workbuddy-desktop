#!/usr/bin/env python3
"""Idempotent local installer for Antigravity plugin and Codex MCP/Skill."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Optional, Sequence

try:
    import tomllib  # Python 3.11+
except ModuleNotFoundError:  # pragma: no cover - Python 3.9/3.10 fallback
    tomllib = None  # type: ignore[assignment]

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_DIR = REPO_ROOT / "src"
TEMPLATE_DIR = REPO_ROOT / "integrations" / "antigravity-plugin"
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))

from workbuddy_desktop.data_dir import default_data_dir, ensure_data_dir  # noqa: E402
from workbuddy_desktop.workbuddy_host import DEFAULT_CDP_PORT  # noqa: E402

_CODEX_SECTION_RE = re.compile(
    r"\n?\[mcp_servers\.workbuddy_desktop\][ \t]*(?:#[^\r\n]*)?(?:\r?\n|$).*?"
    r"(?=\r?\n\[(?!mcp_servers\.workbuddy_desktop(?:\.|\])).+\]|\Z)",
    re.DOTALL,
)


def _toml_string(value: str) -> str:
    """Encode a TOML string safely: use literal '...' when legal, else basic JSON-escaped string."""
    if "'" not in value and "\n" not in value and "\r" not in value and "\t" not in value:
        return f"'{value}'"
    return json.dumps(value, ensure_ascii=False)


def resolve_python_exe(raw: Optional[str]) -> Path:
    """Resolve and validate a real Python executable path (rejecting missing paths and pythonw.exe)."""
    text = (raw or "").strip().strip('"').strip("'")
    if not text:
        raise SystemExit("Python executable path is empty; pass --python <path-to-python.exe>.")
    expanded = os.path.expandvars(os.path.expanduser(text))
    candidate = Path(expanded)

    if not candidate.is_absolute() and os.sep not in expanded and "/" not in expanded:
        found = shutil.which(expanded)
        if not found:
            raise SystemExit(f"Python executable not found on PATH: {raw!r}")
        candidate = Path(found)
    else:
        # Preserve Windows venv Scripts/python.exe path without following symlinks to base Python.
        candidate = Path(os.path.abspath(str(candidate)))

    if not candidate.is_file():
        raise SystemExit(f"Python executable does not exist or is not a file: {candidate}")

    if candidate.name.lower() == "pythonw.exe":
        sibling = candidate.with_name("python.exe")
        if sibling.is_file():
            candidate = sibling
        else:
            raise SystemExit(
                f"Refusing pythonw.exe for stdio MCP server (no console stdio): {candidate}. "
                "Pass --python pointing to python.exe."
            )
    return candidate


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
        os.replace(str(tmp_path), str(path))
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def build_codex_mcp_toml_block(
    *,
    python_exe: Path,
    src_dir: Path,
    cdp_port: int,
    max_concurrency: int,
    exec_timeout_sec: int,
    default_model: Optional[str] = None,
    auto_restart: bool = False,
    data_dir: Optional[Path] = None,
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
        args_items.extend(['"--default-model"', json.dumps(default_model, ensure_ascii=False)])

    lines = [
        "[mcp_servers.workbuddy_desktop]",
        f"command = {_toml_string(str(python_exe))}",
        f"args = [{', '.join(args_items)}]",
        "startup_timeout_sec = 60",
        "tool_timeout_sec = 330",
        "",
        "[mcp_servers.workbuddy_desktop.env]",
        f"PYTHONPATH = {_toml_string(str(src_dir))}",
        'PYTHONUTF8 = "1"',
        'PYTHONIOENCODING = "utf-8"',
        'PYTHONUNBUFFERED = "1"',
        f'WORKBUDDY_DESKTOP_CDP_PORT = "{int(cdp_port)}"',
        f'WORKBUDDY_DESKTOP_EXEC_TIMEOUT_SEC = "{int(exec_timeout_sec)}"',
    ]
    if data_dir is not None:
        lines.append(f"WORKBUDDY_DESKTOP_DATA_DIR = {_toml_string(str(data_dir))}")
    if auto_restart:
        lines.append('WORKBUDDY_AUTO_RESTART_FOR_CDP = "1"')
    return "\n".join(lines)


def upsert_codex_config_toml(existing_text: str, block: str) -> str:
    normalized = existing_text.lstrip("\ufeff").replace("\r\n", "\n")
    cleaned = _CODEX_SECTION_RE.sub("", normalized).rstrip()
    hooks_marker = "\n[hooks.state]"
    idx = cleaned.find(hooks_marker)
    if idx != -1:
        before = cleaned[:idx].rstrip()
        after = cleaned[idx + 1 :]
        result = f"{before}\n\n{block}\n\n{after}\n"
    elif not cleaned:
        result = f"{block}\n"
    else:
        result = f"{cleaned}\n\n{block}\n"
    if tomllib is not None:
        tomllib.loads(result)
    return result


def build_antigravity_mcp_config(
    *,
    python_exe: Path,
    src_dir: Path,
    cdp_port: int,
    max_concurrency: int,
    exec_timeout_sec: int,
    default_model: Optional[str] = None,
    auto_restart: bool = False,
    data_dir: Optional[Path] = None,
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
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "PYTHONUNBUFFERED": "1",
        "WORKBUDDY_DESKTOP_CDP_PORT": str(int(cdp_port)),
        "WORKBUDDY_DESKTOP_EXEC_TIMEOUT_SEC": str(int(exec_timeout_sec)),
    }
    if data_dir is not None:
        env["WORKBUDDY_DESKTOP_DATA_DIR"] = str(data_dir)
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

    python_exe = resolve_python_exe(args.python)
    src_dir = SRC_DIR.resolve()
    if not (src_dir / "workbuddy_desktop" / "__init__.py").is_file():
        raise SystemExit(f"Missing workbuddy_desktop package under {src_dir}")
    home_dir = Path(args.target_home).resolve() if args.target_home else Path.home().resolve()
    explicit_data_dir = Path(args.data_dir).expanduser().resolve() if args.data_dir else None
    raw_data_dir = explicit_data_dir if explicit_data_dir is not None else default_data_dir().resolve()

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
        data_dir=explicit_data_dir,
    )
    toml_block = build_codex_mcp_toml_block(
        python_exe=python_exe,
        src_dir=src_dir,
        cdp_port=args.cdp_port,
        max_concurrency=args.max_concurrency,
        exec_timeout_sec=args.exec_timeout_sec,
        default_model=args.default_model,
        auto_restart=args.auto_restart,
        data_dir=explicit_data_dir,
    )

    summary = {
        "dry_run": bool(args.dry_run),
        "target": args.target,
        "python_exe": str(python_exe),
        "python_exists": python_exe.is_file(),
        "src_dir": str(src_dir),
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
        _atomic_write_text(
            agy_plugin_dir / "mcp_config.json",
            json.dumps(mcp_cfg, ensure_ascii=False, indent=2) + "\n",
        )

    if args.target in ("all", "codex"):
        codex_cfg_path.parent.mkdir(parents=True, exist_ok=True)
        existing = codex_cfg_path.read_text(encoding="utf-8-sig") if codex_cfg_path.exists() else ""
        updated = upsert_codex_config_toml(existing, toml_block)
        _atomic_write_text(codex_cfg_path, updated)
        codex_skill_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(
            TEMPLATE_DIR / "skills" / "workbuddy-desktop" / "SKILL.md",
            codex_skill_path,
        )

    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
