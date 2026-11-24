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
