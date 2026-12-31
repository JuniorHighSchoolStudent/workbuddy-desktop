"""Tests for WorkBuddyService concurrency and MCP JSON-RPC 2.0 stdio server."""

from __future__ import annotations

import io
import json
import time
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from workbuddy_desktop.data_dir import ensure_data_dir
from workbuddy_desktop.errors import QuotaExhaustedError
from workbuddy_desktop.mcp_server import (
    MCP_TOOL_NAMES,
    TOOL_DEFINITIONS,
    WorkBuddyMcpServer,
    run_stdio_server,
)
from workbuddy_desktop.sdk_driver import TurnOutput, TurnRequest
from workbuddy_desktop.service import WorkBuddyService


class _StubDriver:
    def __init__(self) -> None:
        self.calls: List[TurnRequest] = []
        self.cancelled: List[str] = []

    def probe_health(self) -> Dict[str, Any]:
        return {"installed": True, "cdp_reachable": True, "wb_ready": True, "strict_ready": True, "models_count": 2}

    def list_models(self, *, ensure_ready: bool = True) -> List[Dict[str, Any]]:
        return [
            {"id": "custom-local:deepseek-v4-flash", "name": "deepseek-v4-flash", "is_custom": True, "is_free": False, "credits": None},
            {"id": "hy4.1-flash", "name": "Hy4.1 flash", "is_custom": False, "is_free": True, "credits": "x0.00"},
        ]

    def list_spaces(self, *, ensure_ready: bool = True) -> List[Dict[str, Any]]:
        return [{"id": "sp-1", "name": "demo", "path": None}]

    def cancel_conversation(self, conversation_id: str) -> bool:
        self.cancelled.append(conversation_id)
        return True

    def run_turn(
        self,
        req: TurnRequest,
        *,
        on_conversation_created: Optional[Callable[[str], None]] = None,
    ) -> TurnOutput:
        self.calls.append(req)
        cid = f"conv-{req.client_request_id}"
        if on_conversation_created:
            on_conversation_created(cid)
        if req.model == "quota-fail":
            raise QuotaExhaustedError("积分已用完", details={"conversation_id": cid, "deleted": True})
        time.sleep(0.05)
        return TurnOutput(
            text=f"Echo: {req.prompt[-20:]}",
            state="completed",
            conversation_id=cid,
            request_id=f"req-{req.client_request_id}",
            client_request_id=req.client_request_id,
            requested_model=req.model,
            observed_model=req.model or "default",
            artifacts=[],
            deleted=not req.keep_conversation,
            elapsed_ms=50,
        )


def test_mcp_protocol_handshake_tools_and_parallel_execution(tmp_path: Path) -> None:
    layout = ensure_data_dir(tmp_path / "data", harden_acl=False)
    driver = _StubDriver()
    service = WorkBuddyService(driver=driver, layout=layout, max_concurrency=3)  # type: ignore[arg-type]
    try:
        server = WorkBuddyMcpServer(service)

        init_resp = server.handle_request(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}
        )
        assert init_resp is not None
        assert init_resp["result"]["protocolVersion"] == "2025-06-18"
        assert init_resp["result"]["serverInfo"]["name"] == "workbuddy-desktop"

        list_resp = server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        assert list_resp is not None
        names = [t["name"] for t in list_resp["result"]["tools"]]
        assert tuple(names) == MCP_TOOL_NAMES

        # Verify readOnlyHint on read-only tools
        by_name = {t["name"]: t for t in TOOL_DEFINITIONS}
        for ro_tool in ("workbuddy_status", "workbuddy_result", "workbuddy_jobs", "workbuddy_models", "workbuddy_health"):
            assert by_name[ro_tool]["annotations"]["readOnlyHint"] is True

        # Reject unexpected extra arguments fail-closed
        bad = server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "workbuddy_ask", "arguments": {"prompt": "hi", "unknown_arg": 1}},
            }
        )
        assert bad is not None
        assert bad["result"]["isError"] is True
        assert bad["result"]["structuredContent"]["reason_code"] == "input_invalid"

        # Fan out 2 parallel async jobs and read both results
        j1 = server.dispatch_tool("workbuddy_ask", {"prompt": "task-one", "wait_sec": 0})
        j2 = server.dispatch_tool("workbuddy_ask", {"prompt": "task-two", "wait_sec": 0})
        assert j1["job_id"] != j2["job_id"]

        # Wait synchronously for a 3rd job & verify completion
        j3 = server.dispatch_tool("workbuddy_ask", {"prompt": "task-three", "wait_sec": 10})
        assert j3["status"] == "completed"
        assert "task-three" in j3["content"]
        assert j3["deleted"] is True

        # Quota failure -> explicit retry with another model
        failed = server.dispatch_tool("workbuddy_ask", {"prompt": "quota-case", "model": "quota-fail", "wait_sec": 10})
        assert failed["status"] == "failed"
        assert failed["reason_code"] == "quota_exhausted"

        retried = server.dispatch_tool(
            "workbuddy_retry",
            {"job_id": failed["job_id"], "model": "custom-local:deepseek-v4-flash", "wait_sec": 10},
        )
        assert retried["status"] == "completed"
        assert retried["parent_job_id"] == failed["job_id"]

        # Verify custom_only filter on workbuddy_models
        custom_models = server.dispatch_tool("workbuddy_models", {"custom_only": True})
        assert custom_models["count"] == 1
        assert custom_models["models"][0]["id"] == "custom-local:deepseek-v4-flash"
    finally:
        service.shutdown(wait=True)


def test_stdio_server_line_loop(tmp_path: Path) -> None:
    layout = ensure_data_dir(tmp_path / "data2", harden_acl=False)
    service = WorkBuddyService(driver=_StubDriver(), layout=layout)  # type: ignore[arg-type]
    try:
        stdin_lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n",
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n",
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "workbuddy_health", "arguments": {}}}) + "\n",
        ]
        out = io.StringIO()
        rc = run_stdio_server(service, stdin=stdin_lines, stdout=out)
        assert rc == 0
        responses = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        assert len(responses) == 2
        assert responses[0]["id"] == 1
        assert responses[1]["result"]["structuredContent"]["strict_ready"] is True
    finally:
        service.shutdown(wait=True)
