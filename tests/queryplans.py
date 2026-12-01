"""How SQLite plans the statements that a call runs on a database.

``plans_of`` runs a call, records each statement it sends through a
``tle.kcpc.core.db.Database`` (``execute``, ``executemany``, ``fetchone`` and
``fetchall``), then asks SQLite how it plans each one, with the same
parameters: one line per step, as EXPLAIN QUERY PLAN describes it, such as
``SEARCH duel USING INDEX ix_duel_challenger_status (challenger=? AND
status=?)``. Statements that triggers run aren't in it.
"""

from collections.abc import Awaitable, Callable, Sequence
from typing import Any

from tle.kcpc.core.db import Database

_METHODS = ('execute', 'executemany', 'fetchone', 'fetchall')


async def plans_of(
    database: Database, call: Callable[[], Awaitable[object]]
) -> list[str]:
    """The steps of SQLite's plan for each statement that ``call`` runs."""
    statements: list[tuple[str, Sequence[Any]]] = []

    def recording(
        name: str, method: Callable[..., Awaitable[Any]]
    ) -> Callable[..., Awaitable[Any]]:
        async def record(sql: str, params: Any = ()) -> Any:
            if name == 'executemany':
                params = list(params)
                if params:  # nothing runs for no parameters
                    statements.append((sql, params[0]))
            else:
                statements.append((sql, params))
            return await method(database, sql, params)

        return record

    for name in _METHODS:
        setattr(database, name, recording(name, getattr(Database, name)))
    try:
        await call()
    finally:
        for name in _METHODS:
            database.__dict__.pop(name, None)
    steps = []
    for sql, params in statements:
        rows = await database.fetchall(f'EXPLAIN QUERY PLAN {sql}', params)
        steps.extend(row[3] for row in rows)
    return steps
