"""Zero-dependency JSON-RPC 2.0 MCP stdio server for workbuddy-desktop."""

from __future__ import annotations

import io
import json
import math
import sys
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any, BinaryIO, Dict, Iterable, Mapping, Optional, Sequence, TextIO, Union

from . import __version__
from .errors import InputInvalidError, WorkBuddyError
from .service import WorkBuddyService

SERVER_NAME = "workbuddy-desktop"
SERVER_VERSION = __version__
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")
DEFAULT_PROTOCOL_VERSION = SUPPORTED_PROTOCOL_VERSIONS[0]
MAX_MCP_WAIT_SEC = 300.0

MCP_TOOL_NAMES = (
    "workbuddy_ask",
    "workbuddy_run",
    "workbuddy_status",
    "workbuddy_result",
    "workbuddy_jobs",
    "workbuddy_models",
    "workbuddy_cancel",
    "workbuddy_retry",
    "workbuddy_health",
)


def _schema(properties: Dict[str, Any], required: Sequence[str] = ()) -> Dict[str, Any]:
    out: Dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        out["required"] = list(required)
    return out


def _annotations(
    *,
    title: str,
    read_only: bool,
    destructive: bool,
    idempotent: bool,
    open_world: bool,
) -> Dict[str, Any]:
    return {
        "title": title,
        "readOnlyHint": bool(read_only),
        "destructiveHint": bool(destructive),
        "idempotentHint": bool(idempotent),
        "openWorldHint": bool(open_world),
    }


_JOB_ID_PROP = {"type": "string", "minLength": 1}

TOOL_DEFINITIONS = (
    {
        "name": "workbuddy_ask",
        "description": (
            "Submit a read-only Q&A, analysis, or code/document review prompt to WorkBuddy Desktop "
            "via loopback CDP + window.wb SDK (zero focus stealing, zero clipboard, multi-conversation concurrency). "
            "Automatically deletes the ephemeral conversation after capturing the response."
        ),
        "annotations": _annotations(
            title="Ask WorkBuddy Desktop",
            read_only=False,
            destructive=False,
            idempotent=False,
            open_world=True,
        ),
        "inputSchema": _schema(
            {
                "prompt": {"type": "string", "minLength": 1},
                "files": {
                    "type": "array",
                    "items": {"type": "string", "minLength": 1},
                    "description": "Optional text/code files to inline after egress_guard checks (max 10 files).",
                },
                "model": {
                    "type": "string",
                    "description": "Optional WorkBuddy model ID (call workbuddy_models to discover official, free x0.00, and custom-local:* IDs).",
                },
                "thought_level": {"type": "string"},
                "wait_sec": {
                    "type": "number",
                    "minimum": 0,
                    "maximum": MAX_MCP_WAIT_SEC,
                    "default": 0,
                    "description": "Seconds to wait synchronously (0 = async enqueue; up to 300).",
                },
            },
            required=("prompt",),
        ),
    },
    {
        "name": "workbuddy_run",
        "description": (
            "Run a WorkBuddy Desktop Agent task with full desktop capabilities (office plugins like PPTX/DOCX/Sheet/XMind, "
            "connectors, spaces, skills, and optional persistent conversation continuation)."
        ),
        "annotations": _annotations(
            title="Run WorkBuddy Agent Task",
            read_only=False,
            destructive=True,
            idempotent=False,
            open_world=True,
        ),
        "inputSchema": _schema(
            {
                "prompt": {"type": "string", "minLength": 1},
                "files": {"type": "array", "items": {"type": "string", "minLength": 1}},
                "model": {"type": "string"},
                "mode": {"type": "string", "description": "Optional WorkBuddy mode (e.g. 'craft', 'chat')."},
                "permission_mode": {"type": "string"},
                "thought_level": {"type": "string"},
                "space_id": {"type": "string", "description": "Optional WorkBuddy space/group ID."},
                "connectors": {"type": "array", "items": {"type": "string", "minLength": 1}},
                "expert_id": {"type": "string"},
                "conversation_id": {"type": "string", "description": "Existing conversation ID to continue."},
                "keep_conversation": {
                    "type": "boolean",
                    "default": True,
                    "description": "Keep the created conversation visible in WorkBuddy Desktop (default true for workbuddy_run).",
                },
                "wait_sec": {"type": "number", "minimum": 0, "maximum": MAX_MCP_WAIT_SEC, "default": 0},
            },
            required=("prompt",),
        ),
    },
    {
        "name": "workbuddy_status",
        "description": "Check the status and metadata of a WorkBuddy background job.",
        "annotations": _annotations(
            title="WorkBuddy Job Status",
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=False,
        ),
        "inputSchema": _schema({"job_id": _JOB_ID_PROP}, required=("job_id",)),
    },
    {
        "name": "workbuddy_result",
        "description": "Read the Markdown result, artifacts, observed model, or failure diagnostics of a WorkBuddy job.",
        "annotations": _annotations(
            title="WorkBuddy Job Result",
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=False,
        ),
        "inputSchema": _schema({"job_id": _JOB_ID_PROP}, required=("job_id",)),
    },
    {
        "name": "workbuddy_jobs",
        "description": "List recent WorkBuddy background jobs and queue counts.",
        "annotations": _annotations(
            title="List WorkBuddy Jobs",
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=False,
        ),
        "inputSchema": _schema(
            {
                "limit": {"type": "integer", "minimum": 1, "maximum": 200, "default": 30},
                "status": {"type": "string", "enum": ["queued", "running", "completed", "failed", "cancelled"]},
            }
        ),
    },
    {
        "name": "workbuddy_models",
        "description": "Query available WorkBuddy Desktop models (official, x0.00 free, and custom-local:*) via window.wb.models.list().",
        "annotations": _annotations(
            title="List WorkBuddy Models",
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=False,
        ),
        "inputSchema": _schema(
            {
                "custom_only": {"type": "boolean", "default": False},
                "free_only": {"type": "boolean", "default": False},
            }
        ),
    },
    {
        "name": "workbuddy_cancel",
        "description": "Cancel a queued or running WorkBuddy job (invokes conv.cancel() if already running).",
        "annotations": _annotations(
            title="Cancel WorkBuddy Job",
            read_only=False,
            destructive=False,
            idempotent=True,
            open_world=False,
        ),
        "inputSchema": _schema({"job_id": _JOB_ID_PROP}, required=("job_id",)),
    },
    {
        "name": "workbuddy_retry",
        "description": "Retry a failed or cancelled WorkBuddy job as a new child job, optionally switching models.",
        "annotations": _annotations(
            title="Retry WorkBuddy Job",
            read_only=False,
            destructive=False,
            idempotent=False,
            open_world=True,
        ),
        "inputSchema": _schema(
            {
                "job_id": _JOB_ID_PROP,
                "model": {"type": "string"},
                "wait_sec": {"type": "number", "minimum": 0, "maximum": MAX_MCP_WAIT_SEC, "default": 0},
            },
            required=("job_id",),
        ),
    },
    {
        "name": "workbuddy_health",
        "description": "Read-only health probe for WorkBuddy Desktop install, loopback CDP connectivity, window.wb SDK readiness, and queue status.",
        "annotations": _annotations(
            title="WorkBuddy Desktop Health",
            read_only=True,
            destructive=False,
            idempotent=True,
            open_world=False,
        ),
        "inputSchema": _schema({}),
    },
)

_TOOL_SCHEMAS = {tool["name"]: tool["inputSchema"] for tool in TOOL_DEFINITIONS}


def _validate_arguments(tool_name: str, args: Any) -> Dict[str, Any]:
    if args is None:
        args = {}
    if not isinstance(args, Mapping):
        raise InputInvalidError("Tool arguments must be a JSON object")
    schema = _TOOL_SCHEMAS.get(tool_name)
    if schema is None:
        raise InputInvalidError(f"Unknown tool: {tool_name}")

    allowed = set(schema.get("properties", {}).keys())
    extra = sorted(set(args.keys()) - allowed)
    if extra:
        raise InputInvalidError(f"Unexpected arguments for {tool_name}: {extra}")

    for req_key in schema.get("required", ()):
        if req_key not in args or args[req_key] is None:
            raise InputInvalidError(f"Missing required argument {req_key!r} for {tool_name}")

    props = schema.get("properties", {})
    cleaned: Dict[str, Any] = {}
    for k, v in args.items():
        spec = props[k]
        if v is None:
            continue
        t = spec.get("type")
        if t == "string":
            if not isinstance(v, str):
                raise InputInvalidError(f"Argument {k!r} must be a string")
            if spec.get("minLength") and len(v) < int(spec["minLength"]):
                raise InputInvalidError(f"Argument {k!r} must not be empty")
            if "enum" in spec and v not in spec["enum"]:
                raise InputInvalidError(f"Argument {k!r} must be one of {spec['enum']}")
        elif t == "boolean":
            if not isinstance(v, bool):
                raise InputInvalidError(f"Argument {k!r} must be a boolean")
        elif t == "integer":
            if not isinstance(v, int) or isinstance(v, bool):
                raise InputInvalidError(f"Argument {k!r} must be an integer")
            if "minimum" in spec and v < spec["minimum"]:
                raise InputInvalidError(f"Argument {k!r} must be >= {spec['minimum']}")
            if "maximum" in spec and v > spec["maximum"]:
                raise InputInvalidError(f"Argument {k!r} must be <= {spec['maximum']}")
        elif t == "number":
            if not isinstance(v, (int, float)) or isinstance(v, bool):
                raise InputInvalidError(f"Argument {k!r} must be a number")
            if not math.isfinite(float(v)):
                raise InputInvalidError(f"Argument {k!r} must be a finite number")
            if "minimum" in spec and v < spec["minimum"]:
                raise InputInvalidError(f"Argument {k!r} must be >= {spec['minimum']}")
            if "maximum" in spec and v > spec["maximum"]:
                raise InputInvalidError(f"Argument {k!r} must be <= {spec['maximum']}")
        elif t == "array":
            if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
                raise InputInvalidError(f"Argument {k!r} must be a list of non-empty strings")
        cleaned[k] = v
    return cleaned


class WorkBuddyMcpServer:
    """In-process MCP JSON-RPC 2.0 request handler."""

    def __init__(self, service: WorkBuddyService) -> None:
        self.service = service

    def dispatch_tool(self, name: str, raw_args: Any) -> Dict[str, Any]:
        args = _validate_arguments(name, raw_args)
        if name == "workbuddy_health":
            return self.service.health()
        if name == "workbuddy_models":
            res = self.service.list_models(ensure_ready=False)
            models = res["models"]
            if args.get("custom_only"):
                models = [m for m in models if m.get("is_custom")]
            if args.get("free_only"):
                models = [m for m in models if m.get("is_free")]
            return {"count": len(models), "default_model": res["default_model"], "models": models}
        if name == "workbuddy_ask":
            return self.service.submit(
                kind="ask",
                prompt=args["prompt"],
                files=args.get("files"),
                model=args.get("model"),
                thought_level=args.get("thought_level"),
                keep_conversation=False,
                wait_sec=float(args.get("wait_sec", 0.0)),
            )
        if name == "workbuddy_run":
            return self.service.submit(
                kind="run",
                prompt=args["prompt"],
                files=args.get("files"),
                model=args.get("model"),
                mode=args.get("mode"),
                permission_mode=args.get("permission_mode"),
                thought_level=args.get("thought_level"),
                space_id=args.get("space_id"),
                connectors=args.get("connectors"),
                expert_id=args.get("expert_id"),
                conversation_id=args.get("conversation_id"),
                keep_conversation=bool(args.get("keep_conversation", True)),
                wait_sec=float(args.get("wait_sec", 0.0)),
            )
        if name == "workbuddy_status":
            return self.service.get_status(args["job_id"])
        if name == "workbuddy_result":
            return self.service.get_result(args["job_id"])
        if name == "workbuddy_jobs":
            return self.service.list_jobs(limit=int(args.get("limit", 30)), status=args.get("status"))
        if name == "workbuddy_cancel":
            return self.service.cancel(args["job_id"])
        if name == "workbuddy_retry":
            return self.service.retry(
                args["job_id"],
                model=args.get("model"),
                wait_sec=float(args.get("wait_sec", 0.0)),
            )
        raise InputInvalidError(f"Unknown tool: {name}")

    def handle_request(self, message: Mapping[str, Any]) -> Optional[Dict[str, Any]]:
        jsonrpc = message.get("jsonrpc")
        method = message.get("method")
        has_id = "id" in message
        req_id = message.get("id")
        is_notification = not has_id

        if jsonrpc is not None and jsonrpc != "2.0":
            return None if is_notification else {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request: unsupported jsonrpc version"},
            }

        if has_id and (isinstance(req_id, bool) or not isinstance(req_id, (str, int, type(None)))):
            return {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request: invalid id type"},
            }

        if not isinstance(method, str) or not method:
            return None if is_notification else {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32600, "message": "Invalid Request: missing method"},
            }

        raw_params = message.get("params")
        if raw_params is not None and not isinstance(raw_params, Mapping):
            return None if is_notification else {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": "Invalid params: expected JSON object"},
            }
        params: Mapping[str, Any] = raw_params or {}

        if method in ("notifications/initialized", "notifications/cancelled"):
            return None

        if method == "ping":
            return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "initialize":
            if is_notification:
                return None
            requested = str(params.get("protocolVersion") or DEFAULT_PROTOCOL_VERSION)
            negotiated = requested if requested in SUPPORTED_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": negotiated,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                },
            }

        if method == "tools/list":
            if is_notification:
                return None
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": list(TOOL_DEFINITIONS)},
            }

        if method == "tools/call":
            name = params.get("name")
            arguments = params.get("arguments")
            if not isinstance(name, str) or name not in _TOOL_SCHEMAS:
                return None if is_notification else {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown tool: {name!r}"},
                }
            try:
                payload = self.dispatch_tool(name, arguments)
                if is_notification:
                    return None
                is_error = bool(payload.get("status") == "failed")
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(payload, ensure_ascii=False, indent=2, allow_nan=False),
                            }
                        ],
                        "structuredContent": payload,
                        "isError": is_error,
                    },
                }
            except WorkBuddyError as exc:
                if is_notification:
                    return None
                err_payload = exc.to_dict()
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(err_payload, ensure_ascii=False, indent=2, allow_nan=False),
                            }
                        ],
                        "structuredContent": err_payload,
                        "isError": True,
                    },
                }
            except Exception as exc:
                if is_notification:
                    return None
                err_payload = {"reason_code": "internal_error", "message": f"{type(exc).__name__}: {exc}"}
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": json.dumps(err_payload, ensure_ascii=False, indent=2, allow_nan=False),
                            }
                        ],
                        "structuredContent": err_payload,
                        "isError": True,
                    },
                }

        if is_notification:
            return None
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method!r}"},
        }


def _configure_utf8_stream(stream: Any, *, errors: str = "strict") -> None:
    reconfigure = getattr(stream, "reconfigure", None)
    if callable(reconfigure):
        try:
            reconfigure(encoding="utf-8", errors=errors, newline="\n")
        except (OSError, ValueError):
            pass


def _iter_input_lines(stream: Any) -> Iterable[Union[str, bytes]]:
    readline = getattr(stream, "readline", None)
    if callable(readline):
        while True:
            try:
                raw = readline()
            except UnicodeDecodeError:
                yield b"\xff"
                continue
            except OSError:
                break
            if not raw:
                break
            yield raw
        return
    for item in stream:
        yield item


_WORK_TOOLS = frozenset({"workbuddy_ask", "workbuddy_run", "workbuddy_retry"})


def _is_hashable_rpc_id(val: Any) -> bool:
    return isinstance(val, (str, int)) and not isinstance(val, bool)


def _is_work_request(msg: Mapping[str, Any]) -> bool:
    if msg.get("method") != "tools/call":
        return False
    params = msg.get("params")
    return isinstance(params, Mapping) and params.get("name") in _WORK_TOOLS


def run_stdio_server(
    service: WorkBuddyService,
    *,
    stdin: Optional[Iterable[Union[str, bytes]]] = None,
    stdout: Optional[Union[TextIO, BinaryIO]] = None,
) -> int:
    server = WorkBuddyMcpServer(service)

    if stdin is None:
        _configure_utf8_stream(sys.stdin, errors="strict")
        in_stream: Any = getattr(sys.stdin, "buffer", sys.stdin)
    else:
        in_stream = stdin

    if stdout is None:
        _configure_utf8_stream(sys.stdout, errors="strict")
        out_stream: Any = getattr(sys.stdout, "buffer", sys.stdout)
        binary_out = out_stream is not None and isinstance(out_stream, (io.BufferedIOBase, io.RawIOBase))
    else:
        out_stream = stdout
        binary_out = isinstance(out_stream, (io.BufferedIOBase, io.RawIOBase))

    write_lock = threading.Lock()
    closed_pipe = threading.Event()
    state_lock = threading.Lock()
    active_ids: set[Union[str, int]] = set()
    cancelled_ids: set[Union[str, int]] = set()

    def _send(payload: Mapping[str, Any]) -> None:
        if closed_pipe.is_set() or out_stream is None:
            return
        try:
            serialized = json.dumps(payload, ensure_ascii=False, allow_nan=False) + "\n"
        except (TypeError, ValueError):
            fallback = {
                "jsonrpc": "2.0",
                "id": payload.get("id") if _is_hashable_rpc_id(payload.get("id")) else None,
                "error": {"code": -32603, "message": "Internal error: failed to serialize response"},
            }
            serialized = json.dumps(fallback, ensure_ascii=True) + "\n"
        encoded = serialized.encode("utf-8", errors="replace") if binary_out else None
        with write_lock:
            if closed_pipe.is_set():
                return
            try:
                if binary_out:
                    out_stream.write(encoded)
                else:
                    out_stream.write(serialized)
                out_stream.flush()
            except (BrokenPipeError, OSError):
                closed_pipe.set()

    # Isolate control-plane calls (ping / health / models / status / result / jobs / cancel)
    # from long-running work calls (ask / run / retry) to prevent head-of-line blocking.
    control_executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="workbuddy-mcp-ctrl")
    work_executor = ThreadPoolExecutor(
        max_workers=max(2, int(getattr(service, "max_concurrency", 3)) + 1),
        thread_name_prefix="workbuddy-mcp-work",
    )

    def _dispatch_async(msg: Dict[str, Any]) -> None:
        has_id = "id" in msg
        req_id = msg.get("id")
        trackable_id = has_id and _is_hashable_rpc_id(req_id)
        try:
            try:
                response = server.handle_request(msg)
            except Exception as exc:
                if not has_id:
                    return
                response = {
                    "jsonrpc": "2.0",
                    "id": req_id if trackable_id else None,
                    "error": {"code": -32603, "message": f"Internal error: {type(exc).__name__}"},
                }
            if response is None:
                return
            if trackable_id:
                with state_lock:
                    if req_id in cancelled_ids:
                        cancelled_ids.discard(req_id)
                        return
            _send(response)
        finally:
            if trackable_id:
                with state_lock:
                    active_ids.discard(req_id)
                    cancelled_ids.discard(req_id)

    try:
        for raw_line in _iter_input_lines(in_stream):
            if closed_pipe.is_set():
                break
            if isinstance(raw_line, (bytes, bytearray)):
                try:
                    line = bytes(raw_line).decode("utf-8", errors="strict").strip()
                except UnicodeDecodeError:
                    _send(
                        {
                            "jsonrpc": "2.0",
                            "id": None,
                            "error": {"code": -32700, "message": "Parse error: invalid UTF-8 input"},
                        }
                    )
                    continue
            else:
                line = str(raw_line).strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError as exc:
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32700, "message": f"Parse error: {exc}"},
                    }
                )
                continue

            if not isinstance(msg, dict):
                _send(
                    {
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {"code": -32600, "message": "Invalid Request"},
                    }
                )
                continue

            method = msg.get("method")
            if method == "notifications/cancelled":
                params = msg.get("params")
                if isinstance(params, Mapping) and "requestId" in params:
                    target_id = params["requestId"]
                    if _is_hashable_rpc_id(target_id):
                        with state_lock:
                            if target_id in active_ids:
                                cancelled_ids.add(target_id)
                continue

            # Keep initialize strictly ordered before any concurrent requests.
            if method == "initialize":
                resp = server.handle_request(msg)
                if resp is not None:
                    _send(resp)
                continue

            req_id = msg.get("id")
            if "id" in msg and _is_hashable_rpc_id(req_id):
                with state_lock:
                    active_ids.add(req_id)

            pool = work_executor if _is_work_request(msg) else control_executor
            pool.submit(_dispatch_async, msg)
    finally:
        # Drain all in-flight RPC responses before closing on EOF so piped clients never lose replies.
        control_executor.shutdown(wait=True)
        work_executor.shutdown(wait=True)
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    from .cli import main as cli_main

    return cli_main(["mcp", *list(argv or ())])
