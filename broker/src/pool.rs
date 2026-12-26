//! Generic, hot-reloadable upstream proxy pools (`proxy_chain` and `forwarder`),
//! transparent address routes, passive circuit breaker, RAII connection leases,
//! and redacted runtime inspection snapshots.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::fmt;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::sync::{Arc, Mutex, RwLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use serde::{Deserialize, Serialize};
use tracing::warn;

use crate::config::BrokerConfig;
use crate::proxy::{
    format_authority, parse_host_port, parse_proxy_url, strip_scheme_ci, validate_credential,
    validate_host, ProxyAuth, ProxyEndpoint, ProxyKind, SecretString, UpstreamTarget,
};

pub const DEFAULT_MAX_FAILS: u32 = 3;
pub const DEFAULT_FAIL_TIMEOUT_SECS: u64 = 30;
pub const MAX_FAILOVER_ATTEMPTS: usize = 3;

const RTT_MIN_MS: f64 = 0.1;
const RTT_MAX_MS: f64 = 10_000.0;
const RTT_EWMA_ALPHA: f64 = 0.30;
const LOWEST_RTT_LOAD_PENALTY_MS: f64 = 15.0;
const LOWEST_RTT_UNMEASURED_LOAD_PENALTY_MS: f64 = 25.0;

fn default_max_fails() -> u32 {
    DEFAULT_MAX_FAILS
}

fn default_fail_timeout_secs() -> u64 {
    DEFAULT_FAIL_TIMEOUT_SECS
}

/// Supported upstream pool transport kinds.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum PoolKind {
    ProxyChain,
    Forwarder,
}

/// Supported node selection strategies within a pool.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum PoolStrategy {
    RoundRobin,
    LeastConn,
    LowestRtt,
}

/// Inline node entry under `[[pools.<name>.nodes]]`.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PoolNodeConfig {
    #[serde(default)]
    pub name: Option<String>,
    /// Wrapped in `SecretString` so `Debug` never leaks inline proxy credentials.
    pub addr: SecretString,
    #[serde(default)]
    pub max_conns: Option<usize>,
}

/// Configuration for a single `[pools.<name>]` table.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PoolConfig {
    pub kind: PoolKind,
    #[serde(default)]
    pub connector: Option<String>,
    #[serde(default)]
    pub strategy: Option<PoolStrategy>,
    #[serde(default)]
    pub nodes_file: Option<PathBuf>,
    #[serde(default)]
    pub default_max_conns: usize,
    #[serde(default = "default_max_fails")]
    pub max_fails: u32,
    #[serde(default = "default_fail_timeout_secs")]
    pub fail_timeout_secs: u64,
    #[serde(default)]
    pub nodes: Vec<PoolNodeConfig>,
}

/// Configuration for a transparent `[routes.<name>]` entry.
#[derive(Debug, Clone, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct RouteConfig {
    pub match_addr: String,
    pub pool: String,
    #[serde(default)]
    pub target: Option<String>,
}

/// External pools & routes file referenced via `pools_file` in `broker.toml`.
#[derive(Debug, Clone, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
pub struct PoolsFileConfig {
    pub pools: BTreeMap<String, PoolConfig>,
    pub routes: BTreeMap<String, RouteConfig>,
}

/// Errors produced when loading, validating, or reloading pools and routes.
/// Messages are strictly redacted and never embed raw credentials or source lines.
#[derive(Debug, Clone)]
pub struct PoolError(pub String);

impl fmt::Display for PoolError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for PoolError {}

/// Errors produced when planning a dial against a pool.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PoolAcquireError {
    UnknownPool(String),
    Exhausted { pool: String },
}

impl fmt::Display for PoolAcquireError {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            PoolAcquireError::UnknownPool(name) => write!(f, "unknown pool `{name}`"),
            PoolAcquireError::Exhausted { pool } => {
                write!(
                    f,
                    "pool `{pool}` exhausted (all eligible nodes at max_conns)"
                )
            }
        }
    }
}

impl std::error::Error for PoolAcquireError {}

/// Logical target identity stored on a `SessionActor` for re-attach matching.
///
/// Comparing `LogicalTarget` (rather than the ephemeral node picked on dial #1) ensures
/// re-attaching a pooled or routed session never spuriously fails with `TARGET_MISMATCH`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum LogicalTarget {
    Direct(UpstreamTarget),
    Pool {
        pool: String,
        host: String,
        port: u16,
    },
    Route {
        route: String,
        pool: String,
        match_addr: String,
        target: Option<(String, u16)>,
    },
}

impl LogicalTarget {
    /// Returns `true` when two attach requests address the same logical upstream/route/pool.
    pub fn same_logical_target(&self, other: &Self) -> bool {
        match (self, other) {
            (LogicalTarget::Direct(a), LogicalTarget::Direct(b)) => a.same_endpoint(b),
            (
                LogicalTarget::Pool {
                    pool: p1,
                    host: h1,
                    port: pt1,
                },
                LogicalTarget::Pool {
                    pool: p2,
                    host: h2,
                    port: pt2,
                },
            ) => p1 == p2 && h1 == h2 && pt1 == pt2,
            (
                LogicalTarget::Route {
                    pool: p1,
                    match_addr: m1,
                    target: t1,
                    ..
                },
                LogicalTarget::Route {
                    pool: p2,
                    match_addr: m2,
                    target: t2,
                    ..
                },
            ) => p1 == p2 && m1 == m2 && t1 == t2,
            _ => false,
        }
    }

    /// Returns a credential-free human-readable summary for logs and `TARGET_MISMATCH` replies.
    pub fn display_summary(&self) -> String {
        match self {
            LogicalTarget::Direct(t) => t.display_summary(),
            LogicalTarget::Pool { pool, host, port } => {
                format!("{} (pool:{pool})", format_authority(host, *port))
            }
            LogicalTarget::Route {
                pool,
                match_addr,
                target,
                ..
            } => match target {
                Some((h, p)) => format!("{} (pool:{pool})", format_authority(h, *p)),
                None => format!("{match_addr} (pool:{pool})"),
            },
        }
    }

    /// Returns the pool name if this target dials through a pool.
    pub fn pool_name(&self) -> Option<&str> {
        match self {
            LogicalTarget::Direct(_) => None,
            LogicalTarget::Pool { pool, .. } | LogicalTarget::Route { pool, .. } => Some(pool),
        }
    }

    /// Returns the effective destination `(host, port)` to dial through a `proxy_chain` pool.
    pub fn effective_target_host_port(&self) -> Option<(String, u16)> {
        match self {
            LogicalTarget::Direct(t) => Some((t.host.clone(), t.port)),
            LogicalTarget::Pool { host, port, .. } => Some((host.clone(), *port)),
            LogicalTarget::Route {
                match_addr, target, ..
            } => match target {
                Some((h, p)) => Some((h.clone(), *p)),
                None => parse_host_port(match_addr).ok(),
            },
        }
    }
}

/// Summary returned by `PoolManager::reload()`.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct ReloadSummary {
    pub generation: u64,
    pub pools: usize,
    pub routes: usize,
}

/// Snapshot of a single node returned by `{"cmd":"pools"}`.
#[derive(Debug, Clone, Serialize)]
pub struct PoolNodeSnapshot {
    pub name: String,
    pub addr: String,
    pub active_conns: usize,
    pub max_conns: usize,
    pub healthy: bool,
    pub draining: bool,
    pub consecutive_fails: u32,
    pub cooldown_remaining_s: u64,
    pub total_dials: u64,
    pub total_fails: u64,
    pub cb_trips: u64,
    pub ewma_rtt_ms: Option<f64>,
    pub rtt_samples: u64,
    pub last_rtt_at: Option<u64>,
    pub rtt_age_s: Option<u64>,
}

/// Snapshot of a single pool returned by `{"cmd":"pools"}`.
#[derive(Debug, Clone, Serialize)]
pub struct PoolSnapshot {
    pub name: String,
    pub kind: PoolKind,
    pub strategy: PoolStrategy,
    pub max_fails: u32,
    pub fail_timeout_secs: u64,
    pub total_nodes: usize,
    pub healthy_nodes: usize,
    pub available_nodes: usize,
    pub available_slots: Option<usize>,
    pub active_conns: usize,
    pub cb_trips: u64,
    pub nodes: Vec<PoolNodeSnapshot>,
}

/// Snapshot of a single route returned by `{"cmd":"pools"}`.
#[derive(Debug, Clone, Serialize)]
pub struct RouteSnapshot {
    pub name: String,
    pub match_addr: String,
    pub pool: String,
    pub target: Option<String>,
}

/// Top-level response payload for `{"cmd":"pools"}`.
#[derive(Debug, Clone, Serialize)]
pub struct PoolsSnapshot {
    pub ok: bool,
    pub generation: u64,
    pub reloaded_at: u64,
    pub reloads_ok: u64,
    pub reload_failures: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub last_reload_error: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub last_reload_failed_at: Option<u64>,
    pub pools: Vec<PoolSnapshot>,
    pub routes: Vec<RouteSnapshot>,
}

/// RAII connection lease held across dial and session lifetime.
///
/// Dropping `PoolLease` atomically decrements the node's `active_conns` counter on every exit
/// path (dial failure, cancellation, PreAuth disconnect, upstream EOF, `ctl close`, TTL expiry),
/// even if the node has since moved into `draining` after a hot-reload.
#[derive(Debug)]
pub struct PoolLease {
    active_conns: Arc<AtomicUsize>,
    pool_name: String,
    node_name: String,
    node_addr: String,
}

impl PoolLease {
    pub fn pool_name(&self) -> &str {
        &self.pool_name
    }

    pub fn node_name(&self) -> &str {
        &self.node_name
    }

    pub fn node_addr(&self) -> &str {
        &self.node_addr
    }
}

impl Drop for PoolLease {
    fn drop(&mut self) {
        self.active_conns.fetch_sub(1, Ordering::AcqRel);
    }
}

#[derive(Debug, Clone)]
enum NodeTransport {
    Proxy(ProxyEndpoint),
    Forwarder { host: String, port: u16 },
}

#[derive(Debug, Default)]
struct NodeHealth {
    consecutive_fails: u32,
    cooldown_until: Option<Instant>,
    total_dials: u64,
    total_fails: u64,
    cb_trips: u64,
    ewma_rtt_ms: Option<f64>,
    rtt_samples: u64,
    last_rtt_at: Option<Instant>,
    last_rtt_epoch: Option<u64>,
}

#[derive(Debug)]
struct PoolNode {
    key: String,
    name: String,
    addr: String,
    transport: NodeTransport,
    max_conns: usize,
    active_conns: Arc<AtomicUsize>,
    health: Mutex<NodeHealth>,
}

impl PoolNode {
    fn active_count(&self) -> usize {
        self.active_conns.load(Ordering::Acquire)
    }

    fn try_acquire_lease(&self, pool_name: &str) -> Option<PoolLease> {
        if !try_acquire_slot(&self.active_conns, self.max_conns) {
            return None;
        }
        Some(PoolLease {
            active_conns: Arc::clone(&self.active_conns),
            pool_name: pool_name.to_string(),
            node_name: self.name.clone(),
            node_addr: self.addr.clone(),
        })
    }

    fn record_dial_start(&self) {
        let mut h = self.health.lock().expect("node health mutex poisoned");
        h.total_dials = h.total_dials.saturating_add(1);
    }

    fn on_dial_success(&self) {
        let mut h = self.health.lock().expect("node health mutex poisoned");
        h.consecutive_fails = 0;
        h.cooldown_until = None;
    }

    fn record_rtt(&self, rtt_ms: f64) {
        if !rtt_ms.is_finite() {
            return;
        }
        let clamped = rtt_ms.clamp(RTT_MIN_MS, RTT_MAX_MS);
        let mut h = self.health.lock().expect("node health mutex poisoned");
        h.ewma_rtt_ms = Some(match h.ewma_rtt_ms {
            Some(prev) => RTT_EWMA_ALPHA * clamped + (1.0 - RTT_EWMA_ALPHA) * prev,
            None => clamped,
        });
        h.rtt_samples = h.rtt_samples.saturating_add(1);
        h.last_rtt_at = Some(Instant::now());
        h.last_rtt_epoch = Some(unix_epoch_secs());
    }

    fn ewma_rtt_ms(&self) -> Option<f64> {
        self.health
            .lock()
            .expect("node health mutex poisoned")
            .ewma_rtt_ms
    }

    fn on_dial_failure(&self, pool_name: &str, max_fails: u32, fail_timeout: Duration) -> bool {
        let mut h = self.health.lock().expect("node health mutex poisoned");
        h.total_fails = h.total_fails.saturating_add(1);
        h.consecutive_fails = h.consecutive_fails.saturating_add(1);
        if max_fails > 0 && h.consecutive_fails >= max_fails {
            h.cooldown_until = Some(Instant::now() + fail_timeout);
            h.cb_trips = h.cb_trips.saturating_add(1);
            warn!(
                event = "circuit_breaker_trip",
                pool = %pool_name,
                node = %self.name,
                addr = %self.addr,
                consecutive_fails = h.consecutive_fails,
                cooldown_s = fail_timeout.as_secs(),
                cb_trips = h.cb_trips,
                "circuit breaker tripped for pool node"
            );
            return true;
        }
        false
    }

    fn cooldown_remaining(&self, now: Instant) -> Option<Duration> {
        let h = self.health.lock().expect("node health mutex poisoned");
        h.cooldown_until.and_then(|u| u.checked_duration_since(now))
    }

    fn snapshot(&self, now: Instant, draining: bool) -> PoolNodeSnapshot {
        let active_conns = self.active_count();
        let h = self.health.lock().expect("node health mutex poisoned");
        let cooldown_remaining_s = h
            .cooldown_until
            .and_then(|u| u.checked_duration_since(now))
            .map(ceil_secs)
            .unwrap_or(0);
        let healthy = cooldown_remaining_s == 0;
        let ewma_rtt_ms = h.ewma_rtt_ms.map(|v| (v * 100.0).round() / 100.0);
        let rtt_age_s = h
            .last_rtt_at
            .map(|t| now.saturating_duration_since(t).as_secs());
        PoolNodeSnapshot {
            name: self.name.clone(),
            addr: self.addr.clone(),
            active_conns,
            max_conns: self.max_conns,
            healthy,
            draining,
            consecutive_fails: h.consecutive_fails,
            cooldown_remaining_s,
            total_dials: h.total_dials,
            total_fails: h.total_fails,
            cb_trips: h.cb_trips,
            ewma_rtt_ms,
            rtt_samples: h.rtt_samples,
            last_rtt_at: h.last_rtt_epoch,
            rtt_age_s,
        }
    }
}

/// Ordered candidate plan returned by `PoolManager::plan_dial`.
pub struct PoolDialPlan {
    pool_name: String,
    target_host: String,
    target_port: u16,
    max_fails: u32,
    fail_timeout: Duration,
    candidates: Vec<Arc<PoolNode>>,
}

/// Health outcome recorder split out of `LeasedCandidate` so `PoolLease` can live on `SessionActor`.
pub struct CandidateTracker {
    pool_name: String,
    node: Arc<PoolNode>,
    max_fails: u32,
    fail_timeout: Duration,
}

impl CandidateTracker {
    pub fn on_dial_success(&self) {
        self.node.on_dial_success();
    }

    pub fn on_dial_success_with_rtt(&self, rtt: Duration) {
        self.node.on_dial_success();
        self.node.record_rtt(rtt.as_secs_f64() * 1000.0);
    }

    pub fn record_rtt_ms(&self, rtt_ms: f64) {
        self.node.record_rtt(rtt_ms);
    }

    /// Records a dial failure and returns `true` if this failure tripped/re-armed the circuit breaker.
    pub fn on_dial_failure(&self) -> bool {
        self.node
            .on_dial_failure(&self.pool_name, self.max_fails, self.fail_timeout)
    }
}

/// A leased, ready-to-dial candidate produced from a `PoolDialPlan`.
pub struct LeasedCandidate {
    pool_name: String,
    node: Arc<PoolNode>,
    max_fails: u32,
    fail_timeout: Duration,
    pub lease: PoolLease,
    pub upstream_target: UpstreamTarget,
    pub upstream_summary: String,
    pub proxy_summary: Option<String>,
}

impl LeasedCandidate {
    pub fn on_dial_success(&self) {
        self.node.on_dial_success();
    }

    pub fn on_dial_failure(&self) -> bool {
        self.node
            .on_dial_failure(&self.pool_name, self.max_fails, self.fail_timeout)
    }

    pub fn split(
        self,
    ) -> (
        PoolLease,
        CandidateTracker,
        UpstreamTarget,
        String,
        Option<String>,
    ) {
        let tracker = CandidateTracker {
            pool_name: self.pool_name,
            node: self.node,
            max_fails: self.max_fails,
            fail_timeout: self.fail_timeout,
        };
        (
            self.lease,
            tracker,
            self.upstream_target,
            self.upstream_summary,
            self.proxy_summary,
        )
    }
}

impl PoolDialPlan {
    pub fn max_attempts(&self) -> usize {
        self.candidates.len().min(MAX_FAILOVER_ATTEMPTS)
    }

    pub fn candidate_count(&self) -> usize {
        self.candidates.len()
    }

    /// Attempts to acquire a `PoolLease` for the `idx`-th candidate in this plan.
    /// Returns `None` if a concurrent dial filled the node's `max_conns` capacity first.
    pub fn try_lease(&self, idx: usize) -> Option<LeasedCandidate> {
        let node = self.candidates.get(idx)?;
        let lease = node.try_acquire_lease(&self.pool_name)?;
        node.record_dial_start();

        let (upstream_target, upstream_summary, proxy_summary) = match &node.transport {
            NodeTransport::Proxy(ep) => {
                let ut = UpstreamTarget {
                    host: self.target_host.clone(),
                    port: self.target_port,
                    proxy: Some(ep.clone()),
                };
                let up_sum = ut.display_summary();
                let pr_sum = Some(ep.redacted_summary());
                (ut, up_sum, pr_sum)
            }
            NodeTransport::Forwarder { host, port } => {
                let ut = UpstreamTarget {
                    host: host.clone(),
                    port: *port,
                    proxy: None,
                };
                let up_sum = ut.display_summary();
                (ut, up_sum, None)
            }
        };

        Some(LeasedCandidate {
            pool_name: self.pool_name.clone(),
            node: Arc::clone(node),
            max_fails: self.max_fails,
            fail_timeout: self.fail_timeout,
            lease,
            upstream_target,
            upstream_summary,
            proxy_summary,
        })
    }
}

#[derive(Debug)]
struct Pool {
    name: String,
    kind: PoolKind,
    strategy: PoolStrategy,
    max_fails: u32,
    fail_timeout: Duration,
    rr_cursor: AtomicUsize,
    nodes: Vec<Arc<PoolNode>>,
    draining: Mutex<Vec<Arc<PoolNode>>>,
}

impl Pool {
    fn snapshot(&self, now: Instant) -> PoolSnapshot {
        let mut nodes_out = Vec::with_capacity(self.nodes.len());
        let mut healthy_nodes = 0usize;
        let mut available_nodes = 0usize;
        let mut active_conns = 0usize;
        let mut cb_trips = 0u64;
        let mut has_unlimited_healthy = false;
        let mut slots_sum = 0usize;

        for node in &self.nodes {
            let ns = node.snapshot(now, false);
            if ns.healthy {
                healthy_nodes += 1;
                if ns.max_conns == 0 {
                    available_nodes += 1;
                    has_unlimited_healthy = true;
                } else if ns.active_conns < ns.max_conns {
                    available_nodes += 1;
                    slots_sum = slots_sum.saturating_add(ns.max_conns - ns.active_conns);
                }
            }
            active_conns += ns.active_conns;
            cb_trips = cb_trips.saturating_add(ns.cb_trips);
            nodes_out.push(ns);
        }

        let available_slots = if healthy_nodes == 0 {
            Some(0)
        } else if has_unlimited_healthy {
            None
        } else {
            Some(slots_sum)
        };

        {
            let mut draining = self.draining.lock().expect("draining mutex poisoned");
            draining.retain(|n| n.active_count() > 0);
            for node in draining.iter() {
                let ns = node.snapshot(now, true);
                active_conns += ns.active_conns;
                nodes_out.push(ns);
            }
        }

        PoolSnapshot {
            name: self.name.clone(),
            kind: self.kind,
            strategy: self.strategy,
            max_fails: self.max_fails,
            fail_timeout_secs: self.fail_timeout.as_secs(),
            total_nodes: self.nodes.len(),
            healthy_nodes,
            available_nodes,
            available_slots,
            active_conns,
            cb_trips,
            nodes: nodes_out,
        }
    }

    fn select_candidates(&self, now: Instant) -> Result<Vec<Arc<PoolNode>>, PoolAcquireError> {
        let total = self.nodes.len();
        if total == 0 {
            return Err(PoolAcquireError::Exhausted {
                pool: self.name.clone(),
            });
        }

        let mut healthy_avail: Vec<(usize, usize, Arc<PoolNode>)> = Vec::new();
        let mut any_healthy = false;
        let mut cooling_avail: Vec<(Duration, usize, Arc<PoolNode>)> = Vec::new();

        for (idx, node) in self.nodes.iter().enumerate() {
            let active = node.active_count();
            let has_cap = node.max_conns == 0 || active < node.max_conns;
            match node.cooldown_remaining(now) {
                None => {
                    any_healthy = true;
                    if has_cap {
                        healthy_avail.push((idx, active, Arc::clone(node)));
                    }
                }
                Some(rem) => {
                    if has_cap {
                        cooling_avail.push((rem, idx, Arc::clone(node)));
                    }
                }
            }
        }

        if !healthy_avail.is_empty() {
            match self.strategy {
                PoolStrategy::RoundRobin => {
                    let start =
                        self.rr_cursor.fetch_add(1, Ordering::Relaxed) % healthy_avail.len();
                    healthy_avail.rotate_left(start);
                }
                PoolStrategy::LeastConn => {
                    let tie_start = self.rr_cursor.fetch_add(1, Ordering::Relaxed) % total;
                    healthy_avail.sort_by_key(|(idx, active, _)| {
                        let rot = (*idx + total - tie_start) % total;
                        (*active, rot)
                    });
                }
                PoolStrategy::LowestRtt => {
                    let tie_start = self.rr_cursor.fetch_add(1, Ordering::Relaxed) % total;
                    let mut scored: Vec<(f64, usize, usize, Arc<PoolNode>)> = healthy_avail
                        .into_iter()
                        .map(|(idx, active, node)| {
                            let score = match node.ewma_rtt_ms() {
                                None => (active as f64) * LOWEST_RTT_UNMEASURED_LOAD_PENALTY_MS,
                                Some(ewma) => ewma + (active as f64) * LOWEST_RTT_LOAD_PENALTY_MS,
                            };
                            let rot = (idx + total - tie_start) % total;
                            (score, active, rot, node)
                        })
                        .collect();
                    scored.sort_by(|a, b| {
                        a.0.total_cmp(&b.0)
                            .then_with(|| a.1.cmp(&b.1))
                            .then_with(|| a.2.cmp(&b.2))
                    });
                    return Ok(scored.into_iter().map(|(_, _, _, n)| n).collect());
                }
            }
            return Ok(healthy_avail.into_iter().map(|(_, _, n)| n).collect());
        }

        if any_healthy {
            // At least one healthy node exists, and every healthy node is at max_conns.
            return Err(PoolAcquireError::Exhausted {
                pool: self.name.clone(),
            });
        }

        if !cooling_avail.is_empty() {
            // All nodes are in cooldown: allow half-open retry of soonest-expiring node(s).
            cooling_avail.sort_by_key(|(rem, idx, _)| (*rem, *idx));
            return Ok(cooling_avail.into_iter().map(|(_, _, n)| n).collect());
        }

        Err(PoolAcquireError::Exhausted {
            pool: self.name.clone(),
        })
    }
}

#[derive(Debug, Clone)]
struct RouteEntry {
    name: String,
    match_addr: String,
    pool: String,
    target: Option<(String, u16)>,
}

impl RouteEntry {
    fn snapshot(&self) -> RouteSnapshot {
        RouteSnapshot {
            name: self.name.clone(),
            match_addr: self.match_addr.clone(),
            pool: self.pool.clone(),
            target: self.target.as_ref().map(|(h, p)| format_authority(h, *p)),
        }
    }
}

struct PoolRuntime {
    generation: u64,
    reloaded_at: u64,
    pools: BTreeMap<String, Arc<Pool>>,
    routes_by_name: BTreeMap<String, Arc<RouteEntry>>,
    routes_by_addr: HashMap<String, Arc<RouteEntry>>,
}

impl PoolRuntime {
    fn empty() -> Self {
        Self {
            generation: 1,
            reloaded_at: unix_epoch_secs(),
            pools: BTreeMap::new(),
            routes_by_name: BTreeMap::new(),
            routes_by_addr: HashMap::new(),
        }
    }
}

struct PoolSource {
    config_path: Option<PathBuf>,
    fallback_pools_file: Option<PathBuf>,
    fallback_pools: BTreeMap<String, PoolConfig>,
    fallback_routes: BTreeMap<String, RouteConfig>,
}

#[derive(Debug, Default)]
struct ReloadStats {
    reloads_ok: u64,
    reload_failures: u64,
    last_reload_error: Option<String>,
    last_reload_failed_at: Option<u64>,
}

/// Thread-safe manager for pools, routes, selection, circuit breaking, and atomic hot-reload.
pub struct PoolManager {
    reload_lock: Mutex<()>,
    source: PoolSource,
    runtime: RwLock<PoolRuntime>,
    reload_stats: Mutex<ReloadStats>,
}

impl fmt::Debug for PoolManager {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let rt = self.runtime.read().expect("pool runtime rwlock poisoned");
        f.debug_struct("PoolManager")
            .field("generation", &rt.generation)
            .field("pools", &rt.pools.len())
            .field("routes", &rt.routes_by_name.len())
            .finish()
    }
}

impl PoolManager {
    /// Creates an empty `PoolManager` with no pools or routes.
    pub fn empty() -> Self {
        Self {
            reload_lock: Mutex::new(()),
            source: PoolSource {
                config_path: None,
                fallback_pools_file: None,
                fallback_pools: BTreeMap::new(),
                fallback_routes: BTreeMap::new(),
            },
            runtime: RwLock::new(PoolRuntime::empty()),
            reload_stats: Mutex::new(ReloadStats::default()),
        }
    }

    /// Loads and validates all pools, routes, `pools_file`, and `nodes_file` entries from `config`.
    pub fn from_config(config: &BrokerConfig) -> Result<Self, PoolError> {
        let parsed = parse_and_validate_from_parts(
            config.config_path.as_deref(),
            config.pools_file.as_deref(),
            &config.pools,
            &config.routes,
        )?;
        let runtime = build_runtime(parsed, None, 1);
        Ok(Self {
            reload_lock: Mutex::new(()),
            source: PoolSource {
                config_path: config.config_path.clone(),
                fallback_pools_file: config.pools_file.clone(),
                fallback_pools: config.pools.clone(),
                fallback_routes: config.routes.clone(),
            },
            runtime: RwLock::new(runtime),
            reload_stats: Mutex::new(ReloadStats::default()),
        })
    }

    /// Returns cumulative `(reloads_ok, reload_failures)` counts for daemon metrics.
    pub fn reload_counts(&self) -> (u64, u64) {
        let st = self
            .reload_stats
            .lock()
            .expect("reload stats mutex poisoned");
        (st.reloads_ok, st.reload_failures)
    }

    /// Re-reads `config_path` (if set), `pools_file`, and every `nodes_file`, validating everything
    /// before atomically swapping live runtime state. On error, live state is untouched and the
    /// redacted error is persisted in reload telemetry.
    pub fn reload(&self) -> Result<ReloadSummary, PoolError> {
        let _guard = self.reload_lock.lock().expect("reload lock poisoned");

        // Phase 1: read, parse, and fully validate BEFORE touching live state.
        let parsed_res = if let Some(cfg_path) = &self.source.config_path {
            std::fs::read_to_string(cfg_path)
                .map_err(|e| {
                    PoolError(format!("failed to read config {}: {e}", cfg_path.display()))
                })
                .and_then(|raw| {
                    toml::from_str::<BrokerConfig>(&raw).map_err(|e| {
                        PoolError(format!(
                            "failed to parse config {}: {}",
                            cfg_path.display(),
                            format_toml_error(&raw, &e)
                        ))
                    })
                })
                .and_then(|cfg| {
                    parse_and_validate_from_parts(
                        Some(cfg_path.as_path()),
                        cfg.pools_file.as_deref(),
                        &cfg.pools,
                        &cfg.routes,
                    )
                })
        } else {
            parse_and_validate_from_parts(
                None,
                self.source.fallback_pools_file.as_deref(),
                &self.source.fallback_pools,
                &self.source.fallback_routes,
            )
        };

        let parsed = match parsed_res {
            Ok(p) => p,
            Err(err) => {
                let redacted: String = redact_error_text(&err.0).chars().take(240).collect();
                let mut st = self
                    .reload_stats
                    .lock()
                    .expect("reload stats mutex poisoned");
                st.reload_failures = st.reload_failures.saturating_add(1);
                st.last_reload_error = Some(redacted);
                st.last_reload_failed_at = Some(unix_epoch_secs());
                return Err(err);
            }
        };

        // Phase 2: brief write lock to swap runtime while preserving active_conns & draining nodes.
        let mut rt = self.runtime.write().expect("pool runtime rwlock poisoned");
        let next_gen = rt.generation.saturating_add(1);
        let new_rt = build_runtime(parsed, Some(&*rt), next_gen);
        let summary = ReloadSummary {
            generation: new_rt.generation,
            pools: new_rt.pools.len(),
            routes: new_rt.routes_by_name.len(),
        };
        *rt = new_rt;
        drop(rt);

        let mut st = self
            .reload_stats
            .lock()
            .expect("reload stats mutex poisoned");
        st.reloads_ok = st.reloads_ok.saturating_add(1);
        st.last_reload_error = None;
        Ok(summary)
    }

    pub fn has_pool(&self, name: &str) -> bool {
        let rt = self.runtime.read().expect("pool runtime rwlock poisoned");
        rt.pools.contains_key(name)
    }

    pub fn match_route(&self, host: &str, port: u16) -> Option<LogicalTarget> {
        let key = format_authority(host, port);
        let rt = self.runtime.read().expect("pool runtime rwlock poisoned");
        let route = rt.routes_by_addr.get(&key)?;
        Some(LogicalTarget::Route {
            route: route.name.clone(),
            pool: route.pool.clone(),
            match_addr: route.match_addr.clone(),
            target: route.target.clone(),
        })
    }

    /// Builds an ordered failover candidate plan for dialing `pool_name`.
    pub fn plan_dial(
        &self,
        pool_name: &str,
        target_host: &str,
        target_port: u16,
    ) -> Result<PoolDialPlan, PoolAcquireError> {
        let pool = {
            let rt = self.runtime.read().expect("pool runtime rwlock poisoned");
            rt.pools
                .get(pool_name)
                .cloned()
                .ok_or_else(|| PoolAcquireError::UnknownPool(pool_name.to_string()))?
        };

        let candidates = pool.select_candidates(Instant::now())?;
        Ok(PoolDialPlan {
            pool_name: pool.name.clone(),
            target_host: target_host.to_string(),
            target_port,
            max_fails: pool.max_fails,
            fail_timeout: pool.fail_timeout,
            candidates,
        })
    }

    /// Exports a redacted real-time snapshot for `{"cmd":"pools"}`.
    pub fn snapshot(&self) -> PoolsSnapshot {
        let now = Instant::now();
        let rt = self.runtime.read().expect("pool runtime rwlock poisoned");
        let pools = rt.pools.values().map(|p| p.snapshot(now)).collect();
        let routes = rt.routes_by_name.values().map(|r| r.snapshot()).collect();
        let generation = rt.generation;
        let reloaded_at = rt.reloaded_at;
        drop(rt);
        let st = self
            .reload_stats
            .lock()
            .expect("reload stats mutex poisoned");
        PoolsSnapshot {
            ok: true,
            generation,
            reloaded_at,
            reloads_ok: st.reloads_ok,
            reload_failures: st.reload_failures,
            last_reload_error: st.last_reload_error.clone(),
            last_reload_failed_at: st.last_reload_failed_at,
            pools,
            routes,
        }
    }
}

/// Validates pool and route settings on a `BrokerConfig` (used by `BrokerConfig::validate`).
pub fn validate_broker_pools(config: &BrokerConfig) -> Result<(), PoolError> {
    let _ = parse_and_validate_from_parts(
        config.config_path.as_deref(),
        config.pools_file.as_deref(),
        &config.pools,
        &config.routes,
    )?;
    Ok(())
}

/// Validates a pool or route identifier (`^[A-Za-z0-9_.-]{1,64}$`).
pub fn is_valid_pool_name(name: &str) -> bool {
    !name.is_empty()
        && name.len() <= 64
        && name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'.' | b'-'))
}

/// Formats a `toml::de::Error` using only its description and line number (never source snippets).
pub(crate) fn format_toml_error(raw: &str, err: &toml::de::Error) -> String {
    let msg = redact_error_text(err.message());
    if let Some(span) = err.span() {
        let offset = span.start.min(raw.len());
        let line = raw[..offset].bytes().filter(|&b| b == b'\n').count() + 1;
        format!("line {line}: {msg}")
    } else {
        msg
    }
}

fn redact_error_text(input: &str) -> String {
    // Strip any `scheme://userinfo@` patterns defensively if an error ever echoes a URL token.
    let mut out = String::with_capacity(input.len());
    let mut rest = input;
    while let Some(scheme_pos) = rest.find("://") {
        let after_scheme = scheme_pos + 3;
        out.push_str(&rest[..after_scheme]);
        rest = &rest[after_scheme..];
        let token_end = rest
            .find(|c: char| c.is_whitespace() || matches!(c, '"' | '\'' | ',' | ')' | ']'))
            .unwrap_or(rest.len());
        let token = &rest[..token_end];
        if let Some(at_pos) = token.rfind('@') {
            out.push_str("<redacted>@");
            out.push_str(&token[at_pos + 1..]);
        } else {
            out.push_str(token);
        }
        rest = &rest[token_end..];
    }
    out.push_str(rest);
    out
}

struct ParsedNode {
    key: String,
    name: String,
    addr: String,
    transport: NodeTransport,
    max_conns: usize,
}

struct ParsedPool {
    kind: PoolKind,
    strategy: PoolStrategy,
    max_fails: u32,
    fail_timeout: Duration,
    nodes: Vec<ParsedNode>,
}

struct ParsedConfig {
    pools: BTreeMap<String, ParsedPool>,
    routes: BTreeMap<String, RouteEntry>,
}

fn parse_and_validate_from_parts(
    config_path: Option<&Path>,
    pools_file: Option<&Path>,
    inline_pools: &BTreeMap<String, PoolConfig>,
    inline_routes: &BTreeMap<String, RouteConfig>,
) -> Result<ParsedConfig, PoolError> {
    let mut merged_pools: BTreeMap<String, (&PoolConfig, Option<PathBuf>)> = BTreeMap::new();
    let mut merged_routes: BTreeMap<String, &RouteConfig> = BTreeMap::new();

    for (name, pool_cfg) in inline_pools {
        merged_pools.insert(name.clone(), (pool_cfg, config_path.map(Path::to_path_buf)));
    }
    for (name, route_cfg) in inline_routes {
        merged_routes.insert(name.clone(), route_cfg);
    }

    let external_cfg_opt: Option<(PathBuf, PoolsFileConfig)> = if let Some(rel_path) = pools_file {
        let resolved = resolve_relative_path(config_path, rel_path);
        let raw = std::fs::read_to_string(&resolved).map_err(|e| {
            PoolError(format!(
                "failed to read pools_file {}: {e}",
                resolved.display()
            ))
        })?;
        let parsed: PoolsFileConfig = toml::from_str(&raw).map_err(|e| {
            PoolError(format!(
                "failed to parse pools_file {}: {}",
                resolved.display(),
                format_toml_error(&raw, &e)
            ))
        })?;
        Some((resolved, parsed))
    } else {
        None
    };

    if let Some((ref ext_path, ref ext_cfg)) = external_cfg_opt {
        for (name, pool_cfg) in &ext_cfg.pools {
            if merged_pools.contains_key(name) {
                return Err(PoolError(format!(
                    "duplicate pool name `{name}` defined in both broker config and pools_file"
                )));
            }
            merged_pools.insert(name.clone(), (pool_cfg, Some(ext_path.clone())));
        }
        for (name, route_cfg) in &ext_cfg.routes {
            if merged_routes.contains_key(name) {
                return Err(PoolError(format!(
                    "duplicate route name `{name}` defined in both broker config and pools_file"
                )));
            }
            merged_routes.insert(name.clone(), route_cfg);
        }
    }

    let mut pools = BTreeMap::new();
    for (name, (pool_cfg, base_file)) in merged_pools {
        if !is_valid_pool_name(&name) {
            return Err(PoolError(format!(
                "invalid pool name `{name}` (must match ^[A-Za-z0-9_.-]{{1,64}}$)"
            )));
        }
        let parsed_pool = parse_pool(&name, pool_cfg, base_file.as_deref())?;
        pools.insert(name, parsed_pool);
    }

    let mut routes = BTreeMap::new();
    let mut seen_match_addrs: HashMap<String, String> = HashMap::new();
    for (name, route_cfg) in merged_routes {
        if !is_valid_pool_name(&name) {
            return Err(PoolError(format!(
                "invalid route name `{name}` (must match ^[A-Za-z0-9_.-]{{1,64}}$)"
            )));
        }
        let (mh, mp) = parse_host_port(route_cfg.match_addr.trim()).map_err(|_| {
            PoolError(format!(
                "route `{name}` has invalid match_addr (expected host:port)"
            ))
        })?;
        validate_host(&mh)
            .map_err(|_| PoolError(format!("route `{name}` has invalid match_addr host")))?;
        let match_addr = format_authority(&mh, mp);

        if let Some(prev) = seen_match_addrs.insert(match_addr.clone(), name.clone()) {
            return Err(PoolError(format!(
                "duplicate route match_addr `{match_addr}` in routes `{prev}` and `{name}`"
            )));
        }

        if !pools.contains_key(&route_cfg.pool) {
            return Err(PoolError(format!(
                "route `{name}` references unknown pool `{}`",
                route_cfg.pool
            )));
        }

        let target = match &route_cfg.target {
            Some(t) => {
                let (th, tp) = parse_host_port(t.trim()).map_err(|_| {
                    PoolError(format!(
                        "route `{name}` has invalid target (expected host:port)"
                    ))
                })?;
                validate_host(&th)
                    .map_err(|_| PoolError(format!("route `{name}` has invalid target host")))?;
                Some((th, tp))
            }
            None => None,
        };

        routes.insert(
            name.clone(),
            RouteEntry {
                name,
                match_addr,
                pool: route_cfg.pool.clone(),
                target,
            },
        );
    }

    Ok(ParsedConfig { pools, routes })
}

fn parse_pool(
    pool_name: &str,
    cfg: &PoolConfig,
    base_file: Option<&Path>,
) -> Result<ParsedPool, PoolError> {
    let default_connector = match cfg.kind {
        PoolKind::ProxyChain => match cfg.connector.as_deref() {
            None => Some(ProxyKind::Socks5),
            Some(raw) => match raw.trim().to_ascii_lowercase().as_str() {
                "socks5" | "socks5h" => Some(ProxyKind::Socks5),
                "http" | "http_connect" | "http-connect" => Some(ProxyKind::HttpConnect),
                _ => {
                    return Err(PoolError(format!(
                        "pool `{pool_name}` has unsupported connector (expected `socks5` or `http`)"
                    )));
                }
            },
        },
        PoolKind::Forwarder => {
            if cfg.connector.is_some() {
                return Err(PoolError(format!(
                    "pool `{pool_name}`: `connector` is only valid for `proxy_chain` pools"
                )));
            }
            None
        }
    };

    let strategy = cfg.strategy.unwrap_or(match cfg.kind {
        PoolKind::ProxyChain => PoolStrategy::RoundRobin,
        PoolKind::Forwarder => PoolStrategy::LeastConn,
    });

    if cfg.max_fails > 0 && cfg.fail_timeout_secs == 0 {
        return Err(PoolError(format!(
            "pool `{pool_name}`: fail_timeout_secs must be >= 1 when max_fails > 0"
        )));
    }

    let mut nodes: Vec<ParsedNode> = Vec::new();
    let mut seen_keys: HashSet<String> = HashSet::new();

    for (idx, nc) in cfg.nodes.iter().enumerate() {
        let explicit_name = match &nc.name {
            Some(n) => {
                let trimmed = n.trim();
                if trimmed.is_empty()
                    || trimmed.len() > 128
                    || trimmed.bytes().any(|b| b < 0x20 || b == 0x7f)
                {
                    return Err(PoolError(format!(
                        "pool `{pool_name}` node #{idx} has invalid name"
                    )));
                }
                Some(trimmed.to_string())
            }
            None => None,
        };
        let max_conns = nc.max_conns.unwrap_or(cfg.default_max_conns);
        let parsed = parse_node_spec(
            nc.addr.expose().trim(),
            cfg.kind,
            default_connector,
            explicit_name,
            max_conns,
        )
        .map_err(|reason| PoolError(format!("pool `{pool_name}` node #{idx}: {reason}")))?;

        if !seen_keys.insert(parsed.key.clone()) {
            return Err(PoolError(format!(
                "pool `{pool_name}` contains duplicate node endpoint `{}`",
                parsed.addr
            )));
        }
        nodes.push(parsed);
    }

    if let Some(rel_nodes_file) = &cfg.nodes_file {
        let resolved = resolve_relative_path(base_file, rel_nodes_file);
        let content = std::fs::read_to_string(&resolved).map_err(|e| {
            PoolError(format!(
                "pool `{pool_name}` failed to read nodes_file {}: {e}",
                resolved.display()
            ))
        })?;

        for (line_idx, raw_line) in content.lines().enumerate() {
            let line_no = line_idx + 1;
            let trimmed = raw_line.trim();
            if trimmed.is_empty() || trimmed.starts_with('#') {
                continue;
            }
            let parsed = parse_node_spec(
                trimmed,
                cfg.kind,
                default_connector,
                None,
                cfg.default_max_conns,
            )
            .map_err(|reason| {
                // Never echo the raw line because it may contain proxy credentials.
                PoolError(format!(
                    "pool `{pool_name}` nodes_file {} line {line_no}: {reason}",
                    resolved.display()
                ))
            })?;

            if !seen_keys.insert(parsed.key.clone()) {
                warn!(
                    pool = %pool_name,
                    addr = %parsed.addr,
                    line = line_no,
                    "skipping duplicate node entry in nodes_file"
                );
                continue;
            }
            nodes.push(parsed);
        }
    }

    if nodes.is_empty() {
        return Err(PoolError(format!(
            "pool `{pool_name}` must define at least one node"
        )));
    }

    Ok(ParsedPool {
        kind: cfg.kind,
        strategy,
        max_fails: cfg.max_fails,
        fail_timeout: Duration::from_secs(cfg.fail_timeout_secs),
        nodes,
    })
}

/// Parses a single node specification string (`host:port`, `host:port:user:pass`,
/// `socks5://[user:pass@]host:port`, or `http://[user:pass@]host:port`).
///
/// Never echoes raw input or credentials in error strings.
fn parse_node_spec(
    raw: &str,
    pool_kind: PoolKind,
    default_connector: Option<ProxyKind>,
    explicit_name: Option<String>,
    max_conns: usize,
) -> Result<ParsedNode, &'static str> {
    if raw.is_empty() || raw.bytes().any(|b| b <= 0x20 || b >= 0x7f) {
        return Err("node entry is empty or contains invalid characters");
    }

    if raw.contains("://") {
        if pool_kind != PoolKind::ProxyChain {
            return Err("forwarder node must use host:port without a proxy URL scheme");
        }
        if strip_scheme_ci(raw, "socks5://").is_none()
            && strip_scheme_ci(raw, "socks5h://").is_none()
            && strip_scheme_ci(raw, "http://").is_none()
        {
            return Err("unsupported proxy URL scheme (expected socks5:// or http://)");
        }
        let ep = parse_proxy_url(raw).map_err(|_| "invalid proxy URL node entry")?;
        let addr = format_authority(&ep.host, ep.port);
        let key = format!("{}://{addr}", ep.kind.scheme());
        let name = explicit_name.unwrap_or_else(|| addr.clone());
        return Ok(ParsedNode {
            key,
            name,
            addr,
            transport: NodeTransport::Proxy(ep),
            max_conns,
        });
    }

    let (host, port, auth) = parse_bare_node_line(raw)?;
    validate_host(&host).map_err(|_| "invalid node host")?;
    let addr = format_authority(&host, port);
    let name = explicit_name.unwrap_or_else(|| addr.clone());

    match pool_kind {
        PoolKind::Forwarder => {
            if auth.is_some() {
                return Err("forwarder node must not include credentials");
            }
            Ok(ParsedNode {
                key: format!("tcp://{addr}"),
                name,
                addr,
                transport: NodeTransport::Forwarder { host, port },
                max_conns,
            })
        }
        PoolKind::ProxyChain => {
            let kind = default_connector.unwrap_or(ProxyKind::Socks5);
            let key = format!("{}://{addr}", kind.scheme());
            let ep = ProxyEndpoint {
                kind,
                host,
                port,
                auth,
                profile: None,
            };
            Ok(ParsedNode {
                key,
                name,
                addr,
                transport: NodeTransport::Proxy(ep),
                max_conns,
            })
        }
    }
}

/// Parses `host:port`, `host:port:user:pass`, `[ipv6]:port`, or `[ipv6]:port:user:pass`.
fn parse_bare_node_line(raw: &str) -> Result<(String, u16, Option<ProxyAuth>), &'static str> {
    if let Some(rest) = raw.strip_prefix('[') {
        let (host, tail) = rest
            .split_once("]:")
            .ok_or("malformed bracketed IPv6 node entry")?;
        let parts: Vec<&str> = tail.splitn(3, ':').collect();
        match parts.as_slice() {
            [port_str] => {
                let port = parse_nonzero_port(port_str)?;
                Ok((host.to_string(), port, None))
            }
            [port_str, user, pass] => {
                let port = parse_nonzero_port(port_str)?;
                validate_credential(user).map_err(|_| "invalid node credential")?;
                validate_credential(pass).map_err(|_| "invalid node credential")?;
                Ok((
                    host.to_string(),
                    port,
                    Some(ProxyAuth {
                        username: SecretString::new(*user),
                        password: SecretString::new(*pass),
                    }),
                ))
            }
            _ => Err("expected [ipv6]:port or [ipv6]:port:user:pass"),
        }
    } else {
        let parts: Vec<&str> = raw.splitn(4, ':').collect();
        match parts.as_slice() {
            [host, port_str] => {
                let port = parse_nonzero_port(port_str)?;
                Ok(((*host).to_string(), port, None))
            }
            [host, port_str, user, pass] => {
                let port = parse_nonzero_port(port_str)?;
                validate_credential(user).map_err(|_| "invalid node credential")?;
                validate_credential(pass).map_err(|_| "invalid node credential")?;
                Ok((
                    (*host).to_string(),
                    port,
                    Some(ProxyAuth {
                        username: SecretString::new(*user),
                        password: SecretString::new(*pass),
                    }),
                ))
            }
            _ => Err("expected host:port or host:port:user:pass"),
        }
    }
}

fn parse_nonzero_port(s: &str) -> Result<u16, &'static str> {
    let port: u16 = s.parse().map_err(|_| "invalid node port")?;
    if port == 0 {
        return Err("node port must be in 1..=65535");
    }
    Ok(port)
}

fn build_runtime(
    parsed: ParsedConfig,
    previous: Option<&PoolRuntime>,
    generation: u64,
) -> PoolRuntime {
    let mut pools = BTreeMap::new();

    for (pool_name, pp) in parsed.pools {
        let prev_pool = previous.and_then(|rt| rt.pools.get(&pool_name));
        let mut prev_nodes_by_key: HashMap<String, Arc<PoolNode>> = HashMap::new();
        if let Some(old) = prev_pool {
            for n in &old.nodes {
                prev_nodes_by_key.insert(n.key.clone(), Arc::clone(n));
            }
            let draining = old.draining.lock().expect("draining mutex poisoned");
            for n in draining.iter() {
                if n.active_count() > 0 {
                    prev_nodes_by_key.insert(n.key.clone(), Arc::clone(n));
                }
            }
        }

        let mut new_nodes = Vec::with_capacity(pp.nodes.len());
        let mut kept_keys = HashSet::with_capacity(pp.nodes.len());

        for pn in pp.nodes {
            kept_keys.insert(pn.key.clone());
            let (
                active_conns,
                total_dials,
                total_fails,
                cb_trips,
                ewma_rtt_ms,
                rtt_samples,
                last_rtt_at,
                last_rtt_epoch,
            ) = if let Some(old_node) = prev_nodes_by_key.get(&pn.key) {
                let h = old_node.health.lock().expect("node health mutex poisoned");
                (
                    Arc::clone(&old_node.active_conns),
                    h.total_dials,
                    h.total_fails,
                    h.cb_trips,
                    h.ewma_rtt_ms,
                    h.rtt_samples,
                    h.last_rtt_at,
                    h.last_rtt_epoch,
                )
            } else {
                (Arc::new(AtomicUsize::new(0)), 0, 0, 0, None, 0, None, None)
            };

            new_nodes.push(Arc::new(PoolNode {
                key: pn.key,
                name: pn.name,
                addr: pn.addr,
                transport: pn.transport,
                max_conns: pn.max_conns,
                active_conns,
                health: Mutex::new(NodeHealth {
                    consecutive_fails: 0,
                    cooldown_until: None,
                    total_dials,
                    total_fails,
                    cb_trips,
                    ewma_rtt_ms,
                    rtt_samples,
                    last_rtt_at,
                    last_rtt_epoch,
                }),
            }));
        }

        // Retain removed nodes that still have live connections in `draining`.
        let mut draining = Vec::new();
        if let Some(old) = prev_pool {
            for n in &old.nodes {
                if !kept_keys.contains(&n.key) && n.active_count() > 0 {
                    draining.push(Arc::clone(n));
                }
            }
            let old_draining = old.draining.lock().expect("draining mutex poisoned");
            for n in old_draining.iter() {
                if !kept_keys.contains(&n.key) && n.active_count() > 0 {
                    draining.push(Arc::clone(n));
                }
            }
        }

        let rr_cursor = prev_pool
            .map(|p| p.rr_cursor.load(Ordering::Relaxed))
            .unwrap_or(0);

        pools.insert(
            pool_name.clone(),
            Arc::new(Pool {
                name: pool_name,
                kind: pp.kind,
                strategy: pp.strategy,
                max_fails: pp.max_fails,
                fail_timeout: pp.fail_timeout,
                rr_cursor: AtomicUsize::new(rr_cursor),
                nodes: new_nodes,
                draining: Mutex::new(draining),
            }),
        );
    }

    let mut routes_by_name = BTreeMap::new();
    let mut routes_by_addr = HashMap::new();
    for (name, route) in parsed.routes {
        let entry = Arc::new(route);
        routes_by_addr.insert(entry.match_addr.clone(), Arc::clone(&entry));
        routes_by_name.insert(name, entry);
    }

    PoolRuntime {
        generation,
        reloaded_at: unix_epoch_secs(),
        pools,
        routes_by_name,
        routes_by_addr,
    }
}

fn resolve_relative_path(base_file: Option<&Path>, path: &Path) -> PathBuf {
    if path.is_absolute() {
        return path.to_path_buf();
    }
    match base_file.and_then(Path::parent) {
        Some(dir) if !dir.as_os_str().is_empty() => dir.join(path),
        _ => path.to_path_buf(),
    }
}

fn try_acquire_slot(counter: &AtomicUsize, max_conns: usize) -> bool {
    if max_conns == 0 {
        counter.fetch_add(1, Ordering::AcqRel);
        return true;
    }
    let mut cur = counter.load(Ordering::Acquire);
    loop {
        if cur >= max_conns {
            return false;
        }
        match counter.compare_exchange_weak(cur, cur + 1, Ordering::AcqRel, Ordering::Acquire) {
            Ok(_) => return true,
            Err(actual) => cur = actual,
        }
    }
}

fn ceil_secs(d: Duration) -> u64 {
    if d.is_zero() {
        0
    } else {
        d.as_secs() + u64::from(d.subsec_nanos() > 0)
    }
}

fn unix_epoch_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_dir(tag: &str) -> PathBuf {
        static CTR: AtomicUsize = AtomicUsize::new(1);
        let n = CTR.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!(
            "mud_broker_pool_unit_{}_{}_{}",
            std::process::id(),
            n,
            tag
        ));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    #[test]
    fn parses_all_nodes_file_formats_and_redacts_secrets() {
        let dir = temp_dir("nodes_file");
        let nodes_path = dir.join("proxies.txt");
        std::fs::write(
            &nodes_path,
            r#"
# Comment line
   # Indented comment

10.0.0.1:1080:alice:s3cr3t:with:colon
10.0.0.2:1081
socks5://bob:hunter2@10.0.0.3:1082
http://carol:pass%40word@10.0.0.4:8080
[::1]:1083:dave:ipv6pass
# Duplicate should be skipped cleanly
10.0.0.2:1081
"#,
        )
        .unwrap();

        let pools_toml = dir.join("pools.toml");
        std::fs::write(
            &pools_toml,
            r#"
[pools.chain_a]
kind = "proxy_chain"
connector = "socks5"
nodes_file = "proxies.txt"
"#,
        )
        .unwrap();

        let cfg = BrokerConfig {
            pools_file: Some(pools_toml),
            ..Default::default()
        };

        let mgr = PoolManager::from_config(&cfg).unwrap();
        let snap = mgr.snapshot();
        assert_eq!(snap.generation, 1);
        assert_eq!(snap.pools.len(), 1);
        let p = &snap.pools[0];
        assert_eq!(p.name, "chain_a");
        assert_eq!(p.kind, PoolKind::ProxyChain);
        assert_eq!(p.strategy, PoolStrategy::RoundRobin);
        assert_eq!(p.total_nodes, 5);
        assert_eq!(p.healthy_nodes, 5);
        assert_eq!(p.available_nodes, 5);

        let json_str = serde_json::to_string(&snap).unwrap();
        for secret in [
            "alice",
            "s3cr3t",
            "bob",
            "hunter2",
            "carol",
            "pass@word",
            "dave",
            "ipv6pass",
        ] {
            assert!(
                !json_str.contains(secret),
                "snapshot leaked secret `{secret}`: {json_str}"
            );
        }

        // Verify plan_dial produces expected proxy transports and credentials internally.
        let plan = mgr.plan_dial("chain_a", "mud.example.com", 4000).unwrap();
        assert_eq!(plan.candidate_count(), 5);
        let c0 = plan.try_lease(0).unwrap();
        let ep0 = c0.upstream_target.proxy.as_ref().unwrap();
        assert_eq!(ep0.kind, ProxyKind::Socks5);
        assert_eq!(ep0.host, "10.0.0.1");
        assert_eq!(ep0.port, 1080);
        assert_eq!(ep0.auth.as_ref().unwrap().username.expose(), "alice");
        assert_eq!(
            ep0.auth.as_ref().unwrap().password.expose(),
            "s3cr3t:with:colon"
        );
        drop(c0);

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn bad_nodes_file_line_never_leaks_credentials_in_error() {
        let dir = temp_dir("bad_nodes");
        let nodes_path = dir.join("bad.txt");
        std::fs::write(
            &nodes_path,
            "10.0.0.1:notaport:secretuser:supersecretpass\n",
        )
        .unwrap();

        let pools_toml = dir.join("pools.toml");
        std::fs::write(
            &pools_toml,
            r#"
[pools.chain_a]
kind = "proxy_chain"
nodes_file = "bad.txt"
"#,
        )
        .unwrap();

        let cfg = BrokerConfig {
            pools_file: Some(pools_toml),
            ..Default::default()
        };

        let err = PoolManager::from_config(&cfg).unwrap_err().to_string();
        assert!(err.contains("line 1"));
        assert!(!err.contains("secretuser"));
        assert!(!err.contains("supersecretpass"));

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn rejects_duplicate_pool_and_route_names_and_unknown_pool() {
        let dir = temp_dir("dups");
        let pools_toml = dir.join("pools.toml");
        std::fs::write(
            &pools_toml,
            r#"
[pools.p1]
kind = "forwarder"
[[pools.p1.nodes]]
addr = "127.0.0.1:9001"
"#,
        )
        .unwrap();

        // Duplicate pool name between inline and pools_file.
        let mut cfg = BrokerConfig {
            pools_file: Some(pools_toml.clone()),
            ..Default::default()
        };
        cfg.pools.insert(
            "p1".to_string(),
            PoolConfig {
                kind: PoolKind::Forwarder,
                connector: None,
                strategy: None,
                nodes_file: None,
                default_max_conns: 0,
                max_fails: 3,
                fail_timeout_secs: 30,
                nodes: vec![PoolNodeConfig {
                    name: None,
                    addr: SecretString::new("127.0.0.1:9002"),
                    max_conns: None,
                }],
            },
        );
        let err = PoolManager::from_config(&cfg).unwrap_err().to_string();
        assert!(err.contains("duplicate pool name"));

        // Route referencing unknown pool.
        let mut cfg2 = BrokerConfig::default();
        cfg2.routes.insert(
            "r1".to_string(),
            RouteConfig {
                match_addr: "127.0.0.1:10000".to_string(),
                pool: "missing_pool".to_string(),
                target: None,
            },
        );
        let err2 = PoolManager::from_config(&cfg2).unwrap_err().to_string();
        assert!(err2.contains("unknown pool"));

        // Duplicate match_addr across routes.
        let mut cfg3 = BrokerConfig {
            pools_file: Some(pools_toml),
            ..Default::default()
        };
        cfg3.routes.insert(
            "r1".to_string(),
            RouteConfig {
                match_addr: "127.0.0.1:10000".to_string(),
                pool: "p1".to_string(),
                target: None,
            },
        );
        cfg3.routes.insert(
            "r2".to_string(),
            RouteConfig {
                match_addr: "127.0.0.1:10000".to_string(),
                pool: "p1".to_string(),
                target: None,
            },
        );
        let err3 = PoolManager::from_config(&cfg3).unwrap_err().to_string();
        assert!(err3.contains("duplicate route match_addr"));

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn least_conn_max_conns_and_raii_lease_drop() {
        let mut cfg = BrokerConfig::default();
        cfg.pools.insert(
            "fwd".to_string(),
            PoolConfig {
                kind: PoolKind::Forwarder,
                connector: None,
                strategy: None, // defaults to least_conn
                nodes_file: None,
                default_max_conns: 1,
                max_fails: 2,
                fail_timeout_secs: 30,
                nodes: vec![
                    PoolNodeConfig {
                        name: Some("n1".to_string()),
                        addr: SecretString::new("127.0.0.1:9101"),
                        max_conns: None,
                    },
                    PoolNodeConfig {
                        name: Some("n2".to_string()),
                        addr: SecretString::new("127.0.0.1:9102"),
                        max_conns: None,
                    },
                ],
            },
        );

        let mgr = PoolManager::from_config(&cfg).unwrap();
        let c1 = mgr
            .plan_dial("fwd", "ignored", 1)
            .unwrap()
            .try_lease(0)
            .unwrap();
        let c2 = mgr
            .plan_dial("fwd", "ignored", 1)
            .unwrap()
            .try_lease(0)
            .unwrap();
        assert_ne!(c1.lease.node_name(), c2.lease.node_name());

        // Pool is now full -> Exhausted.
        assert_eq!(
            mgr.plan_dial("fwd", "ignored", 1).err(),
            Some(PoolAcquireError::Exhausted {
                pool: "fwd".to_string()
            })
        );

        let snap_full = mgr.snapshot();
        assert_eq!(snap_full.pools[0].active_conns, 2);
        assert_eq!(snap_full.pools[0].available_nodes, 0);
        assert_eq!(snap_full.pools[0].available_slots, Some(0));

        // Dropping one lease immediately restores capacity.
        drop(c1);
        let snap_one = mgr.snapshot();
        assert_eq!(snap_one.pools[0].active_conns, 1);
        assert_eq!(snap_one.pools[0].available_nodes, 1);
        assert_eq!(snap_one.pools[0].available_slots, Some(1));

        let c3 = mgr
            .plan_dial("fwd", "ignored", 1)
            .unwrap()
            .try_lease(0)
            .unwrap();
        assert_ne!(c3.lease.node_name(), c2.lease.node_name());
        drop(c2);
        drop(c3);

        assert_eq!(mgr.snapshot().pools[0].active_conns, 0);
    }

    #[test]
    fn circuit_breaker_skips_cooled_node_and_allows_half_open_when_all_cooling() {
        let mut cfg = BrokerConfig::default();
        cfg.pools.insert(
            "fwd".to_string(),
            PoolConfig {
                kind: PoolKind::Forwarder,
                connector: None,
                strategy: Some(PoolStrategy::RoundRobin),
                nodes_file: None,
                default_max_conns: 0,
                max_fails: 2,
                fail_timeout_secs: 60,
                nodes: vec![
                    PoolNodeConfig {
                        name: Some("n1".to_string()),
                        addr: SecretString::new("127.0.0.1:9201"),
                        max_conns: None,
                    },
                    PoolNodeConfig {
                        name: Some("n2".to_string()),
                        addr: SecretString::new("127.0.0.1:9202"),
                        max_conns: None,
                    },
                ],
            },
        );

        let mgr = PoolManager::from_config(&cfg).unwrap();

        // Fail n1 twice to trip its circuit breaker.
        {
            let rt = mgr.runtime.read().unwrap();
            let n1 = &rt.pools["fwd"].nodes[0];
            assert!(!n1.on_dial_failure("fwd", 2, Duration::from_secs(60)));
            assert!(n1.cooldown_remaining(Instant::now()).is_none());
            assert!(n1.on_dial_failure("fwd", 2, Duration::from_secs(60)));
            assert!(n1.cooldown_remaining(Instant::now()).is_some());
        }

        // Only n2 should be selected while n1 is cooling.
        for _ in 0..4 {
            let plan = mgr.plan_dial("fwd", "x", 1).unwrap();
            assert_eq!(plan.candidate_count(), 1);
            let c = plan.try_lease(0).unwrap();
            assert_eq!(c.lease.node_name(), "n2");
        }

        // Now trip n2 with a shorter cooldown -> all nodes cooling, n2 expires sooner!
        {
            let rt = mgr.runtime.read().unwrap();
            let n2 = &rt.pools["fwd"].nodes[1];
            assert!(!n2.on_dial_failure("fwd", 2, Duration::from_secs(10)));
            assert!(n2.on_dial_failure("fwd", 2, Duration::from_secs(10)));
        }

        let half_open = mgr.plan_dial("fwd", "x", 1).unwrap();
        assert_eq!(half_open.candidate_count(), 2);
        let first = half_open.try_lease(0).unwrap();
        assert_eq!(first.lease.node_name(), "n2");
        first.on_dial_success();

        // n2 is healthy again; cb_trips are retained across recovery.
        let snap = mgr.snapshot();
        assert_eq!(snap.pools[0].healthy_nodes, 1);
        assert_eq!(snap.pools[0].available_slots, None); // max_conns == 0 -> unlimited
        assert_eq!(snap.pools[0].cb_trips, 2);
        assert_eq!(snap.pools[0].nodes[0].cb_trips, 1);
        assert_eq!(snap.pools[0].nodes[1].cb_trips, 1);
        assert_eq!(snap.pools[0].nodes[1].consecutive_fails, 0);
        assert_eq!(snap.pools[0].nodes[1].cooldown_remaining_s, 0);
    }

    #[test]
    fn reload_preserves_active_conns_drains_removed_and_rejects_broken_toml() {
        let dir = temp_dir("reload");
        let pools_toml = dir.join("pools.toml");
        std::fs::write(
            &pools_toml,
            r#"
[pools.fwd]
kind = "forwarder"
default_max_conns = 5
[[pools.fwd.nodes]]
name = "n1"
addr = "127.0.0.1:9301"
[[pools.fwd.nodes]]
name = "n2"
addr = "127.0.0.1:9302"
"#,
        )
        .unwrap();

        let cfg = BrokerConfig {
            pools_file: Some(pools_toml.clone()),
            ..Default::default()
        };
        let mgr = PoolManager::from_config(&cfg).unwrap();

        // Lease one connection on n1 and one on n2.
        let plan1 = mgr.plan_dial("fwd", "x", 1).unwrap();
        let lease_a = plan1.try_lease(0).unwrap();
        let plan2 = mgr.plan_dial("fwd", "x", 1).unwrap();
        let lease_b = plan2.try_lease(0).unwrap();
        let (lease_n1, lease_n2) = if lease_a.lease.node_name() == "n1" {
            (lease_a, lease_b)
        } else {
            (lease_b, lease_a)
        };

        // Reload removing n1 and adding n3.
        std::fs::write(
            &pools_toml,
            r#"
[pools.fwd]
kind = "forwarder"
default_max_conns = 5
[[pools.fwd.nodes]]
name = "n2"
addr = "127.0.0.1:9302"
[[pools.fwd.nodes]]
name = "n3"
addr = "127.0.0.1:9303"
"#,
        )
        .unwrap();

        let summary = mgr.reload().unwrap();
        assert_eq!(summary.generation, 2);
        assert_eq!(summary.pools, 1);

        let snap = mgr.snapshot();
        assert_eq!(snap.generation, 2);
        assert_eq!(snap.pools[0].total_nodes, 2); // n2 + n3 (draining n1 excluded from total_nodes)
        assert_eq!(snap.pools[0].active_conns, 2); // n2(1) + draining n1(1)
        assert_eq!(snap.pools[0].nodes.len(), 3);
        let draining_n1 = snap.pools[0].nodes.iter().find(|n| n.name == "n1").unwrap();
        assert!(draining_n1.draining);
        assert_eq!(draining_n1.active_conns, 1);

        // Drop lease on n1 -> auto-pruned from snapshot!
        drop(lease_n1);
        let snap2 = mgr.snapshot();
        assert_eq!(snap2.pools[0].active_conns, 1);
        assert_eq!(snap2.pools[0].nodes.len(), 2);
        assert!(snap2.pools[0].nodes.iter().all(|n| !n.draining));

        // Corrupt pools_file with embedded secret -> reload fails, old state intact, secret redacted!
        std::fs::write(
            &pools_toml,
            "not valid toml = \"socks5://u_leak:p_leak@1.2.3.4:1080\n",
        )
        .unwrap();
        let err = mgr.reload().unwrap_err().to_string();
        assert!(!err.contains("u_leak"));
        assert!(!err.contains("p_leak"));
        let snap_err = mgr.snapshot();
        assert_eq!(snap_err.generation, 2);
        assert_eq!(snap_err.reloads_ok, 1);
        assert_eq!(snap_err.reload_failures, 1);
        assert!(snap_err.last_reload_failed_at.is_some());
        let last_err = snap_err.last_reload_error.as_deref().unwrap();
        assert!(!last_err.contains("u_leak"));
        assert!(!last_err.contains("p_leak"));
        assert_eq!(snap_err.pools[0].total_nodes, 2);

        drop(lease_n2);
        assert_eq!(mgr.snapshot().pools[0].active_conns, 0);

        let _ = std::fs::remove_dir_all(&dir);
    }

    #[test]
    fn lowest_rtt_ewma_math_clamping_and_snapshot_json() {
        let mut cfg = BrokerConfig::default();
        cfg.pools.insert(
            "rtt".to_string(),
            PoolConfig {
                kind: PoolKind::Forwarder,
                connector: None,
                strategy: Some(PoolStrategy::LowestRtt),
                nodes_file: None,
                default_max_conns: 4,
                max_fails: 2,
                fail_timeout_secs: 30,
                nodes: vec![
                    PoolNodeConfig {
                        name: Some("n1".to_string()),
                        addr: SecretString::new("127.0.0.1:9401"),
                        max_conns: None,
                    },
                    PoolNodeConfig {
                        name: Some("n2".to_string()),
                        addr: SecretString::new("127.0.0.1:9402"),
                        max_conns: None,
                    },
                    PoolNodeConfig {
                        name: Some("n3".to_string()),
                        addr: SecretString::new("127.0.0.1:9403"),
                        max_conns: None,
                    },
                ],
            },
        );

        let mgr = PoolManager::from_config(&cfg).unwrap();
        {
            let rt = mgr.runtime.read().unwrap();
            let nodes = &rt.pools["rtt"].nodes;

            // Non-finite samples are ignored.
            nodes[0].record_rtt(f64::NAN);
            nodes[0].record_rtt(f64::INFINITY);
            nodes[0].record_rtt(f64::NEG_INFINITY);
            assert_eq!(nodes[0].ewma_rtt_ms(), None);

            // EWMA alpha = 0.30: 100.0 -> 0.3*200 + 0.7*100 = 130.0 -> 0.3*50 + 0.7*130 = 106.0
            nodes[0].record_rtt(100.0);
            assert!((nodes[0].ewma_rtt_ms().unwrap() - 100.0).abs() < 1e-9);
            nodes[0].record_rtt(200.0);
            assert!((nodes[0].ewma_rtt_ms().unwrap() - 130.0).abs() < 1e-9);
            nodes[0].record_rtt(50.0);
            assert!((nodes[0].ewma_rtt_ms().unwrap() - 106.0).abs() < 1e-9);

            // Clamping to [0.1, 10_000.0].
            nodes[1].record_rtt(0.001);
            assert!((nodes[1].ewma_rtt_ms().unwrap() - 0.1).abs() < 1e-9);
            nodes[1].record_rtt(999_999.0);
            // 0.30 * 10000.0 + 0.70 * 0.1 = 3000.07
            assert!((nodes[1].ewma_rtt_ms().unwrap() - 3000.07).abs() < 1e-9);

            // Rounding precision check (3 decimals -> rounded to 0.01 ms in snapshot).
            nodes[2].record_rtt(12.3456);
        }

        let snap = mgr.snapshot();
        assert_eq!(snap.pools[0].strategy, PoolStrategy::LowestRtt);
        assert_eq!(snap.pools[0].nodes[0].ewma_rtt_ms, Some(106.0));
        assert_eq!(snap.pools[0].nodes[0].rtt_samples, 3);
        assert_eq!(snap.pools[0].nodes[1].ewma_rtt_ms, Some(3000.07));
        assert_eq!(snap.pools[0].nodes[1].rtt_samples, 2);
        assert_eq!(snap.pools[0].nodes[2].ewma_rtt_ms, Some(12.35));
        assert_eq!(snap.pools[0].nodes[2].rtt_samples, 1);

        let val = serde_json::to_value(&snap).unwrap();
        assert_eq!(val["pools"][0]["strategy"], "lowest_rtt");
        assert_eq!(val["pools"][0]["nodes"][0]["ewma_rtt_ms"], 106.0);
        assert_eq!(val["pools"][0]["nodes"][0]["rtt_samples"], 3);
        assert_eq!(val["pools"][0]["nodes"][2]["ewma_rtt_ms"], 12.35);
    }

    #[test]
    fn lowest_rtt_probes_unmeasured_prefers_fast_spreads_load_and_respects_max_conns() {
        let mut cfg = BrokerConfig::default();
        cfg.pools.insert(
            "rtt".to_string(),
            PoolConfig {
                kind: PoolKind::Forwarder,
                connector: None,
                strategy: Some(PoolStrategy::LowestRtt),
                nodes_file: None,
                default_max_conns: 2,
                max_fails: 2,
                fail_timeout_secs: 30,
                nodes: vec![
                    PoolNodeConfig {
                        name: Some("n1".to_string()),
                        addr: SecretString::new("127.0.0.1:9501"),
                        max_conns: None,
                    },
                    PoolNodeConfig {
                        name: Some("n2".to_string()),
                        addr: SecretString::new("127.0.0.1:9502"),
                        max_conns: None,
                    },
                    PoolNodeConfig {
                        name: Some("n3".to_string()),
                        addr: SecretString::new("127.0.0.1:9503"),
                        max_conns: None,
                    },
                ],
            },
        );

        let mgr = PoolManager::from_config(&cfg).unwrap();

        // Unmeasured exploratory probing: 3 concurrent dials probe all 3 distinct nodes once without stacking.
        let p1 = mgr.plan_dial("rtt", "x", 1).unwrap().try_lease(0).unwrap();
        let p2 = mgr.plan_dial("rtt", "x", 1).unwrap().try_lease(0).unwrap();
        let p3 = mgr.plan_dial("rtt", "x", 1).unwrap().try_lease(0).unwrap();
        let probed: HashSet<String> = [
            p1.lease.node_name().to_string(),
            p2.lease.node_name().to_string(),
            p3.lease.node_name().to_string(),
        ]
        .into_iter()
        .collect();
        assert_eq!(probed.len(), 3);

        // Assign distinct RTTs via CandidateTracker: n1=20ms, n2=30ms, n3=200ms.
        for cand in [p1, p2, p3] {
            let (lease, tracker, _, _, _) = cand.split();
            let ms = match lease.node_name() {
                "n1" => 20,
                "n2" => 30,
                "n3" => 200,
                other => panic!("unexpected node {other}"),
            };
            tracker.on_dial_success_with_rtt(Duration::from_millis(ms));
            drop(lease);
        }

        // Now all active=0:
        // Dial 1 -> n1 (20 < 30 < 200); n1 becomes active=1 (score 20 + 15 = 35).
        let l1 = mgr.plan_dial("rtt", "x", 1).unwrap().try_lease(0).unwrap();
        assert_eq!(l1.lease.node_name(), "n1");

        // Dial 2 -> n2 (30 < n1's 35 < 200); load-penalty spreads across comparably fast nodes!
        let l2 = mgr.plan_dial("rtt", "x", 1).unwrap().try_lease(0).unwrap();
        assert_eq!(l2.lease.node_name(), "n2");

        // Dial 3 -> n1 (35 < n2's 45 < 200); n1 hits max_conns=2.
        let l3 = mgr.plan_dial("rtt", "x", 1).unwrap().try_lease(0).unwrap();
        assert_eq!(l3.lease.node_name(), "n1");

        // Dial 4 -> n1 is at max_conns=2 (excluded), so n2 (45 < 200) is picked and hits max_conns=2.
        let l4 = mgr.plan_dial("rtt", "x", 1).unwrap().try_lease(0).unwrap();
        assert_eq!(l4.lease.node_name(), "n2");

        // Dial 5 & 6 -> n1 and n2 are full, so dials spill over to slow n3 up to max_conns=2.
        let l5 = mgr.plan_dial("rtt", "x", 1).unwrap().try_lease(0).unwrap();
        assert_eq!(l5.lease.node_name(), "n3");
        let l6 = mgr.plan_dial("rtt", "x", 1).unwrap().try_lease(0).unwrap();
        assert_eq!(l6.lease.node_name(), "n3");

        // Dial 7 -> all nodes at hard max_conns cap -> Exhausted.
        assert_eq!(
            mgr.plan_dial("rtt", "x", 1).err(),
            Some(PoolAcquireError::Exhausted {
                pool: "rtt".to_string()
            })
        );

        drop((l1, l2, l3, l4, l5, l6));
    }

    #[test]
    fn lowest_rtt_unmeasured_node_probed_once_without_stacking_against_measured_fast_node() {
        let mut cfg = BrokerConfig::default();
        cfg.pools.insert(
            "rtt".to_string(),
            PoolConfig {
                kind: PoolKind::Forwarder,
                connector: None,
                strategy: Some(PoolStrategy::LowestRtt),
                nodes_file: None,
                default_max_conns: 4,
                max_fails: 2,
                fail_timeout_secs: 30,
                nodes: vec![
                    PoolNodeConfig {
                        name: Some("fast".to_string()),
                        addr: SecretString::new("127.0.0.1:9511"),
                        max_conns: None,
                    },
                    PoolNodeConfig {
                        name: Some("unmeasured".to_string()),
                        addr: SecretString::new("127.0.0.1:9512"),
                        max_conns: None,
                    },
                ],
            },
        );

        let mgr = PoolManager::from_config(&cfg).unwrap();
        {
            let rt = mgr.runtime.read().unwrap();
            rt.pools["rtt"].nodes[0].record_rtt(10.0);
        }

        // Unmeasured (active=0 -> score 0.0) beats fast (active=0 -> score 10.0) for 1 probe.
        let probe = mgr.plan_dial("rtt", "x", 1).unwrap().try_lease(0).unwrap();
        assert_eq!(probe.lease.node_name(), "unmeasured");

        // While probe is in flight (unmeasured active=1 -> score 25.0), fast (active=0 -> 10.0) wins.
        let second = mgr.plan_dial("rtt", "x", 1).unwrap().try_lease(0).unwrap();
        assert_eq!(second.lease.node_name(), "fast");

        drop((probe, second));
    }

    #[test]
    fn reload_preserves_rtt_state_for_surviving_nodes() {
        let dir = temp_dir("reload_rtt");
        let pools_toml = dir.join("pools.toml");
        std::fs::write(
            &pools_toml,
            r#"
[pools.fwd]
kind = "forwarder"
strategy = "lowest_rtt"
default_max_conns = 5
[[pools.fwd.nodes]]
name = "n1"
addr = "127.0.0.1:9601"
[[pools.fwd.nodes]]
name = "n2"
addr = "127.0.0.1:9602"
"#,
        )
        .unwrap();

        let cfg = BrokerConfig {
            pools_file: Some(pools_toml.clone()),
            ..Default::default()
        };
        let mgr = PoolManager::from_config(&cfg).unwrap();

        {
            let rt = mgr.runtime.read().unwrap();
            rt.pools["fwd"].nodes[0].record_rtt(40.0);
            rt.pools["fwd"].nodes[0].record_rtt(50.0); // 0.3*50 + 0.7*40 = 43.0, samples=2
            rt.pools["fwd"].nodes[1].record_rtt(180.0);
        }

        // Hot-reload keeping n1, removing n2, adding n3.
        std::fs::write(
            &pools_toml,
            r#"
[pools.fwd]
kind = "forwarder"
strategy = "lowest_rtt"
default_max_conns = 5
[[pools.fwd.nodes]]
name = "n1"
addr = "127.0.0.1:9601"
[[pools.fwd.nodes]]
name = "n3"
addr = "127.0.0.1:9603"
"#,
        )
        .unwrap();

        let summary = mgr.reload().unwrap();
        assert_eq!(summary.generation, 2);

        let snap = mgr.snapshot();
        let n1 = snap.pools[0].nodes.iter().find(|n| n.name == "n1").unwrap();
        let n3 = snap.pools[0].nodes.iter().find(|n| n.name == "n3").unwrap();
        assert_eq!(n1.ewma_rtt_ms, Some(43.0));
        assert_eq!(n1.rtt_samples, 2);
        assert!(n1.last_rtt_at.is_some());
        assert!(n1.rtt_age_s.is_some());
        assert_eq!(n3.ewma_rtt_ms, None);
        assert_eq!(n3.rtt_samples, 0);
        assert_eq!(n3.last_rtt_at, None);
        assert_eq!(n3.rtt_age_s, None);

        {
            let rt = mgr.runtime.read().unwrap();
            let h1 = rt.pools["fwd"].nodes[0].health.lock().unwrap();
            let h3 = rt.pools["fwd"].nodes[1].health.lock().unwrap();
            assert!(h1.last_rtt_at.is_some());
            assert!(h3.last_rtt_at.is_none());
        }

        let _ = std::fs::remove_dir_all(&dir);
    }
}
