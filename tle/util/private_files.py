"""Keeping the bot's data folders and log files private to the bot's account.

The databases are made private where they open (``Database.open``); this does
the same for the folders under ``data/`` and the log files, and reports any
that stay readable by other accounts, such as one owned by another account.
"""

import os
from collections.abc import Iterable
from io import TextIOWrapper
from logging.handlers import TimedRotatingFileHandler
from pathlib import Path

from tle.kcpc.core.db import make_private

# The umask the bot runs with: what it creates, only its account may use.
PRIVATE_UMASK = 0o077


def make_private_folders(folders: Iterable[Path]) -> None:
    """Make each folder, which only its owner may enter, read or write.

    An older folder keeps its own mode through mkdir, so it is changed too. A
    folder whose mode can't change is left as it is; ``public_paths`` reports
    it. One that can't be made is skipped: what needs it reports that, as the
    log file does and as opening a database does.
    """
    for folder in folders:
        try:
            folder.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(folder, 0o700)
        except OSError:
            pass


def make_private_files(paths: Iterable[Path]) -> None:
    """Make each existing file one only its owner may read or write, as far as
    its mode can change; ``public_paths`` reports the rest.
    """
    for path in paths:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass


def log_files(log_file: Path) -> list[Path]:
    """``log_file`` and the older files rotated from it, those that exist.

    None if the folder can't be listed, as one another account owns: then the
    log file can't be opened either, which setup() reports.
    """
    try:
        return sorted(
            path
            for path in log_file.parent.iterdir()
            if path.is_file()
            and (
                path.name == log_file.name or path.name.startswith(log_file.name + '.')
            )
        )
    except OSError:
        return []


def public_paths(paths: Iterable[Path]) -> list[tuple[Path, int]]:
    """Each of ``paths`` that other accounts may use, with its mode.

    Always empty on Windows, where file modes don't say who may read a file.
    """
    if os.name == 'nt':
        return []
    found = []
    for path in paths:
        try:
            mode = os.stat(path).st_mode & 0o777
        except OSError:
            continue
        if mode & 0o077:
            found.append((path, mode))
    return found


class PrivateTimedRotatingFileHandler(TimedRotatingFileHandler):
    """A TimedRotatingFileHandler whose files only the bot's account may read.

    Each file, the first and each one after a rollover, is opened through
    ``_open``; a rotated file keeps its mode through the rename. A file whose
    mode can't change is used as it is.
    """

    def _open(self) -> TextIOWrapper:
        try:
            make_private(self.baseFilename)
        except OSError:
            # Not logged: at a rollover this runs inside this handler's emit,
            # so a warning would come back here and roll over again, without
            # end. warn_of_public_data reports the file at the next start.
            pass
        return super()._open()
