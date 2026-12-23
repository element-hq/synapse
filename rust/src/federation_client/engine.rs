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

//! HTTP/1.1 requests over pooled connections.

use std::{error::Error as _, pin::pin, sync::atomic::Ordering, time::Duration};

use bytes::Bytes;
use futures::future::{select, Either};
use http::{HeaderMap, Request, StatusCode};
use http_body_util::{BodyExt, Full};
use hyper_util::{
    client::legacy::Client,
    rt::{TokioExecutor, TokioTimer},
};

use crate::{
    clock::Clock,
    federation_client::{
        connector::{with_connect_timeout, ConnectFailure, Connector},
        error::{AttemptFailure, Phase},
        notices::AttemptState,
    },
};

/// Twisted's `HTTPConnectionPool` settings, from `MatrixFederationAgent`.
const MAX_IDLE_PER_HOST: usize = 5;
const IDLE_TIMEOUT: Duration = Duration::from_secs(2 * 60);

/// A response of any status, with its whole body.
#[derive(Debug)]
pub struct HttpResponse {
    pub status: StatusCode,
    pub reason: Bytes,
    pub headers: HeaderMap,
    pub body: Bytes,
}

/// An HTTP/1.1 client with a connection pool. It adds nothing about federation
/// to a request.
pub struct Engine {
    client: Client<Connector, Full<Bytes>>,
    clock: Clock,
}

impl Engine {
    pub fn new(connector: Connector, clock: Clock) -> Self {
        // hyper-util's legacy pool, which is soft-deprecated
        // (https://github.com/hyperium/hyper/issues/2720#issuecomment-5371359826).
        // Its successor, `hyper_util::client::pool`, has no idle expiry or idle
        // limit as of 0.1.22. Without them, sockets to every server contacted
        // stay open until the other side closes them. Switch once it has both
        // and reqwest, its main user, has moved to it.
        let client = Client::builder(TokioExecutor::new())
            .pool_max_idle_per_host(MAX_IDLE_PER_HOST)
            .pool_idle_timeout(IDLE_TIMEOUT)
            // Closes idle connections in the background, not only when the
            // pool is next used for their host.
            .pool_timer(TokioTimer::new())
            .retry_canceled_requests(false)
            // The caller sets `Host`.
            .set_host(false)
            .http1_title_case_headers(true)
            // RFC 9112 section 5.2 has clients accept folded headers. The other
            // leniency switches stay at hyper's defaults, which come closest to
            // Twisted (tested in `client.rs`); a higher header limit allocates on
            // every response.
            .http1_allow_obsolete_multiline_headers_in_responses(true)
            .build(connector);
        Engine { client, clock }
    }

    /// Sends `request` and reads the whole response within `timeout`. Sets
    /// `state.headers_reached` once response headers arrive.
    pub async fn send(
        &self,
        request: Request<Full<Bytes>>,
        timeout: Duration,
        state: &AttemptState,
    ) -> Result<HttpResponse, AttemptFailure> {
        let exchange = async {
            let response = with_connect_timeout(timeout, self.client.request(request))
                .await
                .map_err(|error| request_failure(error, state))?;
            state.headers_reached.store(true, Ordering::Release);
            let (parts, body) = response.into_parts();
            let body = body
                .collect()
                .await
                .map_err(|error| AttemptFailure::ConnectionLost(Phase::Body, error.into()))?
                .to_bytes();
            let reason = parts
                .extensions
                .get::<hyper::ext::ReasonPhrase>()
                .map(|reason| Bytes::copy_from_slice(reason.as_bytes()))
                .unwrap_or_else(|| {
                    Bytes::from_static(parts.status.canonical_reason().unwrap_or("").as_bytes())
                });
            Ok(HttpResponse {
                status: parts.status,
                reason,
                headers: parts.headers,
                body,
            })
        };
        match select(pin!(exchange), pin!(self.clock.sleep(timeout))).await {
            Either::Left((result, _)) => result,
            Either::Right(_) => Err(AttemptFailure::Timeout(
                if state.headers_reached.load(Ordering::Acquire) {
                    Phase::Body
                } else {
                    Phase::BeforeHeaders
                },
            )),
        }
    }
}

/// A failure before response headers. If the request failed because its connect
/// did, the connect's notices are recorded on `state`.
fn request_failure(
    error: hyper_util::client::legacy::Error,
    state: &AttemptState,
) -> AttemptFailure {
    match error
        .source()
        .and_then(|source| source.downcast_ref::<ConnectFailure>())
    {
        Some(failure) => {
            state.record(failure.notices.iter().cloned());
            failure.error.to_attempt_failure()
        }
        None => AttemptFailure::ConnectionLost(Phase::BeforeHeaders, error.into()),
    }
}
