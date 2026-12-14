/*
 * This file is licensed under the Affero General Public License (AGPL) version 3.
 *
 * Copyright (C) 2026 Element Creations Ltd
 *
 * This program is free software: you can redistribute it and/or modify
 * it under the terms of the GNU Affero General Public License as
 * published by the Free Software Foundation, either version 3 of the
 * License, or (at your option) any later version.
 *
 * See the GNU Affero General Public License for more details:
 * <https://www.gnu.org/licenses/agpl-3.0.html>.
 *
 */

//! Extension traits for driving [`tokio_postgres`] futures to completion from
//! synchronous, GIL-holding Python code.
//!
//! [`BlockingPostgres`] releases the GIL (`py.detach`) while blocking on the
//! shared tokio runtime, so other Python threads can make progress (and so the
//! runtime's own connection task can run) while we wait. The [`Ungil`] bounds
//! are what let us hand the future across the `detach` boundary.

use std::{future::Future, pin::pin};

use futures::FutureExt;
use pyo3::{marker::Ungil, PyResult, Python};
use tokio::runtime::Handle;

use crate::database::postgres::errors::pg_err_to_py;

/// Block on a future on a given runtime, releasing the GIL while we wait.
///
/// Note that this drives the future on *this* thread, not on the runtime's
/// worker threads. See [`tokio::runtime::Handle::block_on`] for details.
pub trait BlockingPostgres
where
    Self: Future + Sized + Send + Ungil,
    Self::Output: Ungil + Send,
{
    /// Drive `self` to completion on the given runtime, returning its output.
    /// Releases the GIL for the duration so the wait doesn't block other Python
    /// threads.
    ///
    /// `handle` is expected to be the server's shared runtime (see
    /// [`crate::runtime`]). It is passed in explicitly rather than taken
    /// from the thread-local context via [`Handle::current`], so callers work
    /// from any Python thread with no need to have *entered* the runtime first.
    /// The blocking wait runs on the calling (Python) thread, never on a
    /// runtime worker, so it cannot starve the worker threads that complete the
    /// future.
    fn block_on(self, py: Python<'_>, handle: &Handle) -> Self::Output {
        // Check if this future is already ready, and if so return immediately
        // without needlessly releasing and reacquiring the GIL.
        //
        // This is basically the same as `FutureExt::now_or_never`, except we a)
        // keep the pinned future to poll again below, and b) enter the runtime
        // in case the future needs it.
        let mut pin_self = pin!(self);
        {
            let _guard = handle.enter();
            let noop_waker = std::task::Waker::noop();
            let mut cx = std::task::Context::from_waker(noop_waker);
            match pin_self.poll_unpin(&mut cx) {
                std::task::Poll::Ready(val) => return val,
                std::task::Poll::Pending => (),
            }
        }

        // Note: this will drive the future to completion on *this* thread, not
        // on the runtime's worker threads. See `Handle::block_on` for details.
        py.detach(|| handle.block_on(pin_self))
    }
}

/// Same as [`BlockingPostgres`], but for futures that yield a
/// [`tokio_postgres::Error`], mapping any error into a Python exception.
pub trait BlockingPostgresResult<T>
where
    Self: Future<Output = Result<T, tokio_postgres::Error>> + Sized + Send + Ungil,
    Self::Output: Ungil + Send,
{
    /// Block on `self` on the given runtime and convert a Postgres error into
    /// a `PyErr`.
    fn block_on_pg_result(self, py: Python<'_>, handle: &Handle) -> PyResult<T> {
        self.block_on(py, handle).map_err(pg_err_to_py)
    }
}

// Blanket impls: every suitable future automatically gets `block_on` /
// `block_on_pg_result`, so callers can write `fut.block_on(py, handle)`
// directly.
impl<F> BlockingPostgres for F
where
    F: Future + Sized + Send + Ungil,
    F::Output: Ungil + Send,
{
}
impl<F, T> BlockingPostgresResult<T> for F
where
    F: Future<Output = Result<T, tokio_postgres::Error>> + Sized + Send + Ungil,
    F::Output: Ungil + Send,
{
}

#[cfg(test)]
mod tests {
    //! These tests don't touch Postgres: the future helpers are generic, so we
    //! exercise them with plain async blocks.

    use tokio::runtime::Runtime;

    use super::*;

    /// A throwaway runtime standing in for the shared one. The helpers take
    /// the runtime to block on explicitly, so each test just passes this
    /// runtime's handle.
    fn test_runtime() -> Runtime {
        tokio::runtime::Builder::new_multi_thread()
            .worker_threads(1)
            .enable_all()
            .build()
            .unwrap()
    }

    #[test]
    fn block_on_runs_future_and_returns_output() {
        Python::initialize();
        let rt = test_runtime();
        Python::attach(|py| {
            assert_eq!(async { 1 + 2 }.block_on(py, rt.handle()), 3);
        });
    }

    #[test]
    fn block_on_handles_ready_future() {
        Python::initialize();
        let rt = test_runtime();
        Python::attach(|py| {
            // A future that returns ready on the first poll.
            let fut = std::future::ready(9);
            assert_eq!(fut.block_on(py, rt.handle()), 9);
        });
    }

    #[test]
    fn block_on_handles_not_ready_future() {
        Python::initialize();
        let rt = test_runtime();
        Python::attach(|py| {
            // A future that requires polling multiple times to complete.
            let fut = async {
                tokio::task::yield_now().await;
                9
            };
            assert_eq!(fut.block_on(py, rt.handle()), 9);
        });
    }

    #[test]
    fn block_on_pg_result_maps_ok_through() {
        Python::initialize();
        let rt = test_runtime();
        Python::attach(|py| {
            let ok = async { Ok::<i32, tokio_postgres::Error>(5) };
            assert_eq!(ok.block_on_pg_result(py, rt.handle()).unwrap(), 5);
            // The error path (mapping a `tokio_postgres::Error` to a `PyErr`)
            // isn't covered here, because that error type can't be constructed
            // by hand. Exercising it needs a live server.
        });
    }
}
