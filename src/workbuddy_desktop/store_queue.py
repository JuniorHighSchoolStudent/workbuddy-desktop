"""SQLite WAL job persistence store and retention cleanup."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Optional

from .data_dir import LocalDataDirLayout
from .errors import JobNotFoundError

TERMINAL_STATES = frozenset({"completed", "failed", "cancelled"})


def _utc_iso(ts: Optional[float] = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts if ts is not None else time.time()))


@dataclass(frozen=True)
class JobRecord:
    job_id: str
    kind: str
    status: str
    prompt_sha256: str
    prompt_bytes: int
    requested_model: Optional[str]
    observed_model: Optional[str]
    mode: Optional[str]
    permission_mode: Optional[str]
    thought_level: Optional[str]
    space_id: Optional[str]
    keep_conversation: bool
    conversation_id: Optional[str]
    request_id: Optional[str]
    deleted: bool
    reason_code: Optional[str]
    error_message: Optional[str]
    retryable: bool
    result_path: Optional[str]
    artifacts: List[Dict[str, Any]]
    attached_files: List[str]
    created_at: str
    started_at: Optional[str]
    finished_at: Optional[str]
    elapsed_ms: Optional[int]
    parent_job_id: Optional[str]

    def to_summary(self) -> Dict[str, Any]:
        return {
            "job_id": self.job_id,
            "kind": self.kind,
            "status": self.status,
            "requested_model": self.requested_model,
            "observed_model": self.observed_model,
            "mode": self.mode,
            "permission_mode": self.permission_mode,
            "conversation_id": self.conversation_id,
            "deleted": self.deleted,
            "reason_code": self.reason_code,
            "error_message": self.error_message,
            "retryable": self.retryable,
            "artifacts_count": len(self.artifacts),
            "attached_files_count": len(self.attached_files),
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "elapsed_ms": self.elapsed_ms,
            "parent_job_id": self.parent_job_id,
        }


class JobStore:
    """Thread-safe SQLite WAL job store."""

    def __init__(self, layout: LocalDataDirLayout) -> None:
        self.layout = layout
        self.db_path = layout.state / "jobs.sqlite3"
        self._lock = threading.RLock()
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_db(self) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    prompt_sha256 TEXT NOT NULL,
                    prompt_bytes INTEGER NOT NULL,
                    requested_model TEXT,
                    observed_model TEXT,
                    mode TEXT,
                    permission_mode TEXT,
                    thought_level TEXT,
                    space_id TEXT,
                    keep_conversation INTEGER NOT NULL DEFAULT 0,
                    conversation_id TEXT,
                    request_id TEXT,
                    deleted INTEGER NOT NULL DEFAULT 0,
                    reason_code TEXT,
                    error_message TEXT,
                    retryable INTEGER NOT NULL DEFAULT 0,
                    result_path TEXT,
                    artifacts_json TEXT NOT NULL DEFAULT '[]',
                    attached_files_json TEXT NOT NULL DEFAULT '[]',
                    created_ts REAL NOT NULL,
                    created_at TEXT NOT NULL,
                    started_at TEXT,
                    finished_at TEXT,
                    elapsed_ms INTEGER,
                    parent_job_id TEXT
                );
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_created_ts ON jobs(created_ts DESC);")
            conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);")

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> JobRecord:
        return JobRecord(
            job_id=row["job_id"],
            kind=row["kind"],
            status=row["status"],
            prompt_sha256=row["prompt_sha256"],
            prompt_bytes=int(row["prompt_bytes"]),
            requested_model=row["requested_model"],
            observed_model=row["observed_model"],
            mode=row["mode"],
            permission_mode=row["permission_mode"],
            thought_level=row["thought_level"],
            space_id=row["space_id"],
            keep_conversation=bool(row["keep_conversation"]),
            conversation_id=row["conversation_id"],
            request_id=row["request_id"],
            deleted=bool(row["deleted"]),
            reason_code=row["reason_code"],
            error_message=row["error_message"],
            retryable=bool(row["retryable"]),
            result_path=row["result_path"],
            artifacts=json.loads(row["artifacts_json"] or "[]"),
            attached_files=json.loads(row["attached_files_json"] or "[]"),
            created_at=row["created_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            elapsed_ms=row["elapsed_ms"],
            parent_job_id=row["parent_job_id"],
        )

    def create_job(
        self,
        *,
        job_id: str,
        kind: str,
        prompt_sha256: str,
        prompt_bytes: int,
        requested_model: Optional[str],
        mode: Optional[str],
        permission_mode: Optional[str],
        thought_level: Optional[str],
        space_id: Optional[str],
        keep_conversation: bool,
        conversation_id: Optional[str],
        attached_files: List[str],
        parent_job_id: Optional[str] = None,
    ) -> JobRecord:
        now_ts = time.time()
        now_iso = _utc_iso(now_ts)
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    job_id, kind, status, prompt_sha256, prompt_bytes,
                    requested_model, mode, permission_mode, thought_level, space_id,
                    keep_conversation, conversation_id, attached_files_json,
                    created_ts, created_at, parent_job_id
                ) VALUES (?, ?, 'queued', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    kind,
                    prompt_sha256,
                    int(prompt_bytes),
                    requested_model,
                    mode,
                    permission_mode,
                    thought_level,
                    space_id,
                    1 if keep_conversation else 0,
                    conversation_id,
                    json.dumps(attached_files, ensure_ascii=False),
                    now_ts,
                    now_iso,
                    parent_job_id,
                ),
            )
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            assert row is not None
            return self._row_to_record(row)

    def get_job(self, job_id: str) -> JobRecord:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                raise JobNotFoundError(job_id)
            return self._row_to_record(row)

    def mark_running(self, job_id: str) -> JobRecord:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'running', started_at = ? WHERE job_id = ? AND status = 'queued'",
                (_utc_iso(), job_id),
            )
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                raise JobNotFoundError(job_id)
            return self._row_to_record(row)

    def attach_conversation_id(self, job_id: str, conversation_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE jobs SET conversation_id = ? WHERE job_id = ?",
                (conversation_id, job_id),
            )

    def mark_completed(
        self,
        job_id: str,
        *,
        result_path: Path,
        observed_model: Optional[str],
        conversation_id: str,
        request_id: str,
        deleted: bool,
        artifacts: List[Dict[str, Any]],
        elapsed_ms: int,
    ) -> JobRecord:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE jobs SET
                    status = 'completed',
                    observed_model = ?,
                    conversation_id = ?,
                    request_id = ?,
                    deleted = ?,
                    result_path = ?,
                    artifacts_json = ?,
                    reason_code = NULL,
                    error_message = NULL,
                    retryable = 0,
                    finished_at = ?,
                    elapsed_ms = ?
                WHERE job_id = ?
                """,
                (
                    observed_model,
                    conversation_id,
                    request_id,
                    1 if deleted else 0,
                    str(result_path),
                    json.dumps(artifacts, ensure_ascii=False),
                    _utc_iso(),
                    int(elapsed_ms),
                    job_id,
                ),
            )
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            assert row is not None
            return self._row_to_record(row)

    def mark_failed(
        self,
        job_id: str,
        *,
        reason_code: str,
        error_message: str,
        retryable: bool,
        observed_model: Optional[str] = None,
        conversation_id: Optional[str] = None,
        deleted: bool = False,
        elapsed_ms: Optional[int] = None,
    ) -> JobRecord:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE jobs SET
                    status = 'failed',
                    reason_code = ?,
                    error_message = ?,
                    retryable = ?,
                    observed_model = COALESCE(?, observed_model),
                    conversation_id = COALESCE(?, conversation_id),
                    deleted = CASE WHEN ? = 1 THEN 1 ELSE deleted END,
                    finished_at = ?,
                    elapsed_ms = COALESCE(?, elapsed_ms)
                WHERE job_id = ? AND status != 'cancelled'
                """,
                (
                    reason_code,
                    error_message,
                    1 if retryable else 0,
                    observed_model,
                    conversation_id,
                    1 if deleted else 0,
                    _utc_iso(),
                    elapsed_ms,
                    job_id,
                ),
            )
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            assert row is not None
            return self._row_to_record(row)

    def mark_cancelled(self, job_id: str, *, reason: str = "cancelled_by_caller") -> JobRecord:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE jobs SET
                    status = 'cancelled',
                    reason_code = ?,
                    error_message = 'Cancelled by caller',
                    retryable = 0,
                    finished_at = ?
                WHERE job_id = ? AND status IN ('queued', 'running')
                """,
                (reason, _utc_iso(), job_id),
            )
            row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                raise JobNotFoundError(job_id)
            return self._row_to_record(row)

    def list_jobs(self, *, limit: int = 50, status: Optional[str] = None) -> Dict[str, Any]:
        safe_limit = max(1, min(int(limit), 200))
        with self._lock, self._connect() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM jobs WHERE status = ? ORDER BY created_ts DESC LIMIT ?",
                    (status, safe_limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM jobs ORDER BY created_ts DESC LIMIT ?",
                    (safe_limit,),
                ).fetchall()
            counts_rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM jobs GROUP BY status").fetchall()
            counts = {r["status"]: int(r["cnt"]) for r in counts_rows}
        return {
            "counts": counts,
            "jobs": [self._row_to_record(r).to_summary() for r in rows],
        }

    def cleanup(self, *, retention_days: int = 7) -> Dict[str, Any]:
        cutoff = time.time() - max(0, int(retention_days)) * 86400.0
        removed_jobs = 0
        removed_files = 0
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT job_id, result_path FROM jobs WHERE created_ts < ? AND status IN ('completed', 'failed', 'cancelled')",
                (cutoff,),
            ).fetchall()
            for r in rows:
                jid = r["job_id"]
                for candidate in (
                    Path(r["result_path"]) if r["result_path"] else None,
                    self.layout.snapshots / f"{jid}.json",
                    self.layout.logs / f"{jid}.error.json",
                ):
                    if candidate and candidate.is_file():
                        try:
                            candidate.unlink()
                            removed_files += 1
                        except OSError:
                            pass
            cur = conn.execute(
                "DELETE FROM jobs WHERE created_ts < ? AND status IN ('completed', 'failed', 'cancelled')",
                (cutoff,),
            )
            removed_jobs = int(cur.rowcount or 0)
            conn.commit()
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            conn.execute("VACUUM;")
        return {
            "retention_days": int(retention_days),
            "removed_jobs": removed_jobs,
            "removed_files": removed_files,
        }
