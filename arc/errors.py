"""Structured error model for ARC.

Adapters and executors report *outcomes*, not just exceptions. Every
non-success outcome carries an :class:`ErrorCode` so callers (engine, CLI,
dashboards, tests) can distinguish "this platform cannot do that" from
"you may not do that here" from "something else changed underneath us" —
three situations that need three different operator responses.

Status strings on ``ActionResult`` stay backward compatible
(``applied`` / ``skipped`` / ``failed``); the code adds the structured
distinction without breaking existing consumers.
"""

from __future__ import annotations

import enum

import psutil


class ErrorCode(str, enum.Enum):
    UNSUPPORTED = "unsupported"                # capability unavailable on this platform
    PERMISSION_DENIED = "permission_denied"    # capability exists, caller lacks privilege
    NO_TARGETS = "no_targets"                  # nothing matched the target selector
    STALE_TARGET = "stale_target"              # pid reused / process gone / identity changed
    INVALID_ARGUMENT = "invalid_argument"      # request itself is malformed for this platform
    VERIFICATION_FAILED = "verification_failed"  # mutation applied but read-back disagrees
    EXTERNAL_CONFLICT = "external_conflict"    # state no longer matches ARC's record; do not overwrite
    NO_CHANGE = "no_change"                    # already in the requested state; nothing to do
    FAILED = "failed"                          # any other failure


class ArcError(Exception):
    """Base for typed ARC errors. ``code`` is the structured ErrorCode."""

    code = ErrorCode.FAILED

    def __init__(self, message: str = "", code: ErrorCode | None = None):
        super().__init__(message)
        if code is not None:
            self.code = code


class UnsupportedCapabilityError(ArcError):
    code = ErrorCode.UNSUPPORTED


class PermissionDeniedError(ArcError):
    code = ErrorCode.PERMISSION_DENIED


class VerificationFailedError(ArcError):
    code = ErrorCode.VERIFICATION_FAILED


class ExternalChangeConflictError(ArcError):
    code = ErrorCode.EXTERNAL_CONFLICT


class StaleProcessError(ArcError):
    code = ErrorCode.STALE_TARGET


def code_for_exception(exc: BaseException) -> ErrorCode:
    """Map an OS/psutil exception to a structured code.

    Permission problems are deliberately *not* unsupported capabilities:
    the operation exists on this platform, the caller just may not do it.
    """
    if isinstance(exc, ArcError):
        return exc.code
    if isinstance(exc, (PermissionError, psutil.AccessDenied)):
        return ErrorCode.PERMISSION_DENIED
    if isinstance(exc, (psutil.NoSuchProcess, ProcessLookupError)):
        return ErrorCode.STALE_TARGET
    if isinstance(exc, AttributeError):
        # e.g. Process.cpu_affinity missing on macOS psutil builds
        return ErrorCode.UNSUPPORTED
    if isinstance(exc, NotImplementedError):
        return ErrorCode.UNSUPPORTED
    if isinstance(exc, (ValueError, TypeError)):
        return ErrorCode.INVALID_ARGUMENT
    return ErrorCode.FAILED
