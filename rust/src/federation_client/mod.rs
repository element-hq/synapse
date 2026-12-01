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
 */

//! The outbound federation client.
//!
//! Only [`python`] touches pyo3; every other module is plain Rust.

pub mod client;
pub mod connector;
pub mod dns;
pub mod engine;
pub mod error;
pub mod ip_policy;
pub mod notices;
pub mod python;
pub mod server_name;
pub mod signing;
pub mod tls;
pub mod transport;

pub use python::register_module;
