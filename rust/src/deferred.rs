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

use std::{
    future::Future,
    sync::{Arc, Mutex, MutexGuard, PoisonError},
};

use pyo3::sync::PyOnceLock;
use pyo3::{
    create_exception, exceptions::PyException, exceptions::PyRuntimeError, import_exception,
    intern, prelude::*, types::PyCFunction,
};
use tokio::sync::oneshot;

use crate::logging::context::{with_logcontext, LoggingContext};
use crate::runtime::RustRuntime;

import_exception!(twisted.internet.defer, CancelledError);

create_exception!(
    synapse.synapse_rust.http_client,
    RustPanicError,
    PyException,
    "A panic which happened in a Rust future"
);

impl RustPanicError {
    fn from_panic(panic_err: &(dyn std::any::Any + Send + 'static)) -> PyErr {
        // Apparently this is how you extract the panic message from a panic
        let panic_message = if let Some(str_slice) = panic_err.downcast_ref::<&str>() {
            str_slice
        } else if let Some(string) = panic_err.downcast_ref::<String>() {
            string
        } else {
            "unknown error"
        };
        Self::new_err(panic_message.to_owned())
    }
}

/// A reference to the `twisted.internet.defer` module.
static DEFER: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

/// Access to the `twisted.internet.defer` module.
fn defer(py: Python<'_>) -> PyResult<&Bound<'_, PyAny>> {
    Ok(DEFER
        .get_or_try_init(py, || py.import("twisted.internet.defer").map(Into::into))?
        .bind(py))
}

/// A reference to the `synapse.logging.context` module.
static LOGGING_CONTEXT_MODULE: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

/// Access to the `synapse.logging.context` module.
fn logging_context_module(py: Python<'_>) -> PyResult<&Bound<'_, PyAny>> {
    Ok(LOGGING_CONTEXT_MODULE
        .get_or_try_init(py, || py.import("synapse.logging.context").map(Into::into))?
        .bind(py))
}

/// Whether `deferred` has fired.
fn called(deferred: &Bound<'_, PyAny>) -> bool {
    deferred
        .getattr(intern!(deferred.py(), "called"))
        .and_then(|called| called.is_truthy())
        .unwrap_or(false)
}

/// Whether `deferred` has fired and isn't paused waiting on a chained deferred.
fn finished(deferred: &Bound<'_, PyAny>) -> bool {
    called(deferred)
        && !deferred
            .getattr(intern!(deferred.py(), "paused"))
            .and_then(|paused| paused.is_truthy())
            .unwrap_or(false)
}

tokio::task_local! {
    /// The Python awaitables started by the current [`create_deferred`] task.
    static PYTHON_AWAITABLES: PythonAwaitables;
}

/// The deferreds of the Python awaitables a [`create_deferred`] task has
/// started, or `None` once its deferred has been cancelled. Only locked on the
/// Twisted reactor thread.
#[derive(Clone)]
struct PythonAwaitables(Arc<Mutex<Option<Vec<Py<PyAny>>>>>);

impl PythonAwaitables {
    fn new() -> Self {
        Self(Arc::new(Mutex::new(Some(Vec::new()))))
    }

    // A poisoned lock still guards a valid list: every entry is a deferred this
    // task started, and cancelling one that has already fired does nothing.
    fn lock(&self) -> MutexGuard<'_, Option<Vec<Py<PyAny>>>> {
        self.0.lock().unwrap_or_else(PoisonError::into_inner)
    }

    fn cancelled(&self) -> bool {
        self.lock().is_none()
    }

    /// Adds `deferred` to the deferreds `cancel` will cancel, unless it has
    /// already finished. Removes any that have finished since they were added.
    fn track(&self, deferred: &Bound<'_, PyAny>) {
        let py = deferred.py();
        if let Some(started) = self.lock().as_mut() {
            started.retain(|d| !finished(d.bind(py)));
            if !finished(deferred) {
                started.push(deferred.clone().unbind());
            }
        }
    }

    /// Mark this task's deferreds as cancelled.
    ///
    /// Cancels any existing in-flight deferreds, and ensures
    /// [`run_python_awaitable`] doesn't start any more deferreds.
    ///
    /// Takes a Deferred `caller`, which is the deferred that wraps the tokio
    /// task and is the one that got cancelled. The cancel is only propagated
    /// into `caller` when all the deferreds that we are waiting on finish.
    /// Things like `runInteraction` that are wrapped in `delay_cancellation` do
    /// not get cancelled immediately and instead wait for the underlying
    /// deferred to finish.
    fn cancel(
        &self,
        caller: &Bound<'_, PyAny>,
        context: Option<&Py<LoggingContext>>,
    ) -> PyResult<()> {
        let py = caller.py();
        let started = self.lock().take().unwrap_or_default();

        caller.call_method0(intern!(py, "pause"))?;

        // Cancel each in its own `with_logcontext`. A deferred from
        // `run_in_background` that fires on cancel resets the logcontext to the
        // sentinel, which the next cancel would otherwise run in.
        for deferred in &started {
            let context = context.map(|ctx| ctx.clone_ref(py));
            if let Err(err) = with_logcontext(py, context, || {
                deferred.bind(py).call_method0(intern!(py, "cancel"))
            }) {
                log::error!(
                    "Failed to cancel a Python awaitable for a cancelled Rust future: {err}"
                );
            }
        }

        // Unpause the caller once all started deferreds have fired.
        let unpause = caller.getattr(intern!(py, "unpause"))?.unbind();
        let unpause_caller = PyCFunction::new_closure(
            py,
            None,
            None,
            move |args, _kwargs| -> PyResult<Py<PyAny>> {
                unpause.call0(args.py())?;
                Ok(args.get_item(0)?.unbind())
            },
        )?;
        with_logcontext(py, context.map(|ctx| ctx.clone_ref(py)), || {
            defer(py)?
                .call_method1(intern!(py, "DeferredList"), (started,))?
                .call_method1(intern!(py, "addBoth"), (unpause_caller,))?;
            Ok(())
        })
    }
}

/// Creates a twisted deferred from the given future, spawning the task on the
/// tokio runtime.
///
/// Does not handle contextvars.
///
/// Cancelling the deferred aborts the task and cancels the awaitables it
/// started with [`run_python_awaitable`], so `fut` must be safe to drop at any
/// `.await`. The deferred fails once those awaitables have fired. A result
/// that arrives after cancellation is dropped.
pub fn create_deferred<'py, F, O>(
    py: Python<'py>,
    runtime: &RustRuntime,
    fut: F,
) -> PyResult<Bound<'py, PyAny>>
where
    F: Future<Output = PyResult<O>> + Send + 'static,
    for<'a> O: IntoPyObject<'a> + Send + 'static,
{
    // Capture the caller's logcontext here (on the reactor thread) and record
    // it in the spawned task. Log records emitted while the future is polled
    // (on the tokio threads) are then attributed to the context that was
    // current when the caller invoked us. See `crate::logging::context`.
    let logcontext = crate::logging::context::LogContextHandle::capture(py);
    let awaitables = PythonAwaitables::new();

    let handle = runtime.tokio_handle()?;
    let task =
        handle.spawn(PYTHON_AWAITABLES.scope(awaitables.clone(), logcontext.clone().scope(fut)));

    let abort = task.abort_handle();
    let deferred = PyCFunction::new_closure(py, None, None, move |args, _kwargs| {
        abort.abort();
        let cancelled = args
            .get_item(0)
            .and_then(|caller| awaitables.cancel(&caller, logcontext.logging_context()));
        // Raising here would stop Twisted failing `caller`.
        if let Err(err) = cancelled {
            log::error!("Failed to cancel a Rust future's Python awaitables: {err}");
        }
    })
    .and_then(|canceller| defer(py)?.call_method1("Deferred", (canceller,)))
    .inspect_err(|_| task.abort())?;
    let unbound_deferred = deferred.clone().unbind();

    // Keep the runtime state (and, through it, the reactor) alive while the
    // task is in flight.
    let runtime = runtime.clone();
    handle.spawn(async move {
        let res = task.await;

        // Once done pass the result to the Twisted reactor thread for handling.
        runtime.dispatch_to_twisted(move |py| {
            // With a canceller set, firing a cancelled deferred raises `AlreadyCalledError`.
            let deferred = unbound_deferred.bind(py);
            if called(deferred) {
                return;
            }

            // Flatten the panic into standard python error
            let res = match res {
                Ok(r) => r,
                Err(join_err) => match join_err.try_into_panic() {
                    Ok(panic_err) => Err(RustPanicError::from_panic(&panic_err)),
                    Err(err) => Err(PyException::new_err(format!("Task cancelled: {err}"))),
                },
            };

            // Send the result to the deferred, via `.callback(..)` or `.errback(..)`
            let fired = match res {
                Ok(obj) => deferred.call_method1(intern!(py, "callback"), (obj,)),
                Err(err) => deferred.call_method1(intern!(py, "errback"), (err,)),
            };

            if let Err(err) = fired {
                // There is nowhere to propagate this to. The closure runs from
                // the dispatch reader's `doRead`, and an exception out of that
                // makes Twisted drop the reader. Log it instead.
                log::error!("Failed to fire a deferred from a Rust future: {err}");
            }
        })
    });

    // Make the deferred follow the Synapse logcontext rules
    make_deferred_yieldable(py, &deferred)
}

/// Runs a Python awaitable to completion on the Twisted reactor and resolves
/// with its result.
///
/// This is the inverse of [`create_deferred`]: where that turns a Rust future
/// into a Twisted `Deferred`, this turns a Python awaitable into a Rust future.
///
/// Despite returning a future, the awaitable is kicked off in the background running in
/// the Twisted reactor and runs to completion regardless of whether the returned Rust
/// future is ever polled; awaiting it only observes the result. Cancelling the deferred
/// of the calling [`create_deferred`] task cancels the awaitable, or stops it starting.
///
/// This covers only that task itself, not a task it spawns: tokio does not carry the
/// task-local into a spawned task, so an awaitable started there is neither cancelled
/// nor waited for.
pub(crate) async fn run_python_awaitable<F>(
    runtime: &RustRuntime,
    make_awaitable: F,
) -> PyResult<Py<PyAny>>
where
    F: for<'py> Fn(Python<'py>) -> PyResult<Bound<'py, PyAny>> + Send + Sync + 'static,
{
    // Resolves when the awaitable completes; carries the resolved value or error.
    let (tx, rx) = oneshot::channel::<PyResult<Py<PyAny>>>();
    // Shared between the success and error callbacks (only one ever fires).
    let sender = Arc::new(Mutex::new(Some(tx)));

    // Capture the logcontext of the calling tokio task (if any). We restore it
    // on the reactor thread before driving the awaitable, so Python code
    // invoked from Rust (e.g. `DatabasePool.runInteraction`) runs in the same
    // logcontext that was current when Python originally called into Rust. Its
    // logging and DB-metrics accounting are then attributed to the right
    // request. If we are not inside a scoped task, this is `None` and the
    // awaitable runs in the sentinel.
    let logcontext = crate::logging::context::LogContextHandle::task_current();
    let awaitables = PYTHON_AWAITABLES.try_get().ok();

    runtime.dispatch_to_twisted(move |py| {
        let started = (|| -> PyResult<()> {
            if awaitables.as_ref().is_some_and(PythonAwaitables::cancelled) {
                return Err(CancelledError::new_err(()));
            }

            // Create some deferred success/error callback functions that we will use to get
            // the result from Python to Rust.
            let success_sender = Arc::clone(&sender);
            let on_success = PyCFunction::new_closure(
                py,
                None,
                None,
                move |args, _kwargs| -> PyResult<Py<PyAny>> {
                    let value = args.get_item(0)?.unbind();
                    if let Some(tx) = success_sender
                        .lock()
                        .map_err(|err| {
                            anyhow::anyhow!("Failed to acquire lock on `success_sender`: {:#}", err)
                        })?
                        .take()
                    {
                        let _ = tx.send(Ok(value));
                    }
                    Ok(args.py().None())
                },
            )?
            .unbind();

            let error_sender = Arc::clone(&sender);
            let on_error = PyCFunction::new_closure(
                py,
                None,
                None,
                move |args, _kwargs| -> PyResult<Py<PyAny>> {
                    let err = failure_to_pyerr(&args.get_item(0)?);
                    if let Some(tx) = error_sender
                        .lock()
                        .map_err(|err| {
                            anyhow::anyhow!("Failed to acquire lock on `error_sender`: {:#}", err)
                        })?
                        .take()
                    {
                        let _ = tx.send(Err(err));
                    }
                    Ok(args.py().None())
                },
            )?
            .unbind();

            // Wrap `make_awaitable` as a Python callable so we can hand it to
            // `run_in_background`, which calls it (in the active logcontext) to produce
            // the awaitable it then drives.
            let awaitable_factory = PyCFunction::new_closure(
                py,
                None,
                None,
                move |args, _kwargs| -> PyResult<Py<PyAny>> {
                    let py = args.py();
                    Ok(make_awaitable(py)?.unbind())
                },
            )?
            .unbind();

            // Drive the awaitable in the captured logcontext. Restored here
            // as we're on the reactor thread (the only thread where the
            // context's `main_thread` check passes).
            let context = match &logcontext {
                Some(handle) => handle.logging_context().map(|ctx| ctx.clone_ref(py)),
                // Called from outside any scoped task: the sentinel.
                None => None,
            };

            // Kick off the awaitable, fire-and-forget, via
            // `run_in_background`. It calls the factory in the current
            // logcontext and follows the logcontext rules from there. In
            // particular, it arranges for the reactor to be back at the
            // sentinel when the awaitable later completes.
            with_logcontext(py, context, || {
                let deferred = run_in_background(py, awaitable_factory.bind(py))?;
                if let Some(awaitables) = &awaitables {
                    awaitables.track(&deferred);
                }
                deferred.call_method1(
                    intern!(py, "addCallbacks"),
                    (on_success.bind(py), on_error.bind(py)),
                )?;
                Ok(())
            })
        })();

        if let Err(err) = started {
            // We failed before the awaitable's callbacks were attached, so
            // nothing else will ever resolve the channel. Do it ourselves.
            if let Some(tx) = sender.lock().ok().and_then(|mut slot| slot.take()) {
                let _ = tx.send(Err(err));
            }
        }
    })?;

    match rx.await {
        Ok(result) => result,
        Err(_) => Err(PyRuntimeError::new_err(
            "run_python_awaitable channel closed before the awaitable completed",
        )),
    }
}

/// Convert a Twisted `Failure` (as passed to an Deferred errback) into a [`PyErr`].
///
/// A Twisted `Failure` carries the original exception instance in its `.value`
/// attribute, which we re-raise so callers see the real error. If the `Failure` is
/// mangled, we fallback to raising a generic [`PyRuntimeError`] explaining what we saw
/// instead.
fn failure_to_pyerr(failure: &Bound<'_, PyAny>) -> PyErr {
    match failure.getattr(intern!(failure.py(), "value")) {
        Ok(value) => PyErr::from_value(value),
        Err(_) => PyRuntimeError::new_err(format!(
            "Expected Python object passed here to be a Twisted `Failure` with a `value` attribute \
            but saw something else: {}",
            failure
                .str()
                .map(|s| s.to_string_lossy().into_owned())
                .unwrap_or_else(|_| "<failed to stringify Python object>".to_owned()),
        )),
    }
}

/// A reference to `synapse.logging.context.run_in_background`.
static RUN_IN_BACKGROUND: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

/// Call `synapse.logging.context.run_in_background(f)`, which calls `f` in the
/// current logcontext and drives the awaitable it returns to completion,
/// following the logcontext rules. Returns the resulting `Deferred`.
fn run_in_background<'py>(py: Python<'py>, f: &Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
    let run_in_background = RUN_IN_BACKGROUND.get_or_try_init(py, || {
        logging_context_module(py)?
            .getattr("run_in_background")
            .map(Into::into)
    })?;

    run_in_background
        .call1(py, (f,))?
        .extract(py)
        .map_err(Into::into)
}

/// A reference to `synapse.logging.context.make_deferred_yieldable`.
static MAKE_DEFERRED_YIELDABLE: PyOnceLock<Py<PyAny>> = PyOnceLock::new();

/// Given a deferred, make it follow the Synapse logcontext rules
fn make_deferred_yieldable<'py>(
    py: Python<'py>,
    deferred: &Bound<'py, PyAny>,
) -> PyResult<Bound<'py, PyAny>> {
    let make_deferred_yieldable = MAKE_DEFERRED_YIELDABLE.get_or_try_init(py, || {
        logging_context_module(py)?
            .getattr("make_deferred_yieldable")
            .map(Into::into)
    })?;

    make_deferred_yieldable
        .call1(py, (deferred,))?
        .extract(py)
        .map_err(Into::into)
}

/// Called when registering modules with python.
pub fn register_module(py: Python<'_>, _m: &Bound<'_, PyModule>) -> PyResult<()> {
    // Make sure we fail early if we can't load some modules
    defer(py)?;
    // We can't check this here because of circular import issues
    // logging_context_module(py)?;

    Ok(())
}

#[cfg(test)]
mod tests {
    use std::ffi::CStr;

    use pyo3::types::PyDict;

    use super::*;
    use crate::logging::context::{current_context, set_current_context, testing::test_context};

    /// Every started deferred is cancelled in the task's logcontext, even
    /// though cancelling one resets the logcontext to the sentinel, as a
    /// deferred from `run_in_background` does.
    #[test]
    fn cancel_runs_each_cancel_in_the_task_logcontext() {
        Python::initialize();
        Python::attach(|py| {
            // Context to be used within the deferred tasks
            let task = test_context(py, "task");
            let awaitables = PythonAwaitables::new();
            let cancelled_in = Arc::new(Mutex::new(Vec::new()));

            // Setup the deferred tasks that intentionally reset the logcontext to sentinel
            for _ in 0..2 {
                let cancelled_in = Arc::clone(&cancelled_in);
                let canceller = PyCFunction::new_closure(py, None, None, move |args, _kwargs| {
                    cancelled_in
                        .lock()
                        .unwrap()
                        .push(current_context(args.py()));
                })
                .unwrap();
                let reset_to_sentinel = PyCFunction::new_closure(
                    py,
                    None,
                    None,
                    |args, _kwargs| -> PyResult<Py<PyAny>> {
                        set_current_context(args.py(), None)?;
                        Ok(args.py().None())
                    },
                )
                .unwrap();
                let deferred = defer(py)
                    .unwrap()
                    .call_method1("Deferred", (canceller,))
                    .unwrap();
                deferred
                    .call_method1("addBoth", (reset_to_sentinel,))
                    .unwrap();
                awaitables.track(&deferred);
            }

            // Context for the outer test case
            let outer = test_context(py, "outer");
            set_current_context(py, Some(outer.clone_ref(py))).unwrap();

            // Create a deferred which we will cancel
            let caller = defer(py).unwrap().call_method0("Deferred").unwrap();
            awaitables.cancel(&caller, Some(&task)).unwrap();

            // Verify the cancelled tasks were called with the correct logcontext
            let cancelled_in = cancelled_in.lock().unwrap();
            assert_eq!(cancelled_in.len(), 2);
            for context in cancelled_in.iter() {
                assert!(
                    context.as_ref().is_some_and(|ctx| ctx.is(&task)),
                    "cancelled outside the task's logcontext"
                );
            }

            // Verify the outer test case logcontext is as expected
            assert!(
                current_context(py).is_some_and(|ctx| ctx.is(&outer)),
                "the logcontext was not restored"
            );

            // Reset to the sentinel so we don't leak into another test that
            // reuses this OS thread from the test harness's pool.
            set_current_context(py, None).unwrap();
        });
    }

    /// `track` keeps a deferred that fired after it was tracked but is paused
    /// waiting on a chained deferred, so `cancel` still reaches the chained one.
    #[test]
    fn track_keeps_a_deferred_paused_on_a_chained_one() {
        Python::initialize();
        Python::attach(|py| {
            let globals = PyDict::new(py);
            let run = |code: &CStr| py.run(code, Some(&globals), None).unwrap();
            let get = |name: &str| globals.get_item(name).unwrap().unwrap();

            run(c"
from twisted.internet import defer

# A deferred that `started` will wait on. Its canceller records the cancel.
cancelled = []
inner = defer.Deferred(cancelled.append)

# The deferred of a Python awaitable the task has started.
started = defer.Deferred()

# The deferred wrapping the task, which `cancel` takes as `caller`.
caller = defer.Deferred()
");
            let awaitables = PythonAwaitables::new();

            // Tracked while `started` hasn't fired.
            awaitables.track(&get("started"));

            // `started` fires, and its callback returns `inner`, so `started`
            // pauses until `inner` fires: called, but not finished.
            run(c"
started.callback(None)
started.addCallback(lambda _: inner)
# Swallow the CancelledError that `inner` passes on when cancelled.
started.addErrback(lambda _: None)
");

            // Tracking another deferred drops those that have finished.
            // `started` is called but paused, so it stays.
            let fired = defer(py).unwrap().call_method1("succeed", (py.None(),));
            awaitables.track(&fired.unwrap());

            // `cancel` cancels each tracked deferred. Cancelling the paused
            // `started` cancels `inner`, the deferred it waits on.
            awaitables.cancel(&get("caller"), None).unwrap();
            assert_eq!(get("cancelled").len().unwrap(), 1);
        });
    }
}
