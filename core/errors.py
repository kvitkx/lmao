"""Shared exception hierarchy for core, CLI, API, and MCP adapters."""


class LmaoError(Exception):
    """Base error carrying a stable machine code and CLI exit code."""

    code: str = "runtime"
    exit_code: int = 1

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        exit_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code is not None:
            self.code = code
        if exit_code is not None:
            self.exit_code = exit_code


class UsageError(LmaoError):
    """Invalid CLI arguments or incompatible flag combination."""

    code = "usage"
    exit_code = 2


class ValidationError(LmaoError):
    """Project validation failure or policy denial (e.g. cloud disabled)."""

    code = "validation"
    exit_code = 2


class Cancelled(LmaoError):
    """Run stopped gracefully by user signal or cancellation event."""

    code = "cancelled"
    exit_code = 3


class LockBusy(LmaoError):
    """Another runner already holds the data directory lock."""

    code = "lock_busy"
    exit_code = 4


class RunError(LmaoError):
    """Runtime failure during an evaluation run."""

    code = "runtime"
    exit_code = 1


class ExportError(LmaoError):
    """Failure while building or writing an exported artifact."""

    code = "export"
    exit_code = 1
