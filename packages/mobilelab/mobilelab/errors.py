"""Error model shared by the daemon, the CLI and the MCP server.

Every failure has a stable machine-readable ``code``, an HTTP-ish ``status`` and
a human ``message``. Nothing in MobileLab reports success for an operation that
did not actually happen: unsupported operations raise
:class:`UnsupportedOperation`, environment limits raise
:class:`EnvironmentBlocked`.
"""

from __future__ import annotations

from typing import Any, Dict, Optional


class MobileLabError(Exception):
    """Base class for every error surfaced by MobileLab."""

    code = "mobilelab_error"
    status = 500

    def __init__(self, message: str, *, code: Optional[str] = None,
                 status: Optional[int] = None, detail: Optional[Dict[str, Any]] = None):
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if status is not None:
            self.status = status
        self.detail = detail or {}

    def to_dict(self) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "error": self.code,
            "message": self.message,
            "status": self.status,
        }
        if self.detail:
            body["detail"] = self.detail
        return body


class BadRequest(MobileLabError):
    code = "bad_request"
    status = 400


class Unauthorized(MobileLabError):
    code = "unauthorized"
    status = 401


class Forbidden(MobileLabError):
    """Authenticated, but not allowed to touch this object."""

    code = "forbidden"
    status = 403


class NotFound(MobileLabError):
    code = "not_found"
    status = 404


class Conflict(MobileLabError):
    code = "conflict"
    status = 409


class UnsupportedOperation(MobileLabError):
    """The platform genuinely cannot do this. Never faked, never silently ignored."""

    code = "unsupported_operation"
    status = 501

    def __init__(self, op: str, platform: str, reason: str):
        super().__init__(
            f"operation '{op}' is not supported on {platform}: {reason}",
            detail={"operation": op, "platform": platform, "reason": reason},
        )
        self.op = op
        self.platform = platform


class DeviceError(MobileLabError):
    code = "device_error"
    status = 502


class BackendError(MobileLabError):
    code = "backend_error"
    status = 502


class Timeout(MobileLabError):
    code = "timeout"
    status = 504


class EnvironmentBlocked(MobileLabError):
    """A real, externally verifiable blocker (no KVM, missing runtime, ...)."""

    code = "environment_blocked"
    status = 503
