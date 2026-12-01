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

//! Federation TLS: rustls with the aws-lc-rs provider, configured by Synapse's
//! federation TLS settings.

use std::{fmt, sync::Arc};

use regex::Regex;
use rustls::{
    client::{
        danger::{HandshakeSignatureValid, ServerCertVerified, ServerCertVerifier},
        Resumption, WebPkiServerVerifier,
    },
    crypto::{aws_lc_rs, verify_tls12_signature, verify_tls13_signature, CryptoProvider},
    pki_types::{pem::PemObject, CertificateDer, ServerName, UnixTime},
    ClientConfig, DigitallySignedStruct, ProtocolVersion, RootCertStore, SignatureScheme,
    SupportedProtocolVersion, ALL_VERSIONS,
};
use tokio_rustls::{client::TlsStream, TlsConnector};

use crate::{
    federation_client::transport::BoxedIo,
    push::utils::{glob_to_regex, GlobMatchType},
};

/// The federation TLS settings from `hs.config.tls`.
pub struct TlsConfig {
    /// `federation_verify_certificates`
    pub verify: bool,
    /// `federation_certificate_verification_whitelist`, as globs.
    pub verify_whitelist: Vec<String>,
    /// The contents of each `federation_custom_ca_list` file. Only the first
    /// certificate of each is trusted, and none of the system's.
    pub custom_ca: Option<Vec<Vec<u8>>>,
    /// `federation_client_minimum_tls_version`. Every version rustls speaks
    /// from this one up is allowed.
    pub minimum_version: ProtocolVersion,
}

/// Runs the TLS handshake for outbound federation, verifying the server's
/// certificate unless verification is off for that destination.
pub struct TlsPolicy {
    /// `None` when there are no trusted roots. With no roots, `handshake()`
    /// fails at once for any destination that needs verification; whitelisted
    /// or unverified destinations still connect.
    verify: Option<TlsConnector>,
    no_verify: TlsConnector,
    should_verify: bool,
    whitelist: Vec<Regex>,
}

impl TlsPolicy {
    pub fn new(config: TlsConfig) -> Result<Self, TlsError> {
        let provider = Arc::new(aws_lc_rs::default_provider());
        let versions: Vec<&SupportedProtocolVersion> = ALL_VERSIONS
            .iter()
            .copied()
            .filter(|v| u16::from(v.version) >= u16::from(config.minimum_version))
            .collect();
        let builder = || {
            ClientConfig::builder_with_provider(provider.clone())
                .with_protocol_versions(&versions)
                .map_err(TlsError::setup)
        };
        let connector = |mut config: ClientConfig| {
            // Every connection verifies the server's certificate. rustls doesn't
            // re-verify a resumed session, so one would keep trusting a chain
            // checked up to 7 days earlier.
            config.resumption = Resumption::disabled();
            TlsConnector::from(Arc::new(config))
        };

        let mut roots = RootCertStore::empty();
        match &config.custom_ca {
            Some(files) => {
                // A private federation trusts only its own CAs, so these replace
                // the system's roots instead of adding to them. Each file names
                // one CA: certificates after the first are ignored.
                for pem in files {
                    let cert = CertificateDer::from_pem_slice(pem).map_err(TlsError::setup)?;
                    roots.add(cert).map_err(TlsError::setup)?;
                }
            }
            None => {
                let native = rustls_native_certs::load_native_certs();
                for error in &native.errors {
                    log::warn!("Failed to load system CA certificates: {error}");
                }
                roots.add_parsable_certificates(native.certs);
            }
        }
        if config.verify && roots.is_empty() {
            log::warn!(
                "No CA certificates were found to verify federation servers' TLS \
                 certificates, so outbound federation will fail. Install the \
                 system's CA certificates, or set `federation_custom_ca_list`."
            );
        }
        let verify = if roots.is_empty() {
            None
        } else {
            let verifier =
                WebPkiServerVerifier::builder_with_provider(Arc::new(roots), provider.clone())
                    .build()
                    .map_err(TlsError::setup)?;
            Some(connector(
                builder()?
                    .with_webpki_verifier(verifier)
                    .with_no_client_auth(),
            ))
        };
        // For `federation_verify_certificates: false` and whitelisted names.
        // rustls only takes a verifier that skips certificate checks through
        // `dangerous()`; `NoVerifier` still checks the handshake signature.
        let no_verify = connector(
            builder()?
                .dangerous()
                .with_custom_certificate_verifier(Arc::new(NoVerifier(provider.clone())))
                .with_no_client_auth(),
        );

        let whitelist = config
            .verify_whitelist
            .iter()
            .map(|glob| glob_to_regex(glob, GlobMatchType::Whole))
            .collect::<Result<_, _>>()
            .map_err(TlsError::setup)?;

        Ok(TlsPolicy {
            verify,
            no_verify,
            should_verify: config.verify,
            whitelist,
        })
    }

    /// Runs the client handshake for `tls_name`, a hostname or a bare IP address.
    /// A hostname is sent as SNI. Unless verification is off for `tls_name`, the
    /// certificate must chain to a trusted root and name it.
    pub async fn handshake(
        &self,
        io: BoxedIo,
        tls_name: &str,
    ) -> Result<TlsStream<BoxedIo>, TlsError> {
        let name = ServerName::try_from(tls_name.to_owned())
            .map_err(|_| TlsError::Handshake(format!("invalid hostname {tls_name:?}")))?;
        let connector =
            if self.should_verify && !self.whitelist.iter().any(|glob| glob.is_match(tls_name)) {
                self.verify
                    .as_ref()
                    .ok_or_else(|| TlsError::Handshake("no trusted CA certificates".to_owned()))?
            } else {
                &self.no_verify
            };
        connector
            .connect(name, io)
            .await
            .map_err(|error| TlsError::Handshake(error.to_string()))
    }
}

/// Accepts any certificate, but still checks the handshake's signatures with it.
#[derive(Debug)]
struct NoVerifier(Arc<CryptoProvider>);

impl ServerCertVerifier for NoVerifier {
    fn verify_server_cert(
        &self,
        _: &CertificateDer<'_>,
        _: &[CertificateDer<'_>],
        _: &ServerName<'_>,
        _: &[u8],
        _: UnixTime,
    ) -> Result<ServerCertVerified, rustls::Error> {
        Ok(ServerCertVerified::assertion())
    }

    fn verify_tls12_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        verify_tls12_signature(
            message,
            cert,
            dss,
            &self.0.signature_verification_algorithms,
        )
    }

    fn verify_tls13_signature(
        &self,
        message: &[u8],
        cert: &CertificateDer<'_>,
        dss: &DigitallySignedStruct,
    ) -> Result<HandshakeSignatureValid, rustls::Error> {
        verify_tls13_signature(
            message,
            cert,
            dss,
            &self.0.signature_verification_algorithms,
        )
    }

    fn supported_verify_schemes(&self) -> Vec<SignatureScheme> {
        self.0.signature_verification_algorithms.supported_schemes()
    }
}

#[derive(Debug, Clone)]
pub enum TlsError {
    Setup(String),
    /// Includes a certificate that doesn't verify.
    Handshake(String),
}

impl TlsError {
    fn setup(error: impl fmt::Display) -> Self {
        TlsError::Setup(error.to_string())
    }
}

impl fmt::Display for TlsError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            TlsError::Setup(error) => write!(f, "TLS setup failed: {error}"),
            TlsError::Handshake(error) => write!(f, "TLS handshake failed: {error}"),
        }
    }
}

impl std::error::Error for TlsError {}

/// Certificates and settings for other modules' TLS tests.
#[cfg(test)]
pub(crate) mod testing {
    pub(crate) use super::tests::{config, server_for};
}

#[cfg(test)]
mod tests {
    use std::sync::OnceLock;

    use futures::executor::block_on;
    use rcgen::{BasicConstraints, CertificateParams, CertifiedIssuer, IsCa, KeyPair, SanType};
    use rustls::{
        pki_types::{PrivateKeyDer, PrivatePkcs8KeyDer},
        version::{TLS12, TLS13},
        HandshakeKind, ServerConfig,
    };
    use tokio::io::duplex;
    use tokio_rustls::TlsAcceptor;

    use super::*;

    /// The CA `config` trusts.
    fn shared_ca() -> &'static CertifiedIssuer<'static, KeyPair> {
        static CA: OnceLock<CertifiedIssuer<'static, KeyPair>> = OnceLock::new();
        CA.get_or_init(test_ca)
    }

    pub(crate) fn config() -> TlsConfig {
        trusting(shared_ca())
    }

    /// A server presenting a certificate for `names`, signed by the CA `config`
    /// trusts.
    pub(crate) fn server_for(names: &[&str]) -> Arc<ServerConfig> {
        server(
            &leaf(names, Some(shared_ca())),
            aws_lc_rs::default_provider(),
            &[&TLS13, &TLS12],
        )
    }

    struct Leaf {
        cert: CertificateDer<'static>,
        key: PrivateKeyDer<'static>,
    }

    fn sans(names: &[&str]) -> Vec<SanType> {
        names
            .iter()
            .map(|name| match name.parse() {
                Ok(ip) => SanType::IpAddress(ip),
                Err(_) => SanType::DnsName(name.to_string().try_into().unwrap()),
            })
            .collect()
    }

    fn test_ca() -> CertifiedIssuer<'static, KeyPair> {
        let mut params = CertificateParams::default();
        params.is_ca = IsCa::Ca(BasicConstraints::Unconstrained);
        CertifiedIssuer::self_signed(params, KeyPair::generate().unwrap()).unwrap()
    }

    /// A certificate for `names`, signed by `ca` or by itself.
    fn leaf(names: &[&str], ca: Option<&CertifiedIssuer<'_, KeyPair>>) -> Leaf {
        let key = KeyPair::generate().unwrap();
        let mut params = CertificateParams::default();
        params.subject_alt_names = sans(names);
        let cert = match ca {
            Some(ca) => params.signed_by(&key, ca),
            None => params.self_signed(&key),
        };
        Leaf {
            cert: cert.unwrap().der().clone(),
            key: PrivatePkcs8KeyDer::from(key.serialize_der()).into(),
        }
    }

    fn trusting(ca: &CertifiedIssuer<'_, KeyPair>) -> TlsConfig {
        TlsConfig {
            verify: true,
            verify_whitelist: Vec::new(),
            custom_ca: Some(vec![ca.pem().into_bytes()]),
            minimum_version: ProtocolVersion::TLSv1_0,
        }
    }

    struct Handshake {
        result: Result<(), TlsError>,
        kind: Option<HandshakeKind>,
    }

    /// A server presenting `leaf`, speaking `versions` with `provider`.
    fn server(
        leaf: &Leaf,
        provider: CryptoProvider,
        versions: &[&'static SupportedProtocolVersion],
    ) -> Arc<ServerConfig> {
        let server = ServerConfig::builder_with_provider(Arc::new(provider))
            .with_protocol_versions(versions)
            .unwrap()
            .with_no_client_auth()
            .with_single_cert(vec![leaf.cert.clone()], leaf.key.clone_key())
            .unwrap();
        Arc::new(server)
    }

    fn handshake_to(policy: &TlsPolicy, name: &str, server: Arc<ServerConfig>) -> Handshake {
        let (client_io, server_io) = duplex(1 << 16);
        let (client, _) = block_on(async {
            futures::join!(
                policy.handshake(Box::new(client_io), name),
                TlsAcceptor::from(server).accept(server_io)
            )
        });
        Handshake {
            kind: client
                .as_ref()
                .ok()
                .and_then(|stream| stream.get_ref().1.handshake_kind()),
            result: client.map(drop),
        }
    }

    fn handshake_with(
        config: TlsConfig,
        name: &str,
        leaf: &Leaf,
        provider: CryptoProvider,
        versions: &[&'static SupportedProtocolVersion],
    ) -> Handshake {
        let policy = TlsPolicy::new(config).unwrap();
        handshake_to(&policy, name, server(leaf, provider, versions))
    }

    fn handshake(config: TlsConfig, name: &str, leaf: &Leaf) -> Handshake {
        handshake_with(
            config,
            name,
            leaf,
            aws_lc_rs::default_provider(),
            &[&TLS13, &TLS12],
        )
    }

    #[test]
    fn wrong_name_is_refused() {
        let ca = test_ca();
        let result = handshake(
            trusting(&ca),
            "example.com",
            &leaf(&["example.org"], Some(&ca)),
        )
        .result;
        assert!(matches!(result, Err(TlsError::Handshake(_))), "{result:?}");
    }

    #[test]
    fn untrusted_chain_is_refused() {
        let result = handshake(
            trusting(&test_ca()),
            "example.com",
            &leaf(&["example.com"], None),
        )
        .result;
        assert!(matches!(result, Err(TlsError::Handshake(_))), "{result:?}");
    }

    #[test]
    fn only_the_first_certificate_of_a_custom_ca_file_is_trusted() {
        let ca = test_ca();
        let file = test_ca().pem() + &ca.pem();
        let config = TlsConfig {
            custom_ca: Some(vec![file.into_bytes()]),
            ..trusting(&ca)
        };
        let result = handshake(config, "example.com", &leaf(&["example.com"], Some(&ca))).result;
        assert!(matches!(result, Err(TlsError::Handshake(_))), "{result:?}");
    }

    #[test]
    fn no_trusted_roots_fails_closed() {
        let config = TlsConfig {
            custom_ca: Some(Vec::new()),
            ..trusting(&test_ca())
        };
        let result = handshake(config, "example.com", &leaf(&["example.com"], None)).result;
        assert!(matches!(result, Err(TlsError::Handshake(_))), "{result:?}");
    }

    #[test]
    fn verification_off_accepts_anything() {
        let config = TlsConfig {
            verify: false,
            ..trusting(&test_ca())
        };
        handshake(config, "example.com", &leaf(&["example.org"], None))
            .result
            .unwrap();
    }

    #[test]
    fn whitelisted_names_are_not_verified() {
        let whitelisted = || TlsConfig {
            verify_whitelist: vec!["*.EXAMPLE.com".to_owned()],
            ..trusting(&test_ca())
        };
        let untrusted = leaf(&["example.org"], None);
        handshake(whitelisted(), "a.example.com", &untrusted)
            .result
            .unwrap();
        let result = handshake(whitelisted(), "example.com", &untrusted).result;
        assert!(matches!(result, Err(TlsError::Handshake(_))), "{result:?}");
    }

    #[test]
    fn tls_1_2_is_refused_only_when_1_3_is_required() {
        let ca = test_ca();
        let leaf = leaf(&["example.com"], Some(&ca));
        let tls12 = |config| {
            handshake_with(
                config,
                "example.com",
                &leaf,
                aws_lc_rs::default_provider(),
                &[&TLS12],
            )
            .result
        };
        tls12(trusting(&ca)).unwrap();
        let result = tls12(TlsConfig {
            minimum_version: ProtocolVersion::TLSv1_3,
            ..trusting(&ca)
        });
        assert!(matches!(result, Err(TlsError::Handshake(_))), "{result:?}");
    }

    #[test]
    fn sessions_are_not_resumed() {
        let ca = test_ca();
        let policy = TlsPolicy::new(trusting(&ca)).unwrap();
        let leaf = leaf(&["example.com"], Some(&ca));
        let server = server(&leaf, aws_lc_rs::default_provider(), &[&TLS12]);
        for _ in 0..2 {
            let done = handshake_to(&policy, "example.com", server.clone());
            assert_eq!(done.kind, Some(HandshakeKind::Full));
        }
    }
}
