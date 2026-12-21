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

//! New connections: which address to connect to, and when.

use std::{
    fmt,
    future::Future,
    io,
    net::SocketAddr,
    pin::{pin, Pin},
    sync::Arc,
    task::{Context, Poll},
    time::Duration,
};

use futures::{
    future::{select, BoxFuture, Either},
    stream::FuturesUnordered,
    StreamExt,
};
use http::Uri;
use hyper_util::{
    client::legacy::connect::{Connected, Connection},
    rt::TokioIo,
};
use tokio_rustls::client::TlsStream;

use crate::{
    clock::Clock,
    federation_client::{
        dns::{LookupFailure, Resolver},
        error::AttemptFailure,
        notices::{AttemptState, Notice},
        server_name::ServerName,
        tls::{TlsError, TlsPolicy},
        transport::{BoxedIo, Transport},
    },
};

const DEFAULT_PORT: u16 = 8448;

/// How long after starting one attempt `connect` starts the next.
const ATTEMPT_DELAY: Duration = Duration::from_millis(300);
/// How long each attempt has to connect.
const CONNECT_TIMEOUT: Duration = Duration::from_secs(30);

/// Connects to the first of `addrs` to answer: one attempt every 0.3 s in the
/// given order, each given 30 s. If all fail, the last failure is returned.
///
/// The delay and timeout are the defaults of Twisted's `HostnameEndpoint`,
/// which this replaces.
pub async fn connect(
    transport: &dyn Transport,
    addrs: &[SocketAddr],
    clock: &Clock,
) -> io::Result<BoxedIo> {
    // Runs every attempt concurrently, polling only the ones that woke, and
    // yields each result as it finishes.
    let mut attempts: FuturesUnordered<_> = addrs
        .iter()
        .zip(0..)
        .map(|(&addr, n)| async move {
            // Attempt n starts at n × 0.3 s unless an earlier one has
            // connected, even if earlier ones are still pending or have
            // failed. An address that never answers (dropped packets, a
            // broken IPv6 route) then delays the next by 0.3 s rather than
            // the 30 s timeout, and an address that answers within 0.3 s, as
            // most do, is the only connection opened.
            if n > 0 {
                clock.sleep(ATTEMPT_DELAY * n).await;
            }
            match select(transport.connect(addr), pin!(clock.sleep(CONNECT_TIMEOUT))).await {
                Either::Left((result, _)) => result.map_err(|error| {
                    io::Error::new(
                        error.kind(),
                        format!("connecting to {addr} failed: {error}"),
                    )
                }),
                Either::Right(_) => Err(io::Error::new(
                    io::ErrorKind::TimedOut,
                    format!("connecting to {addr} timed out"),
                )),
            }
        })
        .collect();

    let mut last_error = io::Error::new(io::ErrorKind::NotFound, "no addresses");
    while let Some(result) = attempts.next().await {
        match result {
            Ok(io) => return Ok(io),
            Err(error) => last_error = error,
        }
    }
    Err(last_error)
}

tokio::task_local! {
    /// The attempt a request belongs to and its timeout: hyper hands a connector
    /// only the URI.
    static ATTEMPT: (Arc<AttemptState>, Duration);
}

/// Runs `fut` as part of the attempt with `state` and `timeout`. A connection it
/// opens records notices on `state` and gives up after `timeout`, even if hyper
/// leaves it to finish in the background because the request took another one.
pub async fn with_attempt<F: Future>(
    state: Arc<AttemptState>,
    timeout: Duration,
    fut: F,
) -> F::Output {
    ATTEMPT.scope((state, timeout), fut).await
}

/// Opens TLS connections for hyper's pool. The URI's authority is the server
/// name as written, which is also the pool key; the port defaults to 8448.
#[derive(Clone)]
pub struct Connector {
    inner: Arc<ConnectorInner>,
}

struct ConnectorInner {
    transport: Arc<dyn Transport>,
    resolver: Resolver,
    tls: TlsPolicy,
    clock: Clock,
}

impl Connector {
    pub fn new(
        transport: Arc<dyn Transport>,
        resolver: Resolver,
        tls: TlsPolicy,
        clock: Clock,
    ) -> Self {
        Connector {
            inner: Arc::new(ConnectorInner {
                transport,
                resolver,
                tls,
                clock,
            }),
        }
    }
}

impl tower_service::Service<Uri> for Connector {
    type Response = TlsConnection;
    type Error = ConnectFailure;
    type Future = BoxFuture<'static, Result<TlsConnection, ConnectFailure>>;

    fn poll_ready(&mut self, _: &mut Context<'_>) -> Poll<Result<(), ConnectFailure>> {
        Poll::Ready(Ok(()))
    }

    fn call(&mut self, uri: Uri) -> Self::Future {
        let inner = Arc::clone(&self.inner);
        let (state, timeout) = ATTEMPT
            .try_with(|(state, timeout)| (Arc::clone(state), *timeout))
            .unwrap_or_else(|_| (Arc::default(), CONNECT_TIMEOUT));
        Box::pin(async move {
            match select(
                pin!(inner.connect(&uri, &state)),
                pin!(inner.clock.sleep(timeout)),
            )
            .await
            {
                Either::Left((result, _)) => result,
                Either::Right(_) => Err(ConnectFailure::Connect(io::Error::new(
                    io::ErrorKind::TimedOut,
                    format!("connecting to {uri} timed out"),
                ))),
            }
        })
    }
}

impl ConnectorInner {
    async fn connect(
        &self,
        uri: &Uri,
        state: &AttemptState,
    ) -> Result<TlsConnection, ConnectFailure> {
        let server = uri
            .authority()
            .and_then(|authority| ServerName::parse(authority.as_str()).ok())
            .ok_or_else(|| {
                ConnectFailure::Connect(io::Error::new(
                    io::ErrorKind::InvalidInput,
                    format!("no server name in {uri}"),
                ))
            })?;
        let port = server.port().unwrap_or(DEFAULT_PORT);
        // `host_str` has brackets around an IPv6 address (`[::1]`), which the
        // notices and the TLS name must not have.
        let host = server
            .ip()
            .map_or_else(|| server.host_str().to_owned(), |ip| ip.to_string());
        let failed = |error: &dyn fmt::Display| {
            state.record(Notice::ConnectFailed {
                host: host.clone(),
                port,
                error: error.to_string(),
            })
        };

        let addrs = match server.ip() {
            Some(ip) => vec![SocketAddr::new(ip, port)],
            None => self
                .resolver
                .addresses(&host, port)
                .await
                .inspect_err(|failure| {
                    if let LookupFailure::Blocked(ips) = failure {
                        for &ip in ips {
                            state.record(Notice::AddressBlocked {
                                ip,
                                host: host.clone(),
                            });
                        }
                    }
                    failed(failure)
                })
                .map_err(ConnectFailure::Lookup)?,
        };
        let io = connect(&*self.transport, &addrs, &self.clock)
            .await
            .inspect_err(|error| failed(error))
            .map_err(ConnectFailure::Connect)?;
        // A TLS failure is returned without a `ConnectFailed` notice, which is
        // only for a server that can't be reached. The Twisted client logs the
        // same: its connect succeeds once TCP does, before the handshake, so a
        // TLS failure never gets its "Failed to connect" line.
        let stream = self
            .tls
            .handshake(io, &host)
            .await
            .map_err(ConnectFailure::Tls)?;
        Ok(TlsConnection(TokioIo::new(stream)))
    }
}

/// Why a new connection couldn't be opened. hyper returns it boxed inside its
/// own error.
#[derive(Debug)]
pub enum ConnectFailure {
    Lookup(LookupFailure),
    Connect(io::Error),
    Tls(TlsError),
}

impl ConnectFailure {
    /// An owned copy, as hyper only lends its error's source.
    pub fn to_attempt_failure(&self) -> AttemptFailure {
        let copy = |error: &io::Error| io::Error::new(error.kind(), error.to_string());
        match self {
            ConnectFailure::Lookup(LookupFailure::Failed(error)) => {
                AttemptFailure::Lookup(LookupFailure::Failed(copy(error)))
            }
            ConnectFailure::Lookup(LookupFailure::NoAddresses) => {
                AttemptFailure::Lookup(LookupFailure::NoAddresses)
            }
            ConnectFailure::Lookup(LookupFailure::Blocked(ips)) => {
                AttemptFailure::Lookup(LookupFailure::Blocked(ips.clone()))
            }
            ConnectFailure::Connect(error) => AttemptFailure::Connect(copy(error)),
            ConnectFailure::Tls(error) => AttemptFailure::Tls(error.clone()),
        }
    }
}

impl fmt::Display for ConnectFailure {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            ConnectFailure::Lookup(failure) => failure.fmt(f),
            ConnectFailure::Connect(error) => error.fmt(f),
            ConnectFailure::Tls(error) => error.fmt(f),
        }
    }
}

impl std::error::Error for ConnectFailure {}

/// A TLS connection in the form hyper's pool takes.
pub struct TlsConnection(TokioIo<TlsStream<BoxedIo>>);

impl Connection for TlsConnection {
    fn connected(&self) -> Connected {
        Connected::new()
    }
}

impl hyper::rt::Read for TlsConnection {
    fn poll_read(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: hyper::rt::ReadBufCursor<'_>,
    ) -> Poll<io::Result<()>> {
        Pin::new(&mut self.0).poll_read(cx, buf)
    }
}

impl hyper::rt::Write for TlsConnection {
    fn poll_write(
        mut self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<io::Result<usize>> {
        Pin::new(&mut self.0).poll_write(cx, buf)
    }

    fn poll_flush(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.0).poll_flush(cx)
    }

    fn poll_shutdown(mut self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<io::Result<()>> {
        Pin::new(&mut self.0).poll_shutdown(cx)
    }
}

#[cfg(test)]
mod tests {
    use std::{
        collections::HashMap,
        future::Future,
        sync::Mutex,
        task::{Context, Poll, Waker},
    };

    use async_trait::async_trait;

    use super::*;
    use crate::clock::VirtualTime;

    enum Outcome {
        Connect,
        Fail(io::ErrorKind),
        Hang,
    }

    /// Each address answers `Outcome` after its delay in milliseconds.
    struct FakeTransport {
        time: VirtualTime,
        outcomes: HashMap<SocketAddr, (u64, Outcome)>,
        started: Mutex<Vec<(SocketAddr, u64)>>,
    }

    #[async_trait]
    impl Transport for FakeTransport {
        async fn connect(&self, addr: SocketAddr) -> io::Result<BoxedIo> {
            let clock = Clock::Internal(self.time.clone());
            self.started
                .lock()
                .unwrap()
                .push((addr, clock.now_millis()));
            let (delay, outcome) = &self.outcomes[&addr];
            clock.sleep(Duration::from_millis(*delay)).await;
            match outcome {
                Outcome::Connect => Ok(Box::new(io::Cursor::new(Vec::new()))),
                Outcome::Fail(kind) => Err((*kind).into()),
                Outcome::Hang => futures::future::pending::<io::Result<BoxedIo>>().await,
            }
        }
    }

    fn addr(n: u8) -> SocketAddr {
        SocketAddr::from(([192, 0, 2, n], 8448))
    }

    /// Polls `connect` over `addrs` at each of the times in `steps`, which
    /// all but the last must leave pending.
    fn run(
        outcomes: Vec<(u64, Outcome)>,
        steps: &[u64],
    ) -> (io::Result<BoxedIo>, Vec<(SocketAddr, u64)>) {
        let time = VirtualTime::new(0);
        let addrs: Vec<_> = (1..).map(addr).take(outcomes.len()).collect();
        let transport = FakeTransport {
            time: time.clone(),
            outcomes: addrs.iter().copied().zip(outcomes).collect(),
            started: Mutex::new(Vec::new()),
        };
        let clock = Clock::Internal(time.clone());
        let mut cx = Context::from_waker(Waker::noop());
        let (last, pending) = steps.split_last().unwrap();
        let mut connecting = pin!(connect(&transport, &addrs, &clock));
        for &millis in pending {
            time.set_millis(millis);
            assert!(
                connecting.as_mut().poll(&mut cx).is_pending(),
                "at {millis}"
            );
        }
        time.set_millis(*last);
        let Poll::Ready(result) = connecting.as_mut().poll(&mut cx) else {
            panic!("pending at {last}");
        };
        let started = transport.started.lock().unwrap().clone();
        (result, started)
    }

    #[test]
    fn attempts_are_staggered_in_order() {
        let outcomes = vec![
            (0, Outcome::Hang),
            (0, Outcome::Hang),
            (0, Outcome::Connect),
        ];
        let (result, started) = run(outcomes, &[0, 299, 300, 599, 600]);
        assert!(result.is_ok());
        assert_eq!(started, [(addr(1), 0), (addr(2), 300), (addr(3), 600)]);
    }

    /// The first address fails last, at 500 ms, so its error is the one
    /// returned.
    #[test]
    fn the_last_failure_is_returned() {
        let outcomes = vec![
            (500, Outcome::Fail(io::ErrorKind::ConnectionRefused)),
            (100, Outcome::Fail(io::ErrorKind::ConnectionReset)),
        ];
        let (result, _) = run(outcomes, &[0, 300, 400, 499, 500]);
        assert_eq!(
            result.err().unwrap().kind(),
            io::ErrorKind::ConnectionRefused
        );
    }

    #[test]
    fn each_attempt_times_out_after_30_seconds() {
        let (result, _) = run(vec![(0, Outcome::Hang)], &[0, 29_999, 30_000]);
        assert_eq!(result.err().unwrap().kind(), io::ErrorKind::TimedOut);
    }
}
