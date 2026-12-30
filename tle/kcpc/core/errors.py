"""Exception hierarchy for KCPC code.

Services raise these instead of discord.py exceptions. The Discord layer
(``tle.kcpc.bot``) turns them into replies: ``KcpcUserError`` messages are shown
to the user as-is, anything else gets a generic reply and a logged traceback.

``describe_error`` gives the text of an error that a status keeps, for KCPC's
jobs and TLE's tasks alike.
"""

# The longest error text a status keeps: a job's last error in job_state, and a
# TLE task's.
MAX_ERROR_LENGTH = 500


def describe_error(error: BaseException, *, limit: int | None = None) -> str:
    """``'Type: message'``, or ``'Type'`` when the message is empty; cut to
    ``limit`` characters, the last an ellipsis, if it is longer.
    """
    message = str(error)
    text = f'{type(error).__name__}: {message}' if message else type(error).__name__
    if limit is None or len(text) <= limit:
        return text
    return text[: limit - 1] + '\N{HORIZONTAL ELLIPSIS}'


class KcpcError(Exception):
    """Base class for every KCPC error."""


class KcpcUserError(KcpcError):
    """An error whose message is safe and useful to show to the user."""


class KcpcDisabledError(KcpcUserError):
    """KCPC services are not running (``--nodb``, or they failed to start)."""

    def __init__(self, message: str = 'KCPC features are not available right now.'):
        super().__init__(message)


class ConfigError(KcpcError):
    """Invalid configuration: an environment variable or a stored setting."""


class MigrationError(KcpcError):
    """The KCPC database schema could not be brought up to date."""


class BackupError(KcpcError):
    """A copy of a database could not be made, checked or restored."""


class ExternalServiceError(KcpcUserError):
    """A request to an external site failed, after any retries.

    The message is user-facing (e.g. "AtCoder is not responding right now");
    ``service`` and ``status`` are kept for logs and tests.
    """

    def __init__(self, service: str, message: str, *, status: int | None = None):
        super().__init__(message)
        self.service = service
        self.status = status
