#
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

import socket
import threading
import time
from typing import Any, Callable
from unittest.mock import patch

from twisted.internet import defer
from twisted.internet.testing import MemoryReactor

from synapse.logging.context import (
    LoggingContext,
    PreserveLoggingContext,
    current_context,
    make_deferred_yieldable,
    run_in_background,
)
from synapse.server import HomeServer
from synapse.synapse_rust.http_client import HttpClient
from synapse.util.async_helpers import delay_cancellation
from synapse.util.clock import Clock

from tests.synapse_rust.test_http_client import StubRequestHandler, StubServer
from tests.unittest import HomeserverTestCase, logcontext_clean

# Reached only when a test fails; long enough for a loaded CI runner.
_TIMEOUT = 10


class _StallingHandler(StubRequestHandler):
    server: "_Server"

    def do_GET(self) -> None:
        if self.path != "/stall":
            return super().do_GET()
        self.server.calls += 1
        # The request has no body, so this returns only once the client
        # closes the connection.
        self.connection.settimeout(_TIMEOUT)
        if self.connection.recv(1, socket.MSG_PEEK) == b"":
            self.server.client_gone.set()


class _Server(StubServer):
    """`/stall` never answers; any other path answers at once."""

    def __init__(self) -> None:
        self.client_gone = threading.Event()
        super().__init__(_StallingHandler)


class DeferredCancellationTestCase(HomeserverTestCase):
    def prepare(self, reactor: MemoryReactor, clock: Clock, hs: HomeServer) -> None:
        self.client = HttpClient(runtime=hs.get_rust_runtime(), user_agent="test")
        self.server = _Server()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def _wait_until(self, condition: Callable[[], object]) -> None:
        """Let the tokio threads run, without the reactor, until `condition` holds."""
        deadline = time.monotonic() + _TIMEOUT
        while not condition():
            self.assertLess(time.monotonic(), deadline, "timed out")
            time.sleep(0.001)

    @logcontext_clean
    def test_cancel_aborts_the_request(self) -> None:
        """Cancelling during the request fails the caller at once, in its own
        logcontext, and closes the connection."""
        contexts = []

        async def request() -> None:
            try:
                await self.client.get(
                    url=self.server.endpoint + "stall", response_limit=1024
                )
            except defer.CancelledError:
                contexts.append(str(current_context()))
                raise

        with LoggingContext(name="caller", server_name="test"):
            d = run_in_background(request)
            with PreserveLoggingContext():
                self._wait_until(lambda: self.server.calls == 1)
                d.cancel()
            self.assertEqual(str(current_context()), "caller")

        self.assertEqual(contexts, ["caller"])
        self.failureResultOf(d, defer.CancelledError)
        self.assertTrue(self.server.client_gone.wait(_TIMEOUT))

    def test_late_result_is_dropped(self) -> None:
        """A result already on its way to the reactor when the caller cancels
        is dropped without an error."""
        d = self.client.get(url=self.server.endpoint, response_limit=1024)
        # Wait until the task has queued its result for the reactor, which
        # hasn't run it yet.
        self._wait_until(self.reactor._poll_readers)
        d.cancel()

        with self.assertNoLogs("synapse", level="ERROR"):
            self.reactor.advance(0)
        self.failureResultOf(d, defer.CancelledError)

    def _stall_run_interaction(self) -> tuple[list[str], list[str]]:
        """Make `runInteraction` on the main DB pool wait until cancelled.

        Returns the descriptions it was called with, and the logcontexts it
        was cancelled in."""
        started: list[str] = []
        cancelled_in: list[str] = []

        async def run_interaction(desc: str, *args: Any, **kwargs: Any) -> None:
            started.append(desc)
            await make_deferred_yieldable(
                defer.Deferred(lambda _: cancelled_in.append(str(current_context())))
            )

        self._patch_run_interaction(run_interaction)
        return started, cancelled_in

    def _patch_run_interaction(self, run_interaction: Callable[..., object]) -> None:
        db_pool = self.hs.get_datastores().main.db_pool
        patcher = patch.object(db_pool, "runInteraction", run_interaction)
        patcher.start()
        self.addCleanup(patcher.stop)

    @logcontext_clean
    def test_cancel_cancels_python_awaitable(self) -> None:
        """Cancelling cancels the Python awaitable the task is waiting on, at
        once and in the caller's logcontext."""
        started, cancelled_in = self._stall_run_interaction()
        versions = self.hs.get_rust_handlers().versions

        with LoggingContext(name="caller", server_name="test"):
            d = run_in_background(versions.get_versions, "@user:test")
            with PreserveLoggingContext():
                self._wait_until(self.reactor._poll_readers)
                self.reactor.advance(0)
                self.assertEqual(len(started), 1)
                d.cancel()
            self.assertEqual(str(current_context()), "caller")

        self.assertEqual(cancelled_in, ["caller"])
        self.failureResultOf(d, defer.CancelledError)

    @logcontext_clean
    def test_cancel_stops_python_awaitable_starting(self) -> None:
        """A Python awaitable not yet started when the caller cancels never
        starts."""
        started, _ = self._stall_run_interaction()
        versions = self.hs.get_rust_handlers().versions

        with LoggingContext(name="caller", server_name="test"):
            d = run_in_background(versions.get_versions, "@user:test")
            with PreserveLoggingContext():
                # Wait until the task has queued the awaitable for the reactor,
                # which hasn't run it yet.
                self._wait_until(self.reactor._poll_readers)
                d.cancel()
                with self.assertNoLogs("synapse", level="ERROR"):
                    self.reactor.advance(0)

        self.assertEqual(started, [])
        self.failureResultOf(d, defer.CancelledError)

    @logcontext_clean
    def test_cancel_waits_for_python_awaitable(self) -> None:
        """The caller fails only once a Python awaitable that delays its
        cancellation, as `runInteraction` does, has finished: the awaitable
        resumes in the caller's logcontext, so the caller must not finish it first."""
        release: "defer.Deferred[None]" = defer.Deferred()

        async def transaction() -> None:
            await make_deferred_yieldable(release)

        async def run_interaction(desc: str, *args: Any, **kwargs: Any) -> None:
            await delay_cancellation(transaction())

        self._patch_run_interaction(run_interaction)
        versions = self.hs.get_rust_handlers().versions

        with LoggingContext(name="caller", server_name="test"):
            d = run_in_background(versions.get_versions, "@user:test")
            with PreserveLoggingContext():
                self._wait_until(self.reactor._poll_readers)
                self.reactor.advance(0)
                d.cancel()
                self.assertNoResult(d)
                release.callback(None)

        self.failureResultOf(d, defer.CancelledError)

    @logcontext_clean
    def test_cancel_cancels_a_paused_python_awaitable(self) -> None:
        """A Python awaitable that has fired but is waiting on a chained
        deferred is cancelled through to that deferred."""
        cancelled: list[bool] = []
        inner: "defer.Deferred[None]" = defer.Deferred(lambda _: cancelled.append(True))
        paused: "defer.Deferred[None]" = defer.succeed(None)
        paused.addCallback(lambda _: inner)
        self._patch_run_interaction(lambda *args, **kwargs: paused)
        versions = self.hs.get_rust_handlers().versions

        with LoggingContext(name="caller", server_name="test"):
            d = run_in_background(versions.get_versions, "@user:test")
            with PreserveLoggingContext():
                self._wait_until(self.reactor._poll_readers)
                self.reactor.advance(0)
                d.cancel()

        self.assertEqual(cancelled, [True])
        self.failureResultOf(d, defer.CancelledError)

    @logcontext_clean
    def test_cancel_survives_a_raising_canceller(self) -> None:
        """A Python awaitable whose canceller raises is logged, and the caller
        still fails once the awaitable has fired."""

        def raise_error(_: "defer.Deferred[None]") -> None:
            raise RuntimeError("canceller failed")

        stalled: "defer.Deferred[None]" = defer.Deferred(raise_error)
        self._patch_run_interaction(lambda *args, **kwargs: stalled)
        versions = self.hs.get_rust_handlers().versions

        with LoggingContext(name="caller", server_name="test"):
            d = run_in_background(versions.get_versions, "@user:test")
            with PreserveLoggingContext():
                self._wait_until(self.reactor._poll_readers)
                self.reactor.advance(0)
                with self.assertLogs("synapse", level="ERROR"):
                    d.cancel()
                self.assertNoResult(d)
                stalled.callback(None)

        self.failureResultOf(d, defer.CancelledError)
