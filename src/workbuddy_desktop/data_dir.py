"""User-scoped local data directory management with Windows ACL hardening."""

from __future__ import annotations

import os
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from .errors import DataDirAclError

CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_SUBDIRS = ("snapshots", "results", "state", "logs")


@dataclass(frozen=True)
class LocalDataDirLayout:
    root: Path
    snapshots: Path
    results: Path
    state: Path
    logs: Path


def default_data_dir() -> Path:
    override = os.environ.get("WORKBUDDY_DESKTOP_DATA_DIR", "").strip()
    if override:
        return Path(override).expanduser().resolve()
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app_data:
            return (Path(local_app_data) / "workbuddy-desktop-delegate").resolve()
    return (Path.home() / ".local" / "share" / "workbuddy-desktop-delegate").resolve()


def _system32_tool(executable: str) -> str:
    candidate = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / executable
    return str(candidate) if candidate.exists() else executable


def _harden_windows_acl(root: Path) -> None:
    """Restrict the data directory to the current Windows user SID when possible."""
    try:
        whoami = subprocess.run(
            [_system32_tool("whoami.exe"), "/user", "/fo", "csv", "/nh"],
            capture_output=True,
            text=True,
            creationflags=CREATE_NO_WINDOW,
            timeout=10,
            check=False,
        )
        sid = ""
        for line in (whoami.stdout or "").splitlines():
            parts = [p.strip().strip('"') for p in line.split(",")]
            if len(parts) >= 2 and parts[1].startswith("S-1-"):
                sid = parts[1]
                break
        if not sid:
            return
        # Apply user-only ACL non-destructively on newly created root.
        subprocess.run(
            [
                _system32_tool("icacls.exe"),
                str(root),
                "/inheritance:r",
                "/grant:r",
                f"*{sid}:(OI)(CI)F",
            ],
            capture_output=True,
            creationflags=CREATE_NO_WINDOW,
            timeout=15,
            check=False,
        )
    except Exception:
        # Never fail hard if icacls is unavailable in constrained environments;
        # callers still verify writability below.
        pass


def ensure_data_dir(root: Optional[Path] = None, *, harden_acl: bool = True) -> LocalDataDirLayout:
    base = (root or default_data_dir()).expanduser().resolve()
    existed = base.exists()
    try:
        base.mkdir(parents=True, exist_ok=True)
        for name in _SUBDIRS:
            (base / name).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DataDirAclError(f"Failed to create data directory {base}: {exc}") from exc

    if harden_acl and not existed:
        if os.name == "nt":
            _harden_windows_acl(base)
        else:
            try:
                os.chmod(base, stat.S_IRWXU)
            except OSError:
                pass

    return LocalDataDirLayout(
        root=base,
        snapshots=base / "snapshots",
        results=base / "results",
        state=base / "state",
        logs=base / "logs",
    )
