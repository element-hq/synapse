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

"""Run blocking database functions on connections from the Rust Postgres pool.

`RustConnectionPool` stands in for Twisted's `adbapi.ConnectionPool`, with the
parts of its interface that `DatabasePool` and the test harness use. Unlike
adbapi, it doesn't keep a connection per worker thread: each call checks one out
of the Rust pool, which Rust code shares, and hands it back afterwards.
"""

import logging
from typing import TYPE_CHECKING, Any, Callable, TypeVar

from typing_extensions import Concatenate, ParamSpec

from twisted.internet import threads
from twisted.python.threadpool import ThreadPool

from synapse.synapse_rust.database import postgres

if TYPE_CHECKING:
    from twisted.internet.defer import Deferred

    from synapse.synapse_rust.runtime import RustRuntime
    from synapse.types import ISynapseReactor

logger = logging.getLogger(__name__)

P = ParamSpec("P")
R = TypeVar("R")


def _check_out(pool: "RustConnectionPool") -> postgres.Connection:
    """The default `connectionFactory`: check a connection out of the pool."""
    return pool.pool.acquire()


class RustConnectionPool:
    """Runs blocking database functions against connections from a Rust pool.

    Like adbapi's pool, it starts when the reactor runs and closes when it shuts
    down.
    """

    def __init__(
        self,
        reactor: "ISynapseReactor",
        runtime: "RustRuntime",
        dsn: str,
        *,
        name: str,
        threads: int,
    ) -> None:
        """
        Args:
            reactor: the reactor whose thread the results are delivered on.
            runtime: the homeserver's Rust runtime, which runs the pool.
            dsn: a libpq-style connection string.
            name: the name of the worker thread pool.
            threads: the number of worker threads. Each holds at most one
                connection, and Rust callers share the same pool, so this is
                also the pool's size.
        """
        self._reactor = reactor
        # Rust code that is handed this checks native connections out of the
        # same pool.
        self.pool = postgres.ConnectionPool(runtime, dsn, threads)
        self.threadpool = ThreadPool(minthreads=1, maxthreads=threads, name=name)
        self.running = False
        self.shutdownID: Any = None

        # Called as `connectionFactory(pool)` for each call's connection. Tests
        # replace it.
        self.connectionFactory: Callable[[RustConnectionPool], postgres.Connection] = (
            _check_out
        )

        # As adbapi does. Neither `_start` nor `finalClose` logs, so they need
        # no logcontext.
        self.startID: Any = self._reactor.callWhenRunning(self._start)  # type: ignore[prefer-synapse-clock-call-when-running]

    def _start(self) -> None:
        self.startID = None
        self.start()

    def start(self) -> None:
        """Start the worker threads. Only needed if the reactor isn't run."""
        if not self.running:
            self.threadpool.start()
            self.shutdownID = self._reactor.addSystemEventTrigger(  # type: ignore[prefer-synapse-clock-add-system-event-trigger]
                "during", "shutdown", self.finalClose
            )
            self.running = True

    def close(self) -> None:
        """Stop the worker threads and close the idle connections."""
        if self.shutdownID:
            self._reactor.removeSystemEventTrigger(self.shutdownID)
            self.shutdownID = None
        if self.startID:
            self._reactor.removeSystemEventTrigger(self.startID)
            self.startID = None
        self.finalClose()

    def finalClose(self) -> None:
        """Called by the shutdown trigger, and by `close`."""
        self.shutdownID = None
        self.threadpool.stop()
        self.running = False
        self.pool.close_idle()

    def runWithConnection(
        self,
        func: Callable[Concatenate[postgres.Connection, P], R],
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> "Deferred[R]":
        """Run `func(conn, *args, **kwargs)` on a worker thread.

        As with adbapi, a transaction left open is committed if `func` returns,
        and rolled back if it raises. Then `conn` goes back to the pool.

        Returns:
            A `Deferred` with `func`'s result. Like adbapi's, it doesn't follow
            the Synapse logcontext rules.
        """
        return threads.deferToThreadPool(
            self._reactor,
            self.threadpool,
            self._runWithConnection,
            func,
            *args,
            **kwargs,
        )

    def _runWithConnection(
        self, func: Callable[..., Any], *args: Any, **kwargs: Any
    ) -> Any:
        conn = self.connectionFactory(self)
        try:
            result = func(conn, *args, **kwargs)
            conn.commit()
            return result
        except BaseException:
            # Roll back here, rather than leave it to `close`, so that the
            # connection goes back to the pool instead of being closed.
            try:
                conn.rollback()
            except BaseException:
                logger.exception("Rollback failed")
            raise
        finally:
            conn.close()
