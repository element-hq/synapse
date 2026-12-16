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

//! SRV lookups with hickory, configured from `resolv.conf`.

use std::{
    fs, io,
    net::Ipv4Addr,
    path::{Path, PathBuf},
    sync::{Arc, Mutex},
    time::{Duration, SystemTime},
};

use async_trait::async_trait;
use hickory_resolver::{
    config::{NameServerConfig, ResolveHosts, ResolverConfig, ResolverOpts},
    net::{runtime::TokioRuntimeProvider, DnsError, NetError},
    proto::{op::ResponseCode, rr::RData},
    system_conf::parse_resolv_conf,
    TokioResolver,
};

use super::{SrvError, SrvLookup, SrvRecord};
use crate::clock::Clock;

/// How often `resolv.conf`'s mtime is checked, as Twisted does.
const RELOAD_INTERVAL: Duration = Duration::from_secs(60);

/// Queries the nameservers in `resolv.conf`, rebuilding the resolver when the
/// file changes.
pub struct HickorySrvLookup {
    path: PathBuf,
    clock: Clock,
    state: Mutex<State>,
}

/// The resolver built from the file, and what decides when to rebuild it.
struct State {
    resolver: Arc<TokioResolver>,
    /// The file's mtime when `resolver` was built.
    mtime: Option<SystemTime>,
    checked_at: SystemTime,
}

impl HickorySrvLookup {
    pub fn new(path: impl Into<PathBuf>, clock: Clock) -> Self {
        let path = path.into();
        let (resolver, mtime) = load(&path, log::Level::Warn);
        let checked_at = clock.now();
        HickorySrvLookup {
            path,
            clock,
            state: Mutex::new(State {
                resolver,
                mtime,
                checked_at,
            }),
        }
    }

    /// The resolver for the file, rebuilt first if the file's mtime changed.
    /// The mtime is checked at most once per [`RELOAD_INTERVAL`].
    fn resolver(&self) -> Arc<TokioResolver> {
        let now = self.clock.now();
        let mut state = self.state.lock().expect("lock poisoned");
        let due = now
            .duration_since(state.checked_at)
            .is_ok_and(|elapsed| elapsed >= RELOAD_INTERVAL);
        if due {
            state.checked_at = now;
            if mtime(&self.path) != state.mtime {
                (state.resolver, state.mtime) = load(&self.path, log::Level::Debug);
            }
        }
        state.resolver.clone()
    }
}

#[async_trait]
impl SrvLookup for HickorySrvLookup {
    /// Queries `resolv.conf`'s nameservers for the SRV records of `name`,
    /// keeping only the SRV records in the answer.
    async fn query(&self, name: &str) -> Result<Vec<SrvRecord>, SrvError> {
        let lookup = match self.resolver().srv_lookup(name).await {
            Ok(lookup) => lookup,
            // hickory reports an empty NOERROR answer as `NoRecordsFound`, as it
            // does NXDOMAIN. It is an answer with no records.
            Err(NetError::Dns(DnsError::NoRecordsFound(no_records)))
                if no_records.response_code == ResponseCode::NoError =>
            {
                return Ok(Vec::new())
            }
            Err(error) => return Err(srv_error(error)),
        };
        Ok(lookup
            .answers()
            .iter()
            .filter_map(|record| match &record.data {
                RData::SRV(srv) => Some(SrvRecord {
                    target: srv.target.to_ascii(),
                    port: srv.port,
                    priority: srv.priority,
                    weight: srv.weight,
                }),
                _ => None,
            })
            .collect())
    }
}

/// The file's modification time, or `None` if it can't be read.
fn mtime(path: &Path) -> Option<SystemTime> {
    fs::metadata(path).and_then(|meta| meta.modified()).ok()
}

/// A resolver for the file at `path`, and the file's mtime.
///
/// A file hickory can't use, such as a missing one or one with no
/// nameservers, gives 127.0.0.1 with glibc's default options, as Twisted does, and a
/// log line at `level`.
fn load(path: &Path, level: log::Level) -> (Arc<TokioResolver>, Option<SystemTime>) {
    let mtime = mtime(path);
    let (config, opts) = fs::read(path)
        .map_err(NetError::from)
        .and_then(parse_resolv_conf)
        .unwrap_or_else(|error| {
            log::log!(
                level,
                "Using 127.0.0.1 for SRV lookups, as {} is unusable: {error}",
                path.display()
            );
            let localhost = NameServerConfig::udp_and_tcp(Ipv4Addr::LOCALHOST.into());
            let config = ResolverConfig::from_parts(None, vec![], vec![localhost]);
            let mut opts = ResolverOpts::default();
            opts.edns0 = false;
            (config, opts)
        });
    (Arc::new(build(config, opts)), mtime)
}

/// A resolver for `config`, with the options every SRV lookup uses.
fn build(config: ResolverConfig, mut opts: ResolverOpts) -> TokioResolver {
    // Negative answers aren't cached, as in Twisted, so new SRV records are
    // seen on the next lookup.
    opts.negative_max_ttl = Some(Duration::ZERO);
    // The hosts file has no SRV records.
    opts.use_hosts_file = ResolveHosts::Never;
    TokioResolver::builder_with_config(config, TokioRuntimeProvider::default())
        .with_options(opts)
        .build()
        .expect("a resolver without TLS or DNSSEC always builds")
}

/// The kind of a hickory failure that the resolver acts on.
fn srv_error(error: NetError) -> SrvError {
    match error {
        NetError::Dns(DnsError::NoRecordsFound(_)) => SrvError::NoRecords,
        NetError::Dns(DnsError::ResponseCode(code)) => SrvError::Rcode(code.into()),
        NetError::Timeout => SrvError::Timeout,
        error => SrvError::Io(io::Error::other(error)),
    }
}

#[cfg(test)]
mod tests {
    use std::{
        fs::File,
        net::{SocketAddr, UdpSocket},
        thread,
        time::UNIX_EPOCH,
    };

    use hickory_resolver::{
        config::ConnectionConfig,
        proto::{
            op::Message,
            rr::{
                rdata::{A, SOA, SRV},
                Name, Record,
            },
        },
    };

    use super::*;
    use crate::clock::VirtualTime;

    /// A nameserver on 127.0.0.1 that answers with `respond`, and logs each
    /// query's name.
    fn stub(respond: fn(&Message) -> Message) -> (NameServerConfig, Log) {
        let socket = UdpSocket::bind("127.0.0.1:0").unwrap();
        let addr: SocketAddr = socket.local_addr().unwrap();
        let log = Log::default();
        let queries = Arc::clone(&log);
        thread::spawn(move || {
            let mut buf = [0; 512];
            while let Ok((len, peer)) = socket.recv_from(&mut buf) {
                let query = Message::from_vec(&buf[..len]).unwrap();
                let name = query.queries[0].name().to_ascii();
                queries.lock().unwrap().push(name);
                socket
                    .send_to(&respond(&query).to_vec().unwrap(), peer)
                    .unwrap();
            }
        });
        (nameserver(addr.port()), log)
    }

    /// A nameserver that never answers, while the socket lives.
    fn silent() -> (NameServerConfig, UdpSocket) {
        let socket = UdpSocket::bind("127.0.0.1:0").unwrap();
        (nameserver(socket.local_addr().unwrap().port()), socket)
    }

    fn nameserver(port: u16) -> NameServerConfig {
        let mut connection = ConnectionConfig::udp();
        connection.port = port;
        let mut nameserver = NameServerConfig::udp(Ipv4Addr::LOCALHOST.into());
        nameserver.connections = vec![connection];
        nameserver
    }

    type Log = Arc<Mutex<Vec<String>>>;

    fn response(query: &Message, code: ResponseCode) -> Message {
        let mut response = Message::response(query.metadata.id, query.metadata.op_code);
        response.metadata.response_code = code;
        response.add_query(query.queries[0].clone());
        response
    }

    /// Answers `a.example` with an A record and an SRV record, `b.example`
    /// with NXDOMAIN and a 300 s negative TTL, and `<code>.example` with that
    /// response code.
    fn respond(query: &Message) -> Message {
        let name = query.queries[0].name().clone();
        let label = String::from_utf8_lossy(name.iter().nth(2).unwrap()).into_owned();
        match label.as_str() {
            "a" => {
                let mut response = response(query, ResponseCode::NoError);
                response.add_answer(Record::from_rdata(
                    name.clone(),
                    300,
                    RData::A(A::new(192, 0, 2, 1)),
                ));
                let target = Name::from_ascii("host.example.").unwrap();
                response.add_answer(Record::from_rdata(
                    name,
                    300,
                    RData::SRV(SRV::new(1, 2, 8448, target)),
                ));
                response
            }
            "b" => {
                let mut response = response(query, ResponseCode::NXDomain);
                let soa = SOA::new(Name::root(), Name::root(), 1, 300, 300, 300, 300);
                response.add_authority(Record::from_rdata(
                    Name::from_ascii("example.").unwrap(),
                    300,
                    RData::SOA(soa),
                ));
                response
            }
            code => response(query, code.parse::<u16>().unwrap().into()),
        }
    }

    fn config(nameservers: Vec<NameServerConfig>) -> ResolverConfig {
        ResolverConfig::from_parts(None, vec![], nameservers)
    }

    fn lookup(config: ResolverConfig, opts: ResolverOpts) -> HickorySrvLookup {
        HickorySrvLookup {
            path: PathBuf::new(),
            clock: Clock::default(),
            state: Mutex::new(State {
                resolver: Arc::new(build(config, opts)),
                mtime: None,
                checked_at: SystemTime::now(),
            }),
        }
    }

    fn block_on<F: std::future::Future>(future: F) -> F::Output {
        tokio::runtime::Builder::new_current_thread()
            .enable_all()
            .build()
            .unwrap()
            .block_on(future)
    }

    /// A nameserver that never answers is passed over, even when the first
    /// two are silent.
    #[test]
    fn silent_nameservers_are_passed_over() {
        let silent = [silent(), silent()];
        let mut nameservers: Vec<_> = silent.iter().map(|(ns, _)| ns.clone()).collect();
        nameservers.push(stub(respond).0);
        let mut opts = ResolverOpts::default();
        opts.timeout = Duration::from_millis(200);
        opts.attempts = 2;
        let lookup = lookup(config(nameservers), opts);

        let records = block_on(lookup.query("_matrix._tcp.a.example.")).unwrap();
        assert_eq!(records.len(), 1);
    }

    /// A search domain is never appended, positive answers are cached and
    /// negative ones aren't, and records of other types are dropped.
    #[test]
    fn absolute_names_and_positive_caching() {
        let (nameserver, log) = stub(respond);
        let mut config = config(vec![nameserver]);
        config.add_search(Name::from_ascii("search.example.").unwrap());
        let mut opts = ResolverOpts::default();
        opts.ndots = 10;
        let lookup = lookup(config, opts);

        block_on(async {
            for _ in 0..2 {
                let records = lookup.query("_matrix._tcp.a.example.").await.unwrap();
                let expected = SrvRecord {
                    target: "host.example.".to_owned(),
                    port: 8448,
                    priority: 1,
                    weight: 2,
                };
                assert_eq!(records, [expected]);
                let error = lookup.query("_matrix._tcp.b.example.").await.unwrap_err();
                assert!(matches!(error, SrvError::NoRecords), "{error:?}");
            }
        });

        let names = log.lock().unwrap().clone();
        assert_eq!(
            names,
            [
                "_matrix._tcp.a.example.",
                "_matrix._tcp.b.example.",
                "_matrix._tcp.b.example."
            ]
        );
    }

    #[test]
    fn response_codes() {
        let (nameserver, _) = stub(respond);
        let lookup = lookup(config(vec![nameserver]), ResolverOpts::default());
        let query = |code: u16| block_on(lookup.query(&format!("_matrix._tcp.{code}.example.")));

        assert!(matches!(query(0), Ok(records) if records.is_empty()));
        assert!(matches!(query(3), Err(SrvError::NoRecords)));
        for code in [1, 2, 4, 5, 6] {
            assert!(matches!(query(code), Err(SrvError::Rcode(c)) if c == code));
        }
    }

    #[test]
    fn a_silent_nameserver_times_out() {
        let (nameserver, _socket) = silent();
        let mut opts = ResolverOpts::default();
        opts.timeout = Duration::from_millis(100);
        opts.attempts = 1;
        let lookup = lookup(config(vec![nameserver]), opts);

        let error = block_on(lookup.query("_matrix._tcp.a.example.")).unwrap_err();
        assert!(matches!(error, SrvError::Timeout), "{error:?}");
    }

    /// A rewritten file is read on the first query 60 s after the last check.
    #[test]
    fn reloads_a_changed_file() {
        let path = std::env::temp_dir().join(format!("resolv.conf.{}", std::process::id()));
        let write = |timeout: u64, mtime: u64| {
            fs::write(
                &path,
                format!("nameserver 192.0.2.1\noptions timeout:{timeout}\n"),
            )
            .unwrap();
            let mtime = UNIX_EPOCH + Duration::from_secs(mtime);
            File::options()
                .write(true)
                .open(&path)
                .unwrap()
                .set_modified(mtime)
                .unwrap();
        };
        let time = VirtualTime::new(1_000_000);
        write(3, 100);
        let lookup = HickorySrvLookup::new(&path, Clock::Internal(time.clone()));
        let timeout = || lookup.resolver().options().timeout.as_secs();
        assert_eq!(timeout(), 3);

        write(4, 200);
        time.set_millis(1_059_999);
        assert_eq!(timeout(), 3);
        time.set_millis(1_060_000);
        assert_eq!(timeout(), 4);

        fs::remove_file(&path).unwrap();
    }
}
