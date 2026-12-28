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

//! Name resolution for new connections.

use std::{
    collections::HashMap,
    fmt, io,
    net::{IpAddr, SocketAddr},
    sync::{Arc, Mutex, MutexGuard},
};

use async_trait::async_trait;
use rand::{
    distr::{weighted::WeightedIndex, Distribution},
    rngs::StdRng,
    seq::SliceRandom,
    Rng,
};

use crate::federation_client::ip_policy::IpPolicy;

pub mod addr;
pub mod srv;

/// Looks up the addresses of a host name.
#[async_trait]
pub trait AddrLookup: Send + Sync + 'static {
    async fn lookup(&self, host: &str, port: u16) -> io::Result<Vec<SocketAddr>>;
}

/// Looks up SRV records.
#[async_trait]
pub trait SrvLookup: Send + Sync + 'static {
    /// The SRV records in the answer for `name`, a fully qualified name (one
    /// ending with a dot).
    async fn query(&self, name: &str) -> Result<Vec<SrvRecord>, SrvError>;
}

/// The data of one SRV record.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SrvRecord {
    /// Ends with a dot.
    pub target: String,
    pub port: u16,
    pub priority: u16,
    pub weight: u16,
}

/// DNS response codes, RFC 1035 section 4.1.1.
pub const FORMERR: u16 = 1;
pub const SERVFAIL: u16 = 2;
pub const NOTIMP: u16 = 4;
pub const REFUSED: u16 = 5;

/// Why an SRV query gave no records.
#[derive(Debug)]
pub enum SrvError {
    /// NXDOMAIN.
    NoRecords,
    /// Any other response code.
    Rcode(u16),
    Timeout,
    Io(io::Error),
}

impl fmt::Display for SrvError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            SrvError::NoRecords => f.write_str("no records"),
            SrvError::Rcode(FORMERR) => f.write_str("FORMERR"),
            SrvError::Rcode(SERVFAIL) => f.write_str("SERVFAIL"),
            SrvError::Rcode(NOTIMP) => f.write_str("NOTIMP"),
            SrvError::Rcode(REFUSED) => f.write_str("REFUSED"),
            SrvError::Rcode(code) => write!(f, "response code {code}"),
            SrvError::Timeout => f.write_str("timed out"),
            SrvError::Io(error) => write!(f, "{error}"),
        }
    }
}

/// What [`Resolver::targets`] found for a host.
#[derive(Debug)]
pub struct Resolution {
    /// In the order to try.
    pub targets: Vec<SrvTarget>,
    /// The SRV name and error, when the name's last good answer was served
    /// because its query failed.
    pub stale: Option<(String, SrvError)>,
}

/// A host and port to connect to.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct SrvTarget {
    pub host: String,
    pub port: u16,
}

/// Why a host name gave no addresses to connect to.
#[derive(Debug)]
pub enum LookupFailure {
    /// The lookup itself failed.
    Failed(io::Error),
    /// The lookup succeeded with an empty answer.
    NoAddresses,
    /// The answer's addresses that the policy blocks.
    Blocked(Vec<IpAddr>),
    /// An SRV query failed, and its name had no last good answer to serve.
    Srv(SrvError),
    /// The SRV answer is a lone `.` target.
    ServiceUnavailable(String),
}

impl fmt::Display for LookupFailure {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            LookupFailure::Failed(error) => write!(f, "lookup failed: {error}"),
            LookupFailure::NoAddresses => f.write_str("no addresses"),
            LookupFailure::Blocked(_) => f.write_str("an address is blocked"),
            LookupFailure::Srv(error) => write!(f, "SRV lookup failed: {error}"),
            LookupFailure::ServiceUnavailable(name) => write!(f, "Service {name} unavailable"),
        }
    }
}

impl std::error::Error for LookupFailure {}

/// The most records kept from an SRV answer: about as many as fit in a
/// 1232-byte UDP answer, DNS Flag Day 2020's size. A hostile answer over TCP
/// can hold about 3,300, each kept as the name's last good answer and sorted in
/// O(n²).
const MAX_SRV_RECORDS: usize = 50;

/// Finds the targets for a host, looks up their addresses, and refuses an
/// answer the policy blocks.
pub struct Resolver {
    addr: Arc<dyn AddrLookup>,
    srv: Arc<dyn SrvLookup>,
    policy: IpPolicy,
    /// The last non-empty answer for each SRV name.
    stale: Mutex<HashMap<String, Vec<SrvRecord>>>,
    rng: Mutex<StdRng>,
}

impl Resolver {
    pub fn new(
        addr: Arc<dyn AddrLookup>,
        srv: Arc<dyn SrvLookup>,
        policy: IpPolicy,
        rng: StdRng,
    ) -> Self {
        Resolver {
            addr,
            srv,
            policy,
            stale: Mutex::default(),
            rng: Mutex::new(rng),
        }
    }

    /// The targets of `_matrix-fed._tcp.<host>`, else of `_matrix._tcp.<host>`,
    /// else `host` on 8448.
    pub async fn targets(&self, host: &str) -> Result<Resolution, LookupFailure> {
        for service in ["_matrix-fed._tcp", "_matrix._tcp"] {
            let name = format!("{service}.{host}.");
            let (records, stale) = match self.srv.query(&name).await {
                Ok(mut records) => {
                    if matches!(records.as_slice(), [record] if record.target == ".") {
                        return Err(LookupFailure::ServiceUnavailable(name));
                    }
                    records.truncate(MAX_SRV_RECORDS);
                    if records.is_empty() {
                        self.stale().remove(&name);
                    } else {
                        self.stale().insert(name, records.clone());
                    }
                    (records, None)
                }
                Err(SrvError::NoRecords | SrvError::Rcode(NOTIMP)) => (Vec::new(), None),
                Err(error @ SrvError::Rcode(_)) => {
                    let Some(records) = self.stale().get(&name).cloned() else {
                        return Err(LookupFailure::Srv(error));
                    };
                    (records, Some((name, error)))
                }
                Err(error) => return Err(LookupFailure::Srv(error)),
            };
            if !records.is_empty() {
                let targets = sort(records, &mut *self.rng.lock().expect("lock poisoned"))
                    .into_iter()
                    .map(|record| SrvTarget {
                        // Without the root's dot, as Python's targets are.
                        host: record
                            .target
                            .strip_suffix('.')
                            .unwrap_or(&record.target)
                            .to_owned(),
                        port: record.port,
                    })
                    .collect();
                return Ok(Resolution { targets, stale });
            }
        }
        Ok(Resolution {
            targets: vec![SrvTarget {
                host: host.to_owned(),
                port: 8448,
            }],
            stale: None,
        })
    }

    /// The last good answers, locked.
    fn stale(&self) -> MutexGuard<'_, HashMap<String, Vec<SrvRecord>>> {
        self.stale.lock().expect("lock poisoned")
    }

    /// Addresses for one target, in lookup order. One blocked address refuses
    /// them all.
    pub async fn addresses(&self, host: &str, port: u16) -> Result<Vec<SocketAddr>, LookupFailure> {
        let addrs = self
            .addr
            .lookup(host, port)
            .await
            .map_err(LookupFailure::Failed)?;
        let blocked: Vec<IpAddr> = addrs
            .iter()
            .map(SocketAddr::ip)
            .filter(|&ip| self.policy.blocks(ip))
            .collect();
        if !blocked.is_empty() {
            Err(LookupFailure::Blocked(blocked))
        } else if addrs.is_empty() {
            Err(LookupFailure::NoAddresses)
        } else {
            Ok(addrs)
        }
    }
}

/// Orders records by priority, then within each priority by RFC 2782's
/// weighted shuffle, without its off-by-one, as Synapse's Python resolver does.
/// Zero-weight records go last in their priority, shuffled.
fn sort(mut records: Vec<SrvRecord>, rng: &mut impl Rng) -> Vec<SrvRecord> {
    records.sort_by_key(|record| record.priority);
    let mut sorted = Vec::with_capacity(records.len());
    for group in records.chunk_by(|a, b| a.priority == b.priority) {
        let mut group = group.to_vec();
        while let Ok(weights) = WeightedIndex::new(group.iter().map(|r| u32::from(r.weight))) {
            sorted.push(group.remove(weights.sample(rng)));
        }
        group.shuffle(rng);
        sorted.extend(group);
    }
    sorted
}

#[cfg(test)]
mod tests {
    use std::collections::VecDeque;

    use futures::executor::block_on;
    use rand::SeedableRng;

    use super::*;
    use crate::federation_client::ip_policy::IpSet;

    /// Answers with the given addresses, or fails if there are none given.
    struct FakeLookup(Option<Vec<SocketAddr>>);

    #[async_trait]
    impl AddrLookup for FakeLookup {
        async fn lookup(&self, _host: &str, _port: u16) -> io::Result<Vec<SocketAddr>> {
            self.0.clone().ok_or(io::ErrorKind::NotFound.into())
        }
    }

    fn resolve(answer: Option<&[&str]>) -> Result<Vec<String>, LookupFailure> {
        let answer = answer.map(|addrs| addrs.iter().map(|addr| addr.parse().unwrap()).collect());
        let policy = IpPolicy {
            blocklist: IpSet::from_cidrs(["10.0.0.0/8", "fc00::/7"]).unwrap(),
            allowlist: IpSet::from_cidrs(["10.1.0.0/16"]).unwrap(),
        };
        let srv = Arc::new(FakeSrv::default());
        let resolver = Resolver::new(Arc::new(FakeLookup(answer)), srv, policy, rng());
        let result = block_on(resolver.addresses("example.com", 8448));
        result.map(|addrs| addrs.iter().map(SocketAddr::to_string).collect())
    }

    /// `10.1.2.3` is in both sets.
    #[test]
    fn allowed_answers_keep_their_order() {
        let answer = ["[2001:db8::1]:8448", "10.1.2.3:8448", "1.2.3.4:8448"];
        assert_eq!(resolve(Some(&answer)).unwrap(), answer);
    }

    #[test]
    fn one_blocked_address_refuses_the_answer() {
        let answer = ["10.2.3.4:8448", "1.2.3.4:8448", "[fd00::1]:8448"];
        let result = resolve(Some(&answer));
        let blocked: [IpAddr; 2] = ["10.2.3.4".parse().unwrap(), "fd00::1".parse().unwrap()];
        assert!(
            matches!(&result, Err(LookupFailure::Blocked(ips)) if *ips == blocked),
            "{result:?}"
        );
    }

    #[test]
    fn no_addresses() {
        let result = resolve(Some(&[]));
        assert!(
            matches!(result, Err(LookupFailure::NoAddresses)),
            "{result:?}"
        );
    }

    #[test]
    fn a_failed_lookup_keeps_its_error() {
        let result = resolve(None);
        assert!(
            matches!(&result, Err(LookupFailure::Failed(error)) if error.kind() == io::ErrorKind::NotFound),
            "{result:?}"
        );
    }

    fn rng() -> StdRng {
        StdRng::seed_from_u64(0)
    }

    fn record(target: &str, port: u16, priority: u16, weight: u16) -> SrvRecord {
        SrvRecord {
            target: target.to_owned(),
            port,
            priority,
            weight,
        }
    }

    fn target(host: &str, port: u16) -> SrvTarget {
        SrvTarget {
            host: host.to_owned(),
            port,
        }
    }

    type Answer = Result<Vec<SrvRecord>, SrvError>;

    /// Gives each name its queued answers in turn, then no records, and logs
    /// the names queried.
    #[derive(Default)]
    struct FakeSrv {
        answers: Mutex<HashMap<String, VecDeque<Answer>>>,
        queries: Mutex<Vec<String>>,
    }

    impl FakeSrv {
        fn answer(&self, name: &str, answer: Answer) {
            let mut answers = self.answers.lock().unwrap();
            answers
                .entry(name.to_owned())
                .or_default()
                .push_back(answer);
        }
    }

    #[async_trait]
    impl SrvLookup for FakeSrv {
        async fn query(&self, name: &str) -> Result<Vec<SrvRecord>, SrvError> {
            self.queries.lock().unwrap().push(name.to_owned());
            let mut answers = self.answers.lock().unwrap();
            let answer = answers.get_mut(name).and_then(VecDeque::pop_front);
            answer.unwrap_or(Err(SrvError::NoRecords))
        }
    }

    const FED: &str = "_matrix-fed._tcp.example.com.";
    const LEGACY: &str = "_matrix._tcp.example.com.";

    fn srv_resolver() -> (Resolver, Arc<FakeSrv>) {
        let srv = Arc::new(FakeSrv::default());
        let addr = Arc::new(FakeLookup(None));
        let policy = IpPolicy {
            blocklist: IpSet::from_cidrs([]).unwrap(),
            allowlist: IpSet::from_cidrs([]).unwrap(),
        };
        let resolver = Resolver::new(addr, Arc::clone(&srv) as Arc<dyn SrvLookup>, policy, rng());
        (resolver, srv)
    }

    fn targets(resolver: &Resolver) -> Result<Resolution, LookupFailure> {
        block_on(resolver.targets("example.com"))
    }

    #[test]
    fn srv_records_give_the_targets() {
        let (resolver, srv) = srv_resolver();
        srv.answer(FED, Ok(vec![record("target.example.com.", 443, 0, 0)]));

        let resolution = targets(&resolver).unwrap();

        assert_eq!(resolution.targets, [target("target.example.com", 443)]);
        assert!(resolution.stale.is_none());
        assert_eq!(*srv.queries.lock().unwrap(), [FED]);
    }

    #[test]
    fn no_records_falls_back_to_legacy_then_8448() {
        let (resolver, srv) = srv_resolver();
        srv.answer(FED, Err(SrvError::Rcode(NOTIMP)));
        srv.answer(LEGACY, Ok(vec![record("legacy.example.com.", 443, 0, 0)]));

        assert_eq!(
            targets(&resolver).unwrap().targets,
            [target("legacy.example.com", 443)]
        );
        assert_eq!(
            targets(&resolver).unwrap().targets,
            [target("example.com", 8448)]
        );
        assert_eq!(*srv.queries.lock().unwrap(), [FED, LEGACY, FED, LEGACY]);
    }

    #[test]
    fn a_failed_query_serves_the_last_good_answer_sorted() {
        let answer = vec![record("b.", 1, 10, 0), record("a.", 1, 0, 0)];
        for code in [FORMERR, SERVFAIL, REFUSED, 9] {
            let (resolver, srv) = srv_resolver();
            srv.answer(FED, Ok(answer.clone()));
            srv.answer(FED, Err(SrvError::Rcode(code)));

            let fresh = targets(&resolver).unwrap();
            assert_eq!(fresh.targets, [target("a", 1), target("b", 1)]);
            let stale = targets(&resolver).unwrap();
            assert_eq!(stale.targets, [target("a", 1), target("b", 1)]);
            assert_eq!(stale.stale.unwrap().0, FED);
        }
    }

    #[test]
    fn a_failed_query_without_a_good_answer_fails() {
        let (resolver, srv) = srv_resolver();
        srv.answer(FED, Err(SrvError::Rcode(SERVFAIL)));

        let result = targets(&resolver);
        assert!(
            matches!(result, Err(LookupFailure::Srv(SrvError::Rcode(SERVFAIL)))),
            "{result:?}"
        );
    }

    #[test]
    fn a_timeout_never_serves_the_last_good_answer() {
        let (resolver, srv) = srv_resolver();
        srv.answer(FED, Ok(vec![record("a.", 1, 0, 0)]));
        srv.answer(FED, Err(SrvError::Timeout));

        targets(&resolver).unwrap();
        let result = targets(&resolver);
        assert!(
            matches!(result, Err(LookupFailure::Srv(SrvError::Timeout))),
            "{result:?}"
        );
    }

    /// As in Python: NXDOMAIN leaves the cache alone, an empty answer replaces it.
    #[test]
    fn an_empty_answer_forgets_the_last_good_answer() {
        let (resolver, srv) = srv_resolver();
        srv.answer(FED, Ok(vec![record("a.", 1, 0, 0)]));
        srv.answer(FED, Err(SrvError::NoRecords));
        srv.answer(FED, Err(SrvError::Rcode(SERVFAIL)));
        srv.answer(FED, Ok(vec![]));
        srv.answer(FED, Err(SrvError::Rcode(SERVFAIL)));

        targets(&resolver).unwrap();
        assert_eq!(
            targets(&resolver).unwrap().targets,
            [target("example.com", 8448)]
        );
        assert!(targets(&resolver).unwrap().stale.is_some());
        assert_eq!(
            targets(&resolver).unwrap().targets,
            [target("example.com", 8448)]
        );
        assert!(targets(&resolver).is_err());
    }

    #[test]
    fn a_long_answer_keeps_its_first_records() {
        let (resolver, srv) = srv_resolver();
        let answer: Vec<_> = (0..60).map(|port| record("a.", port, 0, 0)).collect();
        srv.answer(FED, Ok(answer.clone()));

        assert_eq!(targets(&resolver).unwrap().targets.len(), MAX_SRV_RECORDS);
        let stale = &resolver.stale.lock().unwrap()[FED];
        assert_eq!(*stale, answer[..MAX_SRV_RECORDS]);
    }

    /// RFC 2782: a lone `.` target means the service is decidedly not
    /// available. Python means to refuse it too, but compares the target with
    /// `Name(b".")`, which a decoded answer never equals.
    #[test]
    fn a_lone_dot_target_is_service_unavailable() {
        let (resolver, srv) = srv_resolver();
        srv.answer(FED, Ok(vec![record(".", 0, 0, 0)]));

        let result = targets(&resolver);
        assert!(
            matches!(&result, Err(LookupFailure::ServiceUnavailable(name)) if name == FED),
            "{result:?}"
        );
    }

    /// Priority 0 before priority 1, and within each, the weighted record
    /// before the zero-weight one, whatever the seed.
    #[test]
    fn sort_orders_by_priority_with_zero_weights_last() {
        let records = vec![
            record("c.", 1, 1, 0),
            record("z.", 1, 0, 0),
            record("a.", 1, 1, 5),
            record("y.", 1, 0, 1),
        ];
        for seed in 0..20 {
            let sorted = sort(records.clone(), &mut StdRng::seed_from_u64(seed));
            let order: Vec<&str> = sorted.iter().map(|r| r.target.as_str()).collect();
            assert_eq!(order, ["y.", "z.", "a.", "c."]);
        }
    }

    /// `heavy.` comes first 3 times in 4. The RNG is seeded, so the count is
    /// the same on every run, and the range is about ±7 standard deviations
    /// around 3,000, so another seed or `rand` version passes too.
    #[test]
    fn sort_picks_by_weight() {
        let records = vec![record("light.", 1, 0, 1), record("heavy.", 1, 0, 3)];
        let mut rng = rng();
        let heavy_first = (0..4000)
            .filter(|_| sort(records.clone(), &mut rng)[0].target == "heavy.")
            .count();
        assert!((2800..3200).contains(&heavy_first), "{heavy_first}");
    }
}
