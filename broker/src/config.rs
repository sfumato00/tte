//! Broker configuration loading and validation (`broker.toml` + CLI overrides).

use std::collections::{BTreeMap, HashMap};
use std::fmt;
use std::path::{Path, PathBuf};
use std::time::Duration;

use serde::Deserialize;

use crate::pool::{format_toml_error, validate_broker_pools, PoolConfig, RouteConfig};
use crate::proxy::ProxyProfileConfig;

pub const DEFAULT_LISTEN_ADDR: &str = "127.0.0.1:17700";
pub const DEFAULT_CONTROL_SOCK: &str = "/tmp/mud-broker.sock";
pub const DEFAULT_TTL_SECS: u64 = 60;
pub const DEFAULT_MAX_TTL_SECS: u64 = 3600;
pub const DEFAULT_RING_BYTES: usize = 256 * 1024;
pub const DEFAULT_CONNECT_TIMEOUT_SECS: u64 = 15;
pub const DEFAULT_HANDSHAKE_TIMEOUT_SECS: u64 = 5;
pub const DEFAULT_MAX_SESSIONS: usize = 512;
pub const DEFAULT_KEEPALIVE_IDLE_SECS: u64 = 30;
pub const DEFAULT_KEEPALIVE_INTERVAL_SECS: u64 = 10;
pub const DEFAULT_TAP_CHANNEL_CAPACITY: usize = 256;
pub const DEFAULT_DISPLAY_ENCODING: &str = "gb18030";
pub const DEFAULT_BLOCK_MCCP: bool = true;
pub const DEFAULT_MSS_COALESCE_MS: u64 = 250;
pub const DEFAULT_READY_MIN_SECS: u64 = 5;

/// Supported text/wire encodings for `tap`, `send`, and `ready_patterns`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum TextEncoding {
    Gb18030,
    Utf8,
    Raw,
}

impl TextEncoding {
    pub fn parse(name: &str) -> Result<Self, String> {
        match name.trim().to_ascii_lowercase().as_str() {
            "gb18030" | "gbk" => Ok(TextEncoding::Gb18030),
            "utf8" | "utf-8" => Ok(TextEncoding::Utf8),
            "raw" => Ok(TextEncoding::Raw),
            other => Err(format!(
                "unsupported encoding `{other}` (expected gb18030, utf8, or raw)"
            )),
        }
    }

    pub fn as_str(self) -> &'static str {
        match self {
            TextEncoding::Gb18030 => "gb18030",
            TextEncoding::Utf8 => "utf8",
            TextEncoding::Raw => "raw",
        }
    }
}

/// Top-level runtime configuration for `mud-broker serve`.
#[derive(Debug, Clone, Deserialize)]
#[serde(default)]
pub struct BrokerConfig {
    pub listen_addr: String,
    pub control_sock: PathBuf,
    pub default_ttl_secs: u64,
    pub max_ttl_secs: u64,
    pub ring_bytes: usize,
    pub connect_timeout_secs: u64,
    pub handshake_timeout_secs: u64,
    pub max_sessions: usize,
    pub keepalive_idle_secs: u64,
    pub keepalive_interval_secs: u64,
    pub tap_channel_capacity: usize,
    pub display_encoding: String,
    pub block_mccp: bool,
    pub mss_coalesce_ms: u64,
    pub ready_patterns: Vec<String>,
    pub ready_heuristic: bool,
    pub ready_min_secs: u64,
    pub proxies: HashMap<String, ProxyProfileConfig>,
    pub pools_file: Option<PathBuf>,
    pub pools: BTreeMap<String, PoolConfig>,
    pub routes: BTreeMap<String, RouteConfig>,
    #[serde(skip)]
    pub config_path: Option<PathBuf>,
}

impl Default for BrokerConfig {
    fn default() -> Self {
        Self {
            listen_addr: DEFAULT_LISTEN_ADDR.to_string(),
            control_sock: PathBuf::from(DEFAULT_CONTROL_SOCK),
            default_ttl_secs: DEFAULT_TTL_SECS,
            max_ttl_secs: DEFAULT_MAX_TTL_SECS,
            ring_bytes: DEFAULT_RING_BYTES,
            connect_timeout_secs: DEFAULT_CONNECT_TIMEOUT_SECS,
            handshake_timeout_secs: DEFAULT_HANDSHAKE_TIMEOUT_SECS,
            max_sessions: DEFAULT_MAX_SESSIONS,
            keepalive_idle_secs: DEFAULT_KEEPALIVE_IDLE_SECS,
            keepalive_interval_secs: DEFAULT_KEEPALIVE_INTERVAL_SECS,
            tap_channel_capacity: DEFAULT_TAP_CHANNEL_CAPACITY,
            display_encoding: DEFAULT_DISPLAY_ENCODING.to_string(),
            block_mccp: DEFAULT_BLOCK_MCCP,
            mss_coalesce_ms: DEFAULT_MSS_COALESCE_MS,
            ready_patterns: Vec::new(),
            ready_heuristic: true,
            ready_min_secs: DEFAULT_READY_MIN_SECS,
            proxies: HashMap::new(),
            pools_file: None,
            pools: BTreeMap::new(),
            routes: BTreeMap::new(),
            config_path: None,
        }
    }
}

#[derive(Debug)]
pub struct ConfigError(pub String);

impl fmt::Display for ConfigError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for ConfigError {}

impl BrokerConfig {
    /// Loads a `BrokerConfig` from a TOML file and validates all fields.
    pub fn from_file(path: &Path) -> Result<Self, ConfigError> {
        let raw = std::fs::read_to_string(path)
            .map_err(|e| ConfigError(format!("failed to read config {}: {e}", path.display())))?;
        let mut cfg: BrokerConfig = toml::from_str(&raw).map_err(|e| {
            ConfigError(format!(
                "failed to parse config {}: {}",
                path.display(),
                format_toml_error(&raw, &e)
            ))
        })?;
        cfg.config_path = Some(path.to_path_buf());
        cfg.validate()?;
        Ok(cfg)
    }

    /// Validates configuration invariants and proxy profiles.
    pub fn validate(&self) -> Result<(), ConfigError> {
        if self.listen_addr.trim().is_empty() {
            return Err(ConfigError("listen_addr must not be empty".into()));
        }
        if self.control_sock.as_os_str().is_empty() {
            return Err(ConfigError("control_sock must not be empty".into()));
        }
        if self.max_ttl_secs == 0 {
            return Err(ConfigError("max_ttl_secs must be >= 1".into()));
        }
        if self.default_ttl_secs == 0 || self.default_ttl_secs > self.max_ttl_secs {
            return Err(ConfigError(format!(
                "default_ttl_secs ({}) must be in 1..={}",
                self.default_ttl_secs, self.max_ttl_secs
            )));
        }
        if self.connect_timeout_secs == 0 {
            return Err(ConfigError("connect_timeout_secs must be >= 1".into()));
        }
        if self.handshake_timeout_secs == 0 {
            return Err(ConfigError("handshake_timeout_secs must be >= 1".into()));
        }
        if self.max_sessions == 0 {
            return Err(ConfigError("max_sessions must be >= 1".into()));
        }
        if self.tap_channel_capacity == 0 {
            return Err(ConfigError("tap_channel_capacity must be >= 1".into()));
        }
        let enc = TextEncoding::parse(&self.display_encoding).map_err(ConfigError)?;
        if enc == TextEncoding::Raw {
            return Err(ConfigError(
                "display_encoding must be a text encoding (`gb18030` or `utf8`)".into(),
            ));
        }
        for (name, profile) in &self.proxies {
            profile
                .to_endpoint(name)
                .map_err(|e| ConfigError(format!("proxy profile `{name}` invalid: {e}")))?;
        }
        validate_broker_pools(self).map_err(|e| ConfigError(e.to_string()))?;
        Ok(())
    }

    pub fn display_encoding_enum(&self) -> TextEncoding {
        TextEncoding::parse(&self.display_encoding).unwrap_or(TextEncoding::Gb18030)
    }

    pub fn connect_timeout(&self) -> Duration {
        Duration::from_secs(self.connect_timeout_secs)
    }

    pub fn handshake_timeout(&self) -> Duration {
        Duration::from_secs(self.handshake_timeout_secs)
    }

    pub fn clamp_ttl(&self, requested: Option<u64>) -> u64 {
        requested
            .unwrap_or(self.default_ttl_secs)
            .clamp(1, self.max_ttl_secs)
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn default_config_is_valid() {
        let cfg = BrokerConfig::default();
        assert!(cfg.validate().is_ok());
        assert_eq!(cfg.ring_bytes, 262_144);
        assert_eq!(cfg.default_ttl_secs, 60);
        assert_eq!(cfg.display_encoding_enum(), TextEncoding::Gb18030);
        assert!(cfg.block_mccp);
        assert_eq!(cfg.mss_coalesce_ms, 250);
    }

    #[test]
    fn parse_toml_with_redacted_proxy_profile() {
        let raw = r#"
listen_addr = "127.0.0.1:17701"
control_sock = "/tmp/test-broker.sock"
default_ttl_secs = 45
block_mccp = false
mss_coalesce_ms = 180
ready_patterns = ["Welcome", "Logged in"]

[proxies.pool_a]
url = "http://user_a:secret_a@proxy.example.com:8080"
"#;
        let cfg: BrokerConfig = toml::from_str(raw).unwrap();
        assert!(cfg.validate().is_ok());
        assert_eq!(cfg.default_ttl_secs, 45);
        assert!(!cfg.block_mccp);
        assert_eq!(cfg.mss_coalesce_ms, 180);
        assert_eq!(cfg.ready_patterns.len(), 2);
        let dbg = format!("{cfg:?}");
        assert!(!dbg.contains("secret_a"));
        assert!(!dbg.contains("user_a"));
    }
}
