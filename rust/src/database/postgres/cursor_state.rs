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

//! Tracks the result of the cursor's most recent `execute`.
//!
//! [`tokio_postgres`] returns rows as a [`RowStream`] that is consumed lazily,
//! so a cursor only ever holds the current query's stream plus the column
//! names and rowcount derived from it.
//!
//! [`CursorQueryState`] models the lifecycle as an explicit state machine.
//! Field combinations that make no sense cannot be represented. A fetch after
//! the result set was reported exhausted raises a specific error. Polling a
//! finished `RowStream` again would instead fail with a misleading
//! "connection closed".
//!
//! The methods are async and return the driver's rows. The caller drives them
//! and converts the rows to Python afterwards (see [`super::connection`]).
//!
//! The state machine is generic over the stream type `S` to allow using
//! different stream implementations in tests. This is always [`PgRowStream`]
//! outside of tests.

use std::pin::Pin;

use futures::{
    stream::{FusedStream, Peekable},
    FutureExt, StreamExt, TryStreamExt,
};
use pyo3::{marker::Ungil, PyErr, PyResult};
use tokio_postgres::RowStream;

use crate::database::postgres::errors::{pg_err_to_py, InterfaceError};

/// What the cursor state machine needs from the row stream beyond
/// [`futures::Stream`] itself.
///
/// This is always [`PgRowStream`], except in unit tests which implement it for
/// an in-memory stream.
///
/// The stream must be fused, so that polling it after its end keeps returning
/// [`None`]. It must be [`Unpin`], so that the cursor can poll it where it is
/// stored. The [`Send`] and [`Ungil`] bounds on the stream and its row and
/// error types let them cross the GIL release in the `block_on*` helpers.
pub trait CursorRowStream:
    FusedStream<Item = Result<Self::Row, Self::Error>> + Unpin + Send + Ungil + Sized
{
    /// A single result row.
    type Row: Send + Ungil;
    /// The stream's error type.
    type Error: Send + Ungil;

    /// The number of rows the query affected. Postgres sends it after the last
    /// row, so it is only valid once the stream has been fully drained. Maps to
    /// [`RowStream::rows_affected`] in production.
    fn rows_affected(&self) -> Option<u64>;

    /// Build the Python error raised when the stream yields an error.
    fn stream_err(err: Self::Error) -> PyErr;
}

/// The row stream production code stores. A [`RowStream`] is neither [`Unpin`]
/// nor fused, so it is boxed and fused once when the query starts. It is
/// peekable so that `execute` can wait for the first row without taking it.
pub type PgRowStream = Pin<Box<Peekable<RowStream>>>;

impl CursorRowStream for PgRowStream {
    type Row = tokio_postgres::Row;
    type Error = tokio_postgres::Error;

    fn rows_affected(&self) -> Option<u64> {
        // The `get_ref` calls unwrap the `Pin` and the `Peekable`.
        self.as_ref().get_ref().get_ref().rows_affected()
    }

    fn stream_err(err: Self::Error) -> PyErr {
        pg_err_to_py(err)
    }
}

/// The lifecycle of the cursor's most recent query.
#[derive(Default)]
pub enum CursorQueryState<S = PgRowStream> {
    /// No `execute` has happened yet, or an error occurred during the previous
    /// `execute` or while fetching its rows. Fetching is an error.
    #[default]
    Idle,
    /// A query has been executed and rows can be fetched. The end of the
    /// result set has not yet been reported to the caller.
    Active {
        /// Live row stream for the current query.
        stream: S,
        /// Column names of the result set, empty if it has no rows.
        description: Vec<String>,
    },
    /// The result set has been fully consumed and its end reported. A fetch
    /// returned [`None`] or an empty batch, or [`CursorQueryState::fetch_all`]
    /// or [`CursorQueryState::rowcount`] drained the stream. A further
    /// `fetch_*` is an error. `rowcount` still returns the count.
    Closed {
        /// Column names of the result set, carried over from
        /// [`CursorQueryState::Active`].
        description: Vec<String>,
        /// The affected-row count for PEP-249's `rowcount`, if Postgres
        /// reported one.
        rowcount: Option<u64>,
    },
}

impl<S: CursorRowStream> CursorQueryState<S> {
    /// Record the stream and column names of a newly started query.
    ///
    /// The cursor must not have an active query. If it does, an error is
    /// returned. Callers should ensure the previous query is finished or call
    /// [`CursorQueryState::close`] before starting a new one.
    ///
    /// `description` holds the column names as plain strings, empty for a
    /// result set with no rows. Plain strings keep this module free of
    /// the driver's column type, so the tests need no driver.
    pub fn on_query_start(&mut self, stream: S, description: Vec<String>) -> PyResult<()> {
        if let Self::Active { .. } = self {
            return Err(InterfaceError::new_err(
                "on_query_start called with an active stream: call finish first",
            ));
        }

        *self = Self::Active {
            stream,
            description,
        };
        Ok(())
    }

    /// Record a finished statement that has no rows to fetch, such as a
    /// script, and the rows it affected if known.
    ///
    /// This moves the cursor to [`Self::Closed`], so a fetch is an error and
    /// [`Self::rowcount`] returns `rowcount`. The cursor must not have an
    /// active query, as in [`Self::on_query_start`].
    pub fn on_command_complete(&mut self, rowcount: Option<u64>) -> PyResult<()> {
        if let Self::Active { .. } = self {
            return Err(InterfaceError::new_err(
                "on_command_complete called with an active stream: call close first",
            ));
        }

        *self = Self::Closed {
            description: Vec::new(),
            rowcount,
        };
        Ok(())
    }

    /// Pull the next row from the stream, or [`None`] once it's exhausted.
    ///
    /// Returning `None` reports exhaustion and moves the cursor to
    /// [`Self::Closed`], so a subsequent fetch is an error. If reading the row
    /// fails, the cursor is reset to [`Self::Idle`] and the error returned.
    pub async fn fetch_one(&mut self) -> PyResult<Option<S::Row>> {
        let row = self
            .with_active_query_state(async |stream| {
                // Fetch the next row from the stream.
                stream.try_next().await.map_err(S::stream_err)
            })
            .await?;

        // If no row was returned, the cursor is exhausted and we close it.
        if row.is_none() {
            self.close().await?;
        }

        Ok(row)
    }

    /// Fetch the next batch of rows.
    ///
    /// Waits until the first row is available, then adds any further rows that
    /// are already buffered without waiting again. `capacity` sizes the
    /// returned buffer and does not cap the batch. This lets Python iterate a
    /// large result set without a call per row ([`Self::fetch_one`]) and
    /// without waiting for the whole result set ([`Self::fetch_all`]).
    ///
    /// An empty batch reports exhaustion and moves the cursor to
    /// [`Self::Closed`], so a subsequent fetch is an error. A batch that
    /// reaches the end of the stream still returns the rows it has, so the
    /// empty batch always comes from a later call. If reading a row fails, the
    /// cursor is reset to [`Self::Idle`] and the error returned.
    pub async fn fetch_next_batch(&mut self, capacity: usize) -> PyResult<Vec<S::Row>> {
        let rows = self
            .with_active_query_state(async |stream| pull_ready_batch(stream, capacity).await)
            .await?;

        // If no rows were returned, the cursor is exhausted and we
        // close it.
        if rows.is_empty() {
            self.close().await?;
        }

        Ok(rows)
    }

    /// Collect every remaining row into a [`Vec`], draining the stream.
    ///
    /// Draining reports exhaustion and moves the cursor to [`Self::Closed`], so
    /// a subsequent fetch is an error. If reading a row fails, the cursor is
    /// reset to [`Self::Idle`] and the error returned.
    pub async fn fetch_all(&mut self) -> PyResult<Vec<S::Row>> {
        let rows = self
            .with_active_query_state(async |stream| {
                // Collect all remaining postgres rows from the stream.
                stream.try_collect::<Vec<_>>().await.map_err(S::stream_err)
            })
            .await?;

        // We've exhausted the stream, so we close the cursor.
        self.close().await?;

        Ok(rows)
    }

    /// Return the affected-row count, or -1 (PEP-249's value for an unknown
    /// count) if there is none.
    ///
    /// This closes an active cursor, discarding any remaining rows. This means
    /// that the caller cannot call the `fetch_*` methods afterwards, and must
    /// only call `rowcount` after fetching any needed rows.
    ///
    /// Unlike the `fetch_*` methods, this also works on a [`Self::Closed`]
    /// cursor. It returns the count captured when the stream ended.
    pub async fn rowcount(&mut self) -> PyResult<i64> {
        let rowcount = self.close().await?;
        Ok(rowcount.map_or(-1, |count| i64::try_from(count).unwrap_or(-1)))
    }

    /// Close the cursor, draining any remaining rows.
    ///
    /// Returns the number of rows affected if available. If the cursor is
    /// already closed, returns the previously captured row count. If the cursor
    /// is idle, returns None.
    pub async fn close(&mut self) -> PyResult<Option<u64>> {
        self.with_reset_on_err(async |slf| match slf {
            Self::Active {
                stream,
                description,
            } => {
                // To get the affected-row count, we need to read all the
                // remaining rows.
                let rows_affected = drain_stream(stream).await.map_err(S::stream_err)?;

                *slf = Self::Closed {
                    rowcount: rows_affected,
                    description: description.clone(),
                };

                Ok(rows_affected)
            }
            Self::Closed { rowcount, .. } => Ok(*rowcount),
            Self::Idle => Ok(None),
        })
        .await
    }

    /// The column names of the result set, or [`None`] if there are none.
    ///
    /// The names stay available once the rows have been read. There are none
    /// before a query, after an error, or for a result set with no rows.
    pub fn description(&self) -> Option<&[String]> {
        match self {
            Self::Active { description, .. } | Self::Closed { description, .. }
                if !description.is_empty() =>
            {
                Some(description)
            }
            _ => None,
        }
    }

    /// Helper method to reset an active cursor to the idle state if an error
    /// occurs within the function.
    ///
    /// A closed cursor remains closed even if an error occurs.
    async fn with_reset_on_err<T>(
        &mut self,
        f: impl AsyncFnOnce(&mut Self) -> PyResult<T>,
    ) -> PyResult<T> {
        let result = f(self).await;
        if result.is_err() && matches!(self, Self::Active { .. }) {
            *self = Self::Idle;
        }
        result
    }

    /// Helper method to operate on the active query state.
    ///
    /// If the cursor is active, the closure is called with the stream.
    ///
    /// If the cursor is closed or idle, an error is returned.
    ///
    /// Any error from the closure resets the cursor to the idle state, like
    /// [`Self::with_reset_on_err`].
    async fn with_active_query_state<T>(
        &mut self,
        f: impl AsyncFnOnce(&mut S) -> PyResult<T>,
    ) -> PyResult<T> {
        self.with_reset_on_err(async |slf| match slf {
            Self::Active { stream, .. } => f(stream).await,
            Self::Closed { .. } => Err(InterfaceError::new_err(
                "the result stream is already exhausted",
            )),
            Self::Idle => Err(InterfaceError::new_err("no active query")),
        })
        .await
    }
}

/// Wait for the first row, then add any rows that are already buffered
/// without waiting again.
///
/// Returns an empty batch only if the stream was already exhausted. If the
/// stream ends after the first row, this returns the rows collected so far. The
/// next call then returns the empty batch, because the fused stream keeps
/// yielding [`None`].
///
/// A stream error part way through discards the rows collected so far.
async fn pull_ready_batch<S: CursorRowStream>(
    stream: &mut S,
    capacity: usize,
) -> PyResult<Vec<S::Row>> {
    let first = match stream.next().await {
        Some(row) => row.map_err(S::stream_err)?,
        None => return Ok(Vec::new()),
    };

    let mut buffer = Vec::with_capacity(capacity);
    buffer.push(first);

    // `now_or_never` returns `None` when the next row is not buffered yet, and
    // `Some(None)` at the end of the stream. Either way the batch is done.
    while let Some(Some(row)) = stream.next().now_or_never() {
        buffer.push(row.map_err(S::stream_err)?);
    }

    Ok(buffer)
}

/// Consume and discard every row of a stream, and return the first stream
/// error. Used to get the affected-row count, which Postgres sends after the
/// last row.
async fn drain_stream<S: CursorRowStream>(stream: &mut S) -> Result<Option<u64>, S::Error> {
    while let Some(row) = stream.next().await {
        row?;
    }
    Ok(stream.rows_affected())
}

#[cfg(test)]
mod tests {
    //! These tests drive the state machine with an in-memory [`FakeStream`]
    //! instead of a live [`RowStream`], so they need no Postgres server. Rows
    //! are integer slices. A fake stream can also return [`Poll::Pending`],
    //! for the partial-batch and waiting paths of
    //! [`CursorQueryState::fetch_next_batch`].
    //!
    //! The fake stream wakes itself, so [`block_on`] drives every operation
    //! without a runtime. Python is only needed to format the errors.

    use std::{
        collections::VecDeque,
        task::{Context, Poll},
    };

    use futures::executor::block_on;
    use pyo3::{exceptions::PyRuntimeError, Python};

    use super::*;

    type FakeRow = &'static [i64];

    /// A stream error carrying a message we can assert on.
    #[derive(Debug)]
    struct FakeError(&'static str);

    /// One poll of a [`FakeStream`].
    #[derive(Clone, Copy)]
    enum Step {
        /// A row that is ready now.
        Row(&'static [i64]),
        /// A stream error that is ready now.
        Err(&'static str),
        /// One poll that returns [`Poll::Pending`]. It models a row that is not
        /// buffered yet. The stream wakes itself, so waiting on it makes
        /// progress. A single [`FutureExt::now_or_never`] poll still sees
        /// `Pending`.
        Pending,
    }

    /// An in-memory stream that plays back its steps and then ends. Once
    /// drained, it reports `rows_affected` as the affected-row count. It is
    /// [`Unpin`] and fused itself, so the tests store it without boxing.
    struct FakeStream {
        steps: VecDeque<Step>,
        rows_affected: Option<u64>,
    }

    impl futures::Stream for FakeStream {
        type Item = Result<FakeRow, FakeError>;

        fn poll_next(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<Option<Self::Item>> {
            match self.steps.pop_front() {
                Some(Step::Row(cells)) => Poll::Ready(Some(Ok(cells))),
                Some(Step::Err(msg)) => Poll::Ready(Some(Err(FakeError(msg)))),
                Some(Step::Pending) => {
                    cx.waker().wake_by_ref();
                    Poll::Pending
                }
                None => Poll::Ready(None),
            }
        }
    }

    impl FusedStream for FakeStream {
        fn is_terminated(&self) -> bool {
            // With no steps left, every poll returns `None`.
            self.steps.is_empty()
        }
    }

    impl CursorRowStream for FakeStream {
        type Row = FakeRow;
        type Error = FakeError;

        fn rows_affected(&self) -> Option<u64> {
            self.rows_affected
        }

        fn stream_err(err: FakeError) -> PyErr {
            PyRuntimeError::new_err(format!("fake stream error: {}", err.0))
        }
    }

    /// Build a [`CursorQueryState::Active`] state that plays back `steps`, with
    /// the given affected-row count.
    fn active_with_steps(
        steps: &[Step],
        rows_affected: Option<u64>,
    ) -> CursorQueryState<FakeStream> {
        let mut state = CursorQueryState::default();
        state
            .on_query_start(
                FakeStream {
                    steps: steps.iter().copied().collect(),
                    rows_affected,
                },
                vec!["col".to_string()],
            )
            .unwrap();
        state
    }

    /// Build a [`CursorQueryState::Active`] state over the given rows, all
    /// ready, with the given affected-row count.
    fn active_with(
        rows: &[&'static [i64]],
        rows_affected: Option<u64>,
    ) -> CursorQueryState<FakeStream> {
        let steps: Vec<Step> = rows.iter().copied().map(Step::Row).collect();
        active_with_steps(&steps, rows_affected)
    }

    /// Assert that `result` is an error whose message contains `expected`.
    #[track_caller]
    fn assert_err<T: std::fmt::Debug>(result: PyResult<T>, expected: &str) {
        Python::initialize();
        let err = result.unwrap_err();
        assert!(err.to_string().contains(expected), "{err}");
    }

    /// [`CursorQueryState::fetch_one`] returns each row in turn, then [`None`]
    /// at the end of the stream. That closes the cursor, and a further fetch
    /// raises the "already exhausted" error.
    #[test]
    fn fetch_one_yields_rows_then_reports_and_closes() {
        let mut state = active_with(&[&[1], &[2]], Some(0));

        assert_eq!(block_on(state.fetch_one()).unwrap(), Some(&[1][..]));
        assert_eq!(block_on(state.fetch_one()).unwrap(), Some(&[2][..]));
        // The end of the stream is reported as `None`, closing the cursor.
        assert_eq!(block_on(state.fetch_one()).unwrap(), None);
        assert!(matches!(state, CursorQueryState::Closed { .. }));

        // A fetch after exhaustion raises the "already exhausted" error.
        assert_err(block_on(state.fetch_one()), "already exhausted");
    }

    /// [`CursorQueryState::fetch_one`] on a cursor that has run no query raises
    /// the "no active query" error.
    #[test]
    fn fetch_one_on_idle_errors_with_no_active_query() {
        let mut state = CursorQueryState::<FakeStream>::default();
        assert_err(block_on(state.fetch_one()), "no active query");
    }

    /// [`CursorQueryState::fetch_all`] returns every row and closes the cursor.
    /// Calling it again raises the "already exhausted" error.
    #[test]
    fn fetch_all_drains_and_closes() {
        let mut state = active_with(&[&[1, 2], &[3, 4]], Some(0));

        let rows = block_on(state.fetch_all()).unwrap();
        assert_eq!(rows, [&[1, 2][..], &[3, 4][..]]);
        assert!(matches!(state, CursorQueryState::Closed { .. }));

        // Draining again is an error, because the result set is gone.
        assert_err(block_on(state.fetch_all()), "exhausted");
    }

    /// [`CursorQueryState::fetch_all`] on a result set with no rows returns an
    /// empty list and closes the cursor.
    #[test]
    fn fetch_all_on_empty_stream_returns_empty_and_closes() {
        let mut state = active_with(&[], Some(0));
        assert!(block_on(state.fetch_all()).unwrap().is_empty());
        assert!(matches!(state, CursorQueryState::Closed { .. }));
    }

    /// [`CursorQueryState::fetch_one`] after [`CursorQueryState::fetch_all`]
    /// raises the "already exhausted" error.
    #[test]
    fn fetch_one_after_fetch_all_errors() {
        let mut state = active_with(&[&[1]], Some(0));
        block_on(state.fetch_all()).unwrap();
        assert_err(block_on(state.fetch_one()), "exhausted");
    }

    /// [`CursorQueryState::fetch_all`] after [`CursorQueryState::fetch_one`]
    /// returns only the remaining rows.
    #[test]
    fn fetch_one_then_fetch_all_continues_partially_consumed_stream() {
        let mut state = active_with(&[&[1], &[2], &[3]], Some(0));

        assert_eq!(block_on(state.fetch_one()).unwrap(), Some(&[1][..]));
        let rest = block_on(state.fetch_all()).unwrap();
        assert_eq!(rest, [&[2][..], &[3][..]]);
        assert!(matches!(state, CursorQueryState::Closed { .. }));
    }

    /// A stream error part way through [`CursorQueryState::fetch_all`] is
    /// raised and resets the cursor to [`CursorQueryState::Idle`].
    #[test]
    fn fetch_all_error_resets_to_idle() {
        // First row ok, then an error part-way through the collection.
        let mut state = active_with_steps(&[Step::Row(&[1]), Step::Err("kaboom")], Some(0));

        assert_err(block_on(state.fetch_all()), "kaboom");
        // A mid-stream error resets to `Idle`, like in `fetch_one`.
        assert!(matches!(state, CursorQueryState::Idle));
        assert_err(block_on(state.fetch_all()), "no active query");
    }

    /// A stream error while [`CursorQueryState::rowcount`] drains the stream is
    /// raised and resets the cursor to [`CursorQueryState::Idle`]. The cursor
    /// keeps no stale count.
    #[test]
    fn rowcount_after_drain_error_resets_to_idle() {
        let mut state = active_with_steps(&[Step::Err("drain failed")], Some(7));

        // Draining for the rowcount hits the error and returns it.
        assert_err(block_on(state.rowcount()), "drain failed");
        // The cursor is reset to `Idle` and keeps no stale count. A later
        // `rowcount` returns -1, PEP-249's value for an unknown count.
        assert!(matches!(state, CursorQueryState::Idle));
        assert_eq!(block_on(state.rowcount()).unwrap(), -1);
    }

    /// A stream error in [`CursorQueryState::fetch_one`] is raised and resets
    /// the cursor to [`CursorQueryState::Idle`], so the next fetch raises "no
    /// active query".
    #[test]
    fn stream_error_resets_to_idle_and_surfaces() {
        // A stream whose second item is an error.
        let mut state = active_with_steps(&[Step::Row(&[1]), Step::Err("boom")], None);

        assert_eq!(block_on(state.fetch_one()).unwrap(), Some(&[1][..]));
        assert_err(block_on(state.fetch_one()), "boom");

        // After an error the cursor is `Idle`, so the next fetch reports "no
        // active query".
        assert!(matches!(state, CursorQueryState::Idle));
        assert_err(block_on(state.fetch_one()), "no active query");
    }

    /// The "already exhausted" error leaves the cursor
    /// [`CursorQueryState::Closed`], so [`CursorQueryState::rowcount`] still
    /// returns the affected-row count.
    #[test]
    fn fetch_after_exhaustion_keeps_the_rowcount() {
        let mut state = active_with(&[&[1]], Some(1));
        block_on(state.fetch_all()).unwrap();
        assert_err(block_on(state.fetch_one()), "exhausted");
        assert!(matches!(state, CursorQueryState::Closed { .. }));
        assert_eq!(block_on(state.rowcount()).unwrap(), 1);
    }

    /// [`CursorQueryState::rowcount`] returns -1 before any query has run,
    /// PEP-249's value for an unknown count.
    #[test]
    fn rowcount_is_minus_one_before_any_query() {
        let mut state = CursorQueryState::<FakeStream>::default();
        assert_eq!(block_on(state.rowcount()).unwrap(), -1);
    }

    /// [`CursorQueryState::rowcount`] drains the stream, closes the cursor and
    /// returns the affected-row count. Reading it again returns the same count.
    #[test]
    fn rowcount_drains_and_reports_affected_rows() {
        // An UPDATE-like result with no rows and 5 affected rows.
        let mut state = active_with(&[], Some(5));
        assert_eq!(block_on(state.rowcount()).unwrap(), 5);
        assert!(matches!(state, CursorQueryState::Closed { .. }));

        // Reading it again on a `Closed` cursor returns the retained count. A
        // `fetch_*` would raise an error here.
        assert_eq!(block_on(state.rowcount()).unwrap(), 5);
    }

    /// [`CursorQueryState::rowcount`] discards the rows not yet fetched to
    /// reach the affected-row count. A fetch afterwards raises the "already
    /// exhausted" error.
    #[test]
    fn rowcount_drains_remaining_rows_of_a_select() {
        let mut state = active_with(&[&[1], &[2]], Some(2));
        assert_eq!(block_on(state.rowcount()).unwrap(), 2);
        // The stream is drained, so a fetch now raises the "exhausted" error.
        assert_err(block_on(state.fetch_one()), "exhausted");
    }

    /// [`CursorQueryState::close`] drains the rest of a partly read stream,
    /// including rows that are not buffered yet, and raises the error at its
    /// end. A dropped stream would lose the error.
    #[test]
    fn close_drains_and_surfaces_an_unread_error() {
        let mut state = active_with_steps(
            &[
                Step::Row(&[1]),
                Step::Pending,
                Step::Row(&[2]),
                Step::Err("late"),
            ],
            None,
        );
        assert_eq!(block_on(state.fetch_one()).unwrap(), Some(&[1][..]));
        assert_err(block_on(state.close()), "late");
        assert!(matches!(state, CursorQueryState::Idle));
        assert_err(block_on(state.fetch_one()), "no active query");
    }

    /// After [`CursorQueryState::on_command_complete`] there is nothing to
    /// fetch, but `rowcount` returns the count.
    #[test]
    fn command_complete_keeps_only_the_rowcount() {
        let mut state = CursorQueryState::<FakeStream>::default();
        state.on_command_complete(Some(5)).unwrap();
        assert_err(block_on(state.fetch_one()), "exhausted");
        assert_eq!(block_on(state.rowcount()).unwrap(), 5);

        state.on_command_complete(None).unwrap();
        assert_eq!(block_on(state.rowcount()).unwrap(), -1);

        // It refuses to replace an active stream, which needs draining first.
        let mut state = active_with(&[&[1]], Some(1));
        assert_err(state.on_command_complete(Some(5)), "active stream");
    }

    /// [`CursorQueryState::description`] keeps the column names once the rows
    /// have been read, and has none before a query, for a result set with no
    /// rows, or after an error.
    #[test]
    fn description_outlives_the_rows() {
        let col = ["col".to_string()];

        let mut state = CursorQueryState::<FakeStream>::default();
        assert_eq!(state.description(), None);

        state = active_with(&[&[1]], Some(1));
        assert_eq!(state.description(), Some(&col[..]));
        block_on(state.fetch_all()).unwrap();
        assert_eq!(state.description(), Some(&col[..]));

        let mut empty = CursorQueryState::<FakeStream>::default();
        let stream = FakeStream {
            steps: VecDeque::new(),
            rows_affected: Some(0),
        };
        empty.on_query_start(stream, Vec::new()).unwrap();
        assert_eq!(empty.description(), None);

        state = active_with_steps(&[Step::Err("boom")], None);
        assert_err(block_on(state.fetch_one()), "boom");
        assert_eq!(state.description(), None);
    }

    // ------------------------------------------------------------------
    // fetch_next_batch
    // ------------------------------------------------------------------

    /// [`CursorQueryState::fetch_next_batch`] returns every ready row but
    /// leaves the cursor [`CursorQueryState::Active`] when it reaches the end
    /// of the stream. The next call returns the empty batch and closes the
    /// cursor.
    #[test]
    fn fetch_next_batch_returns_ready_rows_then_defers_the_empty_report() {
        // Every row is ready, so the first batch takes the whole result set.
        let mut state = active_with(&[&[1], &[2], &[3]], Some(0));
        let batch = block_on(state.fetch_next_batch(100)).unwrap();
        assert_eq!(batch, [&[1][..], &[2][..], &[3][..]]);

        // The cursor stays `Active` even though the batch reached the end of
        // the stream.
        assert!(matches!(state, CursorQueryState::Active { .. }));

        // The next call returns the empty batch and closes the cursor.
        assert!(block_on(state.fetch_next_batch(100)).unwrap().is_empty());
        assert!(matches!(state, CursorQueryState::Closed { .. }));

        // A further fetch raises the "already exhausted" error.
        assert_err(block_on(state.fetch_next_batch(100)), "exhausted");
    }

    /// [`CursorQueryState::fetch_next_batch`] on a result set with no rows
    /// returns an empty batch and closes the cursor in the same call.
    #[test]
    fn fetch_next_batch_empty_stream_reports_exhaustion_immediately() {
        let mut state = active_with(&[], Some(0));
        assert!(block_on(state.fetch_next_batch(100)).unwrap().is_empty());
        assert!(matches!(state, CursorQueryState::Closed { .. }));
    }

    /// The `capacity` passed to [`CursorQueryState::fetch_next_batch`] only
    /// sizes the buffer. The batch holds every ready row, even when there are
    /// more than `capacity`.
    #[test]
    fn fetch_next_batch_capacity_is_a_hint_not_a_limit() {
        let mut state = active_with(&[&[1], &[2], &[3]], Some(0));
        let batch = block_on(state.fetch_next_batch(1)).unwrap();
        assert_eq!(batch.len(), 3);
    }

    /// [`CursorQueryState::fetch_next_batch`] on a cursor that has run no query
    /// raises the "no active query" error.
    #[test]
    fn fetch_next_batch_without_query_errors() {
        let mut state = CursorQueryState::<FakeStream>::default();
        assert_err(block_on(state.fetch_next_batch(100)), "no active query");
    }

    /// A stream error on the first row of
    /// [`CursorQueryState::fetch_next_batch`] is raised and resets the cursor
    /// to [`CursorQueryState::Idle`].
    #[test]
    fn fetch_next_batch_error_resets_to_idle() {
        let mut state = active_with_steps(&[Step::Err("splat")], Some(0));

        assert_err(block_on(state.fetch_next_batch(100)), "splat");
        assert!(matches!(state, CursorQueryState::Idle));
    }

    /// A stream error after the first row of a batch is raised. The rows
    /// collected so far are discarded, and the cursor resets to
    /// [`CursorQueryState::Idle`].
    #[test]
    fn fetch_next_batch_error_after_first_row_discards_buffer_and_resets() {
        // The first row is fine, but the stream errors while the batch is
        // still being collected. Both items are ready at once.
        let mut state = active_with_steps(&[Step::Row(&[1]), Step::Err("midway")], Some(0));

        assert_err(block_on(state.fetch_next_batch(100)), "midway");
        assert!(matches!(state, CursorQueryState::Idle));
    }

    /// [`CursorQueryState::fetch_next_batch`] after
    /// [`CursorQueryState::fetch_one`] returns only the remaining rows.
    #[test]
    fn fetch_next_batch_interleaves_with_fetch_one() {
        let mut state = active_with(&[&[1], &[2], &[3]], Some(0));
        assert_eq!(block_on(state.fetch_one()).unwrap(), Some(&[1][..]));
        let batch = block_on(state.fetch_next_batch(100)).unwrap();
        assert_eq!(batch, [&[2][..], &[3][..]]);
    }

    /// [`CursorQueryState::fetch_next_batch`] stops at the first row that is
    /// not ready yet. The cursor stays [`CursorQueryState::Active`], and the
    /// next call returns the rows after it.
    #[test]
    fn fetch_next_batch_returns_partial_batch_when_next_is_not_ready() {
        // Row 1 is ready. One poll then returns `Pending`, and row 3 is ready
        // after it.
        let mut state =
            active_with_steps(&[Step::Row(&[1]), Step::Pending, Step::Row(&[3])], Some(0));

        // The first batch stops at the `Pending` poll, so it holds only row 1.
        // The cursor stays `Active`.
        assert_eq!(block_on(state.fetch_next_batch(100)).unwrap(), [&[1][..]]);
        assert!(matches!(state, CursorQueryState::Active { .. }));

        // The second batch gets row 3.
        assert_eq!(block_on(state.fetch_next_batch(100)).unwrap(), [&[3][..]]);

        // The third call reaches the end and returns the empty batch.
        assert!(block_on(state.fetch_next_batch(100)).unwrap().is_empty());
        assert!(matches!(state, CursorQueryState::Closed { .. }));
    }

    /// [`CursorQueryState::fetch_next_batch`] waits for a first row that is not
    /// ready yet, then returns it with the rows ready behind it.
    #[test]
    fn fetch_next_batch_waits_for_a_pending_first_row() {
        // The first poll returns `Pending`, so the fetch has to wait for the
        // first row.
        let mut state =
            active_with_steps(&[Step::Pending, Step::Row(&[1]), Step::Row(&[2])], Some(0));

        let batch = block_on(state.fetch_next_batch(100)).unwrap();
        assert_eq!(batch, [&[1][..], &[2][..]]);
    }
}
