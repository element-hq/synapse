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

use std::{
    error::Error as _,
    pin::pin,
    sync::{atomic::Ordering, Arc},
    time::Duration,
};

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
        connector::{with_attempt, ConnectFailure, Connector},
        error::{AttemptFailure, Phase},
        notices::AttemptState,
    },
};

/// Twisted's `HTTPConnectionPool` settings, from `MatrixFederationAgent`.
const MAX_IDLE_PER_HOST: usize = 5;
const IDLE_TIMEOUT: Duration = Duration::from_secs(2 * 60);

#[derive(Debug)]
pub struct HttpResponse {
    pub status: StatusCode,
    pub reason: Bytes,
    pub headers: HeaderMap,
    pub body: Bytes,
}

pub struct Engine {
    client: Client<Connector, Full<Bytes>>,
    clock: Clock,
}

impl Engine {
    pub fn new(connector: Connector, clock: Clock) -> Self {
        // hyper-util's legacy pool, which hyper#2720 soft-deprecates
        // (https://github.com/hyperium/hyper/issues/2720#issuecomment-5371359826).
        // Switch to `hyper_util::client::pool` once it has idle expiry and an
        // idle limit, and reqwest has moved to it (D30).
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
            // As Twisted's parser accepts it. The other leniency switches stay
            // at hyper's defaults, which come closest to Twisted (tested in
            // `client.rs`); a higher header limit allocates on every response.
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
        state: &Arc<AttemptState>,
    ) -> Result<HttpResponse, AttemptFailure> {
        let exchange = async {
            let response = with_attempt(Arc::clone(state), timeout, self.client.request(request))
                .await
                .map_err(request_failure)?;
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
        let result = match select(pin!(exchange), pin!(self.clock.sleep(timeout))).await {
            Either::Left((result, _)) => result,
            Either::Right(_) => Err(AttemptFailure::Timeout(
                if state.headers_reached.load(Ordering::Acquire) {
                    Phase::Body
                } else {
                    Phase::BeforeHeaders
                },
            )),
        };
        state.finish();
        result
    }
}

/// A failure before response headers.
fn request_failure(error: hyper_util::client::legacy::Error) -> AttemptFailure {
    match error
        .source()
        .and_then(|source| source.downcast_ref::<ConnectFailure>())
    {
        Some(failure) => failure.to_attempt_failure(),
        None => AttemptFailure::ConnectionLost(Phase::BeforeHeaders, error.into()),
    }
}
