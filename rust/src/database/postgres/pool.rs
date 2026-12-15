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

//! A pool of [`tokio_postgres`] connections, shared by Python and Rust.
//!
//! The pool holds plain [`Client`]s. Rust code checks one out with
//! [`Pool::get`] and uses the [`tokio_postgres`] API on it directly. Python
//! checks one out through [`PyPool::acquire`], which wraps it in the
//! PEP-249 [`Connection`]. Both kinds of caller wait in the same queue, and
//! their connections count towards the same `max_size`.
//!
//! A checked-out connection goes back to the pool when it is dropped. Before
//! the pool hands a connection out again, it checks that the connection is
//! still open. A Python [`Connection`] closes, rather than returns, a
//! connection that is still in a transaction. The pool can't check that for a
//! Rust caller, hence the rules below.
//!
//! ## Rules for Rust callers
//!
//! * Hold a connection for one transaction, and don't wait on other I/O while
//!   holding it.
//! * Don't check out a second connection while holding one. Once the pool is
//!   exhausted, that waits forever.
//! * Open transactions with [`Client::transaction`], which rolls back when it
//!   is dropped. Change settings with `SET LOCAL` only: anything else outlives
//!   the checkout.

use deadpool::managed::{self, Manager, Metrics, Object, PoolError, RecycleError, RecycleResult};
use log::warn;
use pyo3::prelude::*;
use tokio::runtime::Handle;
use tokio_postgres::{Client, Config, NoTls};

use crate::database::postgres::{
    connection::Connection,
    errors::{pg_err_to_py, InterfaceError, OperationalError},
    helpers::BlockingPostgres,
};
use crate::runtime::RustRuntime;

/// A pool of Postgres connections. See the [module docs](self).
pub type Pool = managed::Pool<ConnectionManager>;

/// A connection checked out of a [`Pool`]. It derefs to [`Client`], and goes
/// back to the pool when dropped.
pub type PooledClient = Object<ConnectionManager>;

/// Opens and checks the connections of a [`Pool`].
pub struct ConnectionManager {
    config: Config,
    /// The runtime that runs each connection's task.
    handle: Handle,
}

impl Manager for ConnectionManager {
    type Type = Client;
    type Error = tokio_postgres::Error;

    async fn create(&self) -> Result<Client, Self::Error> {
        let (client, connection) = self.config.connect(NoTls).await?;

        // The task ends by itself once the client is dropped.
        self.handle.spawn(async move {
            if let Err(e) = connection.await {
                warn!("postgres connection error: {e}");
            }
        });

        Ok(client)
    }

    async fn recycle(&self, client: &mut Client, _: &Metrics) -> RecycleResult<Self::Error> {
        if client.is_closed() {
            return Err(RecycleError::message("connection closed"));
        }

        Ok(())
    }
}

/// Build a pool of at most `max_size` connections to the server `config`
/// points at. Connections are opened when a checkout needs one, and their
/// tasks run on `handle`'s runtime.
pub fn create_pool(config: Config, max_size: usize, handle: Handle) -> PyResult<Pool> {
    let manager = ConnectionManager { config, handle };
    Pool::builder(manager)
        .max_size(max_size)
        .build()
        .map_err(|e| InterfaceError::new_err(format!("Failed to build connection pool: {e}")))
}

/// Convert a failed checkout to the matching Python exception.
pub(crate) fn pool_err_to_py(err: PoolError<tokio_postgres::Error>) -> PyErr {
    match err {
        // Opening a connection failed.
        PoolError::Backend(e) => pg_err_to_py(e),
        other => OperationalError::new_err(format!("Failed to check out a connection: {other}")),
    }
}

/// The Python view of a [`Pool`].
#[pyclass(name = "ConnectionPool", frozen)]
pub struct PyPool {
    pool: Pool,
    /// The runtime that checkouts, and the connections handed out, run on.
    handle: Handle,
}

impl PyPool {
    /// The pool, for Rust code to check out native connections from.
    ///
    /// Python hands the `ConnectionPool` to Rust code, which takes it as a
    /// `Bound<'_, PyPool>` and calls `pool.get().pool()`. The class is frozen,
    /// so that needs no borrow. A [`Pool`] is cheap to clone, for moving into
    /// a task.
    pub fn pool(&self) -> &Pool {
        &self.pool
    }
}

#[pymethods]
impl PyPool {
    /// Build a pool of at most `max_size` connections from a libpq-style DSN.
    ///
    /// No connection is opened here. Every call on the pool, and on the
    /// connections it hands out, runs on `runtime`.
    #[new]
    fn new(runtime: &RustRuntime, dsn: &str, max_size: usize) -> PyResult<Self> {
        let handle = runtime.tokio_handle()?;
        let pool = create_pool(super::parse_dsn(dsn)?, max_size, handle.clone())?;
        Ok(Self { pool, handle })
    }

    /// Check a connection out of the pool, waiting for one if all are in use.
    ///
    /// `close` on the connection hands it back.
    fn acquire(&self, py: Python<'_>) -> PyResult<Connection> {
        let client = self
            .pool
            .get()
            .block_on(py, &self.handle)
            .map_err(pool_err_to_py)?;
        Ok(Connection::new(client, self.handle.clone()))
    }

    /// Close the idle connections. The pool stays open: a later checkout opens
    /// a new connection, and one that is checked out comes back as usual.
    ///
    /// Closing an adbapi `ConnectionPool` likewise drops its connections but
    /// can open new ones, and tests start a closed pool again.
    fn close_idle(&self) {
        self.pool.retain(|_, _| false);
    }
}

#[cfg(test)]
mod tests {
    //! These need a Postgres server, so they only run when
    //! `SYNAPSE_TEST_POSTGRES_DSN` is set, for example to
    //! `host=postgres user=postgres password=postgres`.

    use futures::FutureExt;
    use tokio::runtime::Runtime;

    use super::*;

    fn test_dsn() -> Option<Config> {
        let dsn = std::env::var("SYNAPSE_TEST_POSTGRES_DSN").ok()?;
        Some(dsn.parse().unwrap())
    }

    fn test_runtime() -> Runtime {
        tokio::runtime::Builder::new_multi_thread()
            .worker_threads(1)
            .enable_all()
            .build()
            .unwrap()
    }

    async fn backend_pid(client: &Client) -> i32 {
        client
            .query_one("SELECT pg_backend_pid()", &[])
            .await
            .unwrap()
            .get(0)
    }

    /// A returned connection is reused, and checkouts run side by side up to
    /// `max_size`.
    #[test]
    fn reuses_connections_up_to_max_size() {
        let Some(config) = test_dsn() else {
            return;
        };
        let rt = test_runtime();
        let pool = create_pool(config, 2, rt.handle().clone()).unwrap();

        rt.block_on(async {
            let a = pool.get().await.unwrap();
            let pid = backend_pid(&a).await;
            drop(a);

            let a = pool.get().await.unwrap();
            assert_eq!(backend_pid(&a).await, pid);

            let b = pool.get().await.unwrap();
            assert_ne!(backend_pid(&b).await, pid);
            assert_eq!(pool.status().size, 2);
        });
    }

    /// Rust code reaches the pool through the Python `ConnectionPool`, and its
    /// checkouts wait for the same connections as Python's.
    #[test]
    fn native_checkouts_share_the_python_pool() {
        let Some(config) = test_dsn() else {
            return;
        };
        Python::initialize();
        let rt = test_runtime();
        let handle = rt.handle().clone();
        let pool = create_pool(config, 1, handle.clone()).unwrap();

        Python::attach(|py| {
            let py_pool = Bound::new(py, PyPool { pool, handle }).unwrap().into_any();

            // What a Rust function taking the Python object does.
            let pool = py_pool.cast::<PyPool>().unwrap().get().pool().clone();

            // Python holds the only connection, so a native checkout waits.
            let conn = py_pool.cast::<PyPool>().unwrap().get().acquire(py).unwrap();
            assert_eq!((pool.status().size, pool.status().available), (1, 0));
            let checkout = rt.block_on(async { pool.get().now_or_never() });
            assert!(checkout.is_none(), "the native checkout didn't wait");

            // Once Python hands it back, the native checkout gets it.
            drop(conn);
            rt.block_on(async {
                let client = pool.get().await.unwrap();
                backend_pid(&client).await;
            });
            assert_eq!(pool.status().size, 1);
        });
    }

    /// A connection whose session has ended is replaced at the next checkout.
    #[test]
    fn replaces_a_closed_connection() {
        let Some(config) = test_dsn() else {
            return;
        };
        let rt = test_runtime();
        let pool = create_pool(config.clone(), 1, rt.handle().clone()).unwrap();
        let killer = create_pool(config, 1, rt.handle().clone()).unwrap();

        rt.block_on(async {
            let client = pool.get().await.unwrap();
            let pid = backend_pid(&client).await;
            drop(client);

            killer
                .get()
                .await
                .unwrap()
                .execute("SELECT pg_terminate_backend($1)", &[&pid])
                .await
                .unwrap();

            // The client notices the closed socket when it next reads, so the
            // first checkout may still get the dead connection. Its query
            // fails, and the next checkout replaces it.
            for _ in 0..100 {
                let client = pool.get().await.unwrap();
                if let Ok(row) = client.query_one("SELECT pg_backend_pid()", &[]).await {
                    if row.get::<_, i32>(0) != pid {
                        return;
                    }
                }
                drop(client);
                std::thread::sleep(std::time::Duration::from_millis(10));
            }
            panic!("the closed connection was never replaced");
        });
    }
}
