# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright (C) 2026 Element Creations Ltd.
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.

from types import TracebackType
from typing import Any, Iterable, Optional, Sequence

from synapse.synapse_rust.runtime import RustRuntime

class Error(Exception):
    """Base class of every database error (PEP-249 `Error`)."""

    pgcode: Optional[str]
    """The SQLSTATE the server reported, or `None`."""

class InterfaceError(Error):
    """An error raised by the driver itself rather than the server, such as
    using a closed connection. Its `pgcode` is `None`."""

class DatabaseError(Error):
    """A database error, including any server error with no subclass below."""

class OperationalError(DatabaseError):
    """A failure worth retrying, such as a lost connection, a serialization
    failure or a deadlock."""

class IntegrityError(DatabaseError):
    """A constraint violation (SQLSTATE class `23`)."""

class ProgrammingError(DatabaseError):
    """A SQL-level mistake (SQLSTATE class `42`)."""

class Connection:
    """A native Postgres connection, transactional by default like psycopg2."""

    def cursor(self) -> Cursor: ...
    def commit(self) -> None: ...
    def rollback(self) -> None: ...
    def close(self) -> None:
        """Hand the connection back to its pool. Inside a transaction it is
        closed instead, and the server rolls the transaction back."""
    def set_autocommit(self, autocommit: bool) -> None: ...
    def __enter__(self) -> Connection: ...
    def __exit__(
        self,
        exc_type: Optional[type[BaseException]],
        exc: Optional[BaseException],
        tb: Optional[TracebackType],
    ) -> bool: ...

class Cursor:
    """A PEP-249-style cursor."""

    def execute(self, query: str, params: Optional[Sequence[Any]] = None) -> None: ...
    def executemany(self, query: str, params_seq: Iterable[Sequence[Any]]) -> None:
        """Execute `query` once per parameter set. Afterwards `rowcount` is the
        total of the rows affected."""
    def executescript(self, script: str) -> None:
        """Run a script of `;`-separated statements in the current transaction,
        without committing first."""
    def fetch_one(self) -> Optional[tuple[Any, ...]]: ...
    def fetch_all(self) -> list[tuple[Any, ...]]: ...
    def fetch_next_batch(self, capacity: int = 100) -> list[tuple[Any, ...]]: ...
    @property
    def rowcount(self) -> int: ...
    @property
    def description(self) -> Optional[list[tuple[Any, ...]]]:
        """A PEP-249 7-tuple per column, with only the name set. `None` if
        there is no result set, or if it has no rows."""
    def close(self) -> None: ...

class ConnectionPool:
    """A pool of Postgres connections, shared with Rust code."""

    def __init__(self, runtime: RustRuntime, dsn: str, max_size: int) -> None:
        """Build a pool of at most `max_size` connections. Connections open
        when a checkout needs one."""
    def acquire(self) -> Connection:
        """Check a connection out, waiting for one if all are in use."""
    def close_idle(self) -> None:
        """Close the idle connections. The pool stays open."""

def connect(runtime: RustRuntime, dsn: str) -> Connection:
    """Open a Postgres connection from a libpq-style DSN, blocking until done."""
