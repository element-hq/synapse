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

//! Signs federation requests and sends them, without retrying.

use std::{sync::Arc, time::Duration};

use bytes::Bytes;
use http::{
    header::{AUTHORIZATION, CONTENT_LENGTH, HOST, USER_AGENT},
    uri::PathAndQuery,
    HeaderName, HeaderValue, Method, Request, Uri,
};
use http_body_util::Full;

use crate::federation_client::{
    engine::{Engine, HttpResponse},
    error::AttemptFailure,
    ip_policy::IpPolicy,
    notices::{AttemptState, Notice},
    server_name::ServerName,
    signing::{RequestSigner, SigningInput},
};

/// A federation request to sign and send.
pub struct AttemptRequest {
    pub method: Method,
    pub destination: ServerName,
    pub path_and_query: PathAndQuery,
    /// Must be canonical JSON, the form in which the receiving server checks
    /// the signature.
    pub body: Option<Bytes>,
    /// Additional headers, such as `Content-Type`, sent in this order. Must not
    /// include `Authorization`, `Content-Length` or `Host`, which
    /// [`Client::attempt`] sets. A `User-Agent` here replaces the client's own.
    pub headers: Vec<(HeaderName, HeaderValue)>,
    pub timeout: Duration,
}

/// Sends signed federation requests from one homeserver, reusing connections
/// between them.
pub struct Client {
    signer: Arc<RequestSigner>,
    engine: Engine,
    ip_policy: IpPolicy,
    user_agent: HeaderValue,
}

impl Client {
    pub fn new(
        signer: Arc<RequestSigner>,
        engine: Engine,
        ip_policy: IpPolicy,
        user_agent: HeaderValue,
    ) -> Self {
        Client {
            signer,
            engine,
            ip_policy,
            user_agent,
        }
    }

    /// Signs `request`, sends it once and reads the whole response. An IP literal
    /// that the IP policy blocks is refused without connecting.
    ///
    /// `state` collects what happens on the way, whether or not this succeeds.
    pub async fn attempt(
        &self,
        request: AttemptRequest,
        state: &Arc<AttemptState>,
    ) -> Result<HttpResponse, AttemptFailure> {
        let destination = request.destination.as_str();
        if let Some(ip) = request.destination.ip() {
            if self.ip_policy.blocks(ip) {
                state.record([Notice::IpBlocked { ip }]);
                return Err(AttemptFailure::IpBlocked);
            }
        }

        let authorization = self
            .signer
            .authorization(&SigningInput {
                method: request.method.as_str(),
                uri: request.path_and_query.as_str(),
                destination: Some(destination),
                destination_is: None,
                content: request.body.as_deref(),
            })
            .map_err(invalid)?;

        // The authority is the destination as written, which is hyper's pool key.
        let uri = Uri::builder()
            .scheme("matrix-federation")
            .authority(destination)
            .path_and_query(request.path_and_query)
            .build()
            .map_err(invalid)?;
        let content_length = match &request.body {
            Some(body) => Some(body.len()),
            None if matches!(request.method, Method::PUT | Method::POST) => Some(0),
            None => None,
        };
        let mut http_request = Request::new(Full::new(request.body.unwrap_or_default()));
        *http_request.method_mut() = request.method;
        *http_request.uri_mut() = uri;

        // In the order Twisted writes them. hyper writes a length it sets
        // itself last, and none for a body-less PUT or POST.
        let headers = http_request.headers_mut();
        if let Some(length) = content_length {
            headers.insert(CONTENT_LENGTH, HeaderValue::from(length));
        }
        for (name, value) in request.headers {
            headers.append(name, value);
        }
        headers.insert(AUTHORIZATION, authorization);
        headers.insert(HOST, HeaderValue::from_str(destination).map_err(invalid)?);
        if !headers.contains_key(USER_AGENT) {
            headers.insert(USER_AGENT, self.user_agent.clone());
        }

        self.engine.send(http_request, request.timeout, state).await
    }
}

/// The failure for a request that can't be signed or built.
fn invalid(error: impl std::fmt::Display) -> AttemptFailure {
    AttemptFailure::Invalid(error.to_string())
}

#[cfg(test)]
mod tests {
    use std::{
        collections::{HashMap, VecDeque},
        future::Future,
        io,
        net::SocketAddr,
        sync::{
            atomic::{AtomicUsize, Ordering::SeqCst},
            Mutex,
        },
    };

    use async_trait::async_trait;
    use tokio::{
        io::{duplex, AsyncRead, AsyncReadExt, AsyncWriteExt, DuplexStream},
        sync::oneshot,
    };
    use tokio_rustls::TlsAcceptor;

    use super::*;
    use crate::{
        clock::{Clock, VirtualTime},
        federation_client::{
            connector::Connector,
            dns::{AddrLookup, LookupFailure, Resolver},
            error::Phase,
            ip_policy::IpSet,
            notices::Notice,
            tls::{
                testing::{config, server_for},
                TlsPolicy,
            },
            transport::{BoxedIo, Transport},
        },
    };

    const OK: &[u8] = b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\n{}";

    /// How the server answers one request.
    enum Reply {
        Send(&'static [u8]),
        /// Sends what arrives on the channel.
        Later(oneshot::Receiver<&'static [u8]>),
        /// Closes the connection without answering.
        Close,
    }

    /// Every connection is TLS for `example.com`, signed by the test CA. Each
    /// request gets the next reply, or `OK`.
    #[derive(Default)]
    struct Server {
        replies: Mutex<VecDeque<Reply>>,
        /// The connection number and raw bytes of each request.
        requests: Mutex<Vec<(usize, Vec<u8>)>>,
        connects: AtomicUsize,
        /// Connections the server saw closed.
        closed: AtomicUsize,
        refuse_connects: bool,
        /// Connect number n waits for its gate, and is refused if the gate's
        /// sender is dropped.
        gates: Mutex<HashMap<usize, oneshot::Receiver<()>>>,
        /// Connects refused by their gate.
        gate_refusals: AtomicUsize,
        /// Connections that never answer the TLS handshake.
        stalls: Mutex<Vec<usize>>,
        /// The address of each connect.
        addrs: Mutex<Vec<SocketAddr>>,
    }

    impl Server {
        fn reply(&self, reply: Reply) {
            self.replies.lock().unwrap().push_back(reply);
        }

        fn requests(&self) -> Vec<(usize, String)> {
            let requests = self.requests.lock().unwrap();
            requests
                .iter()
                .map(|(n, bytes)| (*n, String::from_utf8_lossy(bytes).into_owned()))
                .collect()
        }

        async fn serve(self: Arc<Self>, n: usize, mut io: DuplexStream) {
            if self.stalls.lock().unwrap().contains(&n) {
                let mut buf = [0; 1024];
                while io.read(&mut buf).await.is_ok_and(|read| read > 0) {}
                self.closed.fetch_add(1, SeqCst);
                return;
            }
            let server = server_for(&["example.com", "10.1.0.1", "::1"]);
            let Ok(mut tls) = TlsAcceptor::from(server).accept(io).await else {
                return;
            };
            loop {
                let Some(request) = read_request(&mut tls).await else {
                    self.closed.fetch_add(1, SeqCst);
                    return;
                };
                self.requests.lock().unwrap().push((n, request));
                let reply = self.replies.lock().unwrap().pop_front();
                let bytes = match reply.unwrap_or(Reply::Send(OK)) {
                    Reply::Send(bytes) => bytes,
                    Reply::Later(bytes) => bytes.await.unwrap(),
                    Reply::Close => return,
                };
                if tls.write_all(bytes).await.is_err() {
                    return;
                }
            }
        }
    }

    async fn read_request(io: &mut (impl AsyncRead + Unpin)) -> Option<Vec<u8>> {
        let mut request = Vec::new();
        while !request.ends_with(b"\r\n\r\n") {
            let mut byte = [0];
            if io.read(&mut byte).await.ok()? == 0 {
                return None;
            }
            request.push(byte[0]);
        }
        let head = String::from_utf8_lossy(&request).to_ascii_lowercase();
        let length = head
            .lines()
            .find_map(|line| line.strip_prefix("content-length: "))
            .map_or(0, |length| length.parse().unwrap());
        let mut body = vec![0; length];
        io.read_exact(&mut body).await.ok()?;
        request.extend(body);
        Some(request)
    }

    struct Network(Arc<Server>);

    #[async_trait]
    impl Transport for Network {
        async fn connect(&self, addr: SocketAddr) -> io::Result<BoxedIo> {
            self.0.addrs.lock().unwrap().push(addr);
            let n = self.0.connects.fetch_add(1, SeqCst);
            if self.0.refuse_connects {
                return Err(io::ErrorKind::ConnectionRefused.into());
            }
            let gate = self.0.gates.lock().unwrap().remove(&n);
            if let Some(gate) = gate {
                if gate.await.is_err() {
                    self.0.gate_refusals.fetch_add(1, SeqCst);
                    return Err(io::ErrorKind::ConnectionRefused.into());
                }
            }
            let (client, server) = duplex(1 << 16);
            tokio::spawn(Arc::clone(&self.0).serve(n, server));
            Ok(Box::new(client))
        }
    }

    /// `nowhere.example` has no addresses and `blocked.example` is 10.0.0.1;
    /// every other name is 192.0.2.1.
    struct Dns;

    #[async_trait]
    impl AddrLookup for Dns {
        async fn lookup(&self, host: &str, port: u16) -> io::Result<Vec<SocketAddr>> {
            Ok(match host {
                "nowhere.example" => vec![],
                "blocked.example" => vec![SocketAddr::from(([10, 0, 0, 1], port))],
                _ => vec![SocketAddr::from(([192, 0, 2, 1], port))],
            })
        }
    }

    fn ip_policy() -> IpPolicy {
        IpPolicy {
            blocklist: IpSet::from_cidrs(["10.0.0.0/8"]).unwrap(),
            allowlist: IpSet::from_cidrs(["10.1.0.0/16"]).unwrap(),
        }
    }

    fn client(server: &Arc<Server>, time: &VirtualTime) -> Client {
        let clock = Clock::Internal(time.clone());
        let connector = Connector::new(
            Arc::new(Network(Arc::clone(server))),
            Resolver::new(Arc::new(Dns), ip_policy()),
            TlsPolicy::new(config()).unwrap(),
            clock.clone(),
        );
        Client::new(
            Arc::new(
                RequestSigner::new(
                    "origin.example".to_owned(),
                    "ed25519:a".to_owned(),
                    &[7; 32],
                )
                .unwrap(),
            ),
            Engine::new(connector, clock),
            ip_policy(),
            HeaderValue::from_static("Synapse/test"),
        )
    }

    fn get(destination: &str) -> AttemptRequest {
        AttemptRequest {
            method: Method::GET,
            destination: ServerName::parse(destination).unwrap(),
            path_and_query: PathAndQuery::from_static("/_matrix/federation/v1/version"),
            body: None,
            headers: vec![],
            timeout: Duration::from_secs(60),
        }
    }

    fn run<F: Future>(fut: F) -> F::Output {
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
            .block_on(fut)
    }

    /// Lets the other tasks run until `done`.
    async fn until(done: impl Fn() -> bool) {
        for _ in 0..100_000 {
            if done() {
                return;
            }
            tokio::task::yield_now().await;
        }
        panic!("gave up waiting");
    }

    #[test]
    fn sends_a_signed_request_and_reads_the_response() {
        let server = Arc::new(Server::default());
        server.reply(Reply::Send(
            b"HTTP/1.1 202 Custom\r\nContent-Type: application/json\r\nContent-Length: 4\r\n\r\n{\"a\"",
        ));
        let client = client(&server, &VirtualTime::new(0));
        let request = AttemptRequest {
            method: Method::PUT,
            body: Some(Bytes::from_static(b"{}")),
            headers: vec![
                (
                    HeaderName::from_static("content-type"),
                    HeaderValue::from_static("application/json"),
                ),
                (
                    HeaderName::from_static("user-agent"),
                    HeaderValue::from_static("Synapse/caller"),
                ),
            ],
            ..get("example.com")
        };
        let state = Arc::new(AttemptState::default());
        let response = run(client.attempt(request, &state)).unwrap();

        assert_eq!(response.status, 202);
        assert_eq!(response.reason, "Custom");
        assert_eq!(response.headers["content-type"], "application/json");
        assert_eq!(response.body, "{\"a\"");
        assert!(state.headers_reached.load(SeqCst));

        let requests = server.requests();
        let (head, body) = requests[0].1.split_once("\r\n\r\n").unwrap();
        let lines: Vec<_> = head.lines().collect();
        assert_eq!(lines[0], "PUT /_matrix/federation/v1/version HTTP/1.1");
        // Title case, in Twisted's order.
        let names: Vec<_> = lines[1..]
            .iter()
            .map(|line| line.split_once(": ").unwrap().0)
            .collect();
        assert_eq!(
            names,
            [
                "Content-Length",
                "Content-Type",
                "User-Agent",
                "Authorization",
                "Host"
            ]
        );
        assert_eq!(lines[1], "Content-Length: 2");
        assert!(
            lines[4].starts_with("Authorization: X-Matrix "),
            "{}",
            lines[4]
        );
        assert!(
            lines[4].contains("destination=\"example.com\""),
            "{}",
            lines[4]
        );
        assert_eq!(lines[5], "Host: example.com");
        assert_eq!(body, "{}");
    }

    #[test]
    fn adds_the_user_agent_and_a_zero_length_to_a_body_less_post() {
        let server = Arc::new(Server::default());
        server.reply(Reply::Send(b"HTTP/1.1 200\r\nContent-Length: 0\r\n\r\n"));
        let client = client(&server, &VirtualTime::new(0));
        let request = AttemptRequest {
            method: Method::POST,
            ..get("example.com:8448")
        };
        let response = run(client.attempt(request, &Arc::default())).unwrap();
        // Twisted also reads a missing phrase as empty.
        assert_eq!(response.reason, "");

        let request = &server.requests()[0].1;
        assert!(
            request.contains("\r\nHost: example.com:8448\r\n"),
            "{request}"
        );
        assert!(
            request.contains("\r\nUser-Agent: Synapse/test\r\n"),
            "{request}"
        );
        assert!(request.contains("\r\nContent-Length: 0\r\n"), "{request}");

        let request = AttemptRequest {
            method: Method::PUT,
            body: Some(Bytes::new()),
            ..get("example.com:8448")
        };
        run(client.attempt(request, &Arc::default())).unwrap();
        let request = &server.requests()[1].1;
        assert!(request.contains("\r\nContent-Length: 0\r\n"), "{request}");
    }

    #[test]
    fn reuses_a_connection_for_the_same_destination_as_written() {
        let server = Arc::new(Server::default());
        let client = client(&server, &VirtualTime::new(0));
        run(async {
            for destination in ["example.com", "example.com", "example.com:8448"] {
                client
                    .attempt(get(destination), &Arc::default())
                    .await
                    .unwrap();
            }
        });
        // Twisted's pool also keys on the name as written.
        let connections: Vec<_> = server.requests().iter().map(|(n, _)| *n).collect();
        assert_eq!(connections, [0, 0, 1]);
    }

    #[test]
    #[expect(
        clippy::disallowed_methods,
        reason = "hyper's pool runs on tokio's timer, not on `Clock`"
    )]
    fn closes_an_idle_connection_after_two_minutes() {
        let server = Arc::new(Server::default());
        let client = client(&server, &VirtualTime::new(0));
        run(async {
            // hyper's pool runs on tokio's timer.
            tokio::time::pause();
            client
                .attempt(get("example.com"), &Arc::default())
                .await
                .unwrap();
            tokio::time::sleep(Duration::from_secs(119)).await;
            assert_eq!(server.closed.load(SeqCst), 0);
            client
                .attempt(get("example.com"), &Arc::default())
                .await
                .unwrap();
            assert_eq!(server.connects.load(SeqCst), 1);
            // Closed in the background, without another request.
            tokio::time::sleep(Duration::from_secs(241)).await;
            until(|| server.closed.load(SeqCst) == 1).await;
        });
    }

    #[test]
    fn keeps_five_idle_connections_per_host() {
        let server = Arc::new(Server::default());
        let mut senders = Vec::new();
        for _ in 0..6 {
            let (send, receive) = oneshot::channel();
            server.reply(Reply::Later(receive));
            senders.push(send);
        }
        let client = client(&server, &VirtualTime::new(0));
        run(async {
            let states: Vec<Arc<AttemptState>> = (0..6).map(|_| Arc::default()).collect();
            let attempts = futures::future::join_all(
                states
                    .iter()
                    .map(|state| client.attempt(get("example.com"), state)),
            );
            let release = async {
                until(|| server.requests().len() == 6).await;
                for send in senders {
                    send.send(OK).unwrap();
                }
            };
            let (results, ()) = futures::join!(attempts, release);
            assert!(results.iter().all(Result::is_ok));
            until(|| server.closed.load(SeqCst) == 1).await;
        });
        assert_eq!(server.connects.load(SeqCst), 6);
    }

    /// A request that is still connecting takes a connection that another request
    /// returns to the pool, so it doesn't wait for a handshake it no longer
    /// needs. Its own connect finishes in the background and joins the pool, so
    /// a later request can use it.
    #[test]
    fn takes_a_returned_connection_while_connecting() {
        let server = Arc::new(Server::default());
        let (first_reply, receive) = oneshot::channel();
        server.reply(Reply::Later(receive));
        let (open_gate, gate) = oneshot::channel();
        server.gates.lock().unwrap().insert(1, gate);
        let client = client(&server, &VirtualTime::new(0));
        let (first_state, second_state) = (Arc::default(), Arc::default());
        run(async {
            let first = client.attempt(get("example.com"), &first_state);
            let second = async {
                until(|| server.requests().len() == 1).await;
                client.attempt(get("example.com"), &second_state).await
            };
            let release = async {
                until(|| server.connects.load(SeqCst) == 2).await;
                first_reply.send(OK).unwrap();
            };
            let (first, second, ()) = futures::join!(first, second, release);
            first.unwrap();
            second.unwrap();
            let connections: Vec<_> = server.requests().iter().map(|(n, _)| *n).collect();
            assert_eq!(connections, [0, 0]);

            open_gate.send(()).unwrap();
            client
                .attempt(get("example.com"), &Arc::default())
                .await
                .unwrap();
            client
                .attempt(get("example.com"), &Arc::default())
                .await
                .unwrap();
        });
        assert_eq!(server.connects.load(SeqCst), 2);
    }

    /// A connect left in the background fails while its request is still waiting
    /// for a response on the connection it took instead.
    #[test]
    fn a_failed_background_connect_is_not_logged() {
        let server = Arc::new(Server::default());
        let (first_reply, receive) = oneshot::channel();
        server.reply(Reply::Later(receive));
        let (second_reply, receive) = oneshot::channel();
        server.reply(Reply::Later(receive));
        let (gate_sender, gate) = oneshot::channel();
        server.gates.lock().unwrap().insert(1, gate);
        let client = client(&server, &VirtualTime::new(0));
        let (first_state, second_state) = (Arc::default(), Arc::default());
        run(async {
            let first = client.attempt(get("example.com"), &first_state);
            let second = async {
                until(|| server.requests().len() == 1).await;
                client.attempt(get("example.com"), &second_state).await
            };
            let steps = async {
                // The second request starts its own connect, then takes the
                // first's connection.
                until(|| server.connects.load(SeqCst) == 2).await;
                first_reply.send(OK).unwrap();
                until(|| server.requests().len() == 2).await;
                // Its connect fails before its response arrives.
                drop(gate_sender);
                until(|| server.gate_refusals.load(SeqCst) == 1).await;
                second_reply.send(OK).unwrap();
            };
            let (first, second, ()) = futures::join!(first, second, steps);
            first.unwrap();
            second.unwrap();
        });
        let connections: Vec<_> = server.requests().iter().map(|(n, _)| *n).collect();
        assert_eq!(connections, [0, 0]);
        assert_eq!(second_state.take_notices(), []);
    }

    #[test]
    fn times_out_before_headers() {
        let server = Arc::new(Server::default());
        let (_never, receive) = oneshot::channel();
        server.reply(Reply::Later(receive));
        let time = VirtualTime::new(0);
        let client = client(&server, &time);
        let state = Arc::new(AttemptState::default());
        let result = run(async {
            let attempt = client.attempt(get("example.com"), &state);
            let advance = async {
                until(|| server.requests().len() == 1).await;
                time.set_millis(59_999);
                tokio::task::yield_now().await;
                time.set_millis(60_000);
            };
            futures::join!(attempt, advance).0
        });
        assert!(
            matches!(result, Err(AttemptFailure::Timeout(Phase::BeforeHeaders))),
            "{result:?}"
        );
        assert!(!state.headers_reached.load(SeqCst));
    }

    #[test]
    fn times_out_reading_the_body() {
        let server = Arc::new(Server::default());
        server.reply(Reply::Send(
            b"HTTP/1.1 200 OK\r\nContent-Length: 10\r\n\r\n{}",
        ));
        let time = VirtualTime::new(0);
        let client = client(&server, &time);
        let state = Arc::new(AttemptState::default());
        let result = run(async {
            let attempt = client.attempt(get("example.com"), &state);
            let advance = async {
                until(|| state.headers_reached.load(SeqCst)).await;
                time.set_millis(60_000);
            };
            futures::join!(attempt, advance).0
        });
        assert!(
            matches!(result, Err(AttemptFailure::Timeout(Phase::Body))),
            "{result:?}"
        );
    }

    #[test]
    fn a_closed_connection_before_headers_is_lost() {
        let server = Arc::new(Server::default());
        server.reply(Reply::Close);
        let client = client(&server, &VirtualTime::new(0));
        let result = run(client.attempt(get("example.com"), &Arc::default()));
        assert!(
            matches!(
                result,
                Err(AttemptFailure::ConnectionLost(Phase::BeforeHeaders, _))
            ),
            "{result:?}"
        );
    }

    #[test]
    fn failed_lookups_and_connects_are_logged_and_tls_failures_are_not() {
        let refusing = Arc::new(Server {
            refuse_connects: true,
            ..Server::default()
        });
        let server = Arc::new(Server::default());
        /// The server, the destination, the expected failure, and the error
        /// logged as a failed connect, if any.
        type Case<'a> = (
            &'a Arc<Server>,
            &'a str,
            fn(&AttemptFailure) -> bool,
            Option<&'a str>,
        );
        let cases: [Case; 3] = [
            (
                &server,
                "nowhere.example",
                |failure| matches!(failure, AttemptFailure::Lookup(LookupFailure::NoAddresses)),
                Some("no addresses"),
            ),
            (
                &refusing,
                "example.com",
                |failure| matches!(failure, AttemptFailure::Connect(error) if error.kind() == io::ErrorKind::ConnectionRefused),
                Some("connecting to 192.0.2.1:8448 failed: connection refused"),
            ),
            (
                &server,
                "other.example",
                |failure| matches!(failure, AttemptFailure::Tls(_)),
                None,
            ),
        ];
        for (server, destination, expected, logged) in cases {
            let client = client(server, &VirtualTime::new(0));
            let state = Arc::new(AttemptState::default());
            let result = run(client.attempt(get(destination), &state));
            let failure = result.err().unwrap();
            assert!(expected(&failure), "{destination}: {failure:?}");
            let expected_notices = Vec::from_iter(logged.map(|error| Notice::ConnectFailed {
                host: destination.to_owned(),
                port: 8448,
                error: error.to_owned(),
            }));
            assert_eq!(state.take_notices(), expected_notices, "{destination}");
        }
        // Nothing is sent to a server whose certificate fails.
        assert_eq!(server.requests(), []);
    }

    /// The header value read, or `None` for a refused response. Twisted's
    /// column is what Twisted 26.10.0's `HTTPClientParser` gave on the same
    /// bytes; where the columns differ, it's a known difference.
    #[test]
    fn parses_malformed_responses_close_to_twisted() {
        /// `X-A: v`, then `n - 1` more.
        fn many(n: usize) -> String {
            let more: String = (1..n).map(|i| format!("X-{i}: v\r\n")).collect();
            format!("X-A: v\r\n{more}")
        }
        #[rustfmt::skip]
        let cases: Vec<(&str, String, Option<&str>, Option<&str>)> = vec![
            // name, headers, Twisted, here
            ("folded", "X-A: a\r\n b\r\n".into(), Some("a b"), Some("a b")),
            ("folded_tab", "X-A: a\r\n\tb\r\n".into(), Some("a\tb"), Some("a b")),
            ("space_before_colon", "X-A : a\r\n".into(), None, None),
            ("no_colon", "no colon here\r\n".into(), None, None),
            ("bad_name_char", "X(A): a\r\n".into(), None, None),
            ("empty_name", ": a\r\n".into(), None, None),
            ("control_in_value", "X-A: a\x01b\r\n".into(), Some("a\x01b"), None),
            ("nul_in_value", "X-A: a\x00b\r\n".into(), Some("a\x00b"), None),
            ("headers_100", many(99), Some("v"), Some("v")),
            ("headers_101", many(100), Some("v"), None),
        ];
        let mut mismatches = Vec::new();
        for (name, headers, _twisted, expected) in cases {
            let response = format!("HTTP/1.1 200 OK\r\n{headers}Content-Length: 0\r\n\r\n");
            let server = Arc::new(Server::default());
            server.reply(Reply::Send(Box::leak(
                response.into_bytes().into_boxed_slice(),
            )));
            let client = client(&server, &VirtualTime::new(0));
            let result = run(client.attempt(get("example.com"), &Arc::default()));
            let got = result.ok().map(|response| {
                let value = response.headers.get("x-a");
                value.map_or_else(String::new, |value| {
                    String::from_utf8_lossy(value.as_bytes()).into_owned()
                })
            });
            if got.as_deref() != expected {
                mismatches.push(format!("{name}: {got:?}, expected {expected:?}"));
            }
        }
        assert!(mismatches.is_empty(), "{mismatches:#?}");
    }

    #[test]
    fn a_blocked_answer_is_logged_and_refused_without_connecting() {
        let server = Arc::new(Server::default());
        let client = client(&server, &VirtualTime::new(0));
        let state = Arc::new(AttemptState::default());
        let result = run(client.attempt(get("blocked.example"), &state));
        assert!(
            matches!(
                result,
                Err(AttemptFailure::Lookup(LookupFailure::Blocked(_)))
            ),
            "{result:?}"
        );
        assert_eq!(
            state.take_notices(),
            [
                Notice::AddressBlocked {
                    ip: "10.0.0.1".parse().unwrap(),
                    host: "blocked.example".to_owned(),
                },
                Notice::ConnectFailed {
                    host: "blocked.example".to_owned(),
                    port: 8448,
                    error: "an address is blocked".to_owned(),
                },
            ]
        );
        assert_eq!(server.connects.load(SeqCst), 0);
    }

    #[test]
    fn a_blocked_ip_literal_is_refused_without_connecting() {
        let server = Arc::new(Server::default());
        let client = client(&server, &VirtualTime::new(0));
        let state = Arc::new(AttemptState::default());
        let result = run(client.attempt(get("10.0.0.1"), &state));
        assert!(
            matches!(result, Err(AttemptFailure::IpBlocked)),
            "{result:?}"
        );
        assert_eq!(
            state.take_notices(),
            [Notice::IpBlocked {
                ip: "10.0.0.1".parse().unwrap()
            }]
        );
        assert_eq!(server.connects.load(SeqCst), 0);

        for (destination, addr) in [("10.1.0.1", "10.1.0.1:8448"), ("[::1]:8449", "[::1]:8449")] {
            run(client.attempt(get(destination), &Arc::default())).unwrap();
            let host = format!("\r\nHost: {destination}\r\n");
            assert!(
                server.requests().last().unwrap().1.contains(&host),
                "{destination}"
            );
            assert_eq!(
                server.addrs.lock().unwrap().last().unwrap().to_string(),
                addr
            );
        }
    }

    /// A connect left running after its request took another connection still ends
    /// at that request's timeout. Otherwise a server that stalls the TLS
    /// handshake would hold the socket open forever.
    #[test]
    fn a_connect_left_over_from_the_pool_race_is_bounded() {
        let server = Arc::new(Server::default());
        // Connection 0 answers when the test says so, and connection 1 stalls in
        // the TLS handshake.
        let (first_reply, receive) = oneshot::channel();
        server.reply(Reply::Later(receive));
        server.stalls.lock().unwrap().push(1);
        let time = VirtualTime::new(0);
        let client = client(&server, &time);
        let (first_state, second_state) = (Arc::default(), Arc::default());
        run(async {
            // The first request occupies connection 0.
            let first = client.attempt(get("example.com"), &first_state);
            // The second finds no idle connection, so it opens connection 1.
            let second = async {
                until(|| server.requests().len() == 1).await;
                client.attempt(get("example.com"), &second_state).await
            };
            // Once connection 1 is being opened, the first request is answered and
            // returns connection 0 to the pool.
            let release = async {
                until(|| server.connects.load(SeqCst) == 2).await;
                first_reply.send(OK).unwrap();
            };
            let (first, second, ()) = futures::join!(first, second, release);
            // Both succeed on connection 0, and connection 1 is still stalled.
            first.unwrap();
            second.unwrap();
            assert_eq!(server.closed.load(SeqCst), 0);

            // At the second request's timeout, connection 1 is closed.
            time.set_millis(60_000);
            until(|| server.closed.load(SeqCst) == 1).await;
        });
    }
}
