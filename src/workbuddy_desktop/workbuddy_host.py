"""WorkBuddy Desktop discovery, process inspection, and safe CDP bootstrap."""

from __future__ import annotations

import json
import os
import re
import socket
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from .data_dir import CREATE_NO_WINDOW
from .errors import CdpConnectionError

DEFAULT_CDP_HOST = "127.0.0.1"
DEFAULT_CDP_PORT = 9233
_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_SEMVER_RE = re.compile(r"^(\d+)\.(\d+)\.(\d+)(?:[.-](.+))?$")
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _format_host_for_url(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host


@dataclass(frozen=True)
class WorkBuddyInstallInfo:
    install_root: Path
    version: str
    app_exe: Path
    config_dir: Path


def _parse_version_tuple(name: str) -> Tuple[int, int, int, str]:
    m = _SEMVER_RE.match(name.strip())
    if not m:
        return (0, 0, 0, name)
    return (int(m.group(1)), int(m.group(2)), int(m.group(3)), m.group(4) or "")


def discover_workbuddy_install(
    *,
    install_root: Optional[Path] = None,
    config_dir: Optional[Path] = None,
) -> Optional[WorkBuddyInstallInfo]:
    """Locate the newest installed WorkBuddy-app.exe without hardcoding a version."""
    cfg_dir = (
        config_dir
        or Path(os.environ.get("WORKBUDDY_CONFIG_DIR", "").strip() or (Path.home() / ".workbuddy"))
    ).expanduser()

    candidates: List[Path] = []
    env_exe = os.environ.get("WORKBUDDY_APP_EXE", "").strip()
    if env_exe:
        p = Path(env_exe).expanduser()
        if p.is_file():
            ver = p.parent.name
            return WorkBuddyInstallInfo(
                install_root=p.parent.parent.parent if p.parent.parent.name == "versions" else p.parent,
                version=ver,
                app_exe=p.resolve(),
                config_dir=cfg_dir,
            )

    if install_root:
        candidates.append(install_root)
    else:
        for env_var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
            base = os.environ.get(env_var, "").strip()
            if base:
                candidates.append(Path(base) / "WorkBuddy")
                candidates.append(Path(base) / "Programs" / "WorkBuddy")

    # Prefer version recorded in ~/.workbuddy/last-launch.json when valid.
    preferred_version = ""
    last_launch = cfg_dir / "last-launch.json"
    if last_launch.is_file():
        try:
            payload = json.loads(last_launch.read_text(encoding="utf-8"))
            preferred_version = str(payload.get("version") or "").strip()
        except Exception:
            preferred_version = ""

    for root in candidates:
        versions_dir = root / "versions"
        if versions_dir.is_dir():
            if preferred_version:
                pref_exe = versions_dir / preferred_version / "WorkBuddy-app.exe"
                if pref_exe.is_file():
                    return WorkBuddyInstallInfo(
                        install_root=root.resolve(),
                        version=preferred_version,
                        app_exe=pref_exe.resolve(),
                        config_dir=cfg_dir,
                    )
            version_dirs = [d for d in versions_dir.iterdir() if d.is_dir() and (d / "WorkBuddy-app.exe").is_file()]
            if version_dirs:
                newest = max(version_dirs, key=lambda d: _parse_version_tuple(d.name))
                return WorkBuddyInstallInfo(
                    install_root=root.resolve(),
                    version=newest.name,
                    app_exe=(newest / "WorkBuddy-app.exe").resolve(),
                    config_dir=cfg_dir,
                )
        direct_exe = root / "WorkBuddy-app.exe"
        if direct_exe.is_file():
            return WorkBuddyInstallInfo(
                install_root=root.resolve(),
                version="unknown",
                app_exe=direct_exe.resolve(),
                config_dir=cfg_dir,
            )
    return None


def validate_loopback_host(host: str) -> str:
    clean = (host or "").strip().lower()
    if clean not in _LOOPBACK_HOSTS:
        raise CdpConnectionError(
            "non_loopback_cdp_host",
            f"Refusing non-loopback CDP host {host!r}; only 127.0.0.1 / localhost are allowed.",
            retryable=False,
        )
    return "127.0.0.1" if clean == "localhost" else clean


def probe_cdp_version(host: str = DEFAULT_CDP_HOST, port: int = DEFAULT_CDP_PORT, *, timeout_sec: float = 1.5) -> Optional[Dict[str, Any]]:
    safe_host = validate_loopback_host(host)
    url = f"http://{_format_host_for_url(safe_host)}:{int(port)}/json/version"
    try:
        req = urllib.request.Request(url, method="GET")
        with _NO_PROXY_OPENER.open(req, timeout=timeout_sec) as resp:
            if resp.status != 200:
                return None
            return json.loads(resp.read().decode("utf-8"))
    except Exception:
        return None


def list_cdp_targets(host: str = DEFAULT_CDP_HOST, port: int = DEFAULT_CDP_PORT, *, timeout_sec: float = 2.0) -> List[Dict[str, Any]]:
    safe_host = validate_loopback_host(host)
    url = f"http://{_format_host_for_url(safe_host)}:{int(port)}/json/list"
    try:
        req = urllib.request.Request(url, method="GET")
        with _NO_PROXY_OPENER.open(req, timeout=timeout_sec) as resp:
            if resp.status != 200:
                return []
            data = json.loads(resp.read().decode("utf-8"))
            return data if isinstance(data, list) else []
    except Exception:
        return []


def is_workbuddy_renderer_url(url: str) -> bool:
    """Ensure we only ever attach to the local WorkBuddy Electron renderer page."""
    if not isinstance(url, str):
        return False
    low = url.lower()
    return low.startswith("file:///") and "/resources/app.asar/renderer/index.html" in low


def find_workbuddy_renderer_target(
    host: str = DEFAULT_CDP_HOST,
    port: int = DEFAULT_CDP_PORT,
    *,
    timeout_sec: float = 2.0,
) -> Optional[Dict[str, Any]]:
    targets = list_cdp_targets(host, port, timeout_sec=timeout_sec)
    for t in targets:
        if t.get("type") == "page" and is_workbuddy_renderer_url(str(t.get("url") or "")):
            return t
    return None


def list_running_workbuddy_pids() -> List[int]:
    if os.name != "nt":
        return []
    try:
        proc = subprocess.run(
            [
                "powershell.exe",
                "-NoProfile",
                "-Command",
                "(Get-Process -Name 'WorkBuddy-app' -ErrorAction SilentlyContinue).Id",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
            timeout=8,
            check=False,
        )
        return sorted(int(line.strip()) for line in (proc.stdout or "").splitlines() if line.strip().isdigit())
    except Exception:
        return []


def is_tcp_port_open(host: str, port: int, timeout_sec: float = 0.5) -> bool:
    safe_host = validate_loopback_host(host)
    try:
        with socket.create_connection((safe_host, int(port)), timeout=timeout_sec):
            return True
    except OSError:
        return False


def stop_workbuddy_processes(*, wait_timeout_sec: float = 10.0) -> List[int]:
    """Gracefully close WorkBuddy main window, then terminate remaining tray processes."""
    pids = list_running_workbuddy_pids()
    if not pids or os.name != "nt":
        return []
    subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-Command",
            "Get-Process -Name 'WorkBuddy-app' -ErrorAction SilentlyContinue | ForEach-Object { $_.CloseMainWindow() | Out-Null }",
        ],
        capture_output=True,
        creationflags=CREATE_NO_WINDOW,
        timeout=8,
        check=False,
    )
    deadline = time.monotonic() + min(2.5, wait_timeout_sec)
    while time.monotonic() < deadline:
        if not list_running_workbuddy_pids():
            return pids
        time.sleep(0.25)

    remaining = list_running_workbuddy_pids()
    for pid in remaining:
        subprocess.run(
            ["taskkill.exe", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            creationflags=CREATE_NO_WINDOW,
            timeout=8,
            check=False,
        )
    deadline2 = time.monotonic() + wait_timeout_sec
    while time.monotonic() < deadline2:
        if not list_running_workbuddy_pids():
            break
        time.sleep(0.25)
    return pids


def _launch_windows_detached_with_cdp(app_exe: Path, port: int, env: Dict[str, str]) -> int:
    exe_str = str(app_exe)
    ps_script = (
        "$startup = New-CimInstance -ClassName Win32_ProcessStartup -ClientOnly -Property @{ ShowWindow = [uint16]7 }; "
        f"$cmd = 'cmd.exe /c \"set WORKBUDDY_REMOTE_DEBUGGING_PORT={int(port)}&& start \"\" /min \"{exe_str}\"\"'; "
        "$res = Invoke-CimMethod -ClassName Win32_Process -MethodName Create -Arguments @{ CommandLine = $cmd; ProcessStartupInformation = $startup }; "
        "if ($res.ReturnValue -eq 0) { Write-Output $res.ProcessId }"
    )
    try:
        res = subprocess.run(
            ["powershell.exe", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=CREATE_NO_WINDOW,
            timeout=10,
            check=False,
        )
        out = (res.stdout or "").strip()
        if res.returncode == 0 and out.isdigit():
            return int(out)
    except Exception:
        pass

    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 7  # SW_SHOWMINNOACTIVE
    proc = subprocess.Popen(
        [exe_str],
        env=env,
        startupinfo=si,
        creationflags=0x00000008 | 0x00000200,
        close_fds=True,
    )
    return proc.pid


def launch_workbuddy_with_cdp(
    *,
    port: int = DEFAULT_CDP_PORT,
    host: str = DEFAULT_CDP_HOST,
    install_info: Optional[WorkBuddyInstallInfo] = None,
    wait_ready_sec: float = 25.0,
) -> Dict[str, Any]:
    """Launch WorkBuddy minimized (SW_SHOWMINNOACTIVE) with WORKBUDDY_REMOTE_DEBUGGING_PORT."""
    safe_host = validate_loopback_host(host)
    info = install_info or discover_workbuddy_install()
    if info is None:
        raise CdpConnectionError(
            "workbuddy_not_installed",
            "Could not locate WorkBuddy-app.exe. Set WORKBUDDY_APP_EXE if installed in a custom path.",
            retryable=False,
        )

    env = os.environ.copy()
    env["WORKBUDDY_REMOTE_DEBUGGING_PORT"] = str(int(port))

    if os.name == "nt":
        # Prefer WMI Win32_Process.Create so the launched WorkBuddy desktop instance
        # survives outside constrained caller Job Objects (e.g. CLI subshells).
        launched_pid = _launch_windows_detached_with_cdp(info.app_exe, int(port), env)
    else:
        proc = subprocess.Popen([str(info.app_exe)], env=env, start_new_session=True, close_fds=True)
        launched_pid = proc.pid

    deadline = time.monotonic() + float(wait_ready_sec)
    version_info: Optional[Dict[str, Any]] = None
    target: Optional[Dict[str, Any]] = None
    while time.monotonic() < deadline:
        version_info = probe_cdp_version(safe_host, port, timeout_sec=1.0)
        if version_info:
            target = find_workbuddy_renderer_target(safe_host, port, timeout_sec=1.0)
            if target:
                break
        time.sleep(0.4)

    if not version_info or not target:
        raise CdpConnectionError(
            "cdp_launch_timeout",
            f"WorkBuddy launched (PID {launched_pid}) but CDP renderer target on {safe_host}:{port} did not become ready within {wait_ready_sec}s.",
            retryable=True,
            details={"pid": launched_pid, "port": int(port)},
        )

    return {
        "pid": launched_pid,
        "version": info.version,
        "app_exe": str(info.app_exe),
        "cdp_host": safe_host,
        "cdp_port": int(port),
        "browser": version_info.get("Browser"),
        "target_id": target.get("id"),
    }


def ensure_workbuddy_cdp_ready(
    *,
    host: str = DEFAULT_CDP_HOST,
    port: int = DEFAULT_CDP_PORT,
    auto_launch: bool = True,
    allow_restart: bool = False,
    wait_ready_sec: float = 25.0,
) -> Dict[str, Any]:
    """Ensure WorkBuddy CDP is reachable on loopback; fail-closed if restart is required and not authorized."""
    safe_host = validate_loopback_host(host)
    ver = probe_cdp_version(safe_host, port, timeout_sec=1.2)
    if ver:
        target = find_workbuddy_renderer_target(safe_host, port, timeout_sec=1.5)
        if target:
            return {
                "status": "already_ready",
                "cdp_host": safe_host,
                "cdp_port": int(port),
                "browser": ver.get("Browser"),
                "target_id": target.get("id"),
            }
        raise CdpConnectionError(
            "cdp_target_not_workbuddy",
            f"CDP port {safe_host}:{port} is open, but no WorkBuddy renderer target was found (another Chromium process may be using port {port}).",
            retryable=False,
            details={"cdp_host": safe_host, "cdp_port": int(port), "browser": ver.get("Browser")},
        )

    running_pids = list_running_workbuddy_pids()
    if running_pids and not allow_restart:
        raise CdpConnectionError(
            "cdp_not_enabled",
            (
                f"WorkBuddy Desktop is running (PIDs: {running_pids}) without WORKBUDDY_REMOTE_DEBUGGING_PORT={port}. "
                f"Run `workbuddy-desktop ensure-cdp --port {port} --restart` (or set WORKBUDDY_AUTO_RESTART_FOR_CDP=1) "
                "to restart WorkBuddy minimized with loopback CDP enabled."
            ),
            retryable=True,
            details={"running_pids": running_pids, "cdp_port": int(port)},
        )

    if running_pids and allow_restart:
        stop_workbuddy_processes()

    if not auto_launch:
        raise CdpConnectionError(
            "workbuddy_not_running",
            f"WorkBuddy Desktop is not running and auto_launch is disabled (expected CDP on {safe_host}:{port}).",
            retryable=True,
            details={"cdp_port": int(port)},
        )

    launched = launch_workbuddy_with_cdp(port=port, host=safe_host, wait_ready_sec=wait_ready_sec)
    launched["status"] = "restarted" if running_pids else "launched"
    return launched
