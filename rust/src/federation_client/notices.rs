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

//! What happened during an attempt, for Python to log.

use std::{
    net::IpAddr,
    sync::{atomic::AtomicBool, Mutex},
};

/// An event for Python to log.
#[derive(Clone, Debug, PartialEq, Eq)]
pub enum Notice {
    /// `host` resolved to `ip`, which the IP policy blocks.
    AddressBlocked { ip: IpAddr, host: String },
    /// The destination is the IP literal `ip`, which the IP policy blocks.
    IpBlocked { ip: IpAddr },
    /// `host` couldn't be resolved, or no TCP connection to it could be opened.
    ConnectFailed {
        host: String,
        port: u16,
        error: String,
    },
}

/// What Python reads about an attempt whatever its outcome, including
/// cancellation, which returns no result.
#[derive(Default)]
pub struct AttemptState {
    /// Set once response headers arrive.
    pub headers_reached: AtomicBool,
    notices: Mutex<Vec<Notice>>,
}

impl AttemptState {
    pub fn record(&self, notices: impl IntoIterator<Item = Notice>) {
        self.notices
            .lock()
            .expect("notices poisoned")
            .extend(notices);
    }

    pub fn take_notices(&self) -> Vec<Notice> {
        std::mem::take(&mut *self.notices.lock().expect("notices poisoned"))
    }
}
