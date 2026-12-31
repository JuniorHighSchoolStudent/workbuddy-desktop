"""CLI entry point for workbuddy-desktop."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Optional, Sequence

from .data_dir import ensure_data_dir
from .errors import InputInvalidError, WorkBuddyError
from .sdk_driver import WorkBuddySdkDriver
from .service import DEFAULT_EXEC_TIMEOUT_SEC, DEFAULT_MAX_CONCURRENCY, WorkBuddyService
from .workbuddy_host import DEFAULT_CDP_HOST, DEFAULT_CDP_PORT, ensure_workbuddy_cdp_ready


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name, "").strip().lower()
    if not raw:
        return default
    return raw in ("1", "true", "yes", "on")


def build_service_from_args(args: argparse.Namespace) -> WorkBuddyService:
    data_dir = Path(args.data_dir).expanduser().resolve() if getattr(args, "data_dir", None) else None
    layout = ensure_data_dir(data_dir)
    driver = WorkBuddySdkDriver(
        host=getattr(args, "cdp_host", DEFAULT_CDP_HOST),
        port=int(getattr(args, "cdp_port", DEFAULT_CDP_PORT)),
        auto_launch=not getattr(args, "no_auto_launch", False),
        auto_restart=bool(getattr(args, "auto_restart", False)),
    )
    return WorkBuddyService(
        driver=driver,
        layout=layout,
        max_concurrency=int(getattr(args, "max_concurrency", DEFAULT_MAX_CONCURRENCY)),
        exec_timeout_sec=float(getattr(args, "exec_timeout_sec", DEFAULT_EXEC_TIMEOUT_SEC)),
        default_model=getattr(args, "default_model", None),
    )


def _configure_stdio_utf8() -> None:
    for stream, err_mode in (
        (sys.stdin, "replace"),
        (sys.stdout, "replace"),
        (sys.stderr, "replace"),
    ):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors=err_mode, newline="\n")
            except (OSError, ValueError):
                pass


def _read_prompt(positional: Optional[str], use_stdin: bool) -> str:
    if use_stdin:
        buf = getattr(sys.stdin, "buffer", None)
        try:
            if buf is not None:
                text = buf.read().decode("utf-8", errors="strict")
            else:
                text = sys.stdin.read()
        except UnicodeDecodeError as exc:
            raise InputInvalidError(f"Failed to decode UTF-8 prompt from stdin: {exc}") from exc
        if positional:
            return f"{positional}\n\n{text}".strip()
        return text.strip()
    return (positional or "").strip()


def _print_json(payload: object) -> None:
    print(json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False))


def build_parser() -> argparse.ArgumentParser:
    default_port = _env_int("WORKBUDDY_DESKTOP_CDP_PORT", DEFAULT_CDP_PORT)
    default_conc = _env_int("WORKBUDDY_DESKTOP_MAX_CONCURRENCY", DEFAULT_MAX_CONCURRENCY)
    default_timeout = _env_int("WORKBUDDY_DESKTOP_EXEC_TIMEOUT_SEC", int(DEFAULT_EXEC_TIMEOUT_SEC))
    default_model = os.environ.get("WORKBUDDY_DESKTOP_DEFAULT_MODEL", "").strip() or None
    default_restart = _env_bool("WORKBUDDY_AUTO_RESTART_FOR_CDP", False)

    parser = argparse.ArgumentParser(
        prog="workbuddy-desktop",
        description="Zero-focus-stealing loopback CDP + window.wb SDK CLI and MCP bridge for WorkBuddy Desktop.",
    )
    parser.add_argument("--cdp-host", default=DEFAULT_CDP_HOST)
    parser.add_argument("--cdp-port", type=int, default=default_port)
    parser.add_argument("--max-concurrency", type=int, default=default_conc)
    parser.add_argument("--exec-timeout-sec", type=int, default=default_timeout)
    parser.add_argument("--default-model", default=default_model)
    parser.add_argument("--data-dir", default=None)
    parser.add_argument("--no-auto-launch", action="store_true")
    parser.add_argument("--auto-restart", action="store_true", default=default_restart)

    sub = parser.add_subparsers(dest="command", required=True)

    p_doc = sub.add_parser("doctor", help="Read-only health check for WorkBuddy Desktop CDP & window.wb SDK")
    p_doc.add_argument("--json", action="store_true", dest="as_json", default=True)

    p_cdp = sub.add_parser("ensure-cdp", help="Launch or restart WorkBuddy minimized with WORKBUDDY_REMOTE_DEBUGGING_PORT")
    p_cdp.add_argument("--port", "--cdp-port", type=int, dest="ensure_cdp_port", default=None, help="Loopback CDP port override")
    p_cdp.add_argument("--restart", action="store_true", help="Restart running WorkBuddy Desktop to enable loopback CDP")
    p_cdp.add_argument("--wait-ready-sec", type=float, default=25.0)

    p_models = sub.add_parser("models", help="List available WorkBuddy models from window.wb.models.list()")
    p_models.add_argument("--json", action="store_true", dest="as_json")
    p_models.add_argument("--custom-only", action="store_true")
    p_models.add_argument("--free-only", action="store_true")

    p_spaces = sub.add_parser("spaces", help="List WorkBuddy spaces/groups")
    p_spaces.add_argument("--json", action="store_true", dest="as_json", default=True)

    p_ask = sub.add_parser("ask", help="Run a read-only Q&A/analysis prompt (auto-deletes ephemeral conversation)")
    p_ask.add_argument("prompt", nargs="?", default=None)
    p_ask.add_argument("--stdin", action="store_true")
    p_ask.add_argument("--file", action="append", dest="files", default=[])
    p_ask.add_argument("--model", default=None)
    p_ask.add_argument("--thought-level", default=None)
    p_ask.add_argument("--wait-sec", type=float, default=180.0)
    p_ask.add_argument("--json", action="store_true", dest="as_json")

    p_run = sub.add_parser("run", help="Run a WorkBuddy Agent task with optional plugins/connectors/persistent conversation")
    p_run.add_argument("prompt", nargs="?", default=None)
    p_run.add_argument("--stdin", action="store_true")
    p_run.add_argument("--file", action="append", dest="files", default=[])
    p_run.add_argument("--model", default=None)
    p_run.add_argument("--mode", default=None)
    p_run.add_argument("--permission-mode", default=None)
    p_run.add_argument("--thought-level", default=None)
    p_run.add_argument("--space-id", default=None)
    p_run.add_argument("--connector", action="append", dest="connectors", default=None)
    p_run.add_argument("--expert-id", default=None)
    p_run.add_argument("--conversation-id", default=None)
    p_run.add_argument("--keep-conversation", action="store_true")
    p_run.add_argument("--wait-sec", type=float, default=180.0)
    p_run.add_argument("--json", action="store_true", dest="as_json")

    p_status = sub.add_parser("status", help="Inspect job status")
    p_status.add_argument("job_id")

    p_result = sub.add_parser("result", help="Read job result")
    p_result.add_argument("job_id")
    p_result.add_argument("--raw", action="store_true", help="Print only raw Markdown content")

    p_jobs = sub.add_parser("jobs", help="List recent jobs")
    p_jobs.add_argument("--limit", type=int, default=30)
    p_jobs.add_argument("--status", default=None)

    p_cancel = sub.add_parser("cancel", help="Cancel a queued or running job")
    p_cancel.add_argument("job_id")

    p_retry = sub.add_parser("retry", help="Retry a failed or cancelled job")
    p_retry.add_argument("job_id")
    p_retry.add_argument("--model", default=None)
    p_retry.add_argument("--wait-sec", type=float, default=180.0)

    p_clean = sub.add_parser("cleanup", help="Prune old completed/failed/cancelled jobs and compact SQLite WAL")
    p_clean.add_argument("--retention-days", type=int, default=7)

    p_mcp = sub.add_parser("mcp", help="Run JSON-RPC 2.0 MCP server over stdio")
    p_mcp.add_argument("--cdp-port", type=int, dest="mcp_cdp_port", default=None)
    p_mcp.add_argument("--max-concurrency", type=int, dest="mcp_max_concurrency", default=None)
    p_mcp.add_argument("--default-model", dest="mcp_default_model", default=None)

    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    _configure_stdio_utf8()
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "mcp":
        if args.mcp_cdp_port is not None:
            args.cdp_port = args.mcp_cdp_port
        if args.mcp_max_concurrency is not None:
            args.max_concurrency = args.mcp_max_concurrency
        if args.mcp_default_model is not None:
            args.default_model = args.mcp_default_model
        from .mcp_server import run_stdio_server

        service = build_service_from_args(args)
        try:
            return run_stdio_server(service)
        finally:
            service.shutdown(wait=False)

    if args.command == "ensure-cdp":
        if getattr(args, "ensure_cdp_port", None) is not None:
            args.cdp_port = args.ensure_cdp_port
        try:
            out = ensure_workbuddy_cdp_ready(
                host=args.cdp_host,
                port=args.cdp_port,
                auto_launch=True,
                allow_restart=bool(args.restart or args.auto_restart),
                wait_ready_sec=args.wait_ready_sec,
            )
            _print_json(out)
            return 0
        except WorkBuddyError as exc:
            _print_json(exc.to_dict())
            return 1

    service = build_service_from_args(args)
    try:
        if args.command == "doctor":
            report = service.health()
            _print_json(report)
            return 0 if report.get("strict_ready") else 2

        if args.command == "models":
            data = service.list_models(ensure_ready=True)
            models = data["models"]
            if args.custom_only:
                models = [m for m in models if m.get("is_custom")]
            if args.free_only:
                models = [m for m in models if m.get("is_free")]
            if args.as_json:
                _print_json({"count": len(models), "default_model": data["default_model"], "models": models})
            else:
                for m in models:
                    tag = "custom" if m.get("is_custom") else (m.get("credits") or "official")
                    print(f"{m.get('id')}  ({m.get('name')})  [{tag}]")
            return 0

        if args.command == "spaces":
            _print_json(service.list_spaces(ensure_ready=True))
            return 0

        if args.command == "ask":
            prompt = _read_prompt(args.prompt, args.stdin)
            res = service.submit(
                kind="ask",
                prompt=prompt,
                files=args.files,
                model=args.model,
                thought_level=args.thought_level,
                keep_conversation=False,
                wait_sec=args.wait_sec,
            )
            if args.as_json or "content" not in res:
                _print_json(res)
            else:
                print(res["content"])
            return 0 if res.get("status") in ("completed", "queued", "running") else 1

        if args.command == "run":
            prompt = _read_prompt(args.prompt, args.stdin)
            res = service.submit(
                kind="run",
                prompt=prompt,
                files=args.files,
                model=args.model,
                mode=args.mode,
                permission_mode=args.permission_mode,
                thought_level=args.thought_level,
                space_id=args.space_id,
                connectors=args.connectors,
                expert_id=args.expert_id,
                conversation_id=args.conversation_id,
                keep_conversation=bool(args.keep_conversation),
                wait_sec=args.wait_sec,
            )
            if args.as_json or "content" not in res:
                _print_json(res)
            else:
                print(res["content"])
            return 0 if res.get("status") in ("completed", "queued", "running") else 1

        if args.command == "status":
            _print_json(service.get_status(args.job_id))
            return 0

        if args.command == "result":
            res = service.get_result(args.job_id)
            if args.raw and "content" in res:
                print(res["content"])
            else:
                _print_json(res)
            return 0 if res.get("status") == "completed" else 1

        if args.command == "jobs":
            _print_json(service.list_jobs(limit=args.limit, status=args.status))
            return 0

        if args.command == "cancel":
            _print_json(service.cancel(args.job_id))
            return 0

        if args.command == "retry":
            res = service.retry(args.job_id, model=args.model, wait_sec=args.wait_sec)
            _print_json(res)
            return 0 if res.get("status") in ("completed", "queued", "running") else 1

        if args.command == "cleanup":
            _print_json(service.cleanup(retention_days=args.retention_days))
            return 0

        parser.error(f"Unknown command: {args.command}")
        return 2
    except WorkBuddyError as exc:
        _print_json(exc.to_dict())
        return 1
    finally:
        service.shutdown(wait=False)
