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

//! The DBAPI2 exception classes for the Postgres backend, and the mapping from
//! a [`tokio_postgres`] error onto them.
//!
//! Synapse's transaction driver (`synapse.storage.database.new_transaction`)
//! and the Postgres engine branch on the class of the exception a database
//! call raises, and on its `pgcode` (the 5-character SQLSTATE). To stand in for
//! psycopg2 we raise exceptions of the right class and set `pgcode` on them.
//!
//! psycopg2 has ten PEP-249 classes and a full SQLSTATE table. We expose only
//! the classes Synapse catches:
//!
//! * [`Error`] is the base class of every database error. Synapse catches it
//!   when a rollback fails.
//! * [`InterfaceError`] is an error the driver raises itself, with no server
//!   error behind it: a misused connection or cursor, an unusable DSN, or an
//!   aborted transaction. It has no `pgcode`.
//! * [`DatabaseError`] is a server-side error. Synapse catches it and asks
//!   the engine's `is_deadlock` whether to retry, which reads `pgcode`.
//! * [`OperationalError`] is a failure that Synapse retries. That covers the
//!   database going away mid-transaction, and serialization failures and
//!   deadlocks (`40001`/`40P01`).
//! * [`IntegrityError`] is a constraint violation. Synapse catches it to retry
//!   upserts and to handle insert races.
//! * [`ProgrammingError`] is a SQL-level mistake (SQLSTATE class `42`), such as
//!   a syntax error or a duplicate table or index. The search store's GIN
//!   index migration catches it to ignore "already exists".
//!
//! Every other Postgres error surfaces as a plain [`DatabaseError`]. Synapse
//! catches none of psycopg2's other classes (`DataError`, `InternalError`,
//! ...), so it can't tell the difference. If the module needs the rest of
//! PEP-249 later, they can be added as aliases of [`DatabaseError`].

use std::marker::PhantomData;

use pyo3::exceptions::PyException;
use pyo3::prelude::*;
use pyo3::{create_exception, types::PyModule, PyErrArguments, PyTypeInfo};

create_exception!(
    synapse.synapse_rust.database.postgres,
    Error,
    PyException,
    "Base class for every error raised by the Rust Postgres backend (PEP-249 `Error`)."
);
create_exception!(
    synapse.synapse_rust.database.postgres,
    InterfaceError,
    Error,
    "An error raised by the driver itself rather than the server, such as using a closed connection."
);
create_exception!(
    synapse.synapse_rust.database.postgres,
    DatabaseError,
    Error,
    "A server-side database error. Carries the SQLSTATE as `pgcode`."
);
create_exception!(
    synapse.synapse_rust.database.postgres,
    OperationalError,
    DatabaseError,
    "A failure that is worth retrying, such as a lost connection, a serialization failure or a deadlock."
);
create_exception!(
    synapse.synapse_rust.database.postgres,
    IntegrityError,
    DatabaseError,
    "A constraint violation, such as a unique or foreign-key violation."
);
create_exception!(
    synapse.synapse_rust.database.postgres,
    ProgrammingError,
    DatabaseError,
    "A SQL-level mistake, such as a syntax error or a duplicate table or index."
);

/// Build the Python exception for a Postgres failure, with its `pgcode`.
///
/// `code` is the SQLSTATE, or `None` for an error with no server response.
/// The class comes from the SQLSTATE class (its first two characters), as in
/// psycopg2's `base_exception_from_sqlstate`. For example:
///
/// * `23` (integrity constraint violation) is [`IntegrityError`].
/// * `40` (transaction rollback, such as `40001` serialization failure and
///   `40P01` deadlock detected) is [`OperationalError`].
/// * `42` (syntax error or access rule violation, such as `42P07` duplicate
///   table) is [`ProgrammingError`].
///
/// psycopg2 has more exception classes than this module. Synapse doesn't catch
/// them, so their codes, and any code psycopg2 doesn't map, are a plain
/// [`DatabaseError`].
///
/// An error without a code never reached the server, or never heard back. We
/// can't inspect its kind, but `closed` (from
/// [`tokio_postgres::Error::is_closed`]) says whether the connection was lost.
/// A lost connection is an [`OperationalError`], which Synapse retries. Any
/// other error is a client-side problem, such as a parameter that fails to
/// encode or a failed connect. Retrying won't help, so it is a plain
/// [`DatabaseError`].
///
/// This doesn't need the GIL. See [`PgErrArgs`].
fn new_err_for(code: Option<&str>, closed: bool, msg: String) -> PyErr {
    // Extract the SQLSTATE code, or return a generic error.
    let Some(code) = code else {
        if closed {
            // Connection was closed, treat as an operational error so that
            // Synapse will retry it.
            return PgErrArgs::<OperationalError>::new_err(None, msg);
        } else {
            return PgErrArgs::<DatabaseError>::new_err(None, msg);
        }
    };

    if code.len() < 2 {
        // Unknown or malformed SQLSTATE, treat as a generic database error.
        return PgErrArgs::<DatabaseError>::new_err(Some(code), msg);
    }

    // Map the SQLSTATE class (its first two characters) to an exception class,
    // as psycopg2 does for the three exception classes defined here. Codes that
    // psycopg2 maps to any other exception class become a plain `DatabaseError`.
    match &code[..2] {
        "23" => PgErrArgs::<IntegrityError>::new_err(Some(code), msg),
        "08" | "26" | "27" | "28" | "34" | "40" | "53" | "54" | "55" | "57" | "58" | "HV" => {
            PgErrArgs::<OperationalError>::new_err(Some(code), msg)
        }
        "20" | "21" | "3D" | "3F" | "42" | "44" => {
            PgErrArgs::<ProgrammingError>::new_err(Some(code), msg)
        }
        _ => PgErrArgs::<DatabaseError>::new_err(Some(code), msg),
    }
}

/// The arguments of a lazily built exception of class `T` that carries a
/// `pgcode`.
///
/// A [`PyErr`] built from these holds plain Rust data until it reaches Python,
/// so it can be made without the GIL, for example inside a future running in
/// [`Python::detach`]. pyo3 calls [`PyErrArguments::arguments`] with the GIL
/// held when the error is raised (or inspected), and passes the result to
/// `PyErr_SetObject`. That raises an instance of `T` as it is, so `arguments`
/// returns the finished instance, with `pgcode` set.
struct PgErrArgs<T> {
    msg: String,
    pgcode: Option<String>,
    class: PhantomData<fn() -> T>,
}

impl<T: PyTypeInfo + 'static> PgErrArgs<T> {
    fn new_err(pgcode: Option<&str>, msg: String) -> PyErr {
        PyErr::new::<T, _>(Self {
            msg,
            pgcode: pgcode.map(str::to_owned),
            class: PhantomData,
        })
    }
}

impl<T: PyTypeInfo + 'static> PyErrArguments for PgErrArgs<T> {
    fn arguments(self, py: Python<'_>) -> Py<PyAny> {
        let instance = T::type_object(py).call1((&self.msg,)).and_then(|value| {
            value.setattr("pgcode", &self.pgcode)?;
            Ok(value.unbind())
        });

        // Neither call fails in practice. If one does, fall back to raising
        // `T(msg)`, which still has the right class but a `pgcode` of `None`.
        instance.unwrap_or_else(|_| self.msg.arguments(py))
    }
}

/// Map a [`tokio_postgres`] error to the matching Python exception.
///
/// For a server error the message holds the SQLSTATE and the server's
/// message, DETAIL and HINT. The `Display` of [`tokio_postgres::Error`] is only
/// "db error", which hides the reason.
pub(crate) fn pg_err_to_py(e: tokio_postgres::Error) -> PyErr {
    let msg = match e.as_db_error() {
        Some(db_err) => format!("postgres error {}: {db_err}", db_err.code().code()),
        None => format!("postgres error: {e}"),
    };
    new_err_for(e.code().map(|c| c.code()), e.is_closed(), msg)
}

/// Add the exception classes to the `postgres` module.
pub(crate) fn register_exceptions(py: Python<'_>, m: &Bound<'_, PyModule>) -> PyResult<()> {
    // A class-level default, so that `pgcode` is `None` on an error without a
    // SQLSTATE, such as an `InterfaceError`, as in psycopg2.
    py.get_type::<Error>().setattr("pgcode", py.None())?;

    m.add("Error", py.get_type::<Error>())?;
    m.add("InterfaceError", py.get_type::<InterfaceError>())?;
    m.add("DatabaseError", py.get_type::<DatabaseError>())?;
    m.add("OperationalError", py.get_type::<OperationalError>())?;
    m.add("IntegrityError", py.get_type::<IntegrityError>())?;
    m.add("ProgrammingError", py.get_type::<ProgrammingError>())?;
    Ok(())
}

#[cfg(test)]
mod tests {
    //! These tests don't need Postgres. [`new_err_for`] takes the SQLSTATE as a
    //! string, so the mapping can be tested without a [`tokio_postgres::Error`],
    //! which can't be constructed by hand.

    use std::{sync::mpsc, time::Duration};

    use super::*;

    /// Assert that an error with `code` and `closed` is exactly class `T`, and
    /// that its `pgcode` is `code`.
    fn assert_maps<T: PyTypeInfo>(code: Option<&str>, closed: bool) {
        Python::attach(|py| {
            let err = new_err_for(code, closed, "boom".to_string());
            let value = err.value(py);
            assert!(
                value.get_type().is(py.get_type::<T>()),
                "{code:?} mapped to {}",
                value.get_type()
            );

            let pgcode: Option<String> = value.getattr("pgcode").unwrap().extract().unwrap();
            assert_eq!(pgcode.as_deref(), code);
        });
    }

    #[test]
    fn sqlstate_class_picks_the_exception_class() {
        Python::initialize();
        assert_maps::<IntegrityError>(Some("23505"), false); // unique violation
        assert_maps::<IntegrityError>(Some("23503"), false); // foreign-key violation
        assert_maps::<OperationalError>(Some("08006"), false); // connection failure
        assert_maps::<OperationalError>(Some("40001"), false); // serialization failure
        assert_maps::<OperationalError>(Some("40P01"), false); // deadlock detected
        assert_maps::<OperationalError>(Some("53100"), false); // disk full
        assert_maps::<OperationalError>(Some("57014"), false); // query canceled
        assert_maps::<OperationalError>(Some("58000"), false); // system error
        assert_maps::<ProgrammingError>(Some("42601"), false); // syntax error
        assert_maps::<ProgrammingError>(Some("42P07"), false); // duplicate table
        assert_maps::<DatabaseError>(Some("22012"), false); // division by zero
    }

    #[test]
    fn codeless_error_is_operational_only_if_the_connection_closed() {
        Python::initialize();
        // `pgcode` is `None` rather than missing, so `error.pgcode in (...)`
        // doesn't raise `AttributeError`.
        assert_maps::<OperationalError>(None, true);
        assert_maps::<DatabaseError>(None, false);
    }

    #[test]
    fn building_an_error_does_not_need_the_gil() {
        Python::initialize();
        Python::attach(|py| {
            let (tx, rx) = mpsc::channel();
            std::thread::spawn(move || {
                let err = new_err_for(Some("23505"), false, "boom".to_string());
                tx.send(err).unwrap();
            });

            // This thread holds the GIL throughout, so the other thread can
            // only send the error if building it doesn't take the GIL.
            let err = rx
                .recv_timeout(Duration::from_secs(10))
                .expect("building the error waited for the GIL");

            let value = err.value(py);
            assert!(value.is_instance_of::<IntegrityError>());
            let pgcode: String = value.getattr("pgcode").unwrap().extract().unwrap();
            assert_eq!(pgcode, "23505");
            assert_eq!(value.str().unwrap().to_string(), "boom");
        });
    }
}
