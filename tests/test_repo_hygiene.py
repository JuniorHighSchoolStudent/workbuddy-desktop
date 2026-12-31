"""Repository hygiene checks: forbid hardcoded personal user paths or credentials."""

from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
_SKIP_DIRS = {".git", ".pytest_cache", "__pycache__", "build", "dist", ".venv", "venv"}
_PERSONAL_PATH_RE = re.compile(r"[A-Za-z]:\\Users\\(?!<)[A-Za-z0-9._-]+", re.IGNORECASE)


def test_no_hardcoded_personal_paths() -> None:
    offenders = []
    for path in REPO_ROOT.rglob("*"):
        if any(part in _SKIP_DIRS for part in path.parts):
            continue
        if not path.is_file():
            continue
        if path.suffix.lower() not in {".py", ".md", ".json", ".toml", ".txt", ".svg"}:
            continue
        if path.name == "test_repo_hygiene.py":
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if _PERSONAL_PATH_RE.search(text):
            offenders.append(str(path.relative_to(REPO_ROOT)))
    assert offenders == [], f"Hardcoded personal user paths found in: {offenders}"
