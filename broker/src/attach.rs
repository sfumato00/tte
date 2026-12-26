//! Client TCP attach listener (`127.0.0.1:<port>`) implementing the `BROKER ATTACH v1`
//! wire protocol with strict validation, 4 KiB line limit, 5 s handshake timeout, and zero
//! over-read into raw pass-through bytes.

use std::collections::HashSet;
use std::sync::Arc;

use tokio::io::AsyncReadExt;
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::watch;
use tracing::{debug, warn};

use crate::config::BrokerConfig;
use crate::pool::{is_valid_pool_name, LogicalTarget, PoolManager};
use crate::proxy::{resolve_proxy, set_tcp_quickack_best_effort, ProxyError, UpstreamTarget};
use crate::session::{send_broker_err, AttachParams, BrokerRegistry};

pub const MAX_ATTACH_LINE_BYTES: usize = 4096;

/// Errors produced when reading or parsing a `BROKER ATTACH v1` handshake line.
#[derive(Debug, PartialEq, Eq)]
pub enum ParseAttachError {
    BadRequest(String),
    UnknownProxyProfile(String),
    UnknownPool(String),
}

impl ParseAttachError {
    pub fn code(&self) -> &'static str {
        match self {
            ParseAttachError::BadRequest(_) => "BAD_REQUEST",
            ParseAttachError::UnknownProxyProfile(_) => "UNKNOWN_PROXY_PROFILE",
            ParseAttachError::UnknownPool(_) => "UNKNOWN_POOL",
        }
    }

    pub fn message(&self) -> &str {
        match self {
            ParseAttachError::BadRequest(msg) => msg,
            ParseAttachError::UnknownProxyProfile(msg) => msg,
            ParseAttachError::UnknownPool(msg) => msg,
        }
    }
}

/// Runs the TCP attach accept loop until `shutdown` signals `true`.
pub async fn serve_attach_listener(
    listener: TcpListener,
    registry: Arc<BrokerRegistry>,
    mut shutdown: watch::Receiver<bool>,
) {
    loop {
        tokio::select! {
            changed = shutdown.changed() => {
                if changed.is_err() || *shutdown.borrow() {
                    break;
                }
            }
            accepted = listener.accept() => {
                match accepted {
                    Ok((stream, peer)) => {
                        let reg = Arc::clone(&registry);
                        tokio::spawn(async move {
                            debug!(peer = %peer, "accepted client TCP attach connection");
                            handle_client_connection(stream, reg).await;
                        });
                    }
                    Err(err) => {
                        warn!(error = %err, "TCP attach accept error");
                    }
                }
            }
        }
    }
}

async fn handle_client_connection(mut stream: TcpStream, registry: Arc<BrokerRegistry>) {
    let _ = stream.set_nodelay(true);
    set_tcp_quickack_best_effort(&stream);
    let handshake_timeout = registry.config().handshake_timeout();

    let line = match tokio::time::timeout(handshake_timeout, read_exact_line(&mut stream)).await {
        Ok(Ok(Some(line))) => line,
        Ok(Ok(None)) => return, // Client closed before sending handshake.
        Ok(Err(ReadLineError::TooLong)) => {
            registry.metrics().record_bad_request();
            send_broker_err(
                &mut stream,
                "BAD_REQUEST",
                "handshake line exceeded 4096 bytes",
            )
            .await;
            return;
        }
        Ok(Err(ReadLineError::Io(err))) => {
            debug!(error = %err, "client handshake io error");
            return;
        }
        Err(_) => {
            registry.metrics().record_bad_request();
            send_broker_err(&mut stream, "HANDSHAKE_TIMEOUT", "handshake timed out").await;
            return;
        }
    };

    let params = match parse_attach_line_with_pools(&line, registry.config(), registry.pools()) {
        Ok(p) => p,
        Err(err) => {
            registry.metrics().record_bad_request();
            // Never log the raw attach line because it may contain inline proxy credentials.
            warn!(
                code = err.code(),
                reason = err.message(),
                "rejected attach handshake"
            );
            send_broker_err(&mut stream, err.code(), err.message()).await;
            return;
        }
    };

    registry.handle_attach(params, stream).await;
}

enum ReadLineError {
    TooLong,
    Io(std::io::Error),
}

/// Reads exactly one `\n`-terminated line (up to `MAX_ATTACH_LINE_BYTES`) using `peek` +
/// `read_exact` so any pipelined bytes following `\n` remain untouched for raw pass-through.
async fn read_exact_line(stream: &mut TcpStream) -> Result<Option<Vec<u8>>, ReadLineError> {
    let mut line = Vec::with_capacity(256);
    let mut peek_buf = [0u8; 512];

    loop {
        let n = stream
            .peek(&mut peek_buf)
            .await
            .map_err(ReadLineError::Io)?;
        if n == 0 {
            if line.is_empty() {
                return Ok(None);
            }
            return Ok(Some(line));
        }

        if let Some(pos) = peek_buf[..n].iter().position(|&b| b == b'\n') {
            let take = pos + 1;
            if line.len() + take > MAX_ATTACH_LINE_BYTES {
                return Err(ReadLineError::TooLong);
            }
            let start = line.len();
            line.resize(start + take, 0);
            stream
                .read_exact(&mut line[start..])
                .await
                .map_err(ReadLineError::Io)?;
            return Ok(Some(line));
        }

        if line.len() + n > MAX_ATTACH_LINE_BYTES {
            return Err(ReadLineError::TooLong);
        }
        let start = line.len();
        line.resize(start + n, 0);
        stream
            .read_exact(&mut line[start..])
            .await
            .map_err(ReadLineError::Io)?;
    }
}

/// Validates and parses a single `BROKER ATTACH v1 ...` line using pools from `config`.
pub fn parse_attach_line(
    raw_bytes: &[u8],
    config: &BrokerConfig,
) -> Result<AttachParams, ParseAttachError> {
    let pools = PoolManager::from_config(config).unwrap_or_else(|_| PoolManager::empty());
    parse_attach_line_with_pools(raw_bytes, config, &pools)
}

/// Validates and parses a single `BROKER ATTACH v1 ...` line against live `pools` and `routes`.
pub fn parse_attach_line_with_pools(
    raw_bytes: &[u8],
    config: &BrokerConfig,
    pools: &PoolManager,
) -> Result<AttachParams, ParseAttachError> {
    if raw_bytes.len() > MAX_ATTACH_LINE_BYTES {
        return Err(ParseAttachError::BadRequest(
            "handshake line exceeded 4096 bytes".into(),
        ));
    }

    let trimmed = raw_bytes.strip_suffix(b"\n").unwrap_or(raw_bytes);
    let trimmed = trimmed.strip_suffix(b"\r").unwrap_or(trimmed);

    // Reject any non-ASCII or ASCII control characters (including NUL, CR, ESC, TAB).
    if trimmed.is_empty() || trimmed.iter().any(|&b| !(0x20..=0x7e).contains(&b)) {
        return Err(ParseAttachError::BadRequest(
            "handshake line must contain printable ASCII only".into(),
        ));
    }

    let line = std::str::from_utf8(trimmed)
        .map_err(|_| ParseAttachError::BadRequest("handshake line is not valid ASCII".into()))?;

    let mut tokens = line.split_ascii_whitespace();
    let t0 = tokens.next();
    let t1 = tokens.next();
    let t2 = tokens.next();
    if t0 != Some("BROKER") || t1 != Some("ATTACH") || t2 != Some("v1") {
        return Err(ParseAttachError::BadRequest(
            "expected header `BROKER ATTACH v1 ...`".into(),
        ));
    }

    let mut seen = HashSet::new();
    let mut id: Option<String> = None;
    let mut host: Option<String> = None;
    let mut port: Option<u16> = None;
    let mut proxy_raw: Option<String> = None;
    let mut ttl_req: Option<u64> = None;
    let mut replay: usize = 0;
    let mut replace = false;

    for tok in tokens {
        let Some((key, val)) = tok.split_once('=') else {
            return Err(ParseAttachError::BadRequest(
                "expected key=value token".into(),
            ));
        };
        if val.is_empty() {
            return Err(ParseAttachError::BadRequest(format!(
                "empty value for key `{key}`"
            )));
        }
        if !seen.insert(key) {
            return Err(ParseAttachError::BadRequest(format!(
                "duplicate key `{key}`"
            )));
        }

        match key {
            "id" => {
                if !is_valid_session_id(val) {
                    return Err(ParseAttachError::BadRequest(
                        "session id must match ^[A-Za-z0-9_.-]{1,64}$".into(),
                    ));
                }
                id = Some(val.to_string());
            }
            "host" => {
                if !is_valid_host(val) {
                    return Err(ParseAttachError::BadRequest("invalid host".into()));
                }
                host = Some(val.to_string());
            }
            "port" => {
                let p: u16 = val
                    .parse()
                    .map_err(|_| ParseAttachError::BadRequest("invalid port".into()))?;
                if p == 0 {
                    return Err(ParseAttachError::BadRequest(
                        "port must be in 1..=65535".into(),
                    ));
                }
                port = Some(p);
            }
            "proxy" => {
                proxy_raw = Some(val.to_string());
            }
            "ttl" => {
                let secs: u64 = val
                    .parse()
                    .map_err(|_| ParseAttachError::BadRequest("invalid ttl".into()))?;
                ttl_req = Some(secs);
            }
            "replay" => {
                let bytes: usize = val
                    .parse()
                    .map_err(|_| ParseAttachError::BadRequest("invalid replay".into()))?;
                replay = bytes;
            }
            "replace" => match val {
                "0" => replace = false,
                "1" => replace = true,
                _ => {
                    return Err(ParseAttachError::BadRequest(
                        "replace must be 0 or 1".into(),
                    ));
                }
            },
            _ => {
                return Err(ParseAttachError::BadRequest(format!(
                    "unknown parameter `{key}`"
                )));
            }
        }
    }

    let id = id.ok_or_else(|| ParseAttachError::BadRequest("missing required key `id`".into()))?;
    let host =
        host.ok_or_else(|| ParseAttachError::BadRequest("missing required key `host`".into()))?;
    let port =
        port.ok_or_else(|| ParseAttachError::BadRequest("missing required key `port`".into()))?;

    let target = match proxy_raw {
        Some(raw) => {
            if let Some(pool_name) = raw.strip_prefix("pool:") {
                if !is_valid_pool_name(pool_name) {
                    return Err(ParseAttachError::BadRequest("invalid pool name".into()));
                }
                if !pools.has_pool(pool_name) {
                    return Err(ParseAttachError::UnknownPool(format!(
                        "unknown pool `{pool_name}`"
                    )));
                }
                LogicalTarget::Pool {
                    pool: pool_name.to_string(),
                    host,
                    port,
                }
            } else {
                match resolve_proxy(&raw, &config.proxies) {
                    Ok(ep) => LogicalTarget::Direct(UpstreamTarget {
                        host,
                        port,
                        proxy: Some(ep),
                    }),
                    Err(ProxyError::UnknownProfile(name)) => {
                        return Err(ParseAttachError::UnknownProxyProfile(format!(
                            "unknown proxy profile `{name}`"
                        )));
                    }
                    Err(_) => {
                        // Never include the raw proxy token in the error message.
                        return Err(ParseAttachError::BadRequest(
                            "invalid proxy specification".into(),
                        ));
                    }
                }
            }
        }
        None => match pools.match_route(&host, port) {
            Some(route_target) => route_target,
            None => LogicalTarget::Direct(UpstreamTarget {
                host,
                port,
                proxy: None,
            }),
        },
    };

    Ok(AttachParams {
        id,
        target,
        ttl_secs: config.clamp_ttl(ttl_req),
        replay,
        replace,
    })
}

pub fn is_valid_session_id(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 64
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
}

fn is_valid_host(host: &str) -> bool {
    !host.is_empty()
        && host.len() <= 255
        && host
            .bytes()
            .all(|b| (0x21..=0x7e).contains(&b) && !matches!(b, b'/' | b'\\' | b'@'))
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::proxy::{ProxyProfileConfig, SecretString};

    #[test]
    fn parses_valid_attach_line() {
        let mut cfg = BrokerConfig::default();
        cfg.proxies.insert(
            "p1".to_string(),
            ProxyProfileConfig {
                url: Some(SecretString::new("http://u:p@proxy.example.com:8080")),
                ..Default::default()
            },
        );
        let req = parse_attach_line(
            b"BROKER ATTACH v1 id=bot_1.a-2 host=mud.example.com port=4000 proxy=profile:p1 ttl=120 replay=4096 replace=1\r\n",
            &cfg,
        )
        .unwrap();
        assert_eq!(req.id, "bot_1.a-2");
        assert_eq!(req.ttl_secs, 120);
        assert_eq!(req.replay, 4096);
        assert!(req.replace);
        match req.target {
            LogicalTarget::Direct(ut) => {
                assert_eq!(ut.host, "mud.example.com");
                assert_eq!(ut.port, 4000);
                assert_eq!(
                    ut.proxy.as_ref().unwrap().redacted_summary(),
                    "profile:p1 (http://proxy.example.com:8080)"
                );
            }
            other => panic!("expected Direct target, got {other:?}"),
        }
    }

    #[test]
    fn parses_pool_and_route_attach_lines() {
        use crate::pool::{PoolConfig, PoolKind, PoolNodeConfig, RouteConfig};

        let mut cfg = BrokerConfig::default();
        cfg.pools.insert(
            "pool_a".to_string(),
            PoolConfig {
                kind: PoolKind::ProxyChain,
                connector: Some("socks5".to_string()),
                strategy: None,
                nodes_file: None,
                default_max_conns: 0,
                max_fails: 3,
                fail_timeout_secs: 30,
                nodes: vec![PoolNodeConfig {
                    name: None,
                    addr: SecretString::new("127.0.0.1:1080"),
                    max_conns: None,
                }],
            },
        );
        cfg.routes.insert(
            "r1".to_string(),
            RouteConfig {
                match_addr: "127.0.0.1:10000".to_string(),
                pool: "pool_a".to_string(),
                target: Some("mud.example.com:4000".to_string()),
            },
        );

        let pools = PoolManager::from_config(&cfg).unwrap();

        let explicit = parse_attach_line_with_pools(
            b"BROKER ATTACH v1 id=b1 host=mud.example.com port=4000 proxy=pool:pool_a\r\n",
            &cfg,
            &pools,
        )
        .unwrap();
        assert_eq!(
            explicit.target,
            LogicalTarget::Pool {
                pool: "pool_a".to_string(),
                host: "mud.example.com".to_string(),
                port: 4000,
            }
        );

        let routed = parse_attach_line_with_pools(
            b"BROKER ATTACH v1 id=b2 host=127.0.0.1 port=10000\r\n",
            &cfg,
            &pools,
        )
        .unwrap();
        assert_eq!(
            routed.target,
            LogicalTarget::Route {
                route: "r1".to_string(),
                pool: "pool_a".to_string(),
                match_addr: "127.0.0.1:10000".to_string(),
                target: Some(("mud.example.com".to_string(), 4000)),
            }
        );

        let err = parse_attach_line_with_pools(
            b"BROKER ATTACH v1 id=b3 host=mud.example.com port=4000 proxy=pool:missing\r\n",
            &cfg,
            &pools,
        )
        .unwrap_err();
        assert_eq!(err.code(), "UNKNOWN_POOL");
    }

    #[test]
    fn rejects_invalid_inputs() {
        let cfg = BrokerConfig::default();
        assert!(parse_attach_line(b"HELLO\r\n", &cfg).is_err());
        assert!(parse_attach_line(
            b"BROKER ATTACH v1 id=bad/id host=127.0.0.1 port=4000\n",
            &cfg
        )
        .is_err());
        assert!(
            parse_attach_line(b"BROKER ATTACH v1 id=ok host=127.0.0.1 port=0\n", &cfg).is_err()
        );
        assert!(parse_attach_line(
            b"BROKER ATTACH v1 id=ok host=127.0.0.1 port=4000 foo=bar\n",
            &cfg
        )
        .is_err());
        assert!(parse_attach_line(
            b"BROKER ATTACH v1 id=ok host=127.0.0.1 port=4000 replace=2\n",
            &cfg
        )
        .is_err());
        assert!(parse_attach_line(
            b"BROKER ATTACH v1 id=ok\x00 host=127.0.0.1 port=4000\n",
            &cfg
        )
        .is_err());
        assert!(matches!(
            parse_attach_line(
                b"BROKER ATTACH v1 id=ok host=127.0.0.1 port=4000 proxy=profile:nope\n",
                &cfg
            ),
            Err(ParseAttachError::UnknownProxyProfile(_))
        ));
    }

    #[test]
    fn clamps_ttl_to_configured_bounds() {
        let cfg = BrokerConfig {
            max_ttl_secs: 300,
            ..Default::default()
        };
        let r1 = parse_attach_line(
            b"BROKER ATTACH v1 id=s1 host=127.0.0.1 port=4000 ttl=9999\n",
            &cfg,
        )
        .unwrap();
        assert_eq!(r1.ttl_secs, 300);

        let r2 = parse_attach_line(
            b"BROKER ATTACH v1 id=s1 host=127.0.0.1 port=4000 ttl=0\n",
            &cfg,
        )
        .unwrap();
        assert_eq!(r2.ttl_secs, 1);
    }
}
