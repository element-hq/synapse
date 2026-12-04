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
    fs::{self, File},
    io,
    net::{IpAddr, Ipv6Addr, SocketAddr, UdpSocket},
    path::{Path, PathBuf},
    str::FromStr,
    sync::{Arc, Mutex},
    time::{Duration, SystemTime},
};

use async_trait::async_trait;
use hickory_resolver::{
    config::{ResolveHosts, ServerOrderingStrategy},
    net::runtime::TokioRuntimeProvider,
    proto::{
        op::Query,
        rr::{Name, RecordType},
    },
    system_conf::parse_resolv_conf,
    Hosts, TokioResolver,
};

use super::AddrLookup;
use crate::clock::Clock;

/// How often the files are checked for changes, as Twisted's resolver checks
/// `resolv.conf`.
const RELOAD_CHECK: Duration = Duration::from_secs(60);

/// A and AAAA lookups with hickory, configured from `/etc/resolv.conf` and
/// `/etc/hosts`.
pub struct HickoryLookup {
    resolv_conf: PathBuf,
    hosts: PathBuf,
    dns_port: u16,
    clock: Clock,
    loaded: Mutex<Loaded>,
}

struct Loaded {
    resolver: TokioResolver,
    hosts: Arc<Hosts>,
    mtimes: [Option<SystemTime>; 2],
    checked_millis: u64,
}

impl HickoryLookup {
    pub fn new(clock: Clock) -> io::Result<Self> {
        Self::with_files("/etc/resolv.conf".into(), "/etc/hosts".into(), 53, clock)
    }

    fn with_files(
        resolv_conf: PathBuf,
        hosts: PathBuf,
        dns_port: u16,
        clock: Clock,
    ) -> io::Result<Self> {
        let loaded = Loaded::read(&resolv_conf, &hosts, dns_port, clock.now_millis())?;
        Ok(HickoryLookup {
            resolv_conf,
            hosts,
            dns_port,
            clock,
            loaded: Mutex::new(loaded),
        })
    }

    /// glibc rereads `resolv.conf` when it changes and `/etc/hosts` on every
    /// lookup, so an operator's edit applies without a restart. This rereads
    /// both when either file's mtime changes, checked at most every
    /// [`RELOAD_CHECK`].
    fn current(&self) -> (TokioResolver, Arc<Hosts>) {
        let mut loaded = self.loaded.lock().expect("hickory resolver poisoned");
        let now = self.clock.now_millis();
        if now.saturating_sub(loaded.checked_millis) >= RELOAD_CHECK.as_millis() as u64 {
            loaded.checked_millis = now;
            if mtimes(&self.resolv_conf, &self.hosts) != loaded.mtimes {
                match Loaded::read(&self.resolv_conf, &self.hosts, self.dns_port, now) {
                    Ok(reloaded) => *loaded = reloaded,
                    Err(error) => log::warn!("Keeping the previous DNS configuration: {error}"),
                }
            }
        }
        (loaded.resolver.clone(), Arc::clone(&loaded.hosts))
    }
}

impl Loaded {
    fn read(resolv_conf: &Path, hosts: &Path, dns_port: u16, now_millis: u64) -> io::Result<Self> {
        let mtimes = mtimes(resolv_conf, hosts);
        // As glibc does without a `resolv.conf`, or with no nameserver in it.
        let (mut config, mut options) = fs::read(resolv_conf)
            .map_err(Into::into)
            .and_then(parse_resolv_conf)
            .or_else(|_| parse_resolv_conf("nameserver 127.0.0.1"))
            .map_err(io::Error::other)?;
        for connection in config
            .name_servers
            .iter_mut()
            .flat_map(|server| &mut server.connections)
        {
            connection.port = dns_port;
        }
        // As glibc: no cache, and the nameservers asked in file order, one at
        // a time.
        options.cache_size = 0;
        options.server_ordering_strategy = ServerOrderingStrategy::UserProvidedOrder;
        options.num_concurrent_reqs = 1;
        // `/etc/hosts` is read here instead, as hickory reads it once and
        // checks each address family on its own.
        options.use_hosts_file = ResolveHosts::Never;
        let resolver = TokioResolver::builder_with_config(config, TokioRuntimeProvider::default())
            .with_options(options)
            .build()
            .map_err(io::Error::other)?;

        let mut table = Hosts::default();
        match File::open(hosts) {
            Ok(file) => table.read_hosts_conf(file)?,
            Err(error) if error.kind() == io::ErrorKind::NotFound => {}
            Err(error) => return Err(error),
        }

        Ok(Loaded {
            resolver,
            hosts: Arc::new(table),
            mtimes,
            checked_millis: now_millis,
        })
    }
}

fn mtimes(resolv_conf: &Path, hosts: &Path) -> [Option<SystemTime>; 2] {
    [resolv_conf, hosts].map(|path| fs::metadata(path).and_then(|m| m.modified()).ok())
}

/// glibc's `files` backend ends the lookup at a hosts entry of either family.
/// hickory checks the hosts file per family, so a name pinned to an internal
/// IPv4 address would still have its AAAA record asked of DNS, and that
/// public IPv6 address tried first. Checking the table here keeps the pin.
fn from_hosts(hosts: &Hosts, name: &Name) -> Option<Vec<IpAddr>> {
    let ips: Vec<IpAddr> = [RecordType::A, RecordType::AAAA]
        .into_iter()
        .filter_map(|record_type| {
            hosts.lookup_static_host(&Query::query(name.clone(), record_type))
        })
        .flat_map(|lookup| {
            lookup
                .answers()
                .iter()
                .filter_map(|record| record.data.ip_addr())
                .collect::<Vec<_>>()
        })
        .collect();
    (!ips.is_empty()).then_some(ips)
}

/// glibc sorts addresses by RFC 6724, which puts IPv4 first unless the host
/// has a usable IPv6 source address for the destination. hickory returns AAAA
/// before A, so on an IPv4-only host each IPv6 address would fail at once but
/// still hold its 0.3 s slot in [`crate::federation_client::connector::connect`] before
/// IPv4 is tried. The family to try first is chosen here as glibc would, from
/// the first IPv6 address; order within a family is the DNS order.
fn ipv6_first(ips: &[IpAddr], port: u16) -> bool {
    ips.iter()
        .find_map(|ip| match ip {
            IpAddr::V6(ip) => Some(*ip),
            IpAddr::V4(_) => None,
        })
        .is_some_and(|destination| {
            ipv6_source(destination, port).is_some_and(|source| same_kind(source, destination))
        })
}

/// The source address the kernel picks for `destination`, or `None` if there
/// is no route to it. A UDP connect sends nothing.
fn ipv6_source(destination: Ipv6Addr, port: u16) -> Option<Ipv6Addr> {
    let socket = UdpSocket::bind((Ipv6Addr::UNSPECIFIED, 0)).ok()?;
    socket.connect((destination, port)).ok()?;
    match socket.local_addr().ok()? {
        SocketAddr::V6(source) => Some(*source.ip()),
        SocketAddr::V4(_) => None,
    }
}

/// RFC 6724's rules 2 and 5, as glibc's default tables apply them: a
/// link-local or unique local source address only reaches a destination of
/// the same kind without IPv4 being preferred. A host on a ULA-only network
/// with NAT64 or NAT66 has a route to global IPv6 addresses, but glibc still
/// tries IPv4 first there.
fn same_kind(source: Ipv6Addr, destination: Ipv6Addr) -> bool {
    fn kind(ip: Ipv6Addr) -> u8 {
        if ip.is_loopback() || ip.is_unicast_link_local() {
            0
        } else if ip.is_unique_local() {
            1
        } else {
            2
        }
    }
    kind(source) == kind(destination)
}

#[async_trait]
impl AddrLookup for HickoryLookup {
    async fn lookup(&self, host: &str, port: u16) -> io::Result<Vec<SocketAddr>> {
        // getaddrinfo returns an IP literal as is, where hickory looks it up
        // as a name first under an `ndots` above 4.
        if let Ok(ip) = IpAddr::from_str(host) {
            return Ok(vec![SocketAddr::new(ip, port)]);
        }
        let name = Name::from_str(host).map_err(io::Error::other)?;
        let (resolver, hosts) = self.current();
        let mut ips = match from_hosts(&hosts, &name) {
            Some(ips) => ips,
            // When one family's query fails and the other's answers, the
            // answer is used, as glibc does unless `options strict-error` is
            // set.
            None => match resolver.lookup_ip(name).await {
                Ok(lookup) => lookup.iter().collect(),
                Err(error) if error.is_no_records_found() => Vec::new(),
                Err(error) => return Err(io::Error::other(error)),
            },
        };
        let ipv6_first = ipv6_first(&ips, port);
        ips.sort_by_key(|ip| ip.is_ipv6() != ipv6_first);
        Ok(ips
            .into_iter()
            .map(|ip| SocketAddr::new(ip, port))
            .collect())
    }
}

#[cfg(test)]
mod tests {
    use std::collections::HashMap;

    use hickory_resolver::proto::{
        op::{Message, ResponseCode},
        rr::{RData, Record},
    };
    use tokio::runtime::Runtime;

    use super::*;
    use crate::clock::VirtualTime;

    type Answers = HashMap<(&'static str, RecordType), Result<Vec<&'static str>, ResponseCode>>;

    /// A nameserver on 127.0.0.1 that answers from a table and logs each
    /// question, with `resolv.conf` and `hosts` files in a fresh directory.
    struct Setup {
        runtime: Runtime,
        dir: PathBuf,
        port: u16,
        questions: Arc<Mutex<Vec<String>>>,
        time: VirtualTime,
    }

    impl Setup {
        fn new(test: &str, answers: Answers) -> Self {
            let runtime = tokio::runtime::Builder::new_current_thread()
                .enable_all()
                .build()
                .unwrap();
            let socket = runtime
                .block_on(tokio::net::UdpSocket::bind("127.0.0.1:0"))
                .unwrap();
            let port = socket.local_addr().unwrap().port();
            let questions = Arc::<Mutex<Vec<String>>>::default();
            let log = Arc::clone(&questions);
            runtime.spawn(async move {
                let mut buf = [0; 512];
                loop {
                    let (len, peer) = socket.recv_from(&mut buf).await.unwrap();
                    let query = Message::from_vec(&buf[..len]).unwrap();
                    let question = query.queries[0].clone();
                    let name = question.name().to_ascii();
                    log.lock()
                        .unwrap()
                        .push(format!("{name} {}", question.query_type()));
                    let mut response = Message::response(query.metadata.id, query.metadata.op_code);
                    response.add_query(question.clone());
                    let key = (name.trim_end_matches('.'), question.query_type());
                    match answers.get(&key) {
                        Some(Ok(ips)) => {
                            for ip in ips {
                                let ip: IpAddr = ip.parse().unwrap();
                                response.add_answer(Record::from_rdata(
                                    question.name().clone(),
                                    60,
                                    RData::from(ip),
                                ));
                            }
                        }
                        Some(Err(code)) => response.metadata.response_code = *code,
                        None => response.metadata.response_code = ResponseCode::NXDomain,
                    }
                    socket
                        .send_to(&response.to_vec().unwrap(), peer)
                        .await
                        .unwrap();
                }
            });

            let dir = std::env::temp_dir().join(format!("hickory-{test}-{}", std::process::id()));
            let _ = fs::remove_dir_all(&dir);
            fs::create_dir(&dir).unwrap();
            let setup = Setup {
                runtime,
                dir,
                port,
                questions,
                time: VirtualTime::new(0),
            };
            setup.write("resolv.conf", "nameserver 127.0.0.1\n", 1);
            setup
        }

        /// Writes a file with an mtime of `mtime` seconds, as two writes in
        /// quick succession can share one on a coarse filesystem clock.
        fn write(&self, file: &str, contents: &str, mtime: u64) {
            let path = self.dir.join(file);
            fs::write(&path, contents).unwrap();
            File::options()
                .write(true)
                .open(path)
                .unwrap()
                .set_modified(SystemTime::UNIX_EPOCH + Duration::from_secs(mtime))
                .unwrap();
        }

        fn lookup(&self) -> HickoryLookup {
            HickoryLookup::with_files(
                self.dir.join("resolv.conf"),
                self.dir.join("hosts"),
                self.port,
                Clock::Internal(self.time.clone()),
            )
            .unwrap()
        }

        fn resolve(&self, lookup: &HickoryLookup, host: &str) -> io::Result<Vec<String>> {
            let addrs = self.runtime.block_on(lookup.lookup(host, 8448))?;
            Ok(addrs.iter().map(|addr| addr.ip().to_string()).collect())
        }

        fn questions(&self) -> Vec<String> {
            std::mem::take(&mut self.questions.lock().unwrap())
        }
    }

    impl Drop for Setup {
        fn drop(&mut self) {
            let _ = fs::remove_dir_all(&self.dir);
        }
    }

    #[test]
    fn a_literal_is_not_looked_up() {
        let setup = Setup::new("literal", Answers::new());
        setup.write("resolv.conf", "nameserver 127.0.0.1\noptions ndots:5\n", 1);
        let lookup = setup.lookup();
        assert_eq!(
            setup.resolve(&lookup, "2001:db8::1").unwrap(),
            ["2001:db8::1"]
        );
        assert_eq!(setup.resolve(&lookup, "192.0.2.1").unwrap(), ["192.0.2.1"]);
        assert_eq!(setup.questions(), Vec::<String>::new());
    }

    #[test]
    fn a_hosts_entry_of_one_family_ends_the_lookup() {
        let setup = Setup::new(
            "hosts",
            Answers::from([(
                ("internal.example", RecordType::AAAA),
                Ok(vec!["2001:db8::1"]),
            )]),
        );
        setup.write("hosts", "10.0.0.1 internal.example\n", 1);
        let lookup = setup.lookup();
        assert_eq!(
            setup.resolve(&lookup, "Internal.example").unwrap(),
            ["10.0.0.1"]
        );
        assert_eq!(setup.questions(), Vec::<String>::new());
    }

    #[test]
    fn both_families_are_asked() {
        let setup = Setup::new(
            "both",
            Answers::from([
                (
                    ("example.org", RecordType::A),
                    Ok(vec!["192.0.2.2", "192.0.2.1"]),
                ),
                (("example.org", RecordType::AAAA), Ok(vec!["2001:db8::1"])),
            ]),
        );
        let mut addrs = setup.resolve(&setup.lookup(), "example.org").unwrap();
        // Which family comes first depends on this host's routes.
        if addrs[0] == "2001:db8::1" {
            addrs.rotate_left(1);
        }
        assert_eq!(addrs, ["192.0.2.2", "192.0.2.1", "2001:db8::1"]);
    }

    #[test]
    fn one_failed_family_leaves_the_other() {
        let setup = Setup::new(
            "one-failed",
            Answers::from([
                (("example.org", RecordType::A), Ok(vec!["192.0.2.1"])),
                (
                    ("example.org", RecordType::AAAA),
                    Err(ResponseCode::ServFail),
                ),
            ]),
        );
        assert_eq!(
            setup.resolve(&setup.lookup(), "example.org").unwrap(),
            ["192.0.2.1"]
        );
    }

    #[test]
    fn no_records_is_no_addresses() {
        let setup = Setup::new("no-records", Answers::new());
        assert_eq!(
            setup.resolve(&setup.lookup(), "example.org").unwrap(),
            Vec::<String>::new()
        );
    }

    #[test]
    fn a_failure_keeps_its_error() {
        let setup = Setup::new(
            "failed",
            Answers::from([
                (("example.org", RecordType::A), Err(ResponseCode::ServFail)),
                (
                    ("example.org", RecordType::AAAA),
                    Err(ResponseCode::Refused),
                ),
            ]),
        );
        assert!(setup.resolve(&setup.lookup(), "example.org").is_err());
    }

    #[test]
    fn answers_are_not_cached() {
        let setup = Setup::new(
            "no-cache",
            Answers::from([(("example.org", RecordType::A), Ok(vec!["192.0.2.1"]))]),
        );
        let lookup = setup.lookup();
        setup.resolve(&lookup, "example.org").unwrap();
        setup.resolve(&lookup, "example.org").unwrap();
        assert_eq!(setup.questions().len(), 4);
    }

    #[test]
    fn changed_files_are_read_after_the_next_check() {
        let setup = Setup::new(
            "reload",
            Answers::from([(("host.b.example", RecordType::A), Ok(vec!["192.0.2.1"]))]),
        );
        setup.write("resolv.conf", "nameserver 127.0.0.1\nsearch a.example\n", 1);
        let lookup = setup.lookup();
        let first_name = |setup: &Setup| setup.questions()[0].split(' ').next().unwrap().to_owned();

        setup.resolve(&lookup, "host").unwrap();
        assert_eq!(first_name(&setup), "host.a.example.");

        setup.write("resolv.conf", "nameserver 127.0.0.1\nsearch b.example\n", 2);
        setup.write("hosts", "192.0.2.9 pinned.example\n", 2);
        setup.time.set_millis(59_999);
        setup.resolve(&lookup, "host").unwrap();
        assert_eq!(first_name(&setup), "host.a.example.");

        setup.time.set_millis(60_000);
        assert_eq!(setup.resolve(&lookup, "host").unwrap(), ["192.0.2.1"]);
        assert_eq!(first_name(&setup), "host.b.example.");
        assert_eq!(
            setup.resolve(&lookup, "pinned.example").unwrap(),
            ["192.0.2.9"]
        );
    }

    #[test]
    fn ipv6_is_first_only_from_a_source_of_the_same_kind() {
        let ip = |ip: &str| ip.parse().unwrap();
        assert!(same_kind(ip("2001:db8::2"), ip("2001:db8::1")));
        assert!(same_kind(ip("fd00::2"), ip("fd00::1")));
        assert!(same_kind(ip("::1"), ip("::1")));
        assert!(!same_kind(ip("fd00::2"), ip("2001:db8::1")));
        assert!(!same_kind(ip("fe80::2"), ip("2001:db8::1")));
    }
}
