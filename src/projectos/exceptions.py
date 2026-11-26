"""Typed exceptions. CLI maps these to exit codes; nothing is silently swallowed."""


class ProjectOSError(Exception):
    """Base class for all expected, user-facing errors."""

    exit_code = 1


class ConfigError(ProjectOSError):
    exit_code = 2


class NotFoundError(ProjectOSError):
    exit_code = 3


class ValidationError(ProjectOSError):
    exit_code = 4


class InvalidTransitionError(ValidationError):
    pass


class PolicyViolation(ProjectOSError):
    exit_code = 5


class ConflictError(ProjectOSError):
    """Concurrent modification, lock contention, or already-resolved request."""

    exit_code = 6


class PathSecurityError(PolicyViolation):
    pass


class GitError(ProjectOSError):
    exit_code = 7


class ProviderError(ProjectOSError):
    exit_code = 8


class DaemonError(ProjectOSError):
    exit_code = 9


class RevisionSuggested(ConflictError):
    """A run request refers to an existing implementation that should be revised instead."""

    def __init__(self, message: str, *, run_id: str, task_id: str | None, feedback: str) -> None:
        super().__init__(message)
        self.run_id = run_id
        self.task_id = task_id
        self.feedback = feedback
