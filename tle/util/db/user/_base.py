"""What the repositories of user.db share: the database as the type checker
sees it, its rows, the errors they raise, and the ``Repository`` they build
on.
"""

from collections import namedtuple
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from typing import TYPE_CHECKING, Any, TypeVar, cast

from discord.ext import commands

from tle.kcpc.core.db import Database, ExecResult


class UserDbError(commands.CommandError):
    pass


class DatabaseDisabledError(UserDbError):
    pass


def _expect_one(result: ExecResult) -> None:
    """A statement that the transaction's own check guarantees changes one row;
    otherwise the transaction is rolled back.
    """
    if result.rowcount != 1:
        raise RuntimeError(f'Expected to change 1 row, changed {result.rowcount}')


def namedtuple_factory(cursor: Any, row: tuple[Any, ...]) -> Any:
    """Returns sqlite rows as named tuples."""
    fields = [col[0] for col in cursor.description]
    for f in fields:
        if not f.isidentifier():
            raise ValueError(f'Column name {f!r} is not a valid identifier')
    Row = namedtuple('Row', fields)  # type: ignore[misc]  # its fields are known only at runtime
    return Row(*row)


_T = TypeVar('_T')


def row_as(kind: type[_T], row: Any, **converted: object) -> _T:
    """``row``, a row of ``namedtuple_factory``, as a ``kind``, built field by
    field by name, with the fields in ``converted`` replaced.

    By name, so that a column renamed in a query, or one too many or too
    few, fails as the row is built, rather than shifting the fields as
    ``kind(*row)`` would.
    """
    return kind(**{**row._asdict(), **converted})


def index_text(value: object) -> str | None:
    """A problem's index as stored: ``p_index`` has INTEGER affinity, so an
    index of digits alone comes back as an int.
    """
    return None if value is None else str(value)


class _NamedRowDatabase(Database):
    """The user database's connection, as the type checker sees it. Its rows
    are named tuples of each query's columns (``namedtuple_factory``), with
    no type to check their fields against, so they are ``Any``.
    """

    if TYPE_CHECKING:

        async def fetchone(self, sql: str, params: Sequence[Any] = ()) -> Any: ...

        async def fetchall(self, sql: str, params: Sequence[Any] = ()) -> list[Any]: ...


class Repository:
    """The SQL of one feature of user.db, on the database that ``UserDbConn``
    opened.

    It asks for that database on each use, through ``database``, so that it
    is always the one connected now; and it is one object for the life of
    the connection, so that a test can patch its methods.
    """

    def __init__(self, database: Callable[[], _NamedRowDatabase]) -> None:
        self._database = database

    @property
    def database(self) -> _NamedRowDatabase:
        return self._database()

    def transaction(self) -> AbstractAsyncContextManager[_NamedRowDatabase]:
        """One transaction for the calls in the block, which joins the
        caller's if there is one (see ``UserDbConn.transaction``).
        """
        return cast(
            AbstractAsyncContextManager[_NamedRowDatabase],
            self.database.transaction(),  # which gives the database itself
        )
