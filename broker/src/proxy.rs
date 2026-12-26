//! Redacted credentials, proxy specification parsing, and native upstream dialers
//! (direct TCP, HTTP CONNECT with optional Basic Auth, and SOCKS5 RFC 1928/1929).

use std::collections::HashMap;
use std::fmt;
use std::io;
use std::net::{Ipv4Addr, Ipv6Addr};
use std::time::{Duration, Instant};

use base64::Engine as _;
use serde::Deserialize;
use socket2::{SockRef, TcpKeepalive};
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::TcpStream;

const MAX_HTTP_HEADER_BYTES: usize = 16 * 1024;

/// A string wrapper holding sensitive material whose `Debug` and `Display`
/// implementations always render `<redacted>`.
#[derive(Clone, PartialEq, Eq)]
pub struct SecretString(String);

impl SecretString {
    pub fn new(value: impl Into<String>) -> Self {
        Self(value.into())
    }

    /// Exposes the underlying secret value only where strictly required (e.g., wire auth).
    pub fn expose(&self) -> &str {
        &self.0
    }

    pub fn is_empty(&self) -> bool {
        self.0.is_empty()
    }
}

impl fmt::Debug for SecretString {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("<redacted>")
    }
}

impl fmt::Display for SecretString {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str("<redacted>")
    }
}

impl<'de> Deserialize<'de> for SecretString {
    fn deserialize<D>(deserializer: D) -> Result<Self, D::Error>
    where
        D: serde::Deserializer<'de>,
    {
        String::deserialize(deserializer).map(SecretString)
    }
}

/// Supported upstream proxy protocols.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ProxyKind {
    HttpConnect,
    Socks5,
}

impl ProxyKind {
    pub fn scheme(self) -> &'static str {
        match self {
            ProxyKind::HttpConnect => "http",
            ProxyKind::Socks5 => "socks5",
        }
    }
}

/// Optional credentials for proxy authentication.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProxyAuth {
    pub username: SecretString,
    pub password: SecretString,
}

/// Parsed proxy endpoint with redacted credentials.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProxyEndpoint {
    pub kind: ProxyKind,
    pub host: String,
    pub port: u16,
    pub auth: Option<ProxyAuth>,
    pub profile: Option<String>,
}

impl ProxyEndpoint {
    /// Returns a credential-free summary suitable for logs and control status output.
    pub fn redacted_summary(&self) -> String {
        let authority = format_authority(&self.host, self.port);
        match &self.profile {
            Some(name) => format!("profile:{name} ({}://{authority})", self.kind.scheme()),
            None => format!("{}://{authority}", self.kind.scheme()),
        }
    }

    /// Compares the effective proxy transport endpoint (kind, host, port).
    pub fn same_endpoint(&self, other: &Self) -> bool {
        self.kind == other.kind && self.host == other.host && self.port == other.port
    }
}

/// Upstream MUD server target (plus optional proxy).
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct UpstreamTarget {
    pub host: String,
    pub port: u16,
    pub proxy: Option<ProxyEndpoint>,
}

impl UpstreamTarget {
    pub fn display_summary(&self) -> String {
        format_authority(&self.host, self.port)
    }

    /// Returns `true` when host, port, and proxy endpoint all match.
    pub fn same_endpoint(&self, other: &Self) -> bool {
        if self.host != other.host || self.port != other.port {
            return false;
        }
        match (&self.proxy, &other.proxy) {
            (None, None) => true,
            (Some(a), Some(b)) => a.same_endpoint(b),
            _ => false,
        }
    }
}

/// Named proxy profile entry loaded from `broker.toml`.
#[derive(Debug, Clone, Default, Deserialize)]
pub struct ProxyProfileConfig {
    pub url: Option<SecretString>,
    pub kind: Option<String>,
    pub host: Option<String>,
    pub port: Option<u16>,
    pub username: Option<SecretString>,
    pub password: Option<SecretString>,
}

impl ProxyProfileConfig {
    pub fn to_endpoint(&self, profile_name: &str) -> Result<ProxyEndpoint, ProxyError> {
        if let Some(url) = &self.url {
            let mut ep = parse_proxy_url(url.expose())?;
            ep.profile = Some(profile_name.to_string());
            return Ok(ep);
        }

        let kind_str = self
            .kind
            .as_deref()
            .ok_or_else(|| ProxyError::InvalidSpec("profile missing `url` or `kind`".into()))?;
        let kind = match kind_str.to_ascii_lowercase().as_str() {
            "http" | "http_connect" | "http-connect" => ProxyKind::HttpConnect,
            "socks5" | "socks5h" => ProxyKind::Socks5,
            _ => return Err(ProxyError::InvalidSpec("unsupported proxy kind".into())),
        };
        let host = self
            .host
            .as_deref()
            .ok_or_else(|| ProxyError::InvalidSpec("profile missing `host`".into()))?;
        validate_host(host)?;
        let port = self
            .port
            .filter(|&p| p > 0)
            .ok_or_else(|| ProxyError::InvalidSpec("profile missing valid `port`".into()))?;

        let auth = match (&self.username, &self.password) {
            (Some(u), Some(p)) => {
                validate_credential(u.expose())?;
                validate_credential(p.expose())?;
                Some(ProxyAuth {
                    username: u.clone(),
                    password: p.clone(),
                })
            }
            (Some(u), None) => {
                validate_credential(u.expose())?;
                Some(ProxyAuth {
                    username: u.clone(),
                    password: SecretString::new(""),
                })
            }
            (None, Some(_)) => {
                return Err(ProxyError::InvalidSpec(
                    "profile specifies password without username".into(),
                ));
            }
            (None, None) => None,
        };

        Ok(ProxyEndpoint {
            kind,
            host: host.to_string(),
            port,
            auth,
            profile: Some(profile_name.to_string()),
        })
    }
}

/// Errors produced when parsing proxy specs or dialing upstream targets.
#[derive(Debug)]
pub enum ProxyError {
    UnknownProfile(String),
    InvalidSpec(String),
    Timeout,
    Io(io::Error),
    Handshake(String),
}

impl fmt::Display for ProxyError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            ProxyError::UnknownProfile(name) => write!(f, "unknown proxy profile: {name}"),
            ProxyError::InvalidSpec(msg) => write!(f, "invalid proxy specification: {msg}"),
            ProxyError::Timeout => write!(f, "upstream dial timed out"),
            ProxyError::Io(err) => write!(f, "upstream io error: {err}"),
            ProxyError::Handshake(msg) => write!(f, "proxy handshake failed: {msg}"),
        }
    }
}

impl std::error::Error for ProxyError {}

impl From<io::Error> for ProxyError {
    fn from(value: io::Error) -> Self {
        ProxyError::Io(value)
    }
}

/// Resolves a client-supplied `proxy=...` token against configured named profiles or direct URL.
pub fn resolve_proxy(
    spec: &str,
    profiles: &HashMap<String, ProxyProfileConfig>,
) -> Result<ProxyEndpoint, ProxyError> {
    if let Some(name) = spec.strip_prefix("profile:") {
        if name.is_empty()
            || !name
                .chars()
                .all(|c| c.is_ascii_alphanumeric() || matches!(c, '_' | '-' | '.'))
        {
            return Err(ProxyError::InvalidSpec("invalid profile name".into()));
        }
        let profile = profiles
            .get(name)
            .ok_or_else(|| ProxyError::UnknownProfile(name.to_string()))?;
        return profile.to_endpoint(name);
    }
    parse_proxy_url(spec)
}

/// Parses `http://[user:pass@]host:port` or `socks5://[user:pass@]host:port`.
///
/// Error messages never echo credentials or the raw URL string.
pub fn parse_proxy_url(raw: &str) -> Result<ProxyEndpoint, ProxyError> {
    if raw.is_empty() || raw.bytes().any(|b| b <= 0x20 || b >= 0x7f) {
        return Err(ProxyError::InvalidSpec(
            "proxy url contains empty or non-printable characters".into(),
        ));
    }

    let (kind, rest) = if let Some(r) = strip_scheme_ci(raw, "http://") {
        (ProxyKind::HttpConnect, r)
    } else if let Some(r) = strip_scheme_ci(raw, "socks5://") {
        (ProxyKind::Socks5, r)
    } else if let Some(r) = strip_scheme_ci(raw, "socks5h://") {
        (ProxyKind::Socks5, r)
    } else {
        return Err(ProxyError::InvalidSpec(
            "expected http://, socks5://, or profile:<name>".into(),
        ));
    };

    let authority = rest.strip_suffix('/').unwrap_or(rest);
    if authority.is_empty() || authority.contains('/') || authority.contains('?') {
        return Err(ProxyError::InvalidSpec(
            "proxy url must not include path or query".into(),
        ));
    }

    let (auth, hostport) = match authority.rsplit_once('@') {
        Some((userinfo, hp)) => {
            let (raw_user, raw_pass) = match userinfo.split_once(':') {
                Some((u, p)) => (u, p),
                None => (userinfo, ""),
            };
            let user = percent_decode(raw_user)?;
            let pass = percent_decode(raw_pass)?;
            validate_credential(&user)?;
            validate_credential(&pass)?;
            (
                Some(ProxyAuth {
                    username: SecretString::new(user),
                    password: SecretString::new(pass),
                }),
                hp,
            )
        }
        None => (None, authority),
    };

    let (host, port) = parse_host_port(hostport)?;
    validate_host(&host)?;

    Ok(ProxyEndpoint {
        kind,
        host,
        port,
        auth,
        profile: None,
    })
}

/// Best-effort Linux `TCP_QUICKACK` re-arm to prevent 40ms Delayed ACK / spurious TLP stalls.
#[inline]
pub fn set_tcp_quickack_best_effort(stream: &TcpStream) {
    #[cfg(target_os = "linux")]
    {
        let _ = SockRef::from(stream).set_quickack(true);
    }
    #[cfg(not(target_os = "linux"))]
    {
        let _ = stream;
    }
}

/// Applies `TCP_NODELAY`, Linux `TCP_QUICKACK`, and optional TCP keepalive parameters to a connected socket.
pub fn configure_tcp_socket(
    stream: &TcpStream,
    keepalive_idle_secs: u64,
    keepalive_interval_secs: u64,
) -> io::Result<()> {
    stream.set_nodelay(true)?;
    set_tcp_quickack_best_effort(stream);
    if keepalive_idle_secs > 0 {
        let keepalive = TcpKeepalive::new()
            .with_time(Duration::from_secs(keepalive_idle_secs))
            .with_interval(Duration::from_secs(keepalive_interval_secs.max(1)));
        let sock_ref = SockRef::from(stream);
        sock_ref.set_tcp_keepalive(&keepalive)?;
    }
    Ok(())
}

/// Best-effort Linux `TCP_INFO` RTT lookup (`tcpi_rtt` in milliseconds) on an active socket.
///
/// Uses a direct `getsockopt(IPPROTO_TCP, TCP_INFO)` FFI call without adding a `libc` dependency.
/// On non-Linux platforms, always returns `None`.
#[cfg(target_os = "linux")]
pub fn tcp_info_rtt_ms(stream: &TcpStream) -> Option<f64> {
    use std::os::fd::AsRawFd;

    // Linux <netinet/in.h> & <linux/tcp.h> constants (ABI-frozen on x86_64 & aarch64):
    // IPPROTO_TCP = 6, TCP_INFO = 11, struct tcp_info::tcpi_rtt at byte offset 68 (u32, µs).
    const IPPROTO_TCP: i32 = 6;
    const TCP_INFO: i32 = 11;

    extern "C" {
        fn getsockopt(
            sockfd: i32,
            level: i32,
            optname: i32,
            optval: *mut std::ffi::c_void,
            optlen: *mut u32,
        ) -> i32;
    }

    let mut buf = [0u32; 64];
    let mut len = std::mem::size_of_val(&buf) as u32;
    // SAFETY: `buf` is a 256-byte zero-initialized, u32-aligned buffer and `len` holds its exact
    // byte capacity. `getsockopt` writes at most `len` bytes and updates `len` with bytes written.
    let rc = unsafe {
        getsockopt(
            stream.as_raw_fd(),
            IPPROTO_TCP,
            TCP_INFO,
            buf.as_mut_ptr().cast::<std::ffi::c_void>(),
            &mut len,
        )
    };
    if rc == 0 && len >= 72 {
        let rtt_us = buf[17];
        if rtt_us > 0 {
            return Some(rtt_us as f64 / 1000.0);
        }
    }
    None
}

/// Best-effort Linux `TCP_INFO` RTT lookup (`tcpi_rtt` in milliseconds) on an active socket.
///
/// Always returns `None` on non-Linux platforms.
#[cfg(not(target_os = "linux"))]
pub fn tcp_info_rtt_ms(stream: &TcpStream) -> Option<f64> {
    let _ = stream;
    None
}

/// Dials an upstream MUD server directly or via the configured HTTP CONNECT / SOCKS5 proxy,
/// returning both the connected stream and a passive 1x end-to-end RTT measurement.
pub async fn dial_upstream_with_rtt(
    target: &UpstreamTarget,
    connect_timeout: Duration,
    keepalive_idle_secs: u64,
    keepalive_interval_secs: u64,
) -> Result<(TcpStream, Duration), ProxyError> {
    tokio::time::timeout(
        connect_timeout,
        dial_upstream_inner(target, keepalive_idle_secs, keepalive_interval_secs),
    )
    .await
    .map_err(|_| ProxyError::Timeout)?
}

/// Dials an upstream MUD server directly or via the configured HTTP CONNECT / SOCKS5 proxy.
pub async fn dial_upstream(
    target: &UpstreamTarget,
    connect_timeout: Duration,
    keepalive_idle_secs: u64,
    keepalive_interval_secs: u64,
) -> Result<TcpStream, ProxyError> {
    dial_upstream_with_rtt(
        target,
        connect_timeout,
        keepalive_idle_secs,
        keepalive_interval_secs,
    )
    .await
    .map(|(stream, _)| stream)
}

async fn dial_upstream_inner(
    target: &UpstreamTarget,
    keepalive_idle_secs: u64,
    keepalive_interval_secs: u64,
) -> Result<(TcpStream, Duration), ProxyError> {
    validate_host(&target.host)?;
    match &target.proxy {
        None => {
            let t0 = Instant::now();
            let stream = TcpStream::connect((target.host.as_str(), target.port)).await?;
            let rtt = t0.elapsed();
            configure_tcp_socket(&stream, keepalive_idle_secs, keepalive_interval_secs)?;
            Ok((stream, rtt))
        }
        Some(proxy) => match proxy.kind {
            ProxyKind::HttpConnect => {
                dial_http_connect(target, proxy, keepalive_idle_secs, keepalive_interval_secs).await
            }
            ProxyKind::Socks5 => {
                dial_socks5(target, proxy, keepalive_idle_secs, keepalive_interval_secs).await
            }
        },
    }
}

async fn dial_http_connect(
    target: &UpstreamTarget,
    proxy: &ProxyEndpoint,
    keepalive_idle_secs: u64,
    keepalive_interval_secs: u64,
) -> Result<(TcpStream, Duration), ProxyError> {
    let mut stream = TcpStream::connect((proxy.host.as_str(), proxy.port)).await?;
    configure_tcp_socket(&stream, keepalive_idle_secs, keepalive_interval_secs)?;

    let authority = format_authority(&target.host, target.port);
    let mut req = format!(
        "CONNECT {authority} HTTP/1.1\r\nHost: {authority}\r\nProxy-Connection: Keep-Alive\r\n"
    );
    if let Some(auth) = &proxy.auth {
        let pair = format!("{}:{}", auth.username.expose(), auth.password.expose());
        let encoded = base64::engine::general_purpose::STANDARD.encode(pair.as_bytes());
        req.push_str("Proxy-Authorization: Basic ");
        req.push_str(&encoded);
        req.push_str("\r\n");
    }
    req.push_str("\r\n");

    // Measure exact 1x end-to-end CONNECT round-trip (RTT_client_proxy + RTT_proxy_target).
    let t0 = Instant::now();
    stream.write_all(req.as_bytes()).await?;
    stream.flush().await?;

    // Read response headers one byte at a time so we never over-read past `\r\n\r\n`
    // into the tunneled MUD stream's initial banner.
    let mut hdr = Vec::with_capacity(256);
    let mut byte = [0u8; 1];
    loop {
        let n = stream.read(&mut byte).await?;
        if n == 0 {
            return Err(ProxyError::Handshake(
                "http proxy closed connection before completing response headers".into(),
            ));
        }
        hdr.push(byte[0]);
        if hdr.ends_with(b"\r\n\r\n") {
            break;
        }
        if hdr.len() >= MAX_HTTP_HEADER_BYTES {
            return Err(ProxyError::Handshake(
                "http proxy response headers exceeded 16 KiB limit".into(),
            ));
        }
    }
    let rtt = t0.elapsed();

    let first_line_end = hdr
        .windows(2)
        .position(|w| w == b"\r\n")
        .ok_or_else(|| ProxyError::Handshake("malformed http proxy response".into()))?;
    let status_line = std::str::from_utf8(&hdr[..first_line_end])
        .map_err(|_| ProxyError::Handshake("non-utf8 http proxy status line".into()))?;
    let mut parts = status_line.split_ascii_whitespace();
    let version = parts
        .next()
        .ok_or_else(|| ProxyError::Handshake("empty http proxy status line".into()))?;
    let code_str = parts
        .next()
        .ok_or_else(|| ProxyError::Handshake("missing http proxy status code".into()))?;
    if !version.starts_with("HTTP/1.") {
        return Err(ProxyError::Handshake(format!(
            "unexpected http version from proxy: {version}"
        )));
    }
    let code: u16 = code_str
        .parse()
        .map_err(|_| ProxyError::Handshake("invalid http proxy status code".into()))?;
    if !(200..300).contains(&code) {
        return Err(ProxyError::Handshake(format!(
            "http proxy rejected CONNECT with status {code}"
        )));
    }

    Ok((stream, rtt))
}

async fn dial_socks5(
    target: &UpstreamTarget,
    proxy: &ProxyEndpoint,
    keepalive_idle_secs: u64,
    keepalive_interval_secs: u64,
) -> Result<(TcpStream, Duration), ProxyError> {
    let mut stream = TcpStream::connect((proxy.host.as_str(), proxy.port)).await?;
    configure_tcp_socket(&stream, keepalive_idle_secs, keepalive_interval_secs)?;

    // RFC 1928 method negotiation
    if proxy.auth.is_some() {
        stream.write_all(&[0x05, 0x02, 0x00, 0x02]).await?;
    } else {
        stream.write_all(&[0x05, 0x01, 0x00]).await?;
    }
    stream.flush().await?;

    let mut method_reply = [0u8; 2];
    stream.read_exact(&mut method_reply).await?;
    if method_reply[0] != 0x05 {
        return Err(ProxyError::Handshake(format!(
            "unexpected socks version {}",
            method_reply[0]
        )));
    }

    match method_reply[1] {
        0x00 => {}
        0x02 => {
            // RFC 1929 Username/Password subnegotiation
            let auth = proxy.auth.as_ref().ok_or_else(|| {
                ProxyError::Handshake("socks5 proxy required username/password auth".into())
            })?;
            let user_bytes = auth.username.expose().as_bytes();
            let pass_bytes = auth.password.expose().as_bytes();
            if user_bytes.len() > 255 || pass_bytes.len() > 255 {
                return Err(ProxyError::Handshake(
                    "socks5 credentials exceed 255-byte RFC 1929 limit".into(),
                ));
            }
            let mut subneg = Vec::with_capacity(3 + user_bytes.len() + pass_bytes.len());
            subneg.push(0x01);
            subneg.push(user_bytes.len() as u8);
            subneg.extend_from_slice(user_bytes);
            subneg.push(pass_bytes.len() as u8);
            subneg.extend_from_slice(pass_bytes);
            stream.write_all(&subneg).await?;
            stream.flush().await?;

            let mut auth_reply = [0u8; 2];
            stream.read_exact(&mut auth_reply).await?;
            if auth_reply[0] != 0x01 || auth_reply[1] != 0x00 {
                return Err(ProxyError::Handshake(format!(
                    "socks5 authentication rejected (status=0x{:02x})",
                    auth_reply[1]
                )));
            }
        }
        0xFF => {
            return Err(ProxyError::Handshake(
                "socks5 proxy rejected all offered authentication methods".into(),
            ));
        }
        other => {
            return Err(ProxyError::Handshake(format!(
                "socks5 proxy selected unsupported auth method 0x{other:02x}"
            )));
        }
    }

    // RFC 1928 CONNECT request
    let mut req = Vec::with_capacity(6 + target.host.len());
    req.extend_from_slice(&[0x05, 0x01, 0x00]);
    if let Ok(v4) = target.host.parse::<Ipv4Addr>() {
        req.push(0x01);
        req.extend_from_slice(&v4.octets());
    } else if let Ok(v6) = target.host.parse::<Ipv6Addr>() {
        req.push(0x04);
        req.extend_from_slice(&v6.octets());
    } else {
        let host_bytes = target.host.as_bytes();
        if host_bytes.len() > 255 {
            return Err(ProxyError::Handshake(
                "target hostname exceeds 255-byte socks5 limit".into(),
            ));
        }
        req.push(0x03);
        req.push(host_bytes.len() as u8);
        req.extend_from_slice(host_bytes);
    }
    req.extend_from_slice(&target.port.to_be_bytes());

    // Measure exact 1x end-to-end CONNECT round-trip (RTT_client_proxy + RTT_proxy_target).
    let t0 = Instant::now();
    stream.write_all(&req).await?;
    stream.flush().await?;

    // Exact reply read (zero over-read into tunneled stream)
    let mut rep_hdr = [0u8; 4];
    stream.read_exact(&mut rep_hdr).await?;
    if rep_hdr[0] != 0x05 {
        return Err(ProxyError::Handshake(format!(
            "unexpected socks5 reply version {}",
            rep_hdr[0]
        )));
    }
    if rep_hdr[1] != 0x00 {
        return Err(ProxyError::Handshake(format!(
            "socks5 CONNECT failed: {} (0x{:02x})",
            socks5_reply_desc(rep_hdr[1]),
            rep_hdr[1]
        )));
    }

    match rep_hdr[3] {
        0x01 => {
            let mut rest = [0u8; 6];
            stream.read_exact(&mut rest).await?;
        }
        0x04 => {
            let mut rest = [0u8; 18];
            stream.read_exact(&mut rest).await?;
        }
        0x03 => {
            let mut len_buf = [0u8; 1];
            stream.read_exact(&mut len_buf).await?;
            let mut rest = vec![0u8; len_buf[0] as usize + 2];
            stream.read_exact(&mut rest).await?;
        }
        atyp => {
            return Err(ProxyError::Handshake(format!(
                "socks5 reply contained unknown address type 0x{atyp:02x}"
            )));
        }
    }
    let rtt = t0.elapsed();

    Ok((stream, rtt))
}

fn socks5_reply_desc(code: u8) -> &'static str {
    match code {
        0x01 => "general SOCKS server failure",
        0x02 => "connection not allowed by ruleset",
        0x03 => "network unreachable",
        0x04 => "host unreachable",
        0x05 => "connection refused",
        0x06 => "TTL expired",
        0x07 => "command not supported",
        0x08 => "address type not supported",
        _ => "unassigned error",
    }
}

pub(crate) fn strip_scheme_ci<'a>(input: &'a str, scheme: &str) -> Option<&'a str> {
    if input.len() < scheme.len() {
        return None;
    }
    let (prefix, rest) = input.split_at(scheme.len());
    if prefix.eq_ignore_ascii_case(scheme) {
        Some(rest)
    } else {
        None
    }
}

pub(crate) fn format_authority(host: &str, port: u16) -> String {
    if host.contains(':') && !host.starts_with('[') {
        format!("[{host}]:{port}")
    } else {
        format!("{host}:{port}")
    }
}

pub(crate) fn parse_host_port(input: &str) -> Result<(String, u16), ProxyError> {
    let (host, port_str) = if let Some(rest) = input.strip_prefix('[') {
        let (addr, tail) = rest
            .split_once("]:")
            .ok_or_else(|| ProxyError::InvalidSpec("malformed bracketed ipv6 host:port".into()))?;
        (addr, tail)
    } else {
        input
            .rsplit_once(':')
            .ok_or_else(|| ProxyError::InvalidSpec("proxy missing :port".into()))?
    };

    if host.is_empty() {
        return Err(ProxyError::InvalidSpec("proxy host is empty".into()));
    }
    let port: u16 = port_str
        .parse()
        .map_err(|_| ProxyError::InvalidSpec("invalid proxy port".into()))?;
    if port == 0 {
        return Err(ProxyError::InvalidSpec(
            "proxy port must be 1..=65535".into(),
        ));
    }
    Ok((host.to_string(), port))
}

pub(crate) fn validate_host(host: &str) -> Result<(), ProxyError> {
    if host.is_empty()
        || host.len() > 255
        || host
            .bytes()
            .any(|b| b <= 0x20 || b >= 0x7f || matches!(b, b'/' | b'\\' | b'@'))
    {
        return Err(ProxyError::InvalidSpec("invalid hostname".into()));
    }
    Ok(())
}

pub(crate) fn validate_credential(val: &str) -> Result<(), ProxyError> {
    if val.bytes().any(|b| b < 0x20 || b == 0x7f) {
        return Err(ProxyError::InvalidSpec(
            "proxy credential contains control characters".into(),
        ));
    }
    Ok(())
}

fn percent_decode(input: &str) -> Result<String, ProxyError> {
    let bytes = input.as_bytes();
    let mut out = Vec::with_capacity(bytes.len());
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'%' {
            if i + 2 >= bytes.len() {
                return Err(ProxyError::InvalidSpec("truncated percent encoding".into()));
            }
            let hi = from_hex(bytes[i + 1])
                .ok_or_else(|| ProxyError::InvalidSpec("invalid percent encoding".into()))?;
            let lo = from_hex(bytes[i + 2])
                .ok_or_else(|| ProxyError::InvalidSpec("invalid percent encoding".into()))?;
            out.push((hi << 4) | lo);
            i += 3;
        } else {
            out.push(bytes[i]);
            i += 1;
        }
    }
    String::from_utf8(out).map_err(|_| ProxyError::InvalidSpec("non-utf8 proxy credential".into()))
}

fn from_hex(b: u8) -> Option<u8> {
    match b {
        b'0'..=b'9' => Some(b - b'0'),
        b'a'..=b'f' => Some(b - b'a' + 10),
        b'A'..=b'F' => Some(b - b'A' + 10),
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn secret_string_always_redacts() {
        let s = SecretString::new("super-secret-token");
        assert_eq!(format!("{s}"), "<redacted>");
        assert_eq!(format!("{s:?}"), "<redacted>");
        assert_eq!(s.expose(), "super-secret-token");
    }

    #[test]
    fn parse_http_and_socks5_urls() {
        let ep = parse_proxy_url("http://alice:p%40ss%3A1@proxy.example.com:8080").unwrap();
        assert_eq!(ep.kind, ProxyKind::HttpConnect);
        assert_eq!(ep.host, "proxy.example.com");
        assert_eq!(ep.port, 8080);
        let auth = ep.auth.as_ref().unwrap();
        assert_eq!(auth.username.expose(), "alice");
        assert_eq!(auth.password.expose(), "p@ss:1");
        let dbg = format!("{ep:?}");
        assert!(!dbg.contains("alice"));
        assert!(!dbg.contains("p@ss:1"));
        assert_eq!(ep.redacted_summary(), "http://proxy.example.com:8080");

        let ep2 = parse_proxy_url("socks5://127.0.0.1:1080").unwrap();
        assert_eq!(ep2.kind, ProxyKind::Socks5);
        assert_eq!(ep2.host, "127.0.0.1");
        assert_eq!(ep2.port, 1080);
        assert!(ep2.auth.is_none());
    }

    #[test]
    fn reject_malformed_proxy_urls() {
        assert!(parse_proxy_url("ftp://proxy.example.com:21").is_err());
        assert!(parse_proxy_url("http://proxy.example.com:0").is_err());
        assert!(parse_proxy_url("http://proxy.example.com:8080/path").is_err());
        assert!(parse_proxy_url("http://user:bad%0D%0Apass@proxy.example.com:8080").is_err());
    }

    #[test]
    fn resolve_named_profile() {
        let mut profiles = HashMap::new();
        profiles.insert(
            "demo".to_string(),
            ProxyProfileConfig {
                url: Some(SecretString::new("socks5://u1:p1@socks.example.com:1080")),
                ..Default::default()
            },
        );
        let ep = resolve_proxy("profile:demo", &profiles).unwrap();
        assert_eq!(ep.kind, ProxyKind::Socks5);
        assert_eq!(ep.host, "socks.example.com");
        assert_eq!(ep.port, 1080);
        assert_eq!(ep.profile.as_deref(), Some("demo"));
        assert!(!ep.redacted_summary().contains("u1"));
        assert!(!ep.redacted_summary().contains("p1"));

        assert!(matches!(
            resolve_proxy("profile:missing", &profiles),
            Err(ProxyError::UnknownProfile(_))
        ));
    }
}
