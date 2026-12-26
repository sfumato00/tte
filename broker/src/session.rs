//! Per-session actor state machine and global session registry.
//!
//! Safety invariants enforced unconditionally:
//! 1. Upstream EOF / read error / write error ALWAYS closes the session and NEVER auto-reconnects.
//! 2. Client disconnect while `PreAuth` (`ready == false`) closes upstream immediately.
//! 3. Client disconnect while `Ready` transitions to `Detached` with a bounded TTL timer and
//!    continuous upstream drain into the circular buffer.
//! 4. Slow `tap` consumers subscribe to a bounded broadcast channel and lag/drop independently
//!    without ever backpressuring primary upstream↔client forwarding.

use std::collections::HashMap;
use std::pin::Pin;
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use encoding_rs::Decoder;
use serde::Serialize;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::tcp::{OwnedReadHalf, OwnedWriteHalf};
use tokio::net::TcpStream;
use tokio::sync::{broadcast, mpsc, oneshot};
use tokio::time::{Interval, MissedTickBehavior, Sleep};
use tracing::{debug, info, warn};

use crate::config::{BrokerConfig, TextEncoding};
use crate::metrics::{BrokerMetrics, MetricsSnapshot};
use crate::pool::{
    CandidateTracker, LogicalTarget, PoolAcquireError, PoolError, PoolLease, PoolManager,
    PoolsSnapshot, ReloadSummary,
};
use crate::proxy::{
    dial_upstream_with_rtt, set_tcp_quickack_best_effort, tcp_info_rtt_ms, ProxyError,
    UpstreamTarget,
};
use crate::ring::RingBuffer;
use crate::telnet::{MccpBlocker, TelnetStripper, EOR, GA, IAC};

const CLIENT_WRITE_TIMEOUT: Duration = Duration::from_secs(5);
const IO_BUF_SIZE: usize = 16 * 1024;
const READY_LINE_MAX_BYTES: usize = 8 * 1024;
const MSS_COALESCE_MIN_READ_BYTES: usize = 1024;
const MSS_COALESCE_MAX_TAIL_BYTES: usize = 512;
const RTT_SAMPLE_INTERVAL: Duration = Duration::from_secs(30);

/// Lifecycle state reported by `list` / `status`.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum SessionState {
    Connecting,
    Attached,
    Detached,
    Closed,
}

/// Snapshot metadata for a session returned by the control API.
/// Never includes proxy credentials.
#[derive(Debug, Clone, Serialize)]
pub struct SessionInfo {
    pub id: String,
    pub state: SessionState,
    pub ready: bool,
    pub upstream: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub proxy: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pool: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pool_node: Option<String>,
    pub uptime_s: u64,
    pub detached_s: u64,
    pub ttl_s: u64,
    pub rx_bytes: u64,
    pub tx_bytes: u64,
    pub buffered_bytes: usize,
    pub taps: usize,
    pub tap_lag_drops: u64,
    pub reattach_count: u64,
    pub detach_count: u64,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub last_rtt_ms: Option<f64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub last_rtt_at: Option<u64>,
}

/// Direction of a tapped byte chunk.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum TapDirection {
    Rx,
    Tx,
}

/// Events broadcast to non-blocking `tap` observers.
#[derive(Debug, Clone)]
pub enum TapEvent {
    Data { dir: TapDirection, bytes: Arc<[u8]> },
    Closed { reason: String },
}

/// Atomic subscription snapshot returned to a `tap` consumer.
pub struct TapSubscription {
    pub info: SessionInfo,
    pub replay: Vec<u8>,
    pub rx: broadcast::Receiver<TapEvent>,
    pub tap_lag_drops: Arc<AtomicU64>,
}

/// Parameters for a validated client `BROKER ATTACH v1` request.
#[derive(Debug, Clone)]
pub struct AttachParams {
    pub id: String,
    pub target: LogicalTarget,
    pub ttl_secs: u64,
    pub replay: usize,
    pub replace: bool,
}

/// Outcome returned when attempting to attach onto an existing `SessionActor`.
enum ReattachOutcome {
    Attached,
    TargetMismatch {
        current: String,
        requested: String,
        client: TcpStream,
    },
    ReplacedNeedFresh {
        client: TcpStream,
    },
}

enum SessionCmd {
    Status {
        reply: oneshot::Sender<SessionInfo>,
    },
    MarkReady {
        reply: oneshot::Sender<bool>,
    },
    Close {
        reason: String,
        reply: oneshot::Sender<bool>,
    },
    Send {
        bytes: Vec<u8>,
        reply: oneshot::Sender<Result<usize, String>>,
    },
    SubscribeTap {
        replay: usize,
        reply: oneshot::Sender<TapSubscription>,
    },
    Reattach {
        target: LogicalTarget,
        ttl_secs: u64,
        replay: usize,
        replace: bool,
        client: TcpStream,
        reply: oneshot::Sender<ReattachOutcome>,
    },
}

#[derive(Clone)]
struct SessionHandle {
    generation: u64,
    cmd_tx: mpsc::Sender<SessionCmd>,
}

/// Shared registry of all active sessions managed by a broker instance.
pub struct BrokerRegistry {
    config: Arc<BrokerConfig>,
    pools: Arc<PoolManager>,
    metrics: Arc<BrokerMetrics>,
    started_at: Instant,
    next_gen: AtomicU64,
    sessions: Mutex<HashMap<String, SessionHandle>>,
}

impl BrokerRegistry {
    pub fn new(config: Arc<BrokerConfig>, pools: Arc<PoolManager>) -> Arc<Self> {
        Arc::new(Self {
            config,
            pools,
            metrics: Arc::new(BrokerMetrics::new()),
            started_at: Instant::now(),
            next_gen: AtomicU64::new(1),
            sessions: Mutex::new(HashMap::new()),
        })
    }

    pub fn config(&self) -> &Arc<BrokerConfig> {
        &self.config
    }

    pub fn pools(&self) -> &Arc<PoolManager> {
        &self.pools
    }

    pub fn metrics(&self) -> &Arc<BrokerMetrics> {
        &self.metrics
    }

    pub fn metrics_snapshot(&self) -> MetricsSnapshot {
        let (reloads_ok, reload_failures) = self.pools.reload_counts();
        self.metrics.snapshot(reloads_ok, reload_failures)
    }

    pub fn pools_snapshot(&self) -> PoolsSnapshot {
        self.pools.snapshot()
    }

    /// Atomically reloads pools and routes on a blocking worker thread so live TCP forwarding
    /// is never stalled by filesystem reads.
    pub async fn reload_pools(&self) -> Result<ReloadSummary, PoolError> {
        let pools = Arc::clone(&self.pools);
        tokio::task::spawn_blocking(move || pools.reload())
            .await
            .map_err(|e| PoolError(format!("reload worker failed: {e}")))?
    }

    pub fn uptime_secs(&self) -> u64 {
        self.started_at.elapsed().as_secs()
    }

    pub fn session_count(&self) -> usize {
        self.sessions.lock().expect("registry mutex poisoned").len()
    }

    /// Removes `id` only if the stored generation matches `generation` (prevents ABA removal).
    fn remove_if_generation(&self, id: &str, generation: u64) {
        let mut map = self.sessions.lock().expect("registry mutex poisoned");
        if map.get(id).is_some_and(|h| h.generation == generation) {
            map.remove(id);
        }
    }

    /// Handles a validated TCP client attach request (`FRESH`, `ATTACHED`, preemption, or error).
    pub async fn handle_attach(self: &Arc<Self>, params: AttachParams, mut client: TcpStream) {
        let _ = client.set_nodelay(true);
        set_tcp_quickack_best_effort(&client);

        for _attempt in 0..8 {
            let existing = {
                let map = self.sessions.lock().expect("registry mutex poisoned");
                map.get(&params.id).cloned()
            };

            if let Some(handle) = existing {
                let (reply_tx, reply_rx) = oneshot::channel();
                let cmd = SessionCmd::Reattach {
                    target: params.target.clone(),
                    ttl_secs: params.ttl_secs,
                    replay: params.replay,
                    replace: params.replace,
                    client,
                    reply: reply_tx,
                };
                match handle.cmd_tx.send(cmd).await {
                    Ok(()) => match reply_rx.await {
                        Ok(ReattachOutcome::Attached) => return,
                        Ok(ReattachOutcome::TargetMismatch {
                            current,
                            requested,
                            mut client,
                        }) => {
                            self.metrics.record_target_mismatch();
                            let msg = format!(
                                "target mismatch: active={current} requested={requested} (use replace=1 to replace)"
                            );
                            send_broker_err(&mut client, "TARGET_MISMATCH", &msg).await;
                            return;
                        }
                        Ok(ReattachOutcome::ReplacedNeedFresh { client: returned }) => {
                            client = returned;
                            continue;
                        }
                        Err(_) => {
                            // Actor exited concurrently right after receiving command; client was closed.
                            return;
                        }
                    },
                    Err(mpsc::error::SendError(SessionCmd::Reattach {
                        client: returned, ..
                    })) => {
                        self.remove_if_generation(&params.id, handle.generation);
                        client = returned;
                        continue;
                    }
                    Err(_) => return,
                }
            }

            // No active session for this ID: reserve slot and spawn a fresh `SessionActor`.
            let (cmd_tx, cmd_rx) = mpsc::channel(64);
            let generation = self.next_gen.fetch_add(1, Ordering::Relaxed);
            enum SlotDecision {
                Inserted,
                Retry,
                LimitReached,
            }

            let decision = {
                let mut map = self.sessions.lock().expect("registry mutex poisoned");
                if map.contains_key(&params.id) {
                    // Concurrent attach beat us; retry loop to attach/preempt cleanly.
                    SlotDecision::Retry
                } else if map.len() >= self.config.max_sessions {
                    SlotDecision::LimitReached
                } else {
                    map.insert(params.id.clone(), SessionHandle { generation, cmd_tx });
                    SlotDecision::Inserted
                }
            };

            match decision {
                SlotDecision::Retry => continue,
                SlotDecision::LimitReached => {
                    self.metrics.record_session_limit();
                    send_broker_err(
                        &mut client,
                        "SESSION_LIMIT",
                        "maximum concurrent session limit reached",
                    )
                    .await;
                    return;
                }
                SlotDecision::Inserted => {}
            }

            let actor = SessionActor::new(
                Arc::clone(self),
                params.id,
                generation,
                params.target,
                Duration::from_secs(params.ttl_secs),
                cmd_rx,
            );
            tokio::spawn(actor.run(client));
            return;
        }

        send_broker_err(
            &mut client,
            "UPSTREAM_DIAL_FAILED",
            "concurrent session transition retry limit exceeded",
        )
        .await;
    }

    /// Returns metadata for all active sessions, sorted deterministically by session ID.
    pub async fn list_sessions(&self) -> Vec<SessionInfo> {
        let handles: Vec<SessionHandle> = {
            let map = self.sessions.lock().expect("registry mutex poisoned");
            map.values().cloned().collect()
        };

        let mut infos = Vec::with_capacity(handles.len());
        for handle in handles {
            let (tx, rx) = oneshot::channel();
            if handle
                .cmd_tx
                .send(SessionCmd::Status { reply: tx })
                .await
                .is_ok()
            {
                if let Ok(info) = rx.await {
                    infos.push(info);
                }
            }
        }
        infos.sort_by(|a, b| a.id.cmp(&b.id));
        infos
    }

    /// Returns status metadata for a single session, or `None` if absent.
    pub async fn status(&self, id: &str) -> Option<SessionInfo> {
        let handle = {
            let map = self.sessions.lock().expect("registry mutex poisoned");
            map.get(id).cloned()
        }?;
        let (tx, rx) = oneshot::channel();
        handle
            .cmd_tx
            .send(SessionCmd::Status { reply: tx })
            .await
            .ok()?;
        rx.await.ok()
    }

    /// Marks an existing session `Ready = true`. Returns `false` if session does not exist.
    pub async fn mark_ready(&self, id: &str) -> bool {
        let Some(handle) = ({
            let map = self.sessions.lock().expect("registry mutex poisoned");
            map.get(id).cloned()
        }) else {
            return false;
        };
        let (tx, rx) = oneshot::channel();
        if handle
            .cmd_tx
            .send(SessionCmd::MarkReady { reply: tx })
            .await
            .is_err()
        {
            return false;
        }
        rx.await.unwrap_or(false)
    }

    /// Closes a session immediately. Returns `true` if a live session was closed, `false` if absent.
    pub async fn close(&self, id: &str, reason: String) -> bool {
        let Some(handle) = ({
            let map = self.sessions.lock().expect("registry mutex poisoned");
            map.get(id).cloned()
        }) else {
            return false;
        };
        let (tx, rx) = oneshot::channel();
        if handle
            .cmd_tx
            .send(SessionCmd::Close { reason, reply: tx })
            .await
            .is_err()
        {
            return false;
        }
        rx.await.unwrap_or(false)
    }

    /// Writes raw bytes directly to a session's upstream socket with immediate flush.
    pub async fn send_bytes(&self, id: &str, bytes: Vec<u8>) -> Result<usize, String> {
        let Some(handle) = ({
            let map = self.sessions.lock().expect("registry mutex poisoned");
            map.get(id).cloned()
        }) else {
            return Err("not_found".to_string());
        };
        let (tx, rx) = oneshot::channel();
        handle
            .cmd_tx
            .send(SessionCmd::Send { bytes, reply: tx })
            .await
            .map_err(|_| "not_found".to_string())?;
        rx.await.map_err(|_| "not_found".to_string())?
    }

    /// Subscribes a read-only `tap` observer with optional atomic tail replay.
    pub async fn subscribe_tap(&self, id: &str, replay: usize) -> Option<TapSubscription> {
        let handle = {
            let map = self.sessions.lock().expect("registry mutex poisoned");
            map.get(id).cloned()
        }?;
        let (tx, rx) = oneshot::channel();
        handle
            .cmd_tx
            .send(SessionCmd::SubscribeTap { replay, reply: tx })
            .await
            .ok()?;
        rx.await.ok()
    }

    /// Gracefully closes all active sessions (used on broker shutdown).
    pub async fn close_all(&self, reason: &str) {
        let handles: Vec<SessionHandle> = {
            let map = self.sessions.lock().expect("registry mutex poisoned");
            map.values().cloned().collect()
        };
        for handle in handles {
            let (tx, rx) = oneshot::channel();
            if handle
                .cmd_tx
                .send(SessionCmd::Close {
                    reason: reason.to_string(),
                    reply: tx,
                })
                .await
                .is_ok()
            {
                let _ = tokio::time::timeout(Duration::from_secs(2), rx).await;
            }
        }
    }
}

struct ClientConn {
    read: OwnedReadHalf,
    write: OwnedWriteHalf,
}

impl ClientConn {
    fn from_stream(stream: TcpStream) -> Self {
        let (read, write) = stream.into_split();
        Self { read, write }
    }

    async fn shutdown(mut self) {
        let _ = self.write.shutdown().await;
    }
}

struct ReadyPatternMatcher {
    patterns: Vec<String>,
    stripper: TelnetStripper,
    decoder: Decoder,
    pending_line: String,
    max_pat_len: usize,
}

impl ReadyPatternMatcher {
    fn new(patterns: Vec<String>, encoding: TextEncoding) -> Self {
        let decoder = match encoding {
            TextEncoding::Utf8 => encoding_rs::UTF_8.new_decoder(),
            TextEncoding::Gb18030 | TextEncoding::Raw => encoding_rs::GB18030.new_decoder(),
        };
        let max_pat_len = patterns.iter().map(String::len).max().unwrap_or(0);
        Self {
            patterns,
            stripper: TelnetStripper::new(),
            decoder,
            pending_line: String::new(),
            max_pat_len,
        }
    }

    fn is_enabled(&self) -> bool {
        !self.patterns.is_empty()
    }

    fn feed_and_check(&mut self, bytes: &[u8]) -> bool {
        if self.patterns.is_empty() || bytes.is_empty() {
            return false;
        }
        let clean = self.stripper.strip(bytes);
        if clean.is_empty() {
            return false;
        }
        let max_out = self
            .decoder
            .max_utf8_buffer_length(clean.len())
            .unwrap_or(clean.len() * 4);
        let mut decoded = String::with_capacity(max_out);
        let (_, _, _) = self.decoder.decode_to_string(&clean, &mut decoded, false);
        self.pending_line.push_str(&decoded);

        // Check completed lines first.
        while let Some(nl) = self.pending_line.find('\n') {
            let line = self.pending_line[..nl].trim_end_matches('\r');
            if self.patterns.iter().any(|p| line.contains(p.as_str())) {
                return true;
            }
            self.pending_line.drain(..=nl);
        }

        // Also check partial (prompt) line without trailing newline.
        if self
            .patterns
            .iter()
            .any(|p| self.pending_line.contains(p.as_str()))
        {
            return true;
        }

        // Cap incomplete line buffer so binary/no-newline streams never grow unbounded.
        if self.pending_line.len() > READY_LINE_MAX_BYTES {
            let keep = self.max_pat_len.clamp(1024, READY_LINE_MAX_BYTES);
            let mut cut = self.pending_line.len() - keep;
            while !self.pending_line.is_char_boundary(cut) {
                cut += 1;
            }
            self.pending_line.drain(..cut);
        }

        false
    }
}

struct SessionActor {
    registry: Arc<BrokerRegistry>,
    id: String,
    generation: u64,
    logical_target: LogicalTarget,
    resolved_upstream: String,
    resolved_proxy: Option<String>,
    lease: Option<PoolLease>,
    tracker: Option<CandidateTracker>,
    remote_hop_rtt_ms: Option<f64>,
    detach_ttl: Duration,
    cmd_rx: mpsc::Receiver<SessionCmd>,
    state: SessionState,
    ready: bool,
    created_at: Instant,
    detached_at: Option<Instant>,
    detach_deadline: Option<Pin<Box<Sleep>>>,
    ready_deadline: Option<Pin<Box<Sleep>>>,
    ring: RingBuffer,
    rx_bytes: u64,
    tx_bytes: u64,
    tap_tx: broadcast::Sender<TapEvent>,
    tap_lag_drops: Arc<AtomicU64>,
    reattach_count: u64,
    detach_count: u64,
    last_rtt_ms: Option<f64>,
    last_rtt_at: Option<u64>,
    ready_matcher: ReadyPatternMatcher,
    mccp_blocker: Option<MccpBlocker>,
    pending_tail: Vec<u8>,
    tail_deadline: Option<Pin<Box<Sleep>>>,
    client: Option<ClientConn>,
}

enum DialAttemptResult {
    Connected(TcpStream, Duration),
    DialFailed(ProxyError),
    Aborted,
}

impl SessionActor {
    fn new(
        registry: Arc<BrokerRegistry>,
        id: String,
        generation: u64,
        logical_target: LogicalTarget,
        detach_ttl: Duration,
        cmd_rx: mpsc::Receiver<SessionCmd>,
    ) -> Self {
        let cfg = registry.config();
        let (tap_tx, _) = broadcast::channel(cfg.tap_channel_capacity);
        let ring = RingBuffer::new(cfg.ring_bytes);
        let ready_matcher =
            ReadyPatternMatcher::new(cfg.ready_patterns.clone(), cfg.display_encoding_enum());
        let mccp_blocker = cfg.block_mccp.then(MccpBlocker::new);
        let (resolved_upstream, resolved_proxy) = match &logical_target {
            LogicalTarget::Direct(ut) => (
                ut.display_summary(),
                ut.proxy.as_ref().map(|p| p.redacted_summary()),
            ),
            other => (other.display_summary(), None),
        };

        Self {
            registry,
            id,
            generation,
            logical_target,
            resolved_upstream,
            resolved_proxy,
            lease: None,
            tracker: None,
            remote_hop_rtt_ms: None,
            detach_ttl,
            cmd_rx,
            state: SessionState::Connecting,
            ready: false,
            created_at: Instant::now(),
            detached_at: None,
            detach_deadline: None,
            ready_deadline: None,
            ring,
            rx_bytes: 0,
            tx_bytes: 0,
            tap_tx,
            tap_lag_drops: Arc::new(AtomicU64::new(0)),
            reattach_count: 0,
            detach_count: 0,
            last_rtt_ms: None,
            last_rtt_at: None,
            ready_matcher,
            mccp_blocker,
            pending_tail: Vec::new(),
            tail_deadline: None,
            client: None,
        }
    }

    fn snapshot(&mut self) -> SessionInfo {
        self.evaluate_ready_heuristic();
        let pool = self
            .lease
            .as_ref()
            .map(|l| l.pool_name().to_string())
            .or_else(|| self.logical_target.pool_name().map(str::to_string));
        let pool_node = self.lease.as_ref().map(|l| l.node_name().to_string());
        SessionInfo {
            id: self.id.clone(),
            state: self.state,
            ready: self.ready,
            upstream: self.resolved_upstream.clone(),
            proxy: self.resolved_proxy.clone(),
            pool,
            pool_node,
            uptime_s: self.created_at.elapsed().as_secs(),
            detached_s: self.detached_at.map_or(0, |t| t.elapsed().as_secs()),
            ttl_s: self.detach_ttl.as_secs(),
            rx_bytes: self.rx_bytes,
            tx_bytes: self.tx_bytes,
            buffered_bytes: self.ring.len(),
            taps: self.tap_tx.receiver_count(),
            tap_lag_drops: self.tap_lag_drops.load(Ordering::Relaxed),
            reattach_count: self.reattach_count,
            detach_count: self.detach_count,
            last_rtt_ms: self.last_rtt_ms.map(|v| (v * 100.0).round() / 100.0),
            last_rtt_at: self.last_rtt_at,
        }
    }

    fn evaluate_ready_heuristic(&mut self) {
        if self.ready || self.state == SessionState::Connecting {
            return;
        }
        let cfg = self.registry.config();
        if !cfg.ready_heuristic || self.ready_matcher.is_enabled() {
            return;
        }
        if self.tx_bytes == 0 {
            return;
        }
        let min_dur = Duration::from_secs(cfg.ready_min_secs);
        if self.created_at.elapsed() >= min_dur {
            self.ready = true;
            self.ready_deadline = None;
            debug!(session = %self.id, "session marked ready via fallback heuristic");
        } else if self.ready_deadline.is_none() {
            let deadline = tokio::time::Instant::from_std(self.created_at + min_dur);
            self.ready_deadline = Some(Box::pin(tokio::time::sleep_until(deadline)));
        }
    }

    async fn dial_once_cancellable(
        &mut self,
        initial_client: &mut TcpStream,
        dial_target: &UpstreamTarget,
        connect_timeout: Duration,
        ka_idle: u64,
        ka_interval: u64,
    ) -> DialAttemptResult {
        let dial_fut = dial_upstream_with_rtt(dial_target, connect_timeout, ka_idle, ka_interval);
        tokio::pin!(dial_fut);

        loop {
            tokio::select! {
                res = &mut dial_fut => {
                    return match res {
                        Ok((stream, rtt)) => DialAttemptResult::Connected(stream, rtt),
                        Err(err) => DialAttemptResult::DialFailed(err),
                    };
                }
                cmd = self.cmd_rx.recv() => {
                    let Some(cmd) = cmd else {
                        self.registry.remove_if_generation(&self.id, self.generation);
                        self.lease = None;
                        self.tracker = None;
                        self.remote_hop_rtt_ms = None;
                        let _ = initial_client.shutdown().await;
                        return DialAttemptResult::Aborted;
                    };
                    match cmd {
                        SessionCmd::Status { reply } => {
                            let _ = reply.send(self.snapshot());
                        }
                        SessionCmd::MarkReady { reply } => {
                            self.ready = true;
                            let _ = reply.send(true);
                        }
                        SessionCmd::Close { reason, reply } => {
                            self.registry.remove_if_generation(&self.id, self.generation);
                            self.lease = None;
                            self.tracker = None;
                            self.remote_hop_rtt_ms = None;
                            send_broker_err(
                                initial_client,
                                "UPSTREAM_DIAL_FAILED",
                                &format!("closed while connecting: {reason}"),
                            )
                            .await;
                            let _ = self.tap_tx.send(TapEvent::Closed { reason });
                            let _ = reply.send(true);
                            return DialAttemptResult::Aborted;
                        }
                        SessionCmd::Send { reply, .. } => {
                            let _ = reply.send(Err("session is still connecting".to_string()));
                        }
                        SessionCmd::SubscribeTap { replay, reply } => {
                            let info = self.snapshot();
                            let _ = reply.send(TapSubscription {
                                info,
                                replay: self.ring.tail(replay),
                                rx: self.tap_tx.subscribe(),
                                tap_lag_drops: Arc::clone(&self.tap_lag_drops),
                            });
                        }
                        SessionCmd::Reattach {
                            target,
                            replace,
                            client,
                            reply,
                            ..
                        } => {
                            if !replace && !self.logical_target.same_logical_target(&target) {
                                let _ = reply.send(ReattachOutcome::TargetMismatch {
                                    current: self.logical_target.display_summary(),
                                    requested: target.display_summary(),
                                    client,
                                });
                            } else {
                                self.registry.remove_if_generation(&self.id, self.generation);
                                self.lease = None;
                                self.tracker = None;
                                self.remote_hop_rtt_ms = None;
                                let _ = initial_client.shutdown().await;
                                let _ = self.tap_tx.send(TapEvent::Closed {
                                    reason: "replaced_while_connecting".to_string(),
                                });
                                let _ = reply.send(ReattachOutcome::ReplacedNeedFresh { client });
                                return DialAttemptResult::Aborted;
                            }
                        }
                    }
                }
            }
        }
    }

    async fn dial_phase(&mut self, initial_client: &mut TcpStream) -> Option<TcpStream> {
        let cfg = Arc::clone(self.registry.config());
        let connect_timeout = cfg.connect_timeout();
        let ka_idle = cfg.keepalive_idle_secs;
        let ka_interval = cfg.keepalive_interval_secs;

        match self.logical_target.clone() {
            LogicalTarget::Direct(dial_target) => {
                let upstream_summary = dial_target.display_summary();
                let proxy_summary = dial_target
                    .proxy
                    .as_ref()
                    .map(|p| p.redacted_summary())
                    .unwrap_or_else(|| "direct".to_string());
                info!(
                    session = %self.id,
                    upstream = %upstream_summary,
                    proxy = %proxy_summary,
                    ttl_s = self.detach_ttl.as_secs(),
                    "dialing fresh upstream session"
                );
                match self
                    .dial_once_cancellable(
                        initial_client,
                        &dial_target,
                        connect_timeout,
                        ka_idle,
                        ka_interval,
                    )
                    .await
                {
                    DialAttemptResult::Connected(stream, rtt) => {
                        self.registry.metrics().record_dial_ok();
                        self.last_rtt_ms = Some(rtt.as_secs_f64() * 1000.0);
                        self.last_rtt_at = Some(unix_epoch_secs());
                        Some(stream)
                    }
                    DialAttemptResult::DialFailed(err) => {
                        self.registry.metrics().record_dial_failed();
                        warn!(
                            session = %self.id,
                            upstream = %upstream_summary,
                            error = %err,
                            "upstream dial failed"
                        );
                        self.registry
                            .remove_if_generation(&self.id, self.generation);
                        send_broker_err(initial_client, "UPSTREAM_DIAL_FAILED", &err.to_string())
                            .await;
                        let _ = self.tap_tx.send(TapEvent::Closed {
                            reason: "upstream_dial_failed".to_string(),
                        });
                        None
                    }
                    DialAttemptResult::Aborted => None,
                }
            }
            LogicalTarget::Pool { .. } | LogicalTarget::Route { .. } => {
                let pool_name = self
                    .logical_target
                    .pool_name()
                    .expect("pooled target has pool name")
                    .to_string();
                let Some((target_host, target_port)) =
                    self.logical_target.effective_target_host_port()
                else {
                    self.registry
                        .remove_if_generation(&self.id, self.generation);
                    send_broker_err(
                        initial_client,
                        "UPSTREAM_DIAL_FAILED",
                        "invalid routed target address",
                    )
                    .await;
                    let _ = self.tap_tx.send(TapEvent::Closed {
                        reason: "upstream_dial_failed".to_string(),
                    });
                    return None;
                };

                let plan =
                    match self
                        .registry
                        .pools()
                        .plan_dial(&pool_name, &target_host, target_port)
                    {
                        Ok(plan) => plan,
                        Err(PoolAcquireError::Exhausted { pool }) => {
                            self.registry.metrics().record_pool_exhausted();
                            warn!(
                                session = %self.id,
                                pool = %pool,
                                "pool exhausted; rejecting attach"
                            );
                            self.registry
                                .remove_if_generation(&self.id, self.generation);
                            send_broker_err(
                                initial_client,
                                "POOL_EXHAUSTED",
                                &format!("pool `{pool}` exhausted"),
                            )
                            .await;
                            let _ = self.tap_tx.send(TapEvent::Closed {
                                reason: "pool_exhausted".to_string(),
                            });
                            return None;
                        }
                        Err(PoolAcquireError::UnknownPool(pool)) => {
                            warn!(
                                session = %self.id,
                                pool = %pool,
                                "pool disappeared before dial"
                            );
                            self.registry
                                .remove_if_generation(&self.id, self.generation);
                            send_broker_err(
                                initial_client,
                                "UPSTREAM_DIAL_FAILED",
                                &format!("unknown pool `{pool}`"),
                            )
                            .await;
                            let _ = self.tap_tx.send(TapEvent::Closed {
                                reason: "upstream_dial_failed".to_string(),
                            });
                            return None;
                        }
                    };

                let max_attempts = plan.max_attempts();
                let mut attempts = 0usize;
                let mut last_err: Option<ProxyError> = None;

                for idx in 0..plan.candidate_count() {
                    if attempts >= max_attempts {
                        break;
                    }
                    let Some(candidate) = plan.try_lease(idx) else {
                        continue;
                    };
                    attempts += 1;

                    let (lease, tracker, dial_target, upstream_summary, proxy_summary) =
                        candidate.split();
                    let node_name = lease.node_name().to_string();
                    let node_addr = lease.node_addr().to_string();
                    self.resolved_upstream = upstream_summary.clone();
                    self.resolved_proxy = proxy_summary.clone();
                    self.lease = Some(lease);

                    info!(
                        session = %self.id,
                        pool = %pool_name,
                        node = %node_name,
                        node_addr = %node_addr,
                        upstream = %upstream_summary,
                        proxy = %proxy_summary.as_deref().unwrap_or("direct"),
                        attempt = attempts,
                        ttl_s = self.detach_ttl.as_secs(),
                        "dialing pooled upstream session"
                    );

                    match self
                        .dial_once_cancellable(
                            initial_client,
                            &dial_target,
                            connect_timeout,
                            ka_idle,
                            ka_interval,
                        )
                        .await
                    {
                        DialAttemptResult::Connected(stream, dial_rtt) => {
                            self.registry.metrics().record_dial_ok();
                            tracker.on_dial_success_with_rtt(dial_rtt);
                            let dial_rtt_ms = dial_rtt.as_secs_f64() * 1000.0;
                            self.last_rtt_ms = Some(dial_rtt_ms);
                            self.last_rtt_at = Some(unix_epoch_secs());
                            self.remote_hop_rtt_ms =
                                tcp_info_rtt_ms(&stream).map(|t| (dial_rtt_ms - t).max(0.0));
                            self.tracker = Some(tracker);
                            return Some(stream);
                        }
                        DialAttemptResult::DialFailed(err) => {
                            self.registry.metrics().record_dial_failed();
                            // Drop lease immediately before failover or exit.
                            self.lease = None;
                            self.tracker = None;
                            self.remote_hop_rtt_ms = None;
                            if tracker.on_dial_failure() {
                                self.registry.metrics().record_cb_trip();
                            }
                            warn!(
                                session = %self.id,
                                pool = %pool_name,
                                node = %node_name,
                                node_addr = %node_addr,
                                attempt = attempts,
                                error = %err,
                                "pooled upstream dial attempt failed"
                            );
                            last_err = Some(err);
                        }
                        DialAttemptResult::Aborted => {
                            self.lease = None;
                            self.tracker = None;
                            self.remote_hop_rtt_ms = None;
                            return None;
                        }
                    }
                }

                self.registry
                    .remove_if_generation(&self.id, self.generation);
                if attempts == 0 {
                    self.registry.metrics().record_pool_exhausted();
                    send_broker_err(
                        initial_client,
                        "POOL_EXHAUSTED",
                        &format!("pool `{pool_name}` exhausted"),
                    )
                    .await;
                    let _ = self.tap_tx.send(TapEvent::Closed {
                        reason: "pool_exhausted".to_string(),
                    });
                } else {
                    let msg = last_err
                        .map(|e| e.to_string())
                        .unwrap_or_else(|| "all pool candidates failed".to_string());
                    send_broker_err(initial_client, "UPSTREAM_DIAL_FAILED", &msg).await;
                    let _ = self.tap_tx.send(TapEvent::Closed {
                        reason: "upstream_dial_failed".to_string(),
                    });
                }
                None
            }
        }
    }

    async fn run(mut self, mut initial_client: TcpStream) {
        // Phase 1: Connecting (cancellable via `ctl close` or preempting `ATTACH`, with pool failover).
        let Some(upstream) = self.dial_phase(&mut initial_client).await else {
            return;
        };

        // Send `@BROKER OK FRESH` handshake reply and transition into Attached(PreAuth).
        let fresh_line = format!(
            "@BROKER OK FRESH session={} upstream={}\r\n",
            self.id, self.resolved_upstream
        );
        if write_and_flush_timeout(&mut initial_client, fresh_line.as_bytes())
            .await
            .is_err()
        {
            self.registry.metrics().record_preauth_disconnect();
            warn!(
                session = %self.id,
                "initial client disconnected during FRESH handshake; closing upstream"
            );
            self.registry
                .remove_if_generation(&self.id, self.generation);
            drop(upstream);
            self.lease = None;
            self.tracker = None;
            self.remote_hop_rtt_ms = None;
            let _ = self.tap_tx.send(TapEvent::Closed {
                reason: "preauth_client_disconnect".to_string(),
            });
            return;
        }

        self.created_at = Instant::now();
        self.state = SessionState::Attached;
        self.client = Some(ClientConn::from_stream(initial_client));
        let (mut upstream_read, mut upstream_write) = upstream.into_split();

        let mut up_buf = vec![0u8; IO_BUF_SIZE];
        let mut cli_buf = vec![0u8; IO_BUF_SIZE];
        let mut rtt_interval: Option<Interval> = self.tracker.as_ref().map(|_| {
            let mut interval = tokio::time::interval_at(
                tokio::time::Instant::now() + RTT_SAMPLE_INTERVAL,
                RTT_SAMPLE_INTERVAL,
            );
            interval.set_missed_tick_behavior(MissedTickBehavior::Delay);
            interval
        });

        // Phase 2: Live bidirectional relay + Detached TTL drain + Control/Tap commands.
        let close_reason = loop {
            tokio::select! {
                // Control and Reattach commands
                cmd = self.cmd_rx.recv() => {
                    let Some(cmd) = cmd else {
                        break "registry_dropped".to_string();
                    };
                    match cmd {
                        SessionCmd::Status { reply } => {
                            let _ = reply.send(self.snapshot());
                        }
                        SessionCmd::MarkReady { reply } => {
                            self.ready = true;
                            self.ready_deadline = None;
                            info!(session = %self.id, "session marked ready via control API");
                            let _ = reply.send(true);
                        }
                        SessionCmd::Close { reason, reply } => {
                            info!(session = %self.id, reason = %reason, "closing session via control API");
                            self.registry.remove_if_generation(&self.id, self.generation);
                            let _ = upstream_write.shutdown().await;
                            self.lease = None;
                            self.tracker = None;
                            self.remote_hop_rtt_ms = None;
                            let _ = reply.send(true);
                            break reason;
                        }
                        SessionCmd::Send { bytes, reply } => {
                            let len = bytes.len();
                            match write_and_flush(&mut upstream_write, &bytes).await {
                                Ok(()) => {
                                    self.tx_bytes = self.tx_bytes.saturating_add(len as u64);
                                    self.evaluate_ready_heuristic();
                                    // Audit metadata only (never log payload bytes/text).
                                    info!(
                                        event = "ctl_send",
                                        session = %self.id,
                                        bytes = len,
                                        "control API injected upstream bytes"
                                    );
                                    if self.tap_tx.receiver_count() > 0 {
                                        let _ = self.tap_tx.send(TapEvent::Data {
                                            dir: TapDirection::Tx,
                                            bytes: Arc::from(bytes.into_boxed_slice()),
                                        });
                                    }
                                    let _ = reply.send(Ok(len));
                                }
                                Err(err) => {
                                    warn!(
                                        event = "ctl_send_failed",
                                        session = %self.id,
                                        bytes = len,
                                        error = %err,
                                        "control API upstream write failed"
                                    );
                                    let msg = format!("upstream write failed: {err}");
                                    let _ = reply.send(Err(msg));
                                    break format!("upstream_write_error: {err}");
                                }
                            }
                        }
                        SessionCmd::SubscribeTap { replay, reply } => {
                            // Atomically capture tail replay + broadcast receiver in the same actor turn.
                            let info = self.snapshot();
                            let replay_bytes = self.ring.tail(replay);
                            let rx = self.tap_tx.subscribe();
                            let _ = reply.send(TapSubscription {
                                info,
                                replay: replay_bytes,
                                rx,
                                tap_lag_drops: Arc::clone(&self.tap_lag_drops),
                            });
                        }
                        SessionCmd::Reattach {
                            target,
                            ttl_secs,
                            replay,
                            replace,
                            mut client,
                            reply,
                        } => {
                            if replace {
                                info!(session = %self.id, "replacing session with fresh upstream dial");
                                self.registry.remove_if_generation(&self.id, self.generation);
                                let _ = upstream_write.shutdown().await;
                                self.lease = None;
                                self.tracker = None;
                                self.remote_hop_rtt_ms = None;
                                let _ = reply.send(ReattachOutcome::ReplacedNeedFresh { client });
                                break "replaced".to_string();
                            }

                            if !self.logical_target.same_logical_target(&target) {
                                let _ = reply.send(ReattachOutcome::TargetMismatch {
                                    current: self.logical_target.display_summary(),
                                    requested: target.display_summary(),
                                    client,
                                });
                                continue;
                            }

                            self.evaluate_ready_heuristic();
                            if !self.ready {
                                // Preempting a PreAuth session closes old upstream and dials FRESH
                                // so an unauthenticated/stuck login never poisons re-attach.
                                info!(
                                    session = %self.id,
                                    "replacing PreAuth session with fresh upstream dial"
                                );
                                self.registry.remove_if_generation(&self.id, self.generation);
                                let _ = upstream_write.shutdown().await;
                                self.lease = None;
                                self.tracker = None;
                                self.remote_hop_rtt_ms = None;
                                let _ = reply.send(ReattachOutcome::ReplacedNeedFresh { client });
                                break "preauth_replaced".to_string();
                            }

                            // Preempt currently attached client (if any) without touching upstream TCP.
                            if let Some(old_client) = self.client.take() {
                                info!(session = %self.id, "preempting attached client for new attach");
                                old_client.shutdown().await;
                            }
                            if let Some(blocker) = self.mccp_blocker.as_mut() {
                                blocker.reset_client();
                            }

                            let uptime_s = self.created_at.elapsed().as_secs();
                            let detached_s = self.detached_at.map_or(0, |t| t.elapsed().as_secs());
                            let buffered = self.ring.len();
                            let replay_bytes = self.ring.tail(replay);
                            let header = format!(
                                "@BROKER OK ATTACHED session={} uptime={} detached={} buffered={}\r\n",
                                self.id, uptime_s, detached_s, buffered
                            );

                            let mut payload = Vec::with_capacity(header.len() + replay_bytes.len());
                            payload.extend_from_slice(header.as_bytes());
                            payload.extend_from_slice(&replay_bytes);

                            let _ = client.set_nodelay(true);
                            set_tcp_quickack_best_effort(&client);
                            if let Err(err) = write_and_flush_timeout(&mut client, &payload).await {
                                warn!(
                                    session = %self.id,
                                    error = %err,
                                    "new client failed during ATTACHED handshake; keeping upstream detached"
                                );
                                self.enter_detached();
                                let _ = reply.send(ReattachOutcome::Attached);
                                continue;
                            }

                            self.detach_ttl = Duration::from_secs(ttl_secs);
                            self.detached_at = None;
                            self.detach_deadline = None;
                            self.reattach_count = self.reattach_count.saturating_add(1);
                            self.state = SessionState::Attached;
                            self.client = Some(ClientConn::from_stream(client));
                            info!(
                                session = %self.id,
                                uptime_s,
                                detached_s,
                                buffered,
                                replayed = replay_bytes.len(),
                                "client attached to live upstream session"
                            );
                            let _ = reply.send(ReattachOutcome::Attached);
                        }
                    }
                }

                // Detach TTL expiry timer (only active while Detached)
                _ = wait_optional_sleep(&mut self.detach_deadline) => {
                    info!(
                        session = %self.id,
                        ttl_s = self.detach_ttl.as_secs(),
                        "detach TTL expired; closing upstream TCP"
                    );
                    self.detach_deadline = None;
                    break "detach_ttl_expired".to_string();
                }

                // Fallback ready heuristic timer
                _ = wait_optional_sleep(&mut self.ready_deadline) => {
                    self.ready_deadline = None;
                    self.evaluate_ready_heuristic();
                }

                // MSS tail-line coalescer flush timer
                _ = wait_optional_sleep(&mut self.tail_deadline) => {
                    self.tail_deadline = None;
                    if self.flush_pending_tail().await {
                        break "preauth_client_disconnect".to_string();
                    }
                }

                // Passive periodic Linux TCP_INFO RTT update (only active for pooled sessions)
                _ = wait_optional_interval(&mut rtt_interval) => {
                    if let Some(tracker) = self.tracker.as_ref() {
                        if let Some(tcp_rtt) = tcp_info_rtt_ms(upstream_read.as_ref()) {
                            let sample = tcp_rtt + self.remote_hop_rtt_ms.unwrap_or(0.0);
                            tracker.record_rtt_ms(sample);
                            self.last_rtt_ms = Some(sample);
                            self.last_rtt_at = Some(unix_epoch_secs());
                        }
                    }
                }

                // Upstream -> Broker (ALWAYS drained while session is alive)
                res = upstream_read.read(&mut up_buf) => {
                    match res {
                        Ok(0) => {
                            // CRITICAL INVARIANT: Upstream EOF ALWAYS closes session and NEVER auto-reconnects.
                            info!(session = %self.id, "upstream TCP reached EOF; closing session");
                            break "upstream_eof".to_string();
                        }
                        Ok(n) => {
                            set_tcp_quickack_best_effort(upstream_read.as_ref());
                            let filtered_buf;
                            let chunk: &[u8] = if let Some(blocker) = self.mccp_blocker.as_mut() {
                                let res = blocker.filter_upstream(&up_buf[..n]);
                                if !res.replies.is_empty() {
                                    debug!(
                                        session = %self.id,
                                        reply_bytes = res.replies.len(),
                                        "declining upstream MCCP offer with IAC DONT"
                                    );
                                    if let Err(err) =
                                        write_and_flush(&mut upstream_write, &res.replies).await
                                    {
                                        warn!(
                                            session = %self.id,
                                            error = %err,
                                            "upstream TCP write error sending IAC DONT MCCP; closing session"
                                        );
                                        break format!("upstream_write_error: {err}");
                                    }
                                }
                                filtered_buf = res.forward;
                                &filtered_buf
                            } else {
                                &up_buf[..n]
                            };

                            if chunk.is_empty() {
                                continue;
                            }

                            let coalesce_ms = self.registry.config().mss_coalesce_ms;
                            let mut combined_buf;
                            let buf: &[u8] = if self.pending_tail.is_empty() {
                                chunk
                            } else {
                                self.tail_deadline = None;
                                combined_buf = std::mem::take(&mut self.pending_tail);
                                combined_buf.extend_from_slice(chunk);
                                &combined_buf
                            };

                            let to_dispatch: &[u8] = if let Some(split_at) =
                                mss_split_index(buf, n, coalesce_ms > 0)
                            {
                                self.pending_tail.extend_from_slice(&buf[split_at..]);
                                self.tail_deadline = Some(Box::pin(tokio::time::sleep(
                                    Duration::from_millis(coalesce_ms),
                                )));
                                &buf[..split_at]
                            } else {
                                self.tail_deadline = None;
                                buf
                            };

                            if self.dispatch_upstream_bytes(to_dispatch).await {
                                break "preauth_client_disconnect".to_string();
                            }
                        }
                        Err(err) => {
                            warn!(session = %self.id, error = %err, "upstream TCP read error; closing session");
                            break format!("upstream_read_error: {err}");
                        }
                    }
                }

                // Client -> Upstream (immediate flush for zero-latency quit)
                res = read_optional_client(&mut self.client, &mut cli_buf) => {
                    match res {
                        Ok(0) => {
                            debug!(session = %self.id, "client disconnected (EOF)");
                            if self.on_client_disconnected().await {
                                break "preauth_client_disconnect".to_string();
                            }
                        }
                        Ok(n) => {
                            if let Some(client) = self.client.as_ref() {
                                set_tcp_quickack_best_effort(client.read.as_ref());
                            }
                            let filtered_buf;
                            let chunk: &[u8] = if let Some(blocker) = self.mccp_blocker.as_mut() {
                                filtered_buf = blocker.filter_client(&cli_buf[..n]);
                                &filtered_buf
                            } else {
                                &cli_buf[..n]
                            };

                            if chunk.is_empty() {
                                continue;
                            }

                            if let Err(err) = write_and_flush(&mut upstream_write, chunk).await {
                                warn!(session = %self.id, error = %err, "upstream TCP write error; closing session");
                                break format!("upstream_write_error: {err}");
                            }
                            self.tx_bytes = self.tx_bytes.saturating_add(chunk.len() as u64);
                            self.evaluate_ready_heuristic();

                            if self.tap_tx.receiver_count() > 0 {
                                let _ = self.tap_tx.send(TapEvent::Data {
                                    dir: TapDirection::Tx,
                                    bytes: Arc::from(chunk),
                                });
                            }
                        }
                        Err(err) => {
                            debug!(session = %self.id, error = %err, "client read error; detaching");
                            if self.on_client_disconnected().await {
                                break "preauth_client_disconnect".to_string();
                            }
                        }
                    }
                }
            }
        };

        // Record lifecycle close-reason telemetry before teardown.
        if close_reason == "upstream_eof" {
            self.registry.metrics().record_upstream_eof();
        } else if close_reason.starts_with("upstream_read_error")
            || close_reason.starts_with("upstream_write_error")
        {
            self.registry.metrics().record_upstream_error();
        } else if close_reason == "detach_ttl_expired" {
            self.registry.metrics().record_detach_ttl_expired();
        } else if close_reason == "preauth_client_disconnect" {
            self.registry.metrics().record_preauth_disconnect();
        }

        // Flush any held MSS tail fragment before shutting down client and emitting `Closed`.
        self.flush_pending_tail_on_shutdown().await;

        // Teardown: remove from registry, shut down upstream, release lease, shut down client, notify taps.
        self.state = SessionState::Closed;
        self.registry
            .remove_if_generation(&self.id, self.generation);
        let _ = upstream_write.shutdown().await;
        drop(upstream_read);
        self.lease = None;
        self.tracker = None;
        self.remote_hop_rtt_ms = None;
        if let Some(client) = self.client.take() {
            client.shutdown().await;
        }
        let _ = self.tap_tx.send(TapEvent::Closed {
            reason: close_reason,
        });
    }

    /// Dispatches upstream bytes to metrics, ring buffer, ready matcher, tap observers, and any
    /// attached client in a single `write_all` + `flush`. Returns `true` if a PreAuth client write
    /// failure should close the session immediately.
    async fn dispatch_upstream_bytes(&mut self, bytes: &[u8]) -> bool {
        if bytes.is_empty() {
            return false;
        }

        self.rx_bytes = self.rx_bytes.saturating_add(bytes.len() as u64);
        self.ring.push(bytes);

        if !self.ready && self.ready_matcher.feed_and_check(bytes) {
            self.ready = true;
            self.ready_deadline = None;
            info!(session = %self.id, "session marked ready via ready_patterns");
        }

        if self.tap_tx.receiver_count() > 0 {
            let _ = self.tap_tx.send(TapEvent::Data {
                dir: TapDirection::Rx,
                bytes: Arc::from(bytes),
            });
        }

        if let Some(client) = self.client.as_mut() {
            if let Err(err) = write_and_flush_timeout(&mut client.write, bytes).await {
                debug!(session = %self.id, error = %err, "client write failed; detaching");
                if self.on_client_disconnected().await {
                    return true;
                }
            }
        }
        false
    }

    /// Flushes any held MSS tail fragment during normal operation (e.g. timer expiry).
    async fn flush_pending_tail(&mut self) -> bool {
        self.tail_deadline = None;
        let tail = std::mem::take(&mut self.pending_tail);
        self.dispatch_upstream_bytes(&tail).await
    }

    /// Best-effort flush of any held MSS tail fragment on EOF, read error, or session close.
    async fn flush_pending_tail_on_shutdown(&mut self) {
        self.tail_deadline = None;
        let tail = std::mem::take(&mut self.pending_tail);
        if tail.is_empty() {
            return;
        }

        self.rx_bytes = self.rx_bytes.saturating_add(tail.len() as u64);
        self.ring.push(&tail);

        if !self.ready && self.ready_matcher.feed_and_check(&tail) {
            self.ready = true;
            self.ready_deadline = None;
            info!(session = %self.id, "session marked ready via ready_patterns");
        }

        if self.tap_tx.receiver_count() > 0 {
            let _ = self.tap_tx.send(TapEvent::Data {
                dir: TapDirection::Rx,
                bytes: Arc::from(tail.as_slice()),
            });
        }

        if let Some(client) = self.client.as_mut() {
            let _ = write_and_flush_timeout(&mut client.write, &tail).await;
        }
    }

    /// Handles client disconnect. Returns `true` if the session MUST close immediately (`PreAuth`).
    async fn on_client_disconnected(&mut self) -> bool {
        if let Some(client) = self.client.take() {
            client.shutdown().await;
        }
        if let Some(blocker) = self.mccp_blocker.as_mut() {
            blocker.reset_client();
        }
        self.evaluate_ready_heuristic();
        if !self.ready {
            info!(
                session = %self.id,
                "client disconnected while PreAuth; closing upstream immediately"
            );
            return true;
        }
        self.enter_detached();
        false
    }

    fn enter_detached(&mut self) {
        self.state = SessionState::Detached;
        self.detach_count = self.detach_count.saturating_add(1);
        self.detached_at = Some(Instant::now());
        self.detach_deadline = Some(Box::pin(tokio::time::sleep(self.detach_ttl)));
        info!(
            session = %self.id,
            ttl_s = self.detach_ttl.as_secs(),
            "session transitioned to Detached"
        );
    }
}

fn unix_epoch_secs() -> u64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap_or_default()
        .as_secs()
}

/// Returns `Some(split_at)` (the byte index immediately after the last `\n`) when `buf`
/// originated from a saturated upstream TCP read (`raw_len >= 1024`) that ended mid-line
/// without `\n` or Telnet `IAC GA`/`IAC EOR` and has a short trailing fragment (`1..=512` bytes)
/// that should be held briefly to coalesce MSS-split lines.
fn mss_split_index(buf: &[u8], raw_len: usize, enabled: bool) -> Option<usize> {
    if !enabled || raw_len < MSS_COALESCE_MIN_READ_BYTES || buf.is_empty() {
        return None;
    }
    if buf.ends_with(b"\n") || buf.ends_with(&[IAC, GA]) || buf.ends_with(&[IAC, EOR]) {
        return None;
    }
    let last_nl = buf.iter().rposition(|&b| b == b'\n')?;
    let split_at = last_nl + 1;
    let tail_len = buf.len() - split_at;
    if tail_len > 0 && tail_len <= MSS_COALESCE_MAX_TAIL_BYTES {
        Some(split_at)
    } else {
        None
    }
}

async fn wait_optional_sleep(slot: &mut Option<Pin<Box<Sleep>>>) {
    if let Some(sleep) = slot.as_mut() {
        sleep.as_mut().await;
    } else {
        std::future::pending::<()>().await;
    }
}

async fn wait_optional_interval(slot: &mut Option<Interval>) {
    if let Some(interval) = slot.as_mut() {
        interval.tick().await;
    } else {
        std::future::pending::<()>().await;
    }
}

async fn read_optional_client(
    slot: &mut Option<ClientConn>,
    buf: &mut [u8],
) -> std::io::Result<usize> {
    if let Some(client) = slot.as_mut() {
        client.read.read(buf).await
    } else {
        std::future::pending::<std::io::Result<usize>>().await
    }
}

async fn write_and_flush<W: AsyncWriteExt + Unpin>(
    writer: &mut W,
    data: &[u8],
) -> std::io::Result<()> {
    writer.write_all(data).await?;
    writer.flush().await
}

async fn write_and_flush_timeout<W: AsyncWriteExt + Unpin>(
    writer: &mut W,
    data: &[u8],
) -> std::io::Result<()> {
    match tokio::time::timeout(CLIENT_WRITE_TIMEOUT, write_and_flush(writer, data)).await {
        Ok(res) => res,
        Err(_) => Err(std::io::Error::new(
            std::io::ErrorKind::TimedOut,
            "client write timed out",
        )),
    }
}

/// Sends a single `@BROKER ERR <CODE> <reason>\r\n` response line and shuts down the socket.
pub async fn send_broker_err(stream: &mut TcpStream, code: &str, reason: &str) {
    let clean_reason: String = reason
        .chars()
        .map(|c| {
            if c.is_ascii() && !c.is_ascii_control() {
                c
            } else {
                ' '
            }
        })
        .take(240)
        .collect();
    let line = format!("@BROKER ERR {code} {clean_reason}\r\n");
    let _ = write_and_flush_timeout(stream, line.as_bytes()).await;
    let _ = stream.shutdown().await;
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mss_split_index_handles_saturated_and_short_reads() {
        // Short prompt (< 1024 bytes) without newline: never held.
        let prompt = b"Please input encoding: ";
        assert_eq!(mss_split_index(prompt, prompt.len(), true), None);

        // Saturated read ending with `\r\n` + short tail: splits right after `\n`.
        let mut seg = vec![b'A'; 1436];
        seg.extend_from_slice(b"\r\nSPLIT_HEAD");
        assert_eq!(seg.len(), 1448);
        assert_eq!(mss_split_index(&seg, seg.len(), true), Some(1438));

        // Disabled coalescer never splits.
        assert_eq!(mss_split_index(&seg, seg.len(), false), None);

        // Saturated read ending with `\n`: never held.
        let mut nl_end = vec![b'B'; 1446];
        nl_end.extend_from_slice(b"\r\n");
        assert_eq!(mss_split_index(&nl_end, nl_end.len(), true), None);

        // Saturated read ending with Telnet IAC GA or IAC EOR: never held.
        let mut ga_end = vec![b'C'; 1440];
        ga_end.extend_from_slice(b"\r\n> ");
        ga_end.extend_from_slice(&[IAC, GA]);
        assert_eq!(mss_split_index(&ga_end, ga_end.len(), true), None);

        let mut eor_end = vec![b'D'; 1440];
        eor_end.extend_from_slice(b"\r\n> ");
        eor_end.extend_from_slice(&[IAC, EOR]);
        assert_eq!(mss_split_index(&eor_end, eor_end.len(), true), None);

        // Saturated read with no `\n` at all: never held.
        let no_nl = vec![b'E'; 1448];
        assert_eq!(mss_split_index(&no_nl, no_nl.len(), true), None);

        // Tail length boundary: 512 bytes splits, 513 bytes does not.
        let mut max_tail = vec![b'F'; 935];
        max_tail.push(b'\n');
        max_tail.extend_from_slice(&vec![b'T'; 512]);
        assert_eq!(max_tail.len(), 1448);
        assert_eq!(mss_split_index(&max_tail, max_tail.len(), true), Some(936));

        let mut over_tail = vec![b'F'; 934];
        over_tail.push(b'\n');
        over_tail.extend_from_slice(&vec![b'T'; 513]);
        assert_eq!(over_tail.len(), 1448);
        assert_eq!(mss_split_index(&over_tail, over_tail.len(), true), None);
    }
}
