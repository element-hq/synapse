#
# This file is licensed under the Affero General Public License (AGPL) version 3.
#
# Copyright (C) 2026 Element Creations Ltd
#
# This program is free software: you can redistribute it and/or modify
# it under the terms of the GNU Affero General Public License as
# published by the Free Software Foundation, either version 3 of the
# License, or (at your option) any later version.
#
# See the GNU Affero General Public License for more details:
# <https://www.gnu.org/licenses/agpl-3.0.html>.
#

from twisted.internet.testing import MemoryReactor

from synapse.server import HomeServer
from synapse.storage.rust_pool import RustConnectionPool
from synapse.synapse_rust.database import postgres
from synapse.util.clock import Clock

from tests.server import ThreadPool
from tests.unittest import HomeserverTestCase
from tests.utils import POSTGRES_HOST, USE_POSTGRES_FOR_TESTS, make_dsn


class MarkerError(Exception):
    pass


class RustConnectionPoolTestCase(HomeserverTestCase):
    """Tests `RustConnectionPool` against a real server, with one real worker
    thread.

    Each test gets the homeserver's freshly created database, with an empty
    table `t`.
    """

    if not USE_POSTGRES_FOR_TESTS or POSTGRES_HOST is None:
        skip = "Requires Postgres, with SYNAPSE_POSTGRES_HOST set"

    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        runtime = hs.get_rust_runtime()
        dsn = make_dsn(hs.config.database.databases[0].config["args"])

        # Cleanups run last in, first out, so these close before the
        # homeserver's cleanup stops the Rust runtime.
        self.observer = postgres.connect(runtime, dsn)
        self.addCleanup(self.observer.close)
        self.observer.set_autocommit(True)
        self.observer.cursor().execute("CREATE TABLE t (id INT PRIMARY KEY)")

        self.pool = RustConnectionPool(
            self.reactor, runtime, dsn, name="test-rust-db", threads=1
        )
        self.pool.start()

        def close_pool() -> None:
            if self.pool.running:
                self.pool.close()

        self.addCleanup(close_pool)

    def committed_ids(self) -> list[int]:
        cur = self.observer.cursor()
        cur.execute("SELECT id FROM t ORDER BY id")
        return [row[0] for row in cur.fetch_all()]

    def test_returns_the_result(self) -> None:
        """The function gets a connection and its arguments, and its result
        comes back."""

        def func(conn: postgres.Connection, a: int, *, b: int) -> tuple | None:
            cur = conn.cursor()
            cur.execute("SELECT $1::int + $2::int", [a, b])
            return cur.fetch_one()

        result = self.get_success(self.pool.runWithConnection(func, 1, b=2))
        self.assertEqual(result, (3,))

    def test_commits_on_return(self) -> None:
        """A transaction the function leaves open is committed."""

        def insert(conn: postgres.Connection) -> None:
            conn.cursor().execute("INSERT INTO t VALUES (1)")

        self.get_success(self.pool.runWithConnection(insert))
        self.assertEqual(self.committed_ids(), [1])

    def test_rolls_back_on_raise(self) -> None:
        """A transaction is rolled back if the function raises."""

        def insert_then_raise(conn: postgres.Connection) -> None:
            conn.cursor().execute("INSERT INTO t VALUES (1)")
            raise MarkerError()

        self.get_failure(self.pool.runWithConnection(insert_then_raise), MarkerError)
        self.assertEqual(self.committed_ids(), [])

    def test_connection_factory(self) -> None:
        """Each call gets its connection from `connectionFactory`, as with
        adbapi."""
        calls: list[RustConnectionPool] = []
        original = self.pool.connectionFactory

        def factory(pool: RustConnectionPool) -> postgres.Connection:
            calls.append(pool)
            return original(pool)

        self.pool.connectionFactory = factory
        self.get_success(self.pool.runWithConnection(lambda conn: None))
        self.assertEqual(calls, [self.pool])

    def test_close(self) -> None:
        """`close` stops the pool. The Rust pool stays open, so a test can start
        it again with a threadless pool, as `test_events_worker` does."""
        self.get_success(self.pool.runWithConnection(lambda conn: None))
        self.pool.close()
        self.assertFalse(self.pool.running)

        self.pool.threadpool = ThreadPool(self.reactor)  # type: ignore[assignment]
        self.pool.start()
        self.get_success(self.pool.runWithConnection(lambda conn: None))
