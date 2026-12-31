"""Tests for egress_guard sensitive path blocking and SQLite WAL job store."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path

import pytest

from workbuddy_desktop.data_dir import ensure_data_dir
from workbuddy_desktop.egress_guard import is_sensitive_path, package_prompt_with_files
from workbuddy_desktop.errors import EgressDeniedError, InputInvalidError
from workbuddy_desktop.store_queue import JobStore


@pytest.mark.parametrize(
    "rel",
    [
        ".env",
        ".env.production",
        "secrets/id_rsa",
        "certs/server.pem",
        "certs/private.key",
        ".git/config",
        ".workbuddy/auth/workbuddy-desktop.info",
        ".workbuddy/wbipc/endpoint.json",
        "models.json",
        "profile/Cookies",
    ],
)
def test_egress_guard_blocks_sensitive_paths(tmp_path: Path, rel: str) -> None:
    target = tmp_path / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("secret=1", encoding="utf-8")

    assert is_sensitive_path(target) is not None
    with pytest.raises(EgressDeniedError):
        package_prompt_with_files("hello", [str(target)])


def test_egress_guard_packages_safe_text_and_blocks_binary(tmp_path: Path) -> None:
    ok_file = tmp_path / "sample.py"
    ok_file.write_text("print('hi')\n", encoding="utf-8")
    pkg = package_prompt_with_files("Review this", [str(ok_file)])
    assert "Review this" in pkg.text
    assert "print('hi')" in pkg.text
    assert len(pkg.sha256) == 64
    assert len(pkg.attached_files) == 1

    bin_file = tmp_path / "blob.bin"
    bin_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    with pytest.raises(InputInvalidError):
        package_prompt_with_files("Review this", [str(bin_file)])


def test_job_store_lifecycle_and_cleanup(tmp_path: Path) -> None:
    layout = ensure_data_dir(tmp_path / "data", harden_acl=False)
    store = JobStore(layout)
    rec = store.create_job(
        job_id="wb-test1",
        kind="ask",
        prompt_sha256="a" * 64,
        prompt_bytes=10,
        requested_model="custom-local:deepseek-v4-flash",
        mode=None,
        permission_mode=None,
        thought_level=None,
        space_id=None,
        keep_conversation=False,
        conversation_id=None,
        attached_files=[],
    )
    assert rec.status == "queued"

    rec = store.mark_running("wb-test1")
    assert rec.status == "running"

    res_path = layout.results / "wb-test1.md"
    res_path.write_text("Answer 42", encoding="utf-8")
    rec = store.mark_completed(
        "wb-test1",
        result_path=res_path,
        observed_model="deepseek-v4.1-flash-1214",
        conversation_id="conv-1",
        request_id="req-1",
        deleted=True,
        artifacts=[],
        elapsed_ms=1234,
    )
    assert rec.status == "completed"
    assert rec.observed_model == "deepseek-v4.1-flash-1214"
    assert rec.deleted is True

    # Backdate created_ts and verify cleanup prunes both DB row and artifact file
    with sqlite3.connect(str(store.db_path)) as conn:
        conn.execute("UPDATE jobs SET created_ts = ? WHERE job_id = 'wb-test1'", (time.time() - 10 * 86400,))
        conn.commit()
    cleaned = store.cleanup(retention_days=7)
    assert cleaned["removed_jobs"] == 1
    assert cleaned["removed_files"] == 1
    assert not res_path.exists()
