"""Tests for WorkBuddyService concurrency and MCP JSON-RPC 2.0 stdio server."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import threading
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
            {"id": "fast-model", "name": "快速", "is_custom": False, "is_free": False, "credits": "x0.15"},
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


def test_stdio_server_utf8_binary_chinese_and_invalid_bytes_recovery(tmp_path: Path) -> None:
    layout = ensure_data_dir(tmp_path / "data_utf8", harden_acl=False)
    service = WorkBuddyService(driver=_StubDriver(), layout=layout)  # type: ignore[arg-type]
    try:
        raw_input = (
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}).encode("utf-8") + b"\n"
            + b"\xff\xfeinvalid-utf8\n"
            + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "workbuddy_models", "arguments": {}}}).encode("utf-8") + b"\n"
            + json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 3,
                    "method": "tools/call",
                    "params": {
                        "name": "workbuddy_ask",
                        "arguments": {"prompt": "中文正文测试 — • ✅ DeepSeek-V4.1-Flash", "wait_sec": 10},
                    },
                },
                ensure_ascii=False,
            ).encode("utf-8")
            + b"\n"
        )
        out = io.BytesIO()
        rc = run_stdio_server(service, stdin=io.BytesIO(raw_input), stdout=out)
        assert rc == 0
        decoded_lines = [line for line in out.getvalue().decode("utf-8", errors="strict").splitlines() if line.strip()]
        responses = [json.loads(line) for line in decoded_lines]
        by_id = {r.get("id"): r for r in responses}
        assert by_id[1]["result"]["serverInfo"]["name"] == "workbuddy-desktop"
        assert by_id[None]["error"]["code"] == -32700
        models = by_id[2]["result"]["structuredContent"]["models"]
        assert any(m["name"] == "快速" for m in models)
        assert by_id[3]["result"]["structuredContent"]["status"] == "completed"
        assert "DeepSeek-V4.1-Flash" in by_id[3]["result"]["structuredContent"]["content"]
    finally:
        service.shutdown(wait=True)


def test_stdio_server_concurrent_nonblocking_and_eof_drain(tmp_path: Path) -> None:
    class _SlowDriver(_StubDriver):
        def run_turn(self, req: TurnRequest, *, on_conversation_created: Optional[Callable[[str], None]] = None) -> TurnOutput:
            time.sleep(0.45)
            return super().run_turn(req, on_conversation_created=on_conversation_created)

    layout = ensure_data_dir(tmp_path / "data_conc", harden_acl=False)
    service = WorkBuddyService(driver=_SlowDriver(), layout=layout, max_concurrency=2)  # type: ignore[arg-type]
    try:
        stdin_lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "workbuddy_ask", "arguments": {"prompt": "slow-task", "wait_sec": 10}},
                }
            ) + "\n",
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping"}) + "\n",
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 4,
                    "method": "tools/call",
                    "params": {"name": "workbuddy_models", "arguments": {}},
                }
            ) + "\n",
        ]
        out = io.StringIO()
        rc = run_stdio_server(service, stdin=stdin_lines, stdout=out)
        assert rc == 0
        responses = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        ids_in_order = [r["id"] for r in responses]
        # initialize must be first; ping (3) and workbuddy_models (4) must complete ahead of slow ask (2)
        assert ids_in_order[0] == 1
        assert set(ids_in_order) == {1, 2, 3, 4}
        assert ids_in_order.index(3) < ids_in_order.index(2)
        assert ids_in_order.index(4) < ids_in_order.index(2)
    finally:
        service.shutdown(wait=True)


def test_stdio_server_jsonrpc_edge_cases_and_notifications(tmp_path: Path) -> None:
    layout = ensure_data_dir(tmp_path / "data_edge", harden_acl=False)
    service = WorkBuddyService(driver=_StubDriver(), layout=layout)  # type: ignore[arg-type]
    try:
        server = WorkBuddyMcpServer(service)
        # Non-dict params should return -32602 rather than raising AttributeError
        bad_params = server.handle_request({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": ["not-a-dict"]})
        assert bad_params is not None and bad_params["error"]["code"] == -32602
        # Notifications (missing id) must never produce a response
        assert server.handle_request({"jsonrpc": "2.0", "method": "initialize", "params": {}}) is None
        assert server.handle_request({"jsonrpc": "2.0", "method": "tools/list"}) is None
        assert server.handle_request({"jsonrpc": "2.0", "method": "tools/call", "params": {"name": "workbuddy_health", "arguments": {}}}) is None
        # Non-finite float wait_sec must be rejected fail-closed
        nan_resp = server.handle_request(
            {
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {"name": "workbuddy_ask", "arguments": {"prompt": "hi", "wait_sec": float("nan")}},
            }
        )
        assert nan_resp is not None and nan_resp["result"]["isError"] is True
        assert nan_resp["result"]["structuredContent"]["reason_code"] == "input_invalid"
    finally:
        service.shutdown(wait=True)


def test_mcp_subprocess_utf8_without_pythonutf8_env(tmp_path: Path) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    env.pop("PYTHONUTF8", None)
    env.pop("PYTHONIOENCODING", None)
    env["PYTHONPATH"] = str(repo_root / "src")
    env["WORKBUDDY_DESKTOP_DATA_DIR"] = str(tmp_path / "subproc_data")

    payload = (
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}}).encode("utf-8") + b"\n"
        + json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}).encode("utf-8") + b"\n"
        + json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "workbuddy_status", "arguments": {"job_id": "中文-不存在-✅—•"}},
            },
            ensure_ascii=False,
        ).encode("utf-8")
        + b"\n"
    )
    proc = subprocess.run(
        [sys.executable, "-m", "workbuddy_desktop", "mcp"],
        input=payload,
        capture_output=True,
        env=env,
        timeout=20,
        check=True,
    )
    lines = [line for line in proc.stdout.decode("utf-8", errors="strict").splitlines() if line.strip()]
    responses = {json.loads(line)["id"]: json.loads(line) for line in lines}
    assert responses[1]["result"]["serverInfo"]["name"] == "workbuddy-desktop"
    assert len(responses[2]["result"]["tools"]) == len(MCP_TOOL_NAMES)
    assert responses[3]["result"]["isError"] is True
    assert "中文-不存在-✅—•" in responses[3]["result"]["structuredContent"]["message"]


def test_stdio_server_unhashable_ids_and_control_pool_isolation(tmp_path: Path) -> None:
    class _SlowDriver(_StubDriver):
        def run_turn(self, req: TurnRequest, *, on_conversation_created: Optional[Callable[[str], None]] = None) -> TurnOutput:
            time.sleep(0.35)
            return super().run_turn(req, on_conversation_created=on_conversation_created)

    layout = ensure_data_dir(tmp_path / "data_iso", harden_acl=False)
    service = WorkBuddyService(driver=_SlowDriver(), layout=layout, max_concurrency=1)  # type: ignore[arg-type]
    try:
        stdin_lines = [
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}) + "\n",
            # Malformed unhashable requestId in cancellation and invalid list id must never crash server
            json.dumps({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": ["bad"]}}) + "\n",
            json.dumps({"jsonrpc": "2.0", "id": ["bad-id"], "method": "ping"}) + "\n",
            # Saturate work_executor (max_workers=2) with 3 slow asks, then verify control_executor responds immediately
            json.dumps({"jsonrpc": "2.0", "id": 10, "method": "tools/call", "params": {"name": "workbuddy_ask", "arguments": {"prompt": "w1", "wait_sec": 10}}}) + "\n",
            json.dumps({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {"name": "workbuddy_ask", "arguments": {"prompt": "w2", "wait_sec": 10}}}) + "\n",
            json.dumps({"jsonrpc": "2.0", "id": 12, "method": "tools/call", "params": {"name": "workbuddy_ask", "arguments": {"prompt": "w3", "wait_sec": 10}}}) + "\n",
            json.dumps({"jsonrpc": "2.0", "id": 20, "method": "ping"}) + "\n",
            json.dumps({"jsonrpc": "2.0", "id": 21, "method": "tools/call", "params": {"name": "workbuddy_models", "arguments": {}}}) + "\n",
        ]
        out = io.StringIO()
        rc = run_stdio_server(service, stdin=stdin_lines, stdout=out)
        assert rc == 0
        responses = [json.loads(line) for line in out.getvalue().splitlines() if line.strip()]
        ids_in_order = [r.get("id") for r in responses]
        # Invalid list id produced -32600 with id=None
        assert any(r.get("id") is None and r.get("error", {}).get("code") == -32600 for r in responses)
        # Control-plane ping (20) & models (21) completed ahead of saturated slow work (10/11/12)
        assert ids_in_order.index(20) < ids_in_order.index(10)
        assert ids_in_order.index(21) < ids_in_order.index(10)
    finally:
        service.shutdown(wait=True)
