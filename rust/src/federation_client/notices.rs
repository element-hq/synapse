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
    sync::{
        atomic::{AtomicBool, Ordering},
        Mutex,
    },
};

/// An event for Python to log.
#[derive(Debug, PartialEq, Eq)]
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

/// What Python reads about an attempt besides its result.
#[derive(Default)]
pub struct AttemptState {
    /// Set once response headers arrive.
    pub headers_reached: AtomicBool,
    finished: AtomicBool,
    notices: Mutex<Vec<Notice>>,
}

impl AttemptState {
    /// Ignored once the attempt has finished: hyper can leave a connect running
    /// after its request took another connection, and what happens to it then is
    /// not part of the attempt's outcome.
    pub fn record(&self, notice: Notice) {
        if !self.finished.load(Ordering::Acquire) {
            self.notices.lock().expect("notices poisoned").push(notice);
        }
    }

    pub fn finish(&self) {
        self.finished.store(true, Ordering::Release);
    }

    pub fn take_notices(&self) -> Vec<Notice> {
        std::mem::take(&mut *self.notices.lock().expect("notices poisoned"))
    }
}
