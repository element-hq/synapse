//! [`tokio_postgres`]-backed Postgres backend for the Rust `database` module.
//!
//! The driver is async. [`helpers`] drives its futures to completion from
//! synchronous Python code on the shared tokio runtime, and [`value`] converts
//! between Python objects and Postgres' wire formats. [`connection`]
//! holds the Python-facing `Connection` and `Cursor`, and [`pool`] the pool
//! that Python and Rust check connections out of.

use pyo3::prelude::*;
use pyo3::types::PyModule;

use crate::database::postgres::{errors::InterfaceError, helpers::BlockingPostgres};
use crate::runtime::RustRuntime;

mod connection;
mod cursor_state;
mod errors;
mod helpers;
pub mod pool;
mod value;

/// Register the `postgres` submodule, with its DBAPI2 exception classes, under
/// the parent `database` module.
pub fn register_module(py: Python<'_>, m: &Bound<'_, PyModule>) -> PyResult<()> {
    let child = PyModule::new(py, "postgres")?;

    child.add_class::<connection::Connection>()?;
    child.add_class::<connection::Cursor>()?;
    child.add_class::<pool::PyPool>()?;
    child.add_function(wrap_pyfunction!(connect, &child)?)?;
    errors::register_exceptions(py, &child)?;

    m.add_submodule(&child)?;

    // We need to manually add the module to sys.modules to make `from
    // synapse.synapse_rust.database import postgres` work.
    py.import("sys")?
        .getattr("modules")?
        .set_item("synapse.synapse_rust.database.postgres", child)?;

    Ok(())
}

/// Parse a libpq-style DSN.
fn parse_dsn(dsn: &str) -> PyResult<tokio_postgres::Config> {
    let config = dsn
        .parse::<tokio_postgres::Config>()
        .map_err(|e| InterfaceError::new_err(format!("Failed to parse DSN: {e}")))?;

    // Unlike libpq, tokio-postgres has no default host, and its own error for
    // a missing one only says "invalid configuration".
    if config.get_hosts().is_empty() && config.get_hostaddrs().is_empty() {
        return Err(InterfaceError::new_err(
            "No database host is configured. Set `host` in the `database.args` \
             section of the config, for example `/var/run/postgresql` for a local \
             Unix socket, or `localhost`.",
        ));
    }

    // TODO: TLS. With `NoTls`, `sslmode=prefer` (the default) connects in
    // plaintext and `sslmode=require` fails to connect. tokio-postgres doesn't
    // accept `verify-ca` or `verify-full`, so those fail to parse.
    Ok(config)
}

/// Open a new Postgres connection from a libpq-style DSN, blocking until it is
/// established. The connection task, and every later call on the connection,
/// runs on `runtime`.
///
/// The connection comes from a pool of one that only it holds, so closing it
/// closes the connection.
#[pyfunction]
fn connect(py: Python<'_>, runtime: &RustRuntime, dsn: &str) -> PyResult<connection::Connection> {
    let handle = runtime.tokio_handle()?;
    let pool = pool::create_pool(parse_dsn(dsn)?, 1, handle.clone())?;
    let client = pool
        .get()
        .block_on(py, &handle)
        .map_err(pool::pool_err_to_py)?;
    Ok(connection::Connection::new(client, handle))
}
