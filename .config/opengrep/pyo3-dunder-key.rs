/*
 * This file is licensed under the Affero General Public License (AGPL) version 3.
 *
 * Copyright (C) 2026 Afri Blanck (@l5yth)
 *
 * This program is free software: you can redistribute it and/or modify
 * it under the terms of the GNU Affero General Public License as
 * published by the Free Software Foundation, either version 3 of the
 * License, or (at your option) any later version.
 *
 * See the GNU Affero General Public License for more details:
 * <https://www.gnu.org/licenses/agpl-3.0.html>.
 */

//! Test cases for the rule in `pyo3-dunder-key.yaml`; run them with
//! `opengrep test .config/opengrep/`. Each case sits below a comment that names
//! the rule: `ruleid` marks a line the rule must flag, `ok` a line it must not.
//! Nothing compiles this file.

use pyo3::prelude::*;
use pyo3::types::PyString;

/// Keys of a concrete type, which PyO3 fails to convert from other objects.
#[pyclass]
struct ConcreteKeys {}

#[pymethods]
impl ConcreteKeys {
    // ruleid: pyo3-dunder-key-not-pyany
    fn __contains__(&self, key: &str) -> bool {
        unimplemented!()
    }

    // ruleid: pyo3-dunder-key-not-pyany
    fn __contains__(&self, key: String) -> bool {
        unimplemented!()
    }

    // ruleid: pyo3-dunder-key-not-pyany
    fn __contains__(&self, key: &Bound<'_, PyString>) -> bool {
        unimplemented!()
    }

    // ruleid: pyo3-dunder-key-not-pyany
    fn __getitem__(&self, key: &str) -> PyResult<String> {
        unimplemented!()
    }

    // ruleid: pyo3-dunder-key-not-pyany
    fn __getitem__(&self, key: String) -> PyResult<String> {
        unimplemented!()
    }

    // ruleid: pyo3-dunder-key-not-pyany
    fn __getitem__(&self, key: &Bound<'_, PyString>) -> PyResult<String> {
        unimplemented!()
    }

    // ruleid: pyo3-dunder-key-not-pyany
    fn __delitem__(&mut self, key: &str) -> PyResult<()> {
        unimplemented!()
    }

    // ruleid: pyo3-dunder-key-not-pyany
    fn __delitem__(&mut self, key: String) -> PyResult<()> {
        unimplemented!()
    }

    // ruleid: pyo3-dunder-key-not-pyany
    fn __delitem__(&mut self, key: &Bound<'_, PyString>) -> PyResult<()> {
        unimplemented!()
    }

    fn __contains__(
        slf: PyRef<'_, Self>,
        // ruleid: pyo3-dunder-key-not-pyany
        key: i64,
    ) -> bool {
        unimplemented!()
    }

    /// The form of `Event.__getitem__` in `rust/src/events/mod.rs`.
    // ruleid: pyo3-dunder-key-not-pyany
    fn __getitem__<'py>(&self, py: Python<'py>, key: &str) -> PyResult<Bound<'py, PyAny>> {
        unimplemented!()
    }
}

/// Keys of any type, which the methods convert themselves.
#[pyclass]
struct AnyKeys {}

#[pymethods]
impl AnyKeys {
    // ok: pyo3-dunder-key-not-pyany
    fn __contains__(&self, key: &Bound<'_, PyAny>) -> bool {
        unimplemented!()
    }

    // ok: pyo3-dunder-key-not-pyany
    fn __getitem__<'py>(&self, key: Bound<'py, PyAny>) -> PyResult<Bound<'py, PyAny>> {
        unimplemented!()
    }

    // ok: pyo3-dunder-key-not-pyany
    fn __delitem__(&mut self, py: Python<'_>, key: Borrowed<'_, '_, PyAny>) -> PyResult<()> {
        unimplemented!()
    }

    // ok: pyo3-dunder-key-not-pyany
    fn __getitem__(slf: PyRef<'_, Self>, key: Py<PyAny>) -> PyResult<Py<PyAny>> {
        unimplemented!()
    }

    // ok: pyo3-dunder-key-not-pyany
    fn __contains__(&self, key: PyObject) -> bool {
        unimplemented!()
    }

    // ok: pyo3-dunder-key-not-pyany
    fn __delitem__(&mut self, key: &pyo3::Bound<'_, pyo3::PyAny>) -> PyResult<()> {
        unimplemented!()
    }

    fn __contains__(
        // ok: pyo3-dunder-key-not-pyany
        slf: PyRef<'_, Self>,
        // ok: pyo3-dunder-key-not-pyany
        key: &Bound<'_, PyAny>,
    ) -> bool {
        unimplemented!()
    }
}

/// Methods the rule leaves alone.
#[pyclass]
struct OutOfScope {}

#[pymethods]
impl OutOfScope {
    // ok: pyo3-dunder-key-not-pyany
    fn __setitem__(&mut self, key: &str, value: &str) -> PyResult<()> {
        unimplemented!()
    }

    // ok: pyo3-dunder-key-not-pyany
    fn __eq__(&self, other: &Self) -> bool {
        unimplemented!()
    }

    // ok: pyo3-dunder-key-not-pyany
    fn contains(&self, key: &str) -> bool {
        unimplemented!()
    }

    // ok: pyo3-dunder-key-not-pyany
    fn get(&self, key: &str) -> Option<String> {
        unimplemented!()
    }
}
