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

use std::{
    collections::BTreeMap,
    time::{Duration, SystemTime},
};

use http::StatusCode;
use pyo3::{
    pyclass, pymethods,
    types::{PyAnyMethods, PyDict, PyModule, PyModuleMethods},
    Bound, Py, PyAny, PyResult, Python,
};
use serde::{de::DeserializeOwned, Deserialize};
use serde_json::error::Category;
use ulid::Ulid;

use self::session::Session;
use crate::{
    duration::SynapseDuration,
    errors::{NotFoundError, SynapseError},
    homeserver::HomeServer,
    http::http_request_from_twisted,
    identifier::OpaqueIdentifier,
    msc4388_rendezvous::session::{ConcurrentWrite, GetResponse, PostResponse, PutResponse},
    runtime::RustRuntime,
};

mod session;

#[pyclass]
struct MSC4388RendezvousHandler {
    runtime: RustRuntime,
    sessions: BTreeMap<Ulid, Session>,
    /// The number of unauthenticated sessions in `sessions`, used to enforce
    /// the limit on how many can be live at once. It is recounted on each
    /// eviction, so cannot drift from `sessions` for longer than that.
    unauthenticated_sessions: usize,
    max_unauthenticated_sessions: usize,
    max_content_length: u64,
    ttl: Duration,
}

/// Check the length of the data parameter and throw error if invalid.
fn check_data_length(data: &str, max_content_length: u64) -> PyResult<()> {
    let data_length = data.len() as u64;
    if data_length > max_content_length {
        return Err(SynapseError::new(
            StatusCode::PAYLOAD_TOO_LARGE,
            "Payload too large".to_owned(),
            "M_TOO_LARGE",
            None,
            None,
        ));
    }
    Ok(())
}

/// Parse the JSON request body, distinguishing between a body which is not
/// JSON (`M_NOT_JSON`) and one which is JSON but has a required field missing
/// or of the wrong type (`M_BAD_JSON`), as MSC4388 requires.
fn parse_json_body<T: DeserializeOwned>(body: &[u8]) -> PyResult<T> {
    serde_json::from_slice(body).map_err(|e| match e.classify() {
        Category::Data => SynapseError::new(
            StatusCode::BAD_REQUEST,
            format!("Invalid request body: {e}"),
            "M_BAD_JSON",
            None,
            None,
        ),
        Category::Io | Category::Syntax | Category::Eof => SynapseError::new(
            StatusCode::BAD_REQUEST,
            "Content not JSON".to_owned(),
            "M_NOT_JSON",
            None,
            None,
        ),
    })
}

impl MSC4388RendezvousHandler {
    /// Evict expired sessions.
    ///
    /// Live sessions are never evicted to make room for new ones, as otherwise
    /// anyone could disrupt sign ins that are in progress by creating lots of
    /// sessions. Instead, new unauthenticated sessions are refused while at
    /// capacity.
    fn evict(&mut self, now: SystemTime) {
        let mut unauthenticated_sessions = 0;
        self.sessions.retain(|_, session| {
            let keep = !session.expired(now);
            if keep && !session.authenticated() {
                unauthenticated_sessions += 1;
            }
            keep
        });
        self.unauthenticated_sessions = unauthenticated_sessions;
    }
}

#[derive(Deserialize)]
pub struct PostRequest {
    data: String,
}

#[derive(Deserialize)]
pub struct PutRequest {
    sequence_token: String,
    data: String,
}

#[pymethods]
impl MSC4388RendezvousHandler {
    #[new]
    #[pyo3(signature = (homeserver, /, max_unauthenticated_sessions=1000, max_content_length=4*1024, eviction_interval=60*1000, ttl=2*60*1000))]
    fn new(
        py: Python<'_>,
        homeserver: HomeServer,
        max_unauthenticated_sessions: usize,
        max_content_length: u64,
        eviction_interval: u64,
        ttl: u64,
    ) -> PyResult<Py<Self>> {
        let runtime = homeserver.get_rust_runtime(py)?;
        let clock = homeserver.get_clock(py)?;

        // Construct a Python object so that we can get a reference to the
        // evict method and schedule it to run.
        let self_ = Py::new(
            py,
            Self {
                runtime,
                sessions: BTreeMap::new(),
                unauthenticated_sessions: 0,
                max_unauthenticated_sessions,
                max_content_length,
                ttl: Duration::from_millis(ttl),
            },
        )?;

        let eviction_duration = SynapseDuration::from_milliseconds(eviction_interval);

        let evict = self_.getattr(py, "_evict")?;
        clock
            .bind(py)
            .call_method("looping_call", (evict, &eviction_duration), None)?;

        Ok(self_)
    }

    fn _evict(&mut self) -> PyResult<()> {
        let now = self.runtime.clock().now();
        self.evict(now);

        Ok(())
    }

    fn handle_post(
        &mut self,
        twisted_request: &Bound<'_, PyAny>,
        authenticated: bool,
    ) -> PyResult<(u8, PostResponse)> {
        let now = self.runtime.clock().now();

        // Generate a new ULID for the session from the current time.
        let id = Ulid::from_datetime(now);

        let request = http_request_from_twisted(twisted_request)?;
        let post_request: PostRequest = parse_json_body(&request.into_body())?;

        let data: String = post_request.data;
        check_data_length(&data, self.max_content_length)?;

        if !authenticated {
            // If we're at capacity, evict expired sessions now rather than waiting
            // for the next eviction run, in case that frees up some room.
            if self.unauthenticated_sessions >= self.max_unauthenticated_sessions {
                self.evict(now);
            }

            if self.unauthenticated_sessions >= self.max_unauthenticated_sessions {
                return Err(SynapseError::new(
                    StatusCode::TOO_MANY_REQUESTS,
                    "Too many rendezvous sessions in progress, try again later".to_owned(),
                    "M_LIMIT_EXCEEDED",
                    None,
                    None,
                ));
            }
        }

        let session = Session::new(id, data, now, self.ttl, authenticated);
        let response = session.post_response(now);
        self.sessions.insert(id, session);
        if !authenticated {
            self.unauthenticated_sessions += 1;
        }

        Ok((200, response))
    }

    fn handle_get(
        &mut self,
        id: &str,
        twisted_request: &Bound<'_, PyAny>,
    ) -> PyResult<(u8, GetResponse)> {
        let request = http_request_from_twisted(twisted_request)?;

        // As per the MSC, we check the Sec-Fetch-* headers to ensure this request did not come from somewhere that will
        // be rendered directly to the user, as the response may contain sensitive data. These headers are added by
        // well behaved browsers so are helpful for protecting regular users.

        // Sec-Fetch-Dest: https://www.w3.org/TR/fetch-metadata/#sec-fetch-dest-header
        //
        // If the header is present then this must be "empty". All other values such as document, image etc.
        // are considered potentially dangerous as they might be rendered to the user.
        //
        // Note that because we only ever return JSON, so it is unlikely that it could somehow be rendered as an image,
        // video or other media.
        let sec_fetch_dest: Option<String> = request
            .headers()
            .get("sec-fetch-dest")
            .and_then(|v| v.to_str().ok())
            .map(|s| s.to_owned());
        if sec_fetch_dest.is_some() && sec_fetch_dest.as_deref() != Some("empty") {
            return Err(SynapseError::new(
                StatusCode::FORBIDDEN,
                "Rendezvous content is not accessible from the request destination".to_owned(),
                "M_FORBIDDEN",
                None,
                None,
            ));
        }

        // Sec-Fetch-Mode: https://www.w3.org/TR/fetch-metadata/#sec-fetch-mode-header
        //
        // A request mode of "navigate" is not allowed as this indicates the request is being made by the
        // browser to navigate to a URL, which could lead to the response being rendered directly to the user.
        //
        // Note that usually Sec-Fetch-Dest would be "document" in this case and so the request would be rejected earlier,
        // but we check the mode just in case the destination is not set correctly.
        let sec_fetch_mode: Option<String> = request
            .headers()
            .get("sec-fetch-mode")
            .and_then(|v| v.to_str().ok())
            .map(|s| s.to_owned());
        if sec_fetch_mode.as_deref() == Some("navigate") {
            return Err(SynapseError::new(
                StatusCode::FORBIDDEN,
                "Rendezvous content is not accessible via top-level navigation".to_owned(),
                "M_FORBIDDEN",
                None,
                None,
            ));
        }

        // Sec-Fetch-User: https://www.w3.org/TR/fetch-metadata/#sec-fetch-user-header
        //
        // If the request has a Sec-Fetch-User header with a value of "?1", this indicates that the
        // request was triggered by user activation, such as a click.
        //
        // Note that usually Sec-Fetch-Mode would be "navigate" or the Sec-Fetch-Dest would be "document" in this case
        // and so the request would be rejected earlier, but we check the user activation just in case those headers are
        // not set correctly.
        let sec_fetch_user: Option<String> = request
            .headers()
            .get("sec-fetch-user")
            .and_then(|v| v.to_str().ok())
            .map(|s| s.to_owned());
        if sec_fetch_user.as_deref() == Some("?1") {
            return Err(SynapseError::new(
                StatusCode::FORBIDDEN,
                "Rendezvous content is not accessible from requests with user activation"
                    .to_owned(),
                "M_FORBIDDEN",
                None,
                None,
            ));
        }

        // Sec-Fetch-Site: https://www.w3.org/TR/fetch-metadata/#sec-fetch-site-header
        //
        // "none" indicates the request did not originate from a web page
        // (e.g. typed URL, bookmark, or browser extension), so we disallow it.
        let sec_fetch_site: Option<String> = request
            .headers()
            .get("sec-fetch-site")
            .and_then(|v| v.to_str().ok())
            .map(|s| s.to_owned());
        if sec_fetch_site.as_deref() == Some("none") {
            return Err(SynapseError::new(
                StatusCode::FORBIDDEN,
                "Rendezvous content is not accessible from requests from user interaction"
                    .to_owned(),
                "M_FORBIDDEN",
                None,
                None,
            ));
        }

        let now = self.runtime.clock().now();

        let id: Ulid = id.parse().map_err(|_| NotFoundError::new())?;
        let session = self
            .sessions
            .get(&id)
            .filter(|s| !s.expired(now))
            .ok_or_else(NotFoundError::new)?;

        Ok((200, session.get_response(now)))
    }

    /// Send a payload to a rendezvous session.
    ///
    /// `unstable` selects the error code returned on a concurrent write: the
    /// unstable `IO_ELEMENT_MSC4388_CONCURRENT_WRITE` for requests made to the
    /// unstable endpoint, or the stable `M_CONCURRENT_WRITE` otherwise.
    #[pyo3(signature = (id, txn_id, twisted_request, unstable=false))]
    fn handle_put(
        &mut self,
        id: &str,
        txn_id: &str,
        twisted_request: &Bound<'_, PyAny>,
        unstable: bool,
    ) -> PyResult<(u8, PutResponse)> {
        // The transaction ID is recorded against the session, so we enforce the
        // opaque identifier grammar (including its 255 byte limit) that MSC4388
        // requires of it, to keep the memory used by a session bounded.
        let txn_id = OpaqueIdentifier::try_from(txn_id).map_err(|_| {
            SynapseError::new(
                StatusCode::BAD_REQUEST,
                "Invalid transaction ID".to_owned(),
                "M_INVALID_PARAM",
                None,
                None,
            )
        })?;

        let request = http_request_from_twisted(twisted_request)?;

        let now = self.runtime.clock().now();

        let id: Ulid = id.parse().map_err(|_| NotFoundError::new())?;
        let session = self
            .sessions
            .get_mut(&id)
            .filter(|s| !s.expired(now))
            .ok_or_else(NotFoundError::new)?;

        // A retry of a successful PUT gets the earlier response without the new
        // request being considered, so MSC4388 requires that we check for a
        // recorded transaction ID before validating the request body.
        if let Some(sequence_token) = session.transaction_outcome(&txn_id) {
            return Ok((200, PutResponse::new(sequence_token.clone())));
        }

        let PutRequest {
            sequence_token,
            data,
        } = parse_json_body(&request.into_body())?;

        check_data_length(&data, self.max_content_length)?;

        // The session performs the compare-and-swap, and remembers a successful
        // result against the transaction ID so that retries are idempotent.
        match session.send(&txn_id, &sequence_token, data, now) {
            Ok(sequence_token) => Ok((200, PutResponse::new(sequence_token))),
            Err(ConcurrentWrite) => Err(SynapseError::new(
                StatusCode::CONFLICT,
                "sequence_token does not match".to_owned(),
                if unstable {
                    "IO_ELEMENT_MSC4388_CONCURRENT_WRITE"
                } else {
                    "M_CONCURRENT_WRITE"
                },
                None,
                None,
            )),
        }
    }

    fn handle_delete<'py>(
        &mut self,
        py: Python<'py>,
        id: &str,
    ) -> PyResult<(u8, Bound<'py, PyDict>)> {
        let now = self.runtime.clock().now();

        let id: Ulid = id.parse().map_err(|_| NotFoundError::new())?;

        let session = self.sessions.remove(&id).ok_or_else(NotFoundError::new)?;
        if !session.authenticated() {
            self.unauthenticated_sessions = self.unauthenticated_sessions.saturating_sub(1);
        }

        // An expired session may not have been evicted yet, but it should be
        // treated as if it no longer exists.
        if session.expired(now) {
            return Err(NotFoundError::new());
        }

        // Respond with an empty JSON object, as is the convention for endpoints
        // with no response body to return.
        Ok((200, PyDict::new(py)))
    }
}

pub fn register_module(py: Python<'_>, m: &Bound<'_, PyModule>) -> PyResult<()> {
    let child_module = PyModule::new(py, "msc4388_rendezvous")?;

    child_module.add_class::<MSC4388RendezvousHandler>()?;

    m.add_submodule(&child_module)?;

    // We need to manually add the module to sys.modules to make `from
    // synapse.synapse_rust import rendezvous` work.
    py.import("sys")?
        .getattr("modules")?
        .set_item("synapse.synapse_rust.msc4388_rendezvous", child_module)?;

    Ok(())
}
