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
    fmt, io,
    net::{IpAddr, SocketAddr},
    sync::Arc,
};

use async_trait::async_trait;

use crate::federation_client::ip_policy::IpPolicy;

pub mod addr;

/// Looks up the addresses of a host name.
#[async_trait]
pub trait AddrLookup: Send + Sync + 'static {
    async fn lookup(&self, host: &str, port: u16) -> io::Result<Vec<SocketAddr>>;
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
}

impl fmt::Display for LookupFailure {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            LookupFailure::Failed(error) => write!(f, "lookup failed: {error}"),
            LookupFailure::NoAddresses => f.write_str("no addresses"),
            LookupFailure::Blocked(_) => f.write_str("an address is blocked"),
        }
    }
}

impl std::error::Error for LookupFailure {}

/// Looks up addresses and refuses an answer the policy blocks.
pub struct Resolver {
    addr: Arc<dyn AddrLookup>,
    policy: IpPolicy,
}

impl Resolver {
    pub fn new(addr: Arc<dyn AddrLookup>, policy: IpPolicy) -> Self {
        Resolver { addr, policy }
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

#[cfg(test)]
mod tests {
    use futures::executor::block_on;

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
        let resolver = Resolver::new(Arc::new(FakeLookup(answer)), policy);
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
}
