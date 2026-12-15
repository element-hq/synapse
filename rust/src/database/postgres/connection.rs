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

//! The Python-facing [`Connection`] / [`Cursor`] pair for the Postgres backend.
//!
//! These cover the parts of PEP-249 (DBAPI2) that
//! `DatabasePool.new_transaction` uses. It opens a cursor, runs the interaction
//! function on it, then commits or rolls back on the connection. Every call
//! blocks on the shared tokio runtime (see [`super::helpers`]).
//!
//! ## Statements
//!
//! A statement goes to the server with
//! [`tokio_postgres::Client::query_typed_raw`], which parses, binds and
//! executes it in one round trip. Each parameter picks its own type (see
//! [`super::value`]).
//!
//! `execute` waits for the statement's first row, or the end of its result
//! set. So a statement that fails before its first row, such as an `INSERT`
//! that violates a constraint, raises from `execute`.
//!
//! `executescript` sends a script of several statements with
//! [`tokio_postgres::Client::batch_execute`] instead. It takes no parameters.
//!
//! `executemany` sends the statement once per parameter set with
//! [`tokio_postgres::Client::execute_typed`]. Inside a transaction it sends
//! up to [`PIPELINE_DEPTH`] of them before waiting for a reply.
//!
//! ## Transactions
//!
//! Like psycopg2, a connection is transactional by default: the first statement
//! issues a `BEGIN`, unless the connection is in autocommit mode.
//!
//! The connection tracks when a statement, or reading its result set, fails
//! inside a transaction. It then raises on every further `execute` until
//! `rollback` (or `commit`) ends the transaction.
//!
//! If `COMMIT` or `ROLLBACK` fails with a server error, such as a serialization
//! failure, Postgres has ended the transaction and the connection stays usable.
//! After any other failure the session state is unknown, so the connection
//! closes its client.
//!
//! ## Pooling
//!
//! A [`Connection`] wraps a client checked out of a [`super::pool::Pool`], and
//! hands it back when closed or dropped, unless a transaction is open.
//!
//! ## One cursor at a time
//!
//! We only support having one active cursor per connection at a time, and only
//! one should be used per transaction.
//!
//! When [`Cursor::execute`] is called, it will drop any existing results for
//! any previous statement on the connection (whether or not on the same
//! cursor). If Postgres reports any errors while dropping the previous result
//! set, those errors are raised immediately (so that they are not lost). This
//! does mean that errors from previous statements can surface during the
//! execution of a new statement. (Generally this is not an issue as Synapse
//! will read the result set before executing a new statement).

use std::{
    future::Future,
    sync::{Arc, Mutex, MutexGuard, TryLockError},
};

use futures::{
    future::{self, BoxFuture},
    stream, FutureExt, StreamExt, TryStreamExt,
};
use pyo3::{
    prelude::*,
    types::{PyNone, PyTuple},
};
use tokio::runtime::Handle;
use tokio_postgres::{
    error::Severity,
    types::{ToSql, Type},
    Client, Row,
};

use crate::database::postgres::{
    cursor_state::{CursorQueryState, PgRowStream},
    errors::{pg_err_to_py, InterfaceError},
    helpers::BlockingPostgres,
    pool::PooledClient,
    value::{pg_row_to_py, PgValue},
};

/// How many statements `executemany` sends inside a transaction before waiting
/// for the first reply.
///
/// 100 is an arbitrary choice, large enough to mitigate the overhead of
/// round-trip latency.
const PIPELINE_DEPTH: usize = 100;

/// The state of a Postgres transaction for a connection.
#[derive(Debug, Clone, Copy, PartialEq)]
enum TransactionState {
    /// No transaction has been started.
    Idle,
    /// A transaction has been started and hasn't been aborted.
    Open,
    /// The transaction has been marked as aborted due to an error.
    Aborted,
}

/// A single Postgres connection exposed to Python. Cursors hold a clone.
#[pyclass(frozen, skip_from_py_object)]
#[derive(Clone)]
pub struct Connection {
    inner: Arc<Mutex<ConnInner>>,
    /// The runtime that drives every call on this connection and its cursors.
    handle: Handle,
}

/// The mutable state of a [`Connection`], behind its mutex.
struct ConnInner {
    /// `None` once the connection has been closed, either by `close` or after
    /// a failure that leaves the session state unknown.
    client: Option<PooledClient>,
    /// The current state of the transaction.
    txn_state: TransactionState,
    /// If false, runs statements outside of transactions.
    autocommit: bool,
    /// The result set of the most recent statement.
    state: CursorQueryState,
    /// The id of the cursor whose statement produced `state`, if any.
    owner: Option<u64>,
    /// The id the next cursor gets.
    next_cursor_id: u64,
}

impl ConnInner {
    fn new(client: Option<PooledClient>) -> Self {
        Self {
            client,
            txn_state: TransactionState::Idle,
            autocommit: false,
            state: CursorQueryState::default(),
            owner: None,
            next_cursor_id: 0,
        }
    }

    /// The live client, or an error if the connection has been closed.
    fn client(&self) -> PyResult<&Client> {
        self.client
            .as_deref()
            .ok_or_else(|| InterfaceError::new_err("connection already closed"))
    }

    /// Give up the client, and forget the transaction and the result set.
    ///
    /// With `reuse`, the client goes back to the pool. Otherwise it is closed,
    /// and the server rolls back any transaction. An unread result set is
    /// dropped, and the client reads and discards the rest of it.
    fn close(&mut self, reuse: bool) {
        let client = self.client.take();

        // Drop the result set before the client goes back. Until its row
        // stream is dropped, the client waits for it to be read, and the next
        // holder's statements would wait behind it.
        self.txn_state = TransactionState::Idle;
        self.state = CursorQueryState::default();
        self.owner = None;

        if let Some(client) = client {
            if !reuse {
                // Detach it from the pool, so the pool can open a replacement.
                drop(PooledClient::take(client));
            }
        }
    }

    /// Close, handing the client back unless a transaction is open or aborted.
    fn release(&mut self) {
        self.close(self.txn_state == TransactionState::Idle);
    }

    /// Run `f` on the result set, setting `aborted` if `f` fails while a row
    /// stream is active.
    ///
    /// `cursor_state` drops an active stream on any error. Either the
    /// statement failed on the server, or its remaining rows went unread along
    /// with any error among them. In both cases the transaction isn't safe to
    /// commit.
    async fn on_state<'a, R, Fut>(
        &'a mut self,
        f: impl FnOnce(&'a mut CursorQueryState) -> Fut,
    ) -> PyResult<R>
    where
        Fut: Future<Output = PyResult<R>>,
    {
        let was_active = matches!(self.state, CursorQueryState::Active { .. });
        let result = f(&mut self.state).await;
        if result.is_err() && was_active && self.txn_state == TransactionState::Open {
            self.txn_state = TransactionState::Aborted;
        }
        result
    }

    /// Convert an error from preparing or starting a statement, setting
    /// `aborted` if the server reported it. A client-side error, such as a
    /// parameter that fails to encode, happens before anything is sent, so it
    /// leaves the transaction intact.
    fn statement_err(&mut self, err: tokio_postgres::Error) -> PyErr {
        if err.as_db_error().is_some() && self.txn_state == TransactionState::Open {
            self.txn_state = TransactionState::Aborted;
        }
        pg_err_to_py(err)
    }
}

impl Drop for ConnInner {
    /// Hand the client back once the connection and all its cursors are gone.
    fn drop(&mut self) {
        self.release();
    }
}

impl Connection {
    /// Wrap a client checked out of a pool, whose connection task runs on
    /// `handle`'s runtime.
    pub fn new(client: PooledClient, handle: Handle) -> Self {
        Self {
            inner: Arc::new(Mutex::new(ConnInner::new(Some(client)))),
            handle,
        }
    }

    /// Lock the connection's state.
    ///
    /// Synapse hands a connection to one thread at a time, so contention is a
    /// caller bug, and we error at once. After a panic poisoned the
    /// mutex, the session state is unknown, so we close the connection and
    /// clear the poison. Later calls then get "connection already closed".
    fn lock(&self) -> PyResult<MutexGuard<'_, ConnInner>> {
        match self.inner.try_lock() {
            Ok(guard) => Ok(guard),
            Err(TryLockError::Poisoned(poisoned)) => {
                poisoned.into_inner().close(false);
                self.inner.clear_poison();
                Err(InterfaceError::new_err("connection mutex poisoned"))
            }
            Err(TryLockError::WouldBlock) => Err(InterfaceError::new_err(
                "connection is being used in another thread and cannot be used concurrently",
            )),
        }
    }

    /// End the current transaction. See [`ConnInner::end_txn`].
    fn end_txn(&self, py: Python<'_>, commit: bool) -> PyResult<()> {
        let mut inner = self.lock()?;
        inner.end_txn(commit).block_on(py, &self.handle)
    }
}

impl ConnInner {
    /// Get ready to run a statement: end the previous result set, and open a
    /// transaction unless in autocommit mode.
    async fn begin_statement(&mut self) -> PyResult<()> {
        // Clear any current owning cursor as we invalidate the result set.
        self.owner = None;

        // Drain the previous result set. This may raise an exception if the
        // previous query failed and the caller dropped the result set without
        // reading it.
        self.on_state(|state| state.close()).await?;

        // If the transaction is aborted, no further statements will
        // successfully execute until the transaction is rolled back.
        if TransactionState::Aborted == self.txn_state {
            return Err(InterfaceError::new_err("the transaction was aborted"));
        }

        // Start a transaction if necessary.
        if !self.autocommit && self.txn_state == TransactionState::Idle {
            self.client()?
                .batch_execute("BEGIN")
                .await
                .map_err(pg_err_to_py)?;
            self.txn_state = TransactionState::Open;
        }

        Ok(())
    }

    /// Run `query` for cursor `id`, which then owns the result set.
    async fn execute(&mut self, id: u64, query: &str, params: Vec<PgValue>) -> PyResult<()> {
        self.begin_statement().await?;

        let params = params.into_iter().map(|param| {
            let ty = param.pg_type();
            (param, ty)
        });
        let stream = self
            .client()?
            .query_typed_raw(query, params)
            .await
            .map_err(|err| self.statement_err(err))?;

        // Wait for the first row, or the end of the result set, so that an
        // error before it raises from `execute`.
        let mut stream: PgRowStream = Box::pin(stream.peekable());
        if let Some(Err(err)) = stream.as_mut().next_if(Result::is_err).await {
            return Err(self.statement_err(err));
        }

        // `query_typed_raw` doesn't return the result set's columns, so take
        // their names from the first row. A result set with no rows has no
        // names.
        let description = match stream.as_mut().peek().await {
            Some(Ok(row)) => row.columns().iter().map(|c| c.name().to_string()).collect(),
            _ => Vec::new(),
        };

        self.state.on_query_start(stream, description)?;

        // The result set is ready to be read by this cursor.
        self.owner = Some(id);

        Ok(())
    }

    /// Run `query` once per parameter set for cursor `id`, which then owns
    /// the total row count. See [`Cursor::executemany`].
    async fn executemany(
        &mut self,
        id: u64,
        query: &str,
        params_seq: Vec<Vec<PgValue>>,
    ) -> PyResult<()> {
        self.begin_statement().await?;

        let params_seq: Vec<Vec<(&(dyn ToSql + Sync), Type)>> = params_seq
            .iter()
            .map(|params| {
                params
                    .iter()
                    .map(|param| (param as &(dyn ToSql + Sync), param.pg_type()))
                    .collect()
            })
            .collect();

        // Each statement is sent when it is first polled, so `buffered` keeps
        // up to `depth` of them in flight without waiting for their replies.
        // In autocommit mode each statement commits by itself, so they run one
        // at a time and stop at the first failure, as in psycopg2.
        let depth = if self.autocommit { 1 } else { PIPELINE_DEPTH };
        let client = self.client()?;
        let result = stream::iter(&params_seq)
            .map(|params| client.execute_typed(query, params))
            .buffered(depth)
            .try_fold(0, |total, rows| future::ready(Ok(total + rows)))
            // Boxing works around rustc failing to prove the stream `Send`
            // (rust-lang/rust#100013).
            .boxed()
            .await;

        // `buffered` yields the results in order, so the error is the first
        // failing statement's.
        let total = result.map_err(|err| {
            // Statements after the failed one may have been sent and run, so
            // the transaction can't be committed, even after a client-side
            // error.
            if self.txn_state == TransactionState::Open {
                self.txn_state = TransactionState::Aborted;
            }
            pg_err_to_py(err)
        })?;

        self.state.on_command_complete(Some(total))?;
        self.owner = Some(id);

        Ok(())
    }

    /// Run a script of `;`-separated statements. See [`Cursor::executescript`].
    async fn executescript(&mut self, id: u64, script: &str) -> PyResult<()> {
        self.begin_statement().await?;

        let result = self.client()?.batch_execute(script).await;
        result.map_err(|err| self.statement_err(err))?;

        // `batch_execute` doesn't report the rows affected.
        self.state.on_command_complete(None)?;
        self.owner = Some(id);

        Ok(())
    }

    /// End the current transaction, if one is open.
    ///
    /// A `commit` of an aborted transaction, or one whose final drain fails,
    /// rolls back and raises instead.
    async fn end_txn(&mut self, commit: bool) -> PyResult<()> {
        // Clear any current owning cursor as we invalidate the result set.
        self.owner = None;

        // Always close the cursor, regardless of transaction state.
        let drained = self.state.close().await;

        // If there is no active transaction, we can return early.
        if self.txn_state == TransactionState::Idle {
            // Report any errors from closing the cursor if we're committing.
            // This ensures the caller sees any pending errors rather than
            // thinking the queries succeeded.
            if commit {
                drained?;
            }

            // This will raise an error if the connection was already closed.
            self.client()?;

            return Ok(());
        }

        // Determine the appropriate statement to execute (`COMMIT` or
        // `ROLLBACK`), and what error to report if any.
        let stmt;
        let our_err;
        if !commit {
            // The caller explicitly requested to rollback, so we don't treat it
            // as an error.
            stmt = "ROLLBACK";
            our_err = None;
        } else if let Err(drain_err) = drained {
            // The cursor failed to drain, so we must rollback the transaction
            // and report the error.
            stmt = "ROLLBACK";
            our_err = Some(drain_err);
        } else if self.txn_state == TransactionState::Aborted {
            // The transaction is already aborted, so we can't commit it. The
            // actual error reason should have been previously reported to the
            // caller.
            stmt = "ROLLBACK";
            our_err = Some(InterfaceError::new_err("the transaction was aborted"));
        } else {
            // There are no errors and the transaction is active, so we can
            // commit it.
            stmt = "COMMIT";
            our_err = None;
        }

        // Use `batch_execute` to run the statement. It uses fewer round trips
        // than `execute`, and immediately returns any errors without requiring
        // reading the result stream.
        let result = self.client()?.batch_execute(stmt).await;

        match result {
            Ok(()) => {
                self.txn_state = TransactionState::Idle;
                our_err.map_or(Ok(()), Err)
            }
            Err(err) => {
                // A server error, such as a serialization failure or a
                // deferred constraint violation, ends the transaction and
                // leaves the session idle. A fatal one closes the session.
                let session_ok = err
                    .as_db_error()
                    .is_some_and(|e| e.parsed_severity() == Some(Severity::Error));
                if session_ok {
                    self.txn_state = TransactionState::Idle;
                } else {
                    // Close the connection as the connection is in an unknown
                    // state.
                    self.close(false);
                }
                // Report the error that turned this into a `ROLLBACK`. A
                // failed drain, for example from a closed socket, is often why
                // the `ROLLBACK` failed too.
                Err(our_err.unwrap_or_else(|| pg_err_to_py(err)))
            }
        }
    }
}

#[pymethods]
impl Connection {
    /// Open a new cursor over this connection. No I/O happens here.
    fn cursor(&self) -> PyResult<Cursor> {
        let mut inner = self.lock()?;
        let id = inner.next_cursor_id;
        inner.next_cursor_id += 1;
        Ok(Cursor {
            connection: self.clone(),
            id,
        })
    }

    /// Commit the current transaction, if one is open. A no-op otherwise.
    fn commit(&self, py: Python<'_>) -> PyResult<()> {
        self.end_txn(py, true)
    }

    /// Roll back the current transaction, if one is open. A no-op otherwise.
    fn rollback(&self, py: Python<'_>) -> PyResult<()> {
        self.end_txn(py, false)
    }

    /// Close the connection, handing it back to the pool. Inside a transaction
    /// the pool's connection is closed instead, and the server rolls the
    /// transaction back. Closing an already closed connection is fine.
    fn close(&self) -> PyResult<()> {
        self.lock()?.release();
        Ok(())
    }

    /// Switch autocommit mode on or off, like psycopg2's
    /// `set_session(autocommit=...)`. Errors inside a transaction.
    fn set_autocommit(&self, autocommit: bool) -> PyResult<()> {
        let mut inner = self.lock()?;
        if inner.txn_state != TransactionState::Idle {
            return Err(InterfaceError::new_err(
                "cannot change autocommit mode while a transaction is in progress",
            ));
        }
        inner.autocommit = autocommit;
        Ok(())
    }

    /// Context-manager entry: returns the connection itself.
    fn __enter__(slf: Py<Self>) -> Py<Self> {
        slf
    }

    /// Context-manager exit: commit, or roll back if the block raised. Like
    /// psycopg2, this leaves the connection open and doesn't suppress the
    /// exception.
    fn __exit__(
        &self,
        py: Python<'_>,
        exc_type: Option<Bound<'_, PyAny>>,
        _exc_value: Option<Bound<'_, PyAny>>,
        _traceback: Option<Bound<'_, PyAny>>,
    ) -> PyResult<bool> {
        self.end_txn(py, exc_type.is_none())?;
        Ok(false)
    }
}

/// A PEP-249-style cursor.
#[pyclass(frozen, skip_from_py_object)]
pub struct Cursor {
    connection: Connection,
    id: u64,
}

impl Cursor {
    /// Run `f` on this cursor's result set, with the connection locked.
    ///
    /// Errors if the current result set isn't this cursor's.
    fn with_state<R>(
        &self,
        py: Python<'_>,
        f: impl FnOnce(&mut CursorQueryState) -> BoxFuture<'_, PyResult<R>> + Send,
    ) -> PyResult<R>
    where
        R: Send,
    {
        let mut inner = self.connection.lock()?;
        if inner.owner != Some(self.id) {
            // A closed connection has no owner, so report that first.
            inner.client()?;
            return Err(InterfaceError::new_err(
                "this cursor has no result set: it hasn't executed, its last execute \
                 failed, or another cursor's execute has replaced it",
            ));
        }
        inner.on_state(f).block_on(py, &self.connection.handle)
    }
}

/// Convert a list of rows to Python tuples.
fn rows_to_py<'py>(py: Python<'py>, rows: Vec<Row>) -> PyResult<Vec<Bound<'py, PyTuple>>> {
    rows.iter().map(|row| pg_row_to_py(py, row)).collect()
}

#[pymethods]
impl Cursor {
    /// Execute `query`, with optional positional `params` bound to `$1`, `$2`,
    /// ... placeholders.
    #[pyo3(signature = (query, params = None))]
    fn execute(&self, py: Python<'_>, query: &str, params: Option<Vec<PgValue>>) -> PyResult<()> {
        let mut inner = self.connection.lock()?;
        let params = params.unwrap_or_default();
        inner
            .execute(self.id, query, params)
            .block_on(py, &self.connection.handle)
    }

    /// Execute `query` once for each parameter set in `params_seq`, which may
    /// be any iterable.
    ///
    /// The statements run in the connection's transaction, as with
    /// [`Self::execute`]. Up to [`PIPELINE_DEPTH`] of them are sent without
    /// waiting for a reply, so a batch takes about one round trip. If one
    /// fails, the transaction is aborted.
    ///
    /// In autocommit mode each statement commits by itself. They then run one
    /// at a time and stop at the first failure, as in psycopg2.
    ///
    /// Afterwards `rowcount` is the total of the rows the statements affected,
    /// and there are no rows to fetch.
    fn executemany(
        &self,
        py: Python<'_>,
        query: &str,
        params_seq: &Bound<'_, PyAny>,
    ) -> PyResult<()> {
        let params_seq = params_seq
            .try_iter()?
            .map(|params| params?.extract())
            .collect::<PyResult<Vec<Vec<PgValue>>>>()?;

        let mut inner = self.connection.lock()?;
        inner
            .executemany(self.id, query, params_seq)
            .block_on(py, &self.connection.handle)
    }

    /// Run a script of `;`-separated statements, such as a schema file.
    ///
    /// [`Self::execute`] can't run these, because Postgres rejects more than
    /// one statement in a parameterised query. The script goes to the server
    /// as one simple query instead. It takes no parameters. Afterwards there
    /// are no rows to fetch, and `rowcount` is -1.
    ///
    /// The script runs in the connection's transaction, which stays open for
    /// the caller to commit. Unlike `sqlite3`'s `executescript`, this doesn't
    /// commit first. In autocommit mode the server runs the script as a
    /// transaction of its own.
    ///
    /// The script must not contain `BEGIN`, `COMMIT` or `ROLLBACK`. The
    /// connection doesn't see them, so it would lose track of whether a
    /// transaction is open.
    fn executescript(&self, py: Python<'_>, script: &str) -> PyResult<()> {
        let mut inner = self.connection.lock()?;
        inner
            .executescript(self.id, script)
            .block_on(py, &self.connection.handle)
    }

    /// Return the next row of the current result set, or `None` if exhausted.
    fn fetch_one<'py>(&self, py: Python<'py>) -> PyResult<Option<Bound<'py, PyTuple>>> {
        let row = self.with_state(py, |state| state.fetch_one().boxed())?;
        row.map(|row| pg_row_to_py(py, &row)).transpose()
    }

    /// Return all remaining rows of the current result set.
    fn fetch_all<'py>(&self, py: Python<'py>) -> PyResult<Vec<Bound<'py, PyTuple>>> {
        let rows = self.with_state(py, |state| state.fetch_all().boxed())?;
        rows_to_py(py, rows)
    }

    /// Fetch the next batch of rows.
    ///
    /// Blocks until the first row is available, then adds any further rows that
    /// are already buffered without blocking again. `capacity` sizes the
    /// returned buffer and does not cap the batch. This lets Python iterate a
    /// large result set without a call per row ([`Self::fetch_one`]) and
    /// without waiting for the whole result set ([`Self::fetch_all`]).
    ///
    /// An empty batch indicates that the result set is exhausted.
    #[pyo3(signature = (capacity = 100))]
    fn fetch_next_batch<'py>(
        &self,
        py: Python<'py>,
        capacity: usize,
    ) -> PyResult<Vec<Bound<'py, PyTuple>>> {
        let rows = self.with_state(py, move |state| state.fetch_next_batch(capacity).boxed())?;
        rows_to_py(py, rows)
    }

    /// Return the affected-row count.
    ///
    /// This closes an active cursor, discarding any remaining rows. This means
    /// that the caller cannot call the `fetch_*` methods afterwards, and must
    /// only call `rowcount` after fetching any needed rows.
    #[getter]
    fn rowcount(&self, py: Python<'_>) -> PyResult<i64> {
        self.with_state(py, |state| state.rowcount().boxed())
    }

    /// PEP-249's `description`: a 7-tuple per column of the result set, or
    /// `None`.
    ///
    /// Only the column name, the first field, is set. That is all Synapse
    /// reads. The rest are `None`.
    ///
    /// It is `None` if the cursor has no result set, or for a statement that
    /// returns no columns, as in psycopg2. Unlike psycopg2, it is also `None`
    /// for a query that returns no rows: the names come from the first row,
    /// because [`Client::query_typed_raw`] doesn't return the columns.
    #[getter]
    fn description<'py>(&self, py: Python<'py>) -> PyResult<Option<Vec<Bound<'py, PyTuple>>>> {
        let inner = self.connection.lock()?;
        let names = match inner.state.description() {
            Some(names) if inner.owner == Some(self.id) => names,
            _ => return Ok(None),
        };

        let none = PyNone::get(py);
        names
            .iter()
            .map(|name| (name, none, none, none, none, none, none).into_pyobject(py))
            .collect::<PyResult<_>>()
            .map(Some)
    }

    /// Close the cursor, draining its result set and raising any error the
    /// statement hit. A cursor with no result set closes as a no-op.
    fn close(&self, py: Python<'_>) -> PyResult<()> {
        let mut inner = self.connection.lock()?;
        if inner.owner == Some(self.id) {
            inner
                .on_state(|state| state.close())
                .block_on(py, &self.connection.handle)?;
        }
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    /// A poisoned connection is closed and errors once, then reports itself
    /// as closed.
    #[test]
    fn poisoned_connection_is_closed_and_cleared() {
        let runtime = tokio::runtime::Builder::new_current_thread()
            .build()
            .unwrap();
        let conn = Connection {
            inner: Arc::new(Mutex::new(ConnInner::new(None))),
            handle: runtime.handle().clone(),
        };
        conn.inner.lock().unwrap().txn_state = TransactionState::Open;
        let inner = conn.inner.clone();
        let _ = std::panic::catch_unwind(move || {
            let _guard = inner.lock().unwrap();
            panic!("poison the mutex");
        });
        assert!(conn.inner.is_poisoned());

        Python::initialize();
        Python::attach(|_py| {
            let err = conn.lock().err().expect("a poisoned lock errors");
            assert!(err.to_string().contains("mutex poisoned"), "{err}");

            let inner = conn.lock().expect("the poison is cleared");
            assert_eq!(inner.txn_state, TransactionState::Idle);
            let err = inner.client().unwrap_err();
            assert!(err.to_string().contains("already closed"), "{err}");
        });
    }
}
