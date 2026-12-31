"""Zero-dependency JSON-RPC 2.0 MCP stdio server for workbuddy-desktop."""

from __future__ import annotations

import json
import sys
from typing import Any, Dict, Iterable, Mapping, Optional, Sequence, TextIO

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
        method = message.get("method")
        req_id = message.get("id")
        is_notification = "id" not in message

        if method in ("notifications/initialized", "notifications/cancelled"):
            return None

        if method == "ping":
            return None if is_notification else {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "initialize":
            params = message.get("params") or {}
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
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": list(TOOL_DEFINITIONS)},
            }

        if method == "tools/call":
            params = message.get("params") or {}
            name = params.get("name")
            arguments = params.get("arguments")
            if not isinstance(name, str) or name not in _TOOL_SCHEMAS:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "error": {"code": -32602, "message": f"Unknown tool: {name!r}"},
                }
            try:
                payload = self.dispatch_tool(name, arguments)
                is_error = bool(payload.get("status") == "failed")
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, indent=2)}],
                        "structuredContent": payload,
                        "isError": is_error,
                    },
                }
            except WorkBuddyError as exc:
                err_payload = exc.to_dict()
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False, indent=2)}],
                        "structuredContent": err_payload,
                        "isError": True,
                    },
                }
            except Exception as exc:
                err_payload = {"reason_code": "internal_error", "message": str(exc)}
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(err_payload, ensure_ascii=False, indent=2)}],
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


def run_stdio_server(
    service: WorkBuddyService,
    *,
    stdin: Optional[Iterable[str]] = None,
    stdout: Optional[TextIO] = None,
) -> int:
    server = WorkBuddyMcpServer(service)
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout

    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": f"Parse error: {exc}"},
            }
            out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out_stream.flush()
            continue

        if not isinstance(msg, dict):
            resp = {
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32600, "message": "Invalid Request"},
            }
            out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out_stream.flush()
            continue

        response = server.handle_request(msg)
        if response is not None:
            out_stream.write(json.dumps(response, ensure_ascii=False) + "\n")
            out_stream.flush()
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    from .cli import main as cli_main

    return cli_main(["mcp", *list(argv or ())])
