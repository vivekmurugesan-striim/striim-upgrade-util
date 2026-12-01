"""Exceptions and process exit codes."""

EXIT_OK = 0
EXIT_STEP_FAILED = 1
EXIT_CONFIG = 2
EXIT_PREREQ = 3
EXIT_ABORTED = 4
EXIT_ROLLED_BACK = 5
EXIT_LOCKED = 6
EXIT_INTERRUPTED = 130


class UpgradeError(Exception):
    """Base class for all expected tool errors."""


class ConfigError(UpgradeError):
    """The configuration file or command line is invalid."""


class StepFailed(UpgradeError):
    """A step (or one of its verifications) failed."""

    def __init__(self, message, remedy=""):
        super().__init__(message)
        self.remedy = remedy


class PrereqFailed(StepFailed):
    """One or more mandatory prerequisite checks failed."""


class StepSkipped(UpgradeError):
    """Raised by a step that decides it does not apply to this host."""


class OperatorAbort(UpgradeError):
    """The operator declined a confirmation or chose to stop."""


class Interrupted(UpgradeError):
    """The operator pressed Ctrl-C / the process received SIGTERM."""


class LockError(UpgradeError):
    """Another upgrade process is already running on this host."""
