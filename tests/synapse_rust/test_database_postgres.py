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

import threading
import time
from contextlib import contextmanager
from decimal import Decimal
from typing import Any, Callable, Iterator

from twisted.internet.testing import MemoryReactor

from synapse.server import HomeServer
from synapse.synapse_rust.database import postgres
from synapse.util.clock import Clock

from tests.unittest import HomeserverTestCase
from tests.utils import POSTGRES_HOST, USE_POSTGRES_FOR_TESTS

# A statement that starts successfully and then fails part way through its
# rows, with a division by zero at `x = 3`. `execute` returns without an
# error, which is only reported once the rows are read.
FAILING_SELECT = "SELECT 1 / (x - 3) FROM generate_series(1, 5) x"

# The SQLSTATEs of the server errors the tests provoke.
DIVISION_BY_ZERO = "22012"
UNIQUE_VIOLATION = "23505"

# Errors the driver raises itself, rather than ones from the server, are an
# `InterfaceError`. These match the messages for the cases the tests need to
# tell apart.
ABORTED = "the transaction was aborted"
NO_RESULT_SET = "no result set"
EXHAUSTED = "already exhausted"
CLOSED = "connection already closed"


def make_dsn(args: dict[str, Any]) -> str:
    """Build a libpq-style DSN from the connection arguments that are set."""

    def quote(value: Any) -> str:
        escaped = str(value).replace("\\", "\\\\").replace("'", "\\'")
        return f"'{escaped}'"

    return " ".join(
        f"{key}={quote(args[key])}"
        for key in ("host", "port", "user", "password", "dbname")
        if args.get(key) is not None
    )


def pooled_pid(conn: postgres.Connection) -> int:
    """The process ID of the server backend for `conn`. Commits, so that the
    connection can go back to its pool."""
    cur = conn.cursor()
    cur.execute("SELECT pg_backend_pid()")
    row = cur.fetch_one()
    assert row is not None
    conn.commit()
    return row[0]


def wait_until_gone(observer: postgres.Connection, pid: int) -> None:
    """Wait, for up to ten seconds, until the server backend `pid` has exited."""
    deadline = time.monotonic() + 10
    while True:
        cur = observer.cursor()
        cur.execute("SELECT 1 FROM pg_stat_activity WHERE pid = $1", [pid])
        if not cur.fetch_all():
            return
        if time.monotonic() > deadline:
            raise AssertionError(f"backend {pid} is still running")
        time.sleep(0.01)


class PostgresConnectionTestCase(HomeserverTestCase):
    """Tests the Rust Postgres `Connection` and `Cursor` against a real server.

    Each test gets the homeserver's freshly created database, with an empty
    table `t`.
    """

    # `connect` needs a host, where psycopg2 would fall back to libpq's default.
    if not USE_POSTGRES_FOR_TESTS or POSTGRES_HOST is None:
        skip = "Requires Postgres, with SYNAPSE_POSTGRES_HOST set"

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.runtime = hs.get_rust_runtime()
        self.db_args = hs.config.database.databases[0].config["args"]
        dsn = make_dsn(self.db_args)

        # Each connection must be closed before the homeserver's cleanup stops
        # the Rust runtime and drops the database. Cleanups run last in, first
        # out, and the homeserver registered its own before `prepare` ran.

        # The connection under test.
        self.conn = postgres.connect(self.runtime, dsn)
        self.addCleanup(self.conn.close)

        # A second connection, used to check what has been committed.
        self.observer = postgres.connect(self.runtime, dsn)
        self.addCleanup(self.observer.close)
        self.observer.set_autocommit(True)
        # If a test leaves a lock held, fail the observer's statement rather
        # than wait for the lock forever.
        self.observer.cursor().execute("SET lock_timeout = '10s'")

        cur = self.conn.cursor()
        cur.execute("CREATE TABLE t (id INT PRIMARY KEY)")
        self.conn.commit()

    @contextmanager
    def assert_pg_error(self, cls: type[postgres.Error], pgcode: str) -> Iterator[None]:
        """Assert that the block raises `cls` itself, not a subclass, with the
        given SQLSTATE."""
        with self.assertRaises(cls) as cm:
            yield
        self.assertIs(type(cm.exception), cls)
        self.assertEqual(cm.exception.pgcode, pgcode)

    def committed_ids(self) -> list[int]:
        """The ids in table `t`, as seen by another connection."""
        cur = self.observer.cursor()
        cur.execute("SELECT id FROM t ORDER BY id")
        return [row[0] for row in cur.fetch_all()]

    def test_connect_errors(self) -> None:
        """`connect` raises for a DSN it can't use, and when the server can't
        be reached or refuses the connection."""
        with self.assertRaisesRegex(postgres.InterfaceError, "Failed to parse DSN"):
            postgres.connect(self.runtime, "this is not a dsn")

        with self.assertRaisesRegex(
            postgres.InterfaceError, "No database host is configured"
        ) as cm:
            postgres.connect(self.runtime, "dbname=synapse user=synapse")
        self.assertIsNone(cm.exception.pgcode)

        # No server listens in this socket directory.
        with self.assertRaises(postgres.DatabaseError):
            postgres.connect(self.runtime, "host=/nonexistent user=synapse")

        # The server refuses a database that doesn't exist.
        no_such_db = make_dsn({**self.db_args, "dbname": "no_such_database"})
        with self.assert_pg_error(postgres.ProgrammingError, "3D000"):
            postgres.connect(self.runtime, no_such_db)

    def test_error_classes(self) -> None:
        """The exception classes follow PEP-249, and a server error's message
        includes the server's own message."""
        self.assertTrue(issubclass(postgres.DatabaseError, postgres.Error))
        self.assertTrue(issubclass(postgres.InterfaceError, postgres.Error))
        self.assertFalse(issubclass(postgres.InterfaceError, postgres.DatabaseError))
        for cls in (
            postgres.OperationalError,
            postgres.IntegrityError,
            postgres.ProgrammingError,
        ):
            self.assertTrue(issubclass(cls, postgres.DatabaseError))

        with self.assertRaisesRegex(
            postgres.DatabaseError, "postgres error 22012: ERROR: division by zero"
        ):
            self.conn.cursor().execute("SELECT 1 / 0")

    def test_serialization_failure(self) -> None:
        """A serialization failure is an `OperationalError`, as in psycopg2, so
        that Synapse retries the transaction."""
        cur = self.conn.cursor()
        cur.execute("INSERT INTO t VALUES (1)")
        self.conn.commit()

        # Take a snapshot, then have another connection change the row.
        cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        cur.execute("SELECT id FROM t")
        cur.fetch_all()
        self.observer.cursor().execute("UPDATE t SET id = 2 WHERE id = 1")

        with self.assert_pg_error(postgres.OperationalError, "40001"):
            cur.execute("UPDATE t SET id = 3 WHERE id = 1")
        self.conn.rollback()

    def test_fetch_one(self) -> None:
        """`fetch_one` returns each row in turn, then `None` once."""
        cur = self.conn.cursor()
        cur.execute("SELECT x FROM generate_series(1, 3) x")

        self.assertEqual(cur.fetch_one(), (1,))
        self.assertEqual(cur.fetch_one(), (2,))
        self.assertEqual(cur.fetch_one(), (3,))
        self.assertIsNone(cur.fetch_one())

        # Reading past the end is an error.
        with self.assertRaisesRegex(postgres.InterfaceError, EXHAUSTED):
            cur.fetch_one()

    def test_fetch_all(self) -> None:
        """`fetch_all` returns the remaining rows, with parameters bound."""
        cur = self.conn.cursor()
        cur.execute("SELECT x + $1 FROM generate_series(1, 3) x", [10])
        self.assertEqual(cur.fetch_one(), (11,))
        self.assertEqual(cur.fetch_all(), [(12,), (13,)])

        # The result set can only be read once.
        with self.assertRaisesRegex(postgres.InterfaceError, EXHAUSTED):
            cur.fetch_all()

        cur.execute("SELECT 1 WHERE false")
        self.assertEqual(cur.fetch_all(), [])

    def test_fetch_next_batch(self) -> None:
        """The batches hold every row in order, and an empty batch ends the
        result set."""
        cur = self.conn.cursor()
        cur.execute("SELECT x FROM generate_series(1, 5) x")

        # How the rows split into batches depends on when they arrive.
        rows: list[tuple[Any, ...]] = []
        while batch := cur.fetch_next_batch():
            rows.extend(batch)

        self.assertEqual(rows, [(x,) for x in range(1, 6)])

        with self.assertRaisesRegex(postgres.InterfaceError, EXHAUSTED):
            cur.fetch_next_batch()

    def test_rowcount(self) -> None:
        """`rowcount` reports the rows a statement affected."""
        cur = self.conn.cursor()

        cur.execute("INSERT INTO t VALUES (1), (2), (3)")
        self.assertEqual(cur.rowcount, 3)

        cur.execute("UPDATE t SET id = id + 10 WHERE id > $1", [1])
        self.assertEqual(cur.rowcount, 2)

        cur.execute("DELETE FROM t WHERE id = 100")
        self.assertEqual(cur.rowcount, 0)

        # Postgres sends the count after the last row, so reading it ends the
        # result set.
        cur.execute("SELECT id FROM t")
        self.assertEqual(cur.rowcount, 3)
        with self.assertRaisesRegex(postgres.InterfaceError, EXHAUSTED):
            cur.fetch_one()

    def test_description(self) -> None:
        """`description` names the result set's columns, while its cursor owns
        it."""
        cur = self.conn.cursor()
        self.assertIsNone(cur.description)

        cur.execute("SELECT 1 AS a, 'x' AS b")
        expected = [("a",) + (None,) * 6, ("b",) + (None,) * 6]
        self.assertEqual(cur.description, expected)
        # The names outlive the rows.
        cur.fetch_all()
        self.assertEqual(cur.description, expected)

        # Another cursor's statement replaces the result set.
        self.conn.cursor().execute("SELECT 1")
        self.assertIsNone(cur.description)

        # A statement with no columns has no description. Nor does a query
        # with no rows, as the names come from the first row.
        cur.execute("INSERT INTO t VALUES (1)")
        self.assertIsNone(cur.description)
        cur.execute("SELECT id FROM t WHERE false")
        self.assertIsNone(cur.description)

    def test_values_round_trip(self) -> None:
        """Each supported Python type survives a trip through Postgres."""
        values = [True, -7, 70_000, 2**40, 0.5, 1.5, "héllo", b"\x00\xff", None]

        cur = self.conn.cursor()
        cur.execute(
            "SELECT $1::bool, $2::int2, $3::int4, $4::int8, $5::float4, $6::float8,"
            " $7::text, $8::bytea, $9::text",
            values,
        )
        rows = cur.fetch_all()
        self.assertEqual(rows, [tuple(values)])

        # `True == 1` and `1.0 == 1`, so compare the types as well.
        self.assertEqual([type(v) for v in rows[0]], [type(v) for v in values])

    def test_numeric_columns(self) -> None:
        """A `NUMERIC` column becomes a `Decimal` that keeps its scale, as
        psycopg2 returns it."""
        values = [
            "1.50",
            "0.0001",
            "0.00000001",
            "-12345.678",
            "0",
            "0.00",
            "100000000000000000000",
            "123456789012345678901234567890.123456789",
            "NaN",
            "Infinity",
            "-Infinity",
        ]

        cur = self.conn.cursor()
        cur.execute(
            "SELECT v::numeric FROM unnest($1::text[]) WITH ORDINALITY AS u(v, i)"
            " ORDER BY i",
            ["{" + ",".join(values) + "}"],
        )
        rows = cur.fetch_all()
        self.assertEqual([type(v) for (v,) in rows], [Decimal] * len(values))
        self.assertEqual([str(v) for (v,) in rows], [str(Decimal(v)) for v in values])

        # `SUM` of a bigint is a `NUMERIC`.
        cur.execute("SELECT SUM(x) FROM generate_series(1::bigint, 3) x")
        self.assertEqual(cur.fetch_all(), [(Decimal(6),)])

    def test_decimal_parameters(self) -> None:
        """A `Decimal` parameter is a `NUMERIC` that keeps its scale, so a
        `NUMERIC` read from a row can be passed back in."""
        values = [Decimal("1.50"), Decimal("1E+2"), Decimal("-0.001"), Decimal("NaN")]

        cur = self.conn.cursor()
        cur.execute(
            "SELECT pg_typeof($1)::text, $1, $2, $3, $4",
            values,
        )
        (row,) = cur.fetch_all()
        self.assertEqual(row[0], "numeric")
        self.assertEqual([str(v) for v in row[1:]], ["1.50", "100", "-0.001", "NaN"])

    def test_parameter_types(self) -> None:
        """Parameters take the types psycopg2's literals would."""
        cur = self.conn.cursor()

        # A string takes the type the query needs, like a quoted literal.
        cur.execute("SELECT x FROM generate_series(1, 3) x WHERE x = $1", ["2"])
        self.assertEqual(cur.fetch_all(), [(2,)])
        cur.execute("SELECT $1::timestamptz < now()", ["2000-01-01T00:00:00Z"])
        self.assertEqual(cur.fetch_all(), [(True,)])

        # An integer that fits is an `INT4`, which a function taking an `INT4`
        # accepts. Postgres won't cast an `INT8` to it implicitly.
        cur.execute("SELECT repeat('ab', $1)", [2])
        self.assertEqual(cur.fetch_all(), [("abab",)])

        # A larger one is an `INT8`.
        cur.execute("SELECT pg_typeof($1)::text, pg_typeof($2)::text", [1, 2**40])
        self.assertEqual(cur.fetch_all(), [("integer", "bigint")])

        # A float is a `NUMERIC`, so it picks the `NUMERIC` overload of a
        # function and arithmetic on it stays exact.
        cur.execute("SELECT pg_typeof($1)::text, round($1, 2), $2 * 3", [1.2345, 0.1])
        self.assertEqual(
            cur.fetch_all(), [("numeric", Decimal("1.23"), Decimal("0.3"))]
        )

        # Storing it in an integer column rounds half away from zero.
        cur.execute("INSERT INTO t VALUES ($1), ($2)", [2.5, -2.5])
        self.conn.commit()
        self.assertEqual(self.committed_ids(), [-3, 3])

        # NaN and ±infinity can be sent too.
        cur.execute(
            "SELECT $1::text, $2::float8, $3::float8",
            [float("nan"), float("inf"), float("-inf")],
        )
        self.assertEqual(cur.fetch_all(), [("NaN", float("inf"), float("-inf"))])

    def test_error_before_first_row(self) -> None:
        """A statement that fails before its first row raises from `execute`."""
        cur = self.conn.cursor()
        with self.assert_pg_error(postgres.DatabaseError, DIVISION_BY_ZERO):
            cur.execute("SELECT 1 / 0")
        with self.assertRaisesRegex(postgres.InterfaceError, ABORTED):
            cur.execute("SELECT 1")

    def test_statement_without_rows(self) -> None:
        """A statement that returns no rows reads as an empty result set."""
        cur = self.conn.cursor()
        cur.execute("INSERT INTO t VALUES (1)")
        self.assertIsNone(cur.fetch_one())
        with self.assertRaisesRegex(postgres.InterfaceError, EXHAUSTED):
            cur.fetch_one()

    def test_executemany(self) -> None:
        """`executemany` runs the statement per parameter set, and `rowcount`
        is the total of the rows they affected."""
        cur = self.conn.cursor()
        # Any iterable of parameter sets will do.
        cur.executemany("INSERT INTO t VALUES ($1), ($1 + 10)", ([i] for i in (1, 2)))
        self.assertEqual(cur.rowcount, 4)
        self.assertIsNone(cur.description)
        with self.assertRaisesRegex(postgres.InterfaceError, EXHAUSTED):
            cur.fetch_one()

        cur.executemany("DELETE FROM t WHERE id > $1", [[10], [100]])
        self.assertEqual(cur.rowcount, 2)

        # More statements than the driver sends before waiting for a reply.
        cur.executemany("INSERT INTO t VALUES ($1)", [[i] for i in range(100, 350)])
        self.assertEqual(cur.rowcount, 250)
        cur.execute("DELETE FROM t WHERE id >= 100")

        cur.executemany("INSERT INTO t VALUES ($1)", [])
        self.assertEqual(cur.rowcount, 0)

        self.conn.commit()
        self.assertEqual(self.committed_ids(), [1, 2])

    def test_executemany_runs_in_order(self) -> None:
        """`executemany` runs the statements in order, including when it sends
        several before waiting for a reply."""
        cur = self.conn.cursor()
        cur.execute("INSERT INTO t VALUES (1)")

        # Each update renames the row the one before it wrote, so it only
        # matches a row if the statements run in order.
        cur.executemany(
            "UPDATE t SET id = $1 WHERE id = $2", [[i + 1, i] for i in range(1, 350)]
        )
        self.assertEqual(cur.rowcount, 349)

        self.conn.commit()
        self.assertEqual(self.committed_ids(), [350])

    def test_executemany_error(self) -> None:
        """A failing statement aborts the whole batch. In autocommit mode the
        statements before it stay committed and the rest don't run."""
        cur = self.conn.cursor()
        cur.execute("INSERT INTO t VALUES (1)")

        # The error is the first failure's, not that of the statements behind
        # it, which fail because the transaction is aborted.
        with self.assert_pg_error(postgres.IntegrityError, UNIQUE_VIOLATION):
            cur.executemany("INSERT INTO t VALUES ($1)", [[2], [1], [3]])
        with self.assertRaisesRegex(postgres.InterfaceError, ABORTED):
            self.conn.commit()
        self.assertEqual(self.committed_ids(), [])

        self.conn.set_autocommit(True)
        cur.execute("INSERT INTO t VALUES (1)")
        with self.assert_pg_error(postgres.IntegrityError, UNIQUE_VIOLATION):
            cur.executemany("INSERT INTO t VALUES ($1)", [[2], [1], [3]])
        self.assertEqual(self.committed_ids(), [1, 2])

    def test_executescript(self) -> None:
        """`executescript` runs every statement of a script in the open
        transaction, and leaves no rows to fetch."""
        cur = self.conn.cursor()
        cur.executescript("INSERT INTO t VALUES (1); INSERT INTO t VALUES (2), (3);")
        self.assertEqual(cur.rowcount, -1)
        with self.assertRaisesRegex(postgres.InterfaceError, EXHAUSTED):
            cur.fetch_one()

        # Neither script commits, so one rollback undoes both.
        cur.executescript("INSERT INTO t VALUES (4);")
        self.assertEqual(self.committed_ids(), [])
        self.conn.rollback()

        cur.executescript("INSERT INTO t VALUES (1); INSERT INTO t VALUES (2);")
        self.conn.commit()
        self.assertEqual(self.committed_ids(), [1, 2])

        # A failing statement aborts the transaction, so the statements before
        # it are rolled back too.
        with self.assert_pg_error(postgres.ProgrammingError, "42601"):
            cur.executescript("INSERT INTO t VALUES (3); NOT SQL;")
        with self.assertRaisesRegex(postgres.InterfaceError, ABORTED):
            cur.executescript("INSERT INTO t VALUES (4);")
        self.conn.rollback()
        self.assertEqual(self.committed_ids(), [1, 2])

        # In autocommit mode the script commits by itself.
        self.conn.set_autocommit(True)
        cur.executescript("INSERT INTO t VALUES (3); INSERT INTO t VALUES (4);")
        self.assertEqual(self.committed_ids(), [1, 2, 3, 4])

    def test_commit(self) -> None:
        """Writes are in a transaction, and visible to others once committed."""
        # With nothing to commit, this does nothing.
        self.conn.commit()

        # Cursors on one connection share its transaction.
        self.conn.cursor().execute("INSERT INTO t VALUES (1)")
        self.conn.cursor().execute("INSERT INTO t VALUES (2)")
        self.assertEqual(self.committed_ids(), [])

        self.conn.commit()
        self.assertEqual(self.committed_ids(), [1, 2])

    def test_rollback(self) -> None:
        """`rollback` discards the transaction and leaves the connection
        usable."""
        cur = self.conn.cursor()
        cur.execute("INSERT INTO t VALUES (1)")
        self.conn.rollback()

        cur.execute("INSERT INTO t VALUES (2)")
        self.conn.commit()
        self.assertEqual(self.committed_ids(), [2])

    def test_autocommit(self) -> None:
        """In autocommit mode each statement commits by itself, and a failed
        statement doesn't block the next one."""
        self.conn.set_autocommit(True)
        cur = self.conn.cursor()

        cur.execute("INSERT INTO t VALUES (1)")
        self.assertEqual(self.committed_ids(), [1])

        with self.assert_pg_error(postgres.IntegrityError, UNIQUE_VIOLATION):
            cur.execute("INSERT INTO t VALUES (1)")
        cur.execute("INSERT INTO t VALUES (2)")
        self.assertEqual(self.committed_ids(), [1, 2])

        # The mode can't change while a transaction is open.
        self.conn.set_autocommit(False)
        cur.execute("INSERT INTO t VALUES (3)")
        with self.assertRaisesRegex(
            postgres.InterfaceError, "transaction is in progress"
        ):
            self.conn.set_autocommit(True)
        self.conn.rollback()
        self.conn.set_autocommit(True)

    def test_context_manager(self) -> None:
        """`with conn` commits, or rolls back if the block raises. It leaves
        the connection open."""
        with self.conn as conn:
            self.assertIs(conn, self.conn)
            self.conn.cursor().execute("INSERT INTO t VALUES (1)")
        self.assertEqual(self.committed_ids(), [1])

        with self.assertRaises(ZeroDivisionError):
            with self.conn:
                self.conn.cursor().execute("INSERT INTO t VALUES (2)")
                raise ZeroDivisionError()
        self.assertEqual(self.committed_ids(), [1])

        with self.conn:
            self.conn.cursor().execute("INSERT INTO t VALUES (3)")
        self.assertEqual(self.committed_ids(), [1, 3])

    def test_close(self) -> None:
        """A closed connection raises from its cursors' methods, and the
        server rolls back its open transaction."""
        cur = self.conn.cursor()
        cur.execute("INSERT INTO t VALUES (1)")
        cur.execute("SELECT 1")

        self.conn.close()
        # Closing twice is fine.
        self.conn.close()

        with self.assertRaisesRegex(postgres.InterfaceError, CLOSED):
            cur.fetch_one()
        with self.assertRaisesRegex(postgres.InterfaceError, CLOSED):
            cur.execute("SELECT 1")
        with self.assertRaisesRegex(postgres.InterfaceError, CLOSED):
            self.conn.cursor().execute("SELECT 1")
        cur.close()

        # The observer's insert of the same id waits for the closed
        # connection's transaction to end. It only succeeds if that
        # transaction rolled back.
        self.observer.cursor().execute("INSERT INTO t VALUES (1)")
        self.assertEqual(self.committed_ids(), [1])

    def test_statement_error_aborts_transaction(self) -> None:
        """After a statement fails, `execute` raises until the transaction
        ends, and `commit` rolls back."""
        cur = self.conn.cursor()
        cur.execute("INSERT INTO t VALUES (1)")

        with self.assert_pg_error(postgres.ProgrammingError, "42P01"):
            cur.execute("SELECT * FROM no_such_table")

        # The failed statement replaced the insert's result.
        with self.assertRaisesRegex(postgres.InterfaceError, NO_RESULT_SET):
            _ = cur.rowcount

        with self.assertRaisesRegex(postgres.InterfaceError, ABORTED):
            cur.execute("SELECT 1")
        with self.assertRaisesRegex(postgres.InterfaceError, ABORTED):
            self.conn.commit()
        self.assertEqual(self.committed_ids(), [])

        # The failed commit ended the transaction, so the next one works.
        cur.execute("INSERT INTO t VALUES (2)")
        self.conn.commit()
        self.assertEqual(self.committed_ids(), [2])

        # A duplicate key is only detected when the statement runs. An insert
        # returns no rows, so `execute` reads its result and raises the error.
        cur.execute("INSERT INTO t VALUES (3)")
        with self.assert_pg_error(postgres.IntegrityError, UNIQUE_VIOLATION):
            cur.execute("INSERT INTO t VALUES (3)")
        with self.assertRaisesRegex(postgres.InterfaceError, ABORTED):
            self.conn.commit()
        self.assertEqual(self.committed_ids(), [2])

    def test_error_while_fetching(self) -> None:
        """An error while reading the rows is raised by the fetch, and aborts
        the transaction."""
        cur = self.conn.cursor()
        cur.execute(FAILING_SELECT)

        with self.assert_pg_error(postgres.DatabaseError, DIVISION_BY_ZERO):
            cur.fetch_all()

        with self.assertRaisesRegex(postgres.InterfaceError, ABORTED):
            cur.execute("SELECT 1")

        self.conn.rollback()
        cur.execute("SELECT 1")
        self.assertEqual(cur.fetch_all(), [(1,)])
        self.conn.rollback()

    def test_undecodable_row_in_each_fetch(self) -> None:
        """A row that fails to convert to Python leaves the transaction
        usable, in every fetch method."""
        cur = self.conn.cursor()
        fetches: list[Callable[[], Any]] = [
            cur.fetch_one,
            cur.fetch_all,
            cur.fetch_next_batch,
        ]
        for i, fetch in enumerate(fetches):
            cur.execute(f"INSERT INTO t VALUES ({i})")
            # The driver can't decode a `timestamptz` column.
            cur.execute("SELECT now()")
            with self.assertRaises(ValueError):
                fetch()

            # The connection still runs statements.
            cur.execute("SELECT 1")
            self.assertEqual(cur.fetch_all(), [(1,)])
            self.conn.commit()

        self.assertEqual(self.committed_ids(), [0, 1, 2])

    def test_error_after_undecodable_row(self) -> None:
        """After a row fails to convert to Python, the next `execute` drains
        the rest of the result set and raises any error in it."""
        cur = self.conn.cursor()
        cur.execute("INSERT INTO t VALUES (1)")
        # The rows decode badly, and the third fails on the server.
        cur.execute("SELECT now(), 1 / (x - 3) FROM generate_series(1, 5) x")
        with self.assertRaises(ValueError):
            cur.fetch_one()

        with self.assert_pg_error(postgres.DatabaseError, DIVISION_BY_ZERO):
            cur.execute("SELECT 1")
        with self.assertRaisesRegex(postgres.InterfaceError, ABORTED):
            self.conn.commit()
        self.assertEqual(self.committed_ids(), [])

    def test_unread_error_is_raised_by_commit(self) -> None:
        """If a failed statement's rows are never read, `commit` raises its
        error and rolls back."""
        cur = self.conn.cursor()
        cur.execute("INSERT INTO t VALUES (1)")
        cur.execute(FAILING_SELECT)

        with self.assert_pg_error(postgres.DatabaseError, DIVISION_BY_ZERO):
            self.conn.commit()
        self.assertEqual(self.committed_ids(), [])

        # `rollback` ignores the same error.
        cur.execute("INSERT INTO t VALUES (2)")
        cur.execute(FAILING_SELECT)
        self.conn.rollback()
        self.assertEqual(self.committed_ids(), [])

    def test_unread_error_in_autocommit(self) -> None:
        """With no transaction open, `commit` still raises an unread error and
        `rollback` still ignores it."""
        self.conn.set_autocommit(True)
        cur = self.conn.cursor()

        cur.execute(FAILING_SELECT)
        with self.assert_pg_error(postgres.DatabaseError, DIVISION_BY_ZERO):
            self.conn.commit()

        cur.execute(FAILING_SELECT)
        self.conn.rollback()

        # The next `execute` raises it too, and only that one.
        cur.execute(FAILING_SELECT)
        with self.assert_pg_error(postgres.DatabaseError, DIVISION_BY_ZERO):
            cur.execute("SELECT 1")

        cur.execute("SELECT 1")
        self.assertEqual(cur.fetch_all(), [(1,)])

    def test_failed_commit_keeps_connection(self) -> None:
        """A `COMMIT` that the server rejects ends the transaction, and the
        connection can be used again."""
        cur = self.conn.cursor()
        cur.execute("CREATE TABLE d (id INT UNIQUE DEFERRABLE INITIALLY DEFERRED)")
        self.conn.commit()

        # The uniqueness check is deferred to the commit.
        cur.execute("INSERT INTO d VALUES (1), (1)")
        with self.assert_pg_error(postgres.IntegrityError, UNIQUE_VIOLATION):
            self.conn.commit()

        # The next statement starts a new transaction. If the connection
        # still thought the old one was open, it would skip the `BEGIN` and
        # this insert would commit by itself.
        cur.execute("INSERT INTO t VALUES (1)")
        self.assertEqual(self.committed_ids(), [])
        self.conn.commit()
        self.assertEqual(self.committed_ids(), [1])

    def test_execute_on_another_cursor_ends_result_set(self) -> None:
        """A connection has one result set, which belongs to the cursor that
        last executed."""
        first = self.conn.cursor()
        second = self.conn.cursor()

        first.execute("SELECT x FROM generate_series(1, 3) x")
        self.assertEqual(first.fetch_one(), (1,))

        second.execute("SELECT 'second'")

        with self.assertRaisesRegex(postgres.InterfaceError, NO_RESULT_SET):
            first.fetch_one()
        with self.assertRaisesRegex(postgres.InterfaceError, NO_RESULT_SET):
            _ = first.rowcount

        # Closing the first cursor leaves the second's result set alone.
        first.close()
        self.assertEqual(second.fetch_all(), [("second",)])

    def test_cursor_close(self) -> None:
        """Closing a cursor ends its result set, and raises an error the
        statement hit that nothing has read yet."""
        cur = self.conn.cursor()
        cur.execute("SELECT x FROM generate_series(1, 3) x")
        cur.close()
        # Closing twice is fine.
        cur.close()
        with self.assertRaisesRegex(postgres.InterfaceError, EXHAUSTED):
            cur.fetch_one()

        cur.execute(FAILING_SELECT)
        with self.assert_pg_error(postgres.DatabaseError, DIVISION_BY_ZERO):
            cur.close()

    def test_concurrent_use_raises(self) -> None:
        """Using a connection while another thread is in a call on it raises
        at once, without waiting for that call."""
        pid = self.backend_pid()

        # The observer holds an advisory lock, so the other thread's `execute`
        # waits on the server until the observer releases it.
        self.observer.cursor().execute("SELECT 1 FROM pg_advisory_lock(1)")
        errors: list[Exception] = []

        def run() -> None:
            try:
                self.conn.cursor().execute("SELECT 1 FROM pg_advisory_lock(1)")
            except Exception as e:
                errors.append(e)

        thread = threading.Thread(target=run)
        thread.start()
        try:
            # Once the server shows the statement waiting on the lock, the
            # thread is inside `execute` and holds the connection.
            self.wait_until(
                "SELECT 1 FROM pg_stat_activity"
                " WHERE pid = $1 AND wait_event_type = 'Lock'",
                pid,
            )
            with self.assertRaisesRegex(
                postgres.InterfaceError, "used in another thread"
            ):
                self.conn.cursor()
        finally:
            self.observer.cursor().execute("SELECT pg_advisory_unlock(1)")
            thread.join(timeout=10)

        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])

        # The connection works again once the other thread's call returns.
        self.conn.cursor().execute("SELECT 1")

    def test_lost_connection_on_commit_closes_it(self) -> None:
        """If the connection is lost, `commit` raises and closes the
        connection, as its state is unknown."""
        pid = self.backend_pid()
        self.conn.cursor().execute("INSERT INTO t VALUES (1)")

        # End the connection's backend, then wait for it to exit.
        self.observer.cursor().execute("SELECT pg_terminate_backend($1)", [pid])
        self.wait_until(
            "SELECT 1 WHERE NOT EXISTS (SELECT 1 FROM pg_stat_activity WHERE pid = $1)",
            pid,
        )

        with self.assertRaises(postgres.OperationalError):
            self.conn.commit()

        # A connection that stayed open would try to send these statements to
        # the server and fail with a different error.
        with self.assertRaisesRegex(postgres.InterfaceError, CLOSED):
            self.conn.cursor().execute("SELECT 1")
        with self.assertRaisesRegex(postgres.InterfaceError, CLOSED):
            self.conn.commit()
        self.assertEqual(self.committed_ids(), [])

    def make_pool(self, max_size: int = 1) -> postgres.ConnectionPool:
        """A pool on the test database, closed at the end of the test."""
        pool = postgres.ConnectionPool(self.runtime, make_dsn(self.db_args), max_size)
        self.addCleanup(pool.close_idle)
        return pool

    def test_pool_reuses_a_returned_connection(self) -> None:
        """`close` hands a connection back to its pool, and the next checkout
        gets it. Settings such as autocommit don't carry over."""
        pool = self.make_pool()
        conn = pool.acquire()
        pid = pooled_pid(conn)
        conn.set_autocommit(True)
        conn.close()

        conn = pool.acquire()
        self.assertEqual(pooled_pid(conn), pid)
        conn.cursor().execute("INSERT INTO t VALUES (1)")
        conn.rollback()
        self.assertEqual(self.committed_ids(), [])

        # So does dropping it, and all its cursors.
        cur = conn.cursor()
        del conn, cur
        self.assertEqual(pooled_pid(pool.acquire()), pid)

    def test_pool_closes_a_connection_in_a_transaction(self) -> None:
        """A connection handed back inside a transaction, open or aborted, is
        closed, and the server rolls the transaction back."""
        pool = self.make_pool()
        conn = pool.acquire()
        pid = pooled_pid(conn)
        conn.cursor().execute("INSERT INTO t VALUES (1)")
        conn.close()

        conn = pool.acquire()
        new_pid = pooled_pid(conn)
        self.assertNotEqual(new_pid, pid)
        # This waits for the old transaction to end, and only succeeds if it
        # rolled back.
        self.observer.cursor().execute("INSERT INTO t VALUES (1)")
        self.assertEqual(self.committed_ids(), [1])

        with self.assertRaises(postgres.DatabaseError):
            conn.cursor().execute("SELECT 1 / 0")
        conn.close()
        self.assertNotEqual(pooled_pid(pool.acquire()), new_pid)

    def test_pool_waits_for_a_free_connection(self) -> None:
        """When every connection is checked out, `acquire` waits for one to be
        handed back, without holding the GIL."""
        pool = self.make_pool()
        conn = pool.acquire()
        pid = pooled_pid(conn)

        pids: list[int] = []
        waiter = threading.Thread(
            target=lambda: pids.append(pooled_pid(pool.acquire()))
        )
        waiter.start()
        waiter.join(0.1)
        self.assertTrue(waiter.is_alive())

        conn.close()
        waiter.join(10)
        self.assertEqual(pids, [pid])

    def test_pool_close_idle(self) -> None:
        """`close_idle` closes the idle connections, and the pool stays open. A
        connection that was checked out comes back as usual."""
        pool = self.make_pool(max_size=2)
        idle = pool.acquire()
        idle_pid = pooled_pid(idle)
        busy = pool.acquire()
        busy_pid = pooled_pid(busy)
        idle.close()

        pool.close_idle()
        wait_until_gone(self.observer, idle_pid)

        busy.close()
        self.assertEqual(pooled_pid(pool.acquire()), busy_pid)

    def test_pool_connect_errors(self) -> None:
        """A pool raises for a DSN it can't use when built, and for a server it
        can't reach when a checkout opens a connection."""
        with self.assertRaisesRegex(postgres.InterfaceError, "Failed to parse DSN"):
            postgres.ConnectionPool(self.runtime, "this is not a dsn", 1)

        pool = postgres.ConnectionPool(
            self.runtime, "host=/nonexistent user=synapse", 1
        )
        with self.assertRaises(postgres.DatabaseError):
            pool.acquire()

    def backend_pid(self) -> int:
        """The process ID of the server backend for `self.conn`."""
        cur = self.conn.cursor()
        cur.execute("SELECT pg_backend_pid()")
        row = cur.fetch_one()
        assert row is not None
        return row[0]

    def wait_until(self, query: str, *params: Any) -> None:
        """Run `query` on the observer until it returns a row, for up to ten
        seconds."""
        deadline = time.monotonic() + 10
        while True:
            cur = self.observer.cursor()
            cur.execute(query, list(params))
            if cur.fetch_all():
                return
            if time.monotonic() > deadline:
                self.fail(f"timed out waiting for: {query}")
            time.sleep(0.01)
