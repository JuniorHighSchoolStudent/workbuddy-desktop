"""Orchestration service: concurrent worker pool, job lifecycle, and result retrieval."""

from __future__ import annotations

import json
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .data_dir import LocalDataDirLayout, ensure_data_dir
from .egress_guard import package_prompt_with_files
from .errors import InputInvalidError, WorkBuddyError
from .sdk_driver import TurnRequest, WorkBuddySdkDriver
from .store_queue import TERMINAL_STATES, JobRecord, JobStore

DEFAULT_MAX_CONCURRENCY = 3
DEFAULT_EXEC_TIMEOUT_SEC = 300.0
_READONLY_ASK_PREFIX = (
    "[Constraint: Read-only analysis/Q&A request. Do not modify workspace files, "
    "do not execute destructive commands, and return a clear Markdown answer.]\n\n"
)


class WorkBuddyService:
    """In-process async job executor shared by the CLI and MCP stdio server."""

    def __init__(
        self,
        *,
        driver: WorkBuddySdkDriver,
        layout: Optional[LocalDataDirLayout] = None,
        max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
        exec_timeout_sec: float = DEFAULT_EXEC_TIMEOUT_SEC,
        default_model: Optional[str] = None,
    ) -> None:
        self.layout = layout or ensure_data_dir()
        self.store = JobStore(self.layout)
        self.driver = driver
        self.max_concurrency = max(1, min(int(max_concurrency), 8))
        self.exec_timeout_sec = max(15.0, float(exec_timeout_sec))
        self.default_model = (default_model or "").strip() or None
        self._executor = ThreadPoolExecutor(
            max_workers=self.max_concurrency,
            thread_name_prefix="workbuddy-worker",
        )
        self._futures_lock = threading.RLock()
        self._futures: Dict[str, Future] = {}
        self._events: Dict[str, threading.Event] = {}
        self._cancelled: set[str] = set()

    def shutdown(self, *, wait: bool = False) -> None:
        self._executor.shutdown(wait=wait, cancel_futures=not wait)

    def health(self) -> Dict[str, Any]:
        drv = self.driver.probe_health()
        jobs_info = self.store.list_jobs(limit=10)
        return {
            **drv,
            "data_dir": str(self.layout.root),
            "max_concurrency": self.max_concurrency,
            "default_model": self.default_model,
            "queue_counts": jobs_info["counts"],
        }

    def list_models(self, *, ensure_ready: bool = False) -> Dict[str, Any]:
        models = self.driver.list_models(ensure_ready=ensure_ready)
        return {
            "count": len(models),
            "default_model": self.default_model,
            "models": models,
        }

    def list_spaces(self, *, ensure_ready: bool = False) -> Dict[str, Any]:
        spaces = self.driver.list_spaces(ensure_ready=ensure_ready)
        return {"count": len(spaces), "spaces": spaces}

    def submit(
        self,
        *,
        kind: str,
        prompt: str,
        files: Optional[Sequence[str]] = None,
        model: Optional[str] = None,
        mode: Optional[str] = None,
        permission_mode: Optional[str] = None,
        thought_level: Optional[str] = None,
        space_id: Optional[str] = None,
        connectors: Optional[Sequence[str]] = None,
        expert_id: Optional[str] = None,
        conversation_id: Optional[str] = None,
        keep_conversation: bool = False,
        wait_sec: float = 0.0,
        parent_job_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        if kind not in ("ask", "run"):
            raise InputInvalidError(f"Unsupported job kind: {kind!r}")
        if wait_sec < 0 or wait_sec > 300:
            raise InputInvalidError("wait_sec must be between 0 and 300")

        effective_prompt = (_READONLY_ASK_PREFIX + prompt.strip()) if kind == "ask" else prompt.strip()
        packaged = package_prompt_with_files(effective_prompt, files)
        resolved_model = (model or "").strip() or self.default_model
        job_id = f"wb-{uuid.uuid4().hex[:12]}"

        # Persist input snapshot for retry & auditability (secrets already blocked by egress_guard)
        snapshot_path = self.layout.snapshots / f"{job_id}.json"
        snapshot_payload = {
            "job_id": job_id,
            "kind": kind,
            "prompt": packaged.text,
            "raw_prompt": prompt,
            "prompt_sha256": packaged.sha256,
            "attached_files": list(packaged.attached_files),
            "model": resolved_model,
            "mode": mode,
            "permission_mode": permission_mode,
            "thought_level": thought_level,
            "space_id": space_id,
            "connectors": list(connectors) if connectors is not None else None,
            "expert_id": expert_id,
            "conversation_id": conversation_id,
            "keep_conversation": bool(keep_conversation),
        }
        snapshot_path.write_text(json.dumps(snapshot_payload, ensure_ascii=False, indent=2), encoding="utf-8")

        record = self.store.create_job(
            job_id=job_id,
            kind=kind,
            prompt_sha256=packaged.sha256,
            prompt_bytes=packaged.byte_length,
            requested_model=resolved_model,
            mode=mode,
            permission_mode=permission_mode,
            thought_level=thought_level,
            space_id=space_id,
            keep_conversation=bool(keep_conversation),
            conversation_id=conversation_id,
            attached_files=list(packaged.attached_files),
            parent_job_id=parent_job_id,
        )

        done_event = threading.Event()
        with self._futures_lock:
            self._events[job_id] = done_event
            fut = self._executor.submit(
                self._execute_job,
                job_id,
                TurnRequest(
                    prompt=packaged.text,
                    client_request_id=job_id,
                    model=resolved_model,
                    mode=mode,
                    permission_mode=permission_mode,
                    thought_level=thought_level,
                    space_id=space_id,
                    connectors=connectors,
                    expert_id=expert_id,
                    conversation_id=conversation_id,
                    keep_conversation=bool(keep_conversation),
                    timeout_sec=self.exec_timeout_sec,
                ),
                done_event,
            )
            self._futures[job_id] = fut

        if wait_sec > 0:
            finished = done_event.wait(timeout=float(wait_sec))
            latest = self.store.get_job(job_id)
            if finished and latest.status == "completed":
                return self.get_result(job_id)
            summary = latest.to_summary()
            if not finished and latest.status not in TERMINAL_STATES:
                summary["reason_code"] = "wait_timeout"
                summary["note"] = (
                    "Job is still running in the background; poll workbuddy_status(job_id) "
                    "and call workbuddy_result(job_id) once completed."
                )
            return summary

        return record.to_summary()

    def _execute_job(self, job_id: str, turn_req: TurnRequest, done_event: threading.Event) -> None:
        t0 = time.monotonic()
        try:
            with self._futures_lock:
                if job_id in self._cancelled:
                    self.store.mark_cancelled(job_id)
                    return
            self.store.mark_running(job_id)

            def _on_conv(cid: str) -> None:
                self.store.attach_conversation_id(job_id, cid)
                with self._futures_lock:
                    if job_id in self._cancelled:
                        self.driver.cancel_conversation(cid)

            out = self.driver.run_turn(turn_req, on_conversation_created=_on_conv)
            result_path = self.layout.results / f"{job_id}.md"
            result_path.write_text(out.text, encoding="utf-8")
            self.store.mark_completed(
                job_id,
                result_path=result_path,
                observed_model=out.observed_model,
                conversation_id=out.conversation_id,
                request_id=out.request_id,
                deleted=out.deleted,
                artifacts=out.artifacts,
                elapsed_ms=out.elapsed_ms,
            )
        except WorkBuddyError as exc:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            err_path = self.layout.logs / f"{job_id}.error.json"
            err_path.write_text(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
            self.store.mark_failed(
                job_id,
                reason_code=exc.reason_code,
                error_message=exc.message,
                retryable=exc.retryable,
                observed_model=exc.details.get("observed_model"),
                conversation_id=exc.details.get("conversation_id"),
                deleted=bool(exc.details.get("deleted")),
                elapsed_ms=elapsed_ms,
            )
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            err_path = self.layout.logs / f"{job_id}.error.json"
            err_path.write_text(
                json.dumps({"reason_code": "unexpected_error", "message": str(exc)}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            self.store.mark_failed(
                job_id,
                reason_code="unexpected_error",
                error_message=str(exc),
                retryable=False,
                elapsed_ms=elapsed_ms,
            )
        finally:
            done_event.set()
            with self._futures_lock:
                self._futures.pop(job_id, None)
                self._events.pop(job_id, None)
                self._cancelled.discard(job_id)

    def get_status(self, job_id: str) -> Dict[str, Any]:
        return self.store.get_job(job_id).to_summary()

    def get_result(self, job_id: str) -> Dict[str, Any]:
        rec = self.store.get_job(job_id)
        payload = rec.to_summary()
        payload["artifacts"] = rec.artifacts
        payload["attached_files"] = rec.attached_files
        if rec.status == "completed" and rec.result_path:
            p = Path(rec.result_path)
            payload["content"] = p.read_text(encoding="utf-8") if p.is_file() else ""
            payload["result_path"] = str(p)
        elif rec.status == "failed":
            err_path = self.layout.logs / f"{job_id}.error.json"
            if err_path.is_file():
                payload["diagnostic_path"] = str(err_path)
        return payload

    def list_jobs(self, *, limit: int = 50, status: Optional[str] = None) -> Dict[str, Any]:
        return self.store.list_jobs(limit=limit, status=status)

    def cancel(self, job_id: str) -> Dict[str, Any]:
        rec = self.store.get_job(job_id)
        if rec.status in TERMINAL_STATES:
            return rec.to_summary()
        with self._futures_lock:
            self._cancelled.add(job_id)
            fut = self._futures.get(job_id)
            if fut is not None:
                fut.cancel()
        if rec.conversation_id:
            self.driver.cancel_conversation(rec.conversation_id)
        updated = self.store.mark_cancelled(job_id)
        return updated.to_summary()

    def retry(
        self,
        job_id: str,
        *,
        model: Optional[str] = None,
        wait_sec: float = 0.0,
    ) -> Dict[str, Any]:
        old = self.store.get_job(job_id)
        if old.status not in ("failed", "cancelled"):
            raise InputInvalidError(
                f"Can only retry failed or cancelled jobs (current status: {old.status})",
                details={"job_id": job_id, "status": old.status},
            )
        snap_path = self.layout.snapshots / f"{job_id}.json"
        if not snap_path.is_file():
            raise InputInvalidError(f"Original prompt snapshot missing for job {job_id}")
        snap = json.loads(snap_path.read_text(encoding="utf-8"))
        return self.submit(
            kind=snap.get("kind") or old.kind,
            prompt=snap.get("raw_prompt") or snap.get("prompt") or "",
            files=snap.get("attached_files") or (),
            model=(model or "").strip() or snap.get("model"),
            mode=snap.get("mode"),
            permission_mode=snap.get("permission_mode"),
            thought_level=snap.get("thought_level"),
            space_id=snap.get("space_id"),
            connectors=snap.get("connectors"),
            expert_id=snap.get("expert_id"),
            conversation_id=snap.get("conversation_id"),
            keep_conversation=bool(snap.get("keep_conversation")),
            wait_sec=wait_sec,
            parent_job_id=job_id,
        )

    def cleanup(self, *, retention_days: int = 7) -> Dict[str, Any]:
        return self.store.cleanup(retention_days=retention_days)
