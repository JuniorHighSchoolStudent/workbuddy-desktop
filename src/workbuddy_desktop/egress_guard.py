"""Fail-closed egress guard for file attachments and prompt packaging."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence, Tuple

from .errors import EgressDeniedError, InputInvalidError

MAX_ATTACHED_FILES = 10
MAX_SINGLE_FILE_BYTES = 512 * 1024  # 512 KiB per inlined text file
MAX_TOTAL_PROMPT_BYTES = 2 * 1024 * 1024  # 2 MiB total packaged prompt

_SENSITIVE_BASENAMES = frozenset(
    {
        ".env",
        ".npmrc",
        ".pypirc",
        ".netrc",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "credentials.json",
        "client_secret.json",
        "cookies",
        "cookies-journal",
        "login data",
        "web data",
        "local state",
        "keyblob",
        "workbuddy-desktop.info",
        "endpoint.json",
        "models.json",
    }
)
_SENSITIVE_SUFFIXES = (".pem", ".key", ".pfx", ".p12", ".kdbx", ".jks", ".keystore")
_SENSITIVE_PATH_PARTS = frozenset(
    {
        ".ssh",
        ".gnupg",
        "cdp-profile",
        ".workbuddy-key-fallback",
    }
)
_SENSITIVE_DIR_PAIRS = (
    (".git", "config"),
    (".workbuddy", "auth"),
    (".workbuddy", "wbipc"),
    (".codebuddy", "auth"),
)


@dataclass(frozen=True)
class PackagedPrompt:
    text: str
    sha256: str
    byte_length: int
    attached_files: Tuple[str, ...]


def is_sensitive_path(path: Path) -> Optional[str]:
    """Return a denial reason if ``path`` looks like a credential or secret file."""
    resolved = path.expanduser()
    name_lower = resolved.name.lower()
    if name_lower in _SENSITIVE_BASENAMES or name_lower.startswith(".env."):
        return f"sensitive filename blocked: {resolved.name}"
    for suffix in _SENSITIVE_SUFFIXES:
        if name_lower.endswith(suffix):
            return f"sensitive key/certificate suffix blocked: {resolved.name}"
    parts_lower = [part.lower() for part in resolved.parts]
    for part in parts_lower:
        if part in _SENSITIVE_PATH_PARTS:
            return f"sensitive path component blocked: {part}"
    for i in range(len(parts_lower) - 1):
        pair = (parts_lower[i], parts_lower[i + 1])
        if pair in _SENSITIVE_DIR_PAIRS:
            return f"sensitive directory/file blocked: {pair[0]}/{pair[1]}"
    return None


def package_prompt_with_files(
    prompt: str,
    files: Optional[Sequence[str]] = None,
    *,
    max_single_file_bytes: int = MAX_SINGLE_FILE_BYTES,
    max_total_bytes: int = MAX_TOTAL_PROMPT_BYTES,
) -> PackagedPrompt:
    """Validate prompt and optional text files, blocking secrets before reading."""
    if not isinstance(prompt, str) or not prompt.strip():
        raise InputInvalidError("prompt must be a non-empty string")

    file_list = list(files or ())
    if len(file_list) > MAX_ATTACHED_FILES:
        raise InputInvalidError(
            f"Too many attached files ({len(file_list)}); maximum is {MAX_ATTACHED_FILES}"
        )

    blocks: List[str] = [prompt.strip()]
    attached: List[str] = []

    for raw_path in file_list:
        if not isinstance(raw_path, str) or not raw_path.strip():
            raise InputInvalidError("Each file path in files must be a non-empty string")
        p = Path(raw_path).expanduser()
        reason = is_sensitive_path(p)
        if reason:
            raise EgressDeniedError(reason, details={"path": str(raw_path)})
        try:
            resolved = p.resolve(strict=True)
        except OSError as exc:
            raise InputInvalidError(f"File not found: {raw_path}", details={"path": str(raw_path)}) from exc
        # Re-check after symlink resolution so symlinks cannot bypass sensitive path rules.
        reason_resolved = is_sensitive_path(resolved)
        if reason_resolved:
            raise EgressDeniedError(reason_resolved, details={"path": str(raw_path)})
        if not resolved.is_file():
            raise InputInvalidError(f"Not a regular file: {raw_path}", details={"path": str(raw_path)})

        size = resolved.stat().st_size
        if size > max_single_file_bytes:
            raise InputInvalidError(
                f"File exceeds {max_single_file_bytes} bytes limit: {resolved.name} ({size} bytes)",
                details={"path": str(resolved), "bytes": size},
            )
        raw_bytes = resolved.read_bytes()
        if b"\x00" in raw_bytes[:4096]:
            raise InputInvalidError(
                f"Binary file cannot be inlined in text prompt: {resolved.name}",
                details={"path": str(resolved)},
            )
        content = raw_bytes.decode("utf-8", errors="replace")
        attached.append(str(resolved))
        blocks.append(f"\n\n--- FILE: {resolved.name} ({resolved}) ---\n{content}\n--- END FILE: {resolved.name} ---")

    full_text = "".join(blocks)
    encoded = full_text.encode("utf-8")
    if len(encoded) > max_total_bytes:
        raise InputInvalidError(
            f"Packaged prompt exceeds {max_total_bytes} bytes ({len(encoded)} bytes)",
            details={"bytes": len(encoded), "limit": max_total_bytes},
        )
    digest = hashlib.sha256(encoded).hexdigest()
    return PackagedPrompt(
        text=full_text,
        sha256=digest,
        byte_length=len(encoded),
        attached_files=tuple(attached),
    )
