"""Exceptions for the VoxOne integration."""

from __future__ import annotations


class VoxOneError(Exception):
    """Base error. The message never carries a password, cookie, CSRF token or media URL."""


class VoxOneConnectionError(VoxOneError):
    """The device cannot be reached (network, timeout, unexpected answer)."""


class VoxOneAuthError(VoxOneError):
    """The device rejected the password (401 on login)."""


class VoxOneRateLimitedError(VoxOneError):
    """Too many login attempts (429 on login); retry_after in seconds."""

    def __init__(self, retry_after: float) -> None:
        super().__init__(f"login rate limited, retry after {retry_after:.0f} s")
        self.retry_after = retry_after


class VoxOneSetupRequiredError(VoxOneError):
    """The device has no administrator account yet (503 setup_required)."""


class VoxOneApiError(VoxOneError):
    """A REST call answered with an error document ({"error": {"code", "message", ...}})."""

    def __init__(
        self,
        status: int,
        code: str,
        message: str = "",
        reason: str | None = None,
        retry_after: float | None = None,
    ) -> None:
        super().__init__(f"HTTP {status} {code}")
        self.status = status
        self.code = code
        self.message = message
        self.reason = reason
        self.retry_after = retry_after


class VoxOneProtocolError(VoxOneError):
    """The peer does not speak the VoxOne GEN2 API (voxone.v2)."""
