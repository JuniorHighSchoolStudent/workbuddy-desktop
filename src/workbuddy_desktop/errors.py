"""Structured error hierarchy and canonical reason codes for workbuddy-desktop."""

from __future__ import annotations

from typing import Any, Dict, Optional


class WorkBuddyError(Exception):
    """Base structured error with machine-readable reason code and retry metadata."""

    def __init__(
        self,
        reason_code: str,
        message: str = "",
        *,
        retryable: bool = False,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.reason_code = str(reason_code)
        self.message = message or self.reason_code
        self.retryable = bool(retryable)
        self.details: Dict[str, Any] = dict(details or {})
        super().__init__(self.message)

    def to_dict(self) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "reason_code": self.reason_code,
            "message": self.message,
            "retryable": self.retryable,
        }
        if self.details:
            payload["details"] = self.details
        return payload


class InputInvalidError(WorkBuddyError):
    def __init__(self, message: str, *, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__("input_invalid", message, retryable=False, details=details)


class EgressDeniedError(WorkBuddyError):
    def __init__(self, message: str, *, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__("egress_denied", message, retryable=False, details=details)


class DataDirAclError(WorkBuddyError):
    def __init__(self, message: str, *, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__("data_dir_acl_failed", message, retryable=False, details=details)


class CdpConnectionError(WorkBuddyError):
    def __init__(
        self,
        reason_code: str,
        message: str,
        *,
        retryable: bool = True,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(reason_code, message, retryable=retryable, details=details)


class QuotaExhaustedError(WorkBuddyError):
    def __init__(self, message: str, *, details: Optional[Dict[str, Any]] = None) -> None:
        super().__init__("quota_exhausted", message, retryable=False, details=details)


class SdkExecutionError(WorkBuddyError):
    def __init__(
        self,
        reason_code: str,
        message: str,
        *,
        retryable: bool = False,
        details: Optional[Dict[str, Any]] = None,
    ) -> None:
        super().__init__(reason_code, message, retryable=retryable, details=details)


class JobNotFoundError(WorkBuddyError):
    def __init__(self, job_id: str) -> None:
        super().__init__(
            "job_not_found",
            f"Unknown job id: {job_id}",
            retryable=False,
            details={"job_id": job_id},
        )
