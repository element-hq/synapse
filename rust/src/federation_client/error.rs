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

//! How an attempt fails.

use std::{fmt, io};

use crate::federation_client::{dns::LookupFailure, tls::TlsError};

pub type BoxError = Box<dyn std::error::Error + Send + Sync>;

/// Whether a failure came before response headers or while reading the body.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Phase {
    BeforeHeaders,
    Body,
}

/// Why an attempt got no complete response. A response with an error status is
/// not a failure.
#[derive(Debug)]
pub enum AttemptFailure {
    Lookup(LookupFailure),
    /// The destination is an IP literal that the IP policy refuses.
    IpBlocked,
    Connect(io::Error),
    Tls(TlsError),
    Timeout(Phase),
    ConnectionLost(Phase, BoxError),
    /// A request that can't be sent as given.
    Invalid(String),
}

impl AttemptFailure {
    pub fn phase(&self) -> Phase {
        match self {
            AttemptFailure::Timeout(phase) | AttemptFailure::ConnectionLost(phase, _) => *phase,
            _ => Phase::BeforeHeaders,
        }
    }
}

impl fmt::Display for AttemptFailure {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            AttemptFailure::Lookup(failure) => failure.fmt(f),
            AttemptFailure::IpBlocked => f.write_str("IP address blocked"),
            AttemptFailure::Connect(error) => error.fmt(f),
            AttemptFailure::Tls(error) => error.fmt(f),
            AttemptFailure::Timeout(_) => f.write_str("timed out"),
            AttemptFailure::ConnectionLost(_, error) => write!(f, "connection lost: {error}"),
            AttemptFailure::Invalid(error) => write!(f, "invalid request: {error}"),
        }
    }
}

impl std::error::Error for AttemptFailure {}
