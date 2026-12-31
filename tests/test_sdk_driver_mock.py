"""Unit tests for WorkBuddySdkDriver with mocked CDP evaluate responses."""

from __future__ import annotations

from typing import Any, List

import pytest

from workbuddy_desktop.errors import QuotaExhaustedError, SdkExecutionError
from workbuddy_desktop.sdk_driver import TurnRequest, WorkBuddySdkDriver, _extract_text_from_content


class _FakeCdpSession:
    def __init__(self, responses: List[Any]) -> None:
        self._responses = list(responses)
        self.expressions: List[str] = []

    def __enter__(self) -> "_FakeCdpSession":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    def evaluate(self, expression: str, *, await_promise: bool = True, timeout_sec: float = 30.0) -> Any:
        self.expressions.append(expression)
        return self._responses.pop(0)


def test_sdk_driver_run_turn_success_and_cleanup() -> None:
    fake = _FakeCdpSession(
        [
            True,  # _wait_wb_ready
            {"ok": True, "cid": "cid-1", "createdNew": True, "configErrors": []},
            {
                "turn": {
                    "clientRequestId": "wb-1",
                    "requestId": "req-1",
                    "state": "completed",
                    "content": [
                        {"type": "reasoning", "text": "19 + 23 = 42"},
                        {"type": "text", "text": "42"},
                    ],
                    "artifacts": [{"name": "report.pptx"}],
                    "requestedModel": {"id": "custom-local:deepseek-v4-flash"},
                    "responseModel": {"id": "deepseek-v4.1-flash-1214"},
                },
                "reqMeta": {"state": "completed"},
                "quotaError": None,
            },
            True,  # delete
        ]
    )
    created_ids: List[str] = []
    drv = WorkBuddySdkDriver(session_factory=lambda: fake)  # type: ignore[arg-type]
    out = drv.run_turn(
        TurnRequest(prompt="19+23", client_request_id="wb-1", model="custom-local:deepseek-v4-flash"),
        on_conversation_created=created_ids.append,
    )
    assert created_ids == ["cid-1"]
    assert out.text == "42"
    assert out.raw_meta.get("reasoning") == "19 + 23 = 42"
    assert out.observed_model == "deepseek-v4.1-flash-1214"
    assert out.deleted is True
    assert len(out.artifacts) == 1


def test_sdk_driver_detects_quota_exhausted() -> None:
    fake = _FakeCdpSession(
        [
            True,
            {"ok": True, "cid": "cid-2", "createdNew": True, "configErrors": []},
            {
                "turn": {
                    "clientRequestId": "wb-2",
                    "requestId": "req-2",
                    "state": "failed",
                    "content": [{"type": "text", "text": "积分已用完，请购买积分或升级套餐"}],
                    "artifacts": [],
                    "requestedModel": {"id": "deepseek-v4.1-flash"},
                    "responseModel": None,
                },
                "reqMeta": {},
                "quotaError": True,
            },
            True,  # delete
        ]
    )
    drv = WorkBuddySdkDriver(session_factory=lambda: fake)  # type: ignore[arg-type]
    with pytest.raises(QuotaExhaustedError) as exc:
        drv.run_turn(TurnRequest(prompt="hi", client_request_id="wb-2", model="deepseek-v4.1-flash"))
    assert exc.value.reason_code == "quota_exhausted"
    assert exc.value.details["deleted"] is True


def test_sdk_driver_config_rejected_cleans_up_conversation() -> None:
    fake = _FakeCdpSession(
        [
            True,
            {"ok": True, "cid": "cid-3", "createdNew": True, "configErrors": [{"field": "model", "result": {"errorCode": "INVALID"}}]},
            True,  # delete
        ]
    )
    drv = WorkBuddySdkDriver(session_factory=lambda: fake)  # type: ignore[arg-type]
    with pytest.raises(SdkExecutionError) as exc:
        drv.run_turn(TurnRequest(prompt="hi", client_request_id="wb-3", model="no-such-model"))
    assert exc.value.reason_code == "config_rejected"
    assert any("convs.delete" in expr for expr in fake.expressions)


def test_sdk_driver_empty_completed_response_fails_closed() -> None:
    fake = _FakeCdpSession(
        [
            True,
            {"ok": True, "cid": "cid-4", "createdNew": True, "configErrors": []},
            {
                "turn": {
                    "clientRequestId": "wb-4",
                    "requestId": "req-4",
                    "state": "completed",
                    "content": [],
                    "artifacts": [],
                    "requestedModel": {"id": "hy4.1-flash"},
                    "responseModel": None,
                },
                "reqMeta": {"state": "completed"},
                "quotaError": None,
            },
            True,
        ]
    )
    drv = WorkBuddySdkDriver(session_factory=lambda: fake)  # type: ignore[arg-type]
    with pytest.raises(SdkExecutionError) as exc:
        drv.run_turn(TurnRequest(prompt="hi", client_request_id="wb-4", model="hy4.1-flash"))
    assert exc.value.reason_code == "empty_response"
    assert exc.value.retryable is True
    assert exc.value.details["deleted"] is True


def test_extract_text_keeps_only_answer_blocks_and_strips_inline_thoughts() -> None:
    blocks = [
        {"type": "reasoning", "text": "Step 1: call WebSearch"},
        {"type": "tool", "toolName": "WebSearch", "content": "raw search result payload"},
        {"type": "tool_result", "text": "should never leak into answer"},
        {"type": "text", "isThought": True, "text": "flagged thought block"},
        {"type": "text", "channel": "analysis", "text": "analysis channel thought"},
        {"type": "reasoning_content", "text": "extra reasoning_content"},
        {
            "type": "text",
            "text": (
                "<think>internal inline thought</think>\n\n"
                "最终结论：今天是 2026-12-31。\n\n"
                "```xml\n<think>keep literal tag inside code fence</think>\n```"
            ),
        },
    ]
    answer, reasoning = _extract_text_from_content(blocks)
    assert "Step 1" not in answer
    assert "raw search result" not in answer
    assert "should never leak" not in answer
    assert "flagged thought" not in answer
    assert "analysis channel" not in answer
    assert "internal inline thought" not in answer
    assert "最终结论：今天是 2026-12-31。" in answer
    assert "<think>keep literal tag inside code fence</think>" in answer
    assert "Step 1: call WebSearch" in reasoning
    assert "internal inline thought" in reasoning


def test_extract_text_does_not_fallback_to_non_answer_blocks() -> None:
    blocks = [
        {"type": "reasoning", "text": "only thinking"},
        {"type": "tool", "text": "tool stdout"},
        {"type": "status", "content": "running"},
    ]
    answer, reasoning = _extract_text_from_content(blocks)
    assert answer == ""
    assert reasoning == "only thinking"


def test_sdk_driver_long_completed_answer_mentioning_quota_is_not_false_positive() -> None:
    long_review = (
        "审查报告：本次修改讨论了 quota 与 429 错误处理逻辑。"
        + " 详细分析说明段落。" * 40
    )
    fake = _FakeCdpSession(
        [
            True,
            {"ok": True, "cid": "cid-5", "createdNew": True, "configErrors": []},
            {
                "turn": {
                    "clientRequestId": "wb-5",
                    "requestId": "req-5",
                    "state": "completed",
                    "content": [{"type": "text", "text": long_review}],
                    "artifacts": [],
                    "requestedModel": {"id": "deepseek-v4.1-flash"},
                    "responseModel": {"id": "deepseek-v4.1-flash-free"},
                },
                "reqMeta": {"state": "completed"},
                "quotaError": None,
            },
            True,
        ]
    )
    drv = WorkBuddySdkDriver(session_factory=lambda: fake)  # type: ignore[arg-type]
    out = drv.run_turn(TurnRequest(prompt="review", client_request_id="wb-5", model="deepseek-v4.1-flash"))
    assert out.text == long_review


def test_sdk_driver_skips_delete_when_ephemeral_conversation_is_active_in_ui() -> None:
    fake = _FakeCdpSession(
        [
            True,
            {"ok": True, "cid": "cid-active", "createdNew": True, "configErrors": []},
            {
                "turn": {
                    "clientRequestId": "wb-6",
                    "requestId": "req-6",
                    "state": "completed",
                    "content": [{"type": "text", "text": "ok"}],
                    "artifacts": [],
                    "requestedModel": {"id": "deepseek-v4.1-flash"},
                    "responseModel": {"id": "deepseek-v4.1-flash-free"},
                },
                "reqMeta": {"state": "completed"},
                "quotaError": None,
            },
            False,  # _safe_delete_in_session skipped deletion because activeId === cid
        ]
    )
    drv = WorkBuddySdkDriver(session_factory=lambda: fake)  # type: ignore[arg-type]
    out = drv.run_turn(TurnRequest(prompt="hi", client_request_id="wb-6", model="deepseek-v4.1-flash"))
    assert out.text == "ok"
    assert out.deleted is False
    delete_expr = fake.expressions[-1]
    assert "convs.currentId" in delete_expr
    assert "activeId === cid" in delete_expr
