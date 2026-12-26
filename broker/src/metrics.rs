//! Lock-free daemon telemetry counters and best-effort OS process FD/RSS stats.

use std::sync::atomic::{AtomicU64, Ordering};

use serde::Serialize;

/// Cumulative rejection counters exposed inside `{"cmd":"ping"}`.
#[derive(Debug, Clone, Copy, Serialize, PartialEq, Eq)]
pub struct RejectionsSnapshot {
    pub pool_exhausted: u64,
    pub session_limit: u64,
    pub target_mismatch: u64,
    pub bad_request: u64,
}

/// Cumulative daemon telemetry counters exposed inside `{"cmd":"ping"}`.
#[derive(Debug, Clone, Copy, Serialize, PartialEq, Eq)]
pub struct MetricsSnapshot {
    pub dials_ok: u64,
    pub dials_failed: u64,
    pub upstream_eofs: u64,
    pub upstream_errors: u64,
    pub detach_ttl_expired: u64,
    pub preauth_disconnects: u64,
    pub rejections: RejectionsSnapshot,
    pub cb_trips: u64,
    pub tap_lag_drops: u64,
    pub tap_lag_events: u64,
    pub reloads_ok: u64,
    pub reload_failures: u64,
}

/// Best-effort process resource usage snapshot (`open_fds` and `rss_bytes` on Linux).
#[derive(Debug, Clone, Copy, Serialize, PartialEq, Eq)]
pub struct ProcessStats {
    pub open_fds: Option<u64>,
    pub rss_bytes: Option<u64>,
}

impl ProcessStats {
    /// Collects open file descriptor count and resident set size (bytes) from `/proc/self` on Linux.
    /// Returns `None` fields gracefully on non-Linux platforms or unreadable procfs.
    #[cfg(target_os = "linux")]
    pub fn collect() -> Self {
        let open_fds = std::fs::read_dir("/proc/self/fd").ok().map(|rd| {
            let count = rd.count() as u64;
            // Subtract the directory stream FD opened by `read_dir` itself.
            count.saturating_sub(1)
        });
        let rss_bytes = std::fs::read_to_string("/proc/self/status")
            .ok()
            .and_then(|s| parse_proc_status_vmrss_bytes(&s));
        Self {
            open_fds,
            rss_bytes,
        }
    }

    #[cfg(not(target_os = "linux"))]
    pub fn collect() -> Self {
        Self {
            open_fds: None,
            rss_bytes: None,
        }
    }
}

/// Parses Linux `/proc/self/status` `VmRSS:` line (kB) into bytes.
pub fn parse_proc_status_vmrss_bytes(status: &str) -> Option<u64> {
    for line in status.lines() {
        let Some(rest) = line.strip_prefix("VmRSS:") else {
            continue;
        };
        let mut parts = rest.split_ascii_whitespace();
        let val_str = parts.next()?;
        let val: u64 = val_str.parse().ok()?;
        let unit = parts.next().unwrap_or("kB");
        return match unit.to_ascii_lowercase().as_str() {
            "kb" | "kib" => val.checked_mul(1024),
            "mb" | "mib" => val.checked_mul(1024 * 1024),
            "b" => Some(val),
            _ => None,
        };
    }
    None
}

/// Thread-safe monotonic counters owned by `BrokerRegistry`.
#[derive(Debug, Default)]
pub struct BrokerMetrics {
    dials_ok: AtomicU64,
    dials_failed: AtomicU64,
    upstream_eofs: AtomicU64,
    upstream_errors: AtomicU64,
    detach_ttl_expired: AtomicU64,
    preauth_disconnects: AtomicU64,
    rejections_pool_exhausted: AtomicU64,
    rejections_session_limit: AtomicU64,
    rejections_target_mismatch: AtomicU64,
    rejections_bad_request: AtomicU64,
    cb_trips: AtomicU64,
    tap_lag_drops: AtomicU64,
    tap_lag_events: AtomicU64,
}

impl BrokerMetrics {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn record_dial_ok(&self) {
        self.dials_ok.fetch_add(1, Ordering::Relaxed);
    }

    pub fn record_dial_failed(&self) {
        self.dials_failed.fetch_add(1, Ordering::Relaxed);
    }

    pub fn record_upstream_eof(&self) {
        self.upstream_eofs.fetch_add(1, Ordering::Relaxed);
    }

    pub fn record_upstream_error(&self) {
        self.upstream_errors.fetch_add(1, Ordering::Relaxed);
    }

    pub fn record_detach_ttl_expired(&self) {
        self.detach_ttl_expired.fetch_add(1, Ordering::Relaxed);
    }

    pub fn record_preauth_disconnect(&self) {
        self.preauth_disconnects.fetch_add(1, Ordering::Relaxed);
    }

    pub fn record_pool_exhausted(&self) {
        self.rejections_pool_exhausted
            .fetch_add(1, Ordering::Relaxed);
    }

    pub fn record_session_limit(&self) {
        self.rejections_session_limit
            .fetch_add(1, Ordering::Relaxed);
    }

    pub fn record_target_mismatch(&self) {
        self.rejections_target_mismatch
            .fetch_add(1, Ordering::Relaxed);
    }

    pub fn record_bad_request(&self) {
        self.rejections_bad_request.fetch_add(1, Ordering::Relaxed);
    }

    pub fn record_cb_trip(&self) {
        self.cb_trips.fetch_add(1, Ordering::Relaxed);
    }

    pub fn record_tap_lag(&self, dropped: u64) {
        self.tap_lag_events.fetch_add(1, Ordering::Relaxed);
        self.tap_lag_drops.fetch_add(dropped, Ordering::Relaxed);
    }

    pub fn snapshot(&self, reloads_ok: u64, reload_failures: u64) -> MetricsSnapshot {
        MetricsSnapshot {
            dials_ok: self.dials_ok.load(Ordering::Relaxed),
            dials_failed: self.dials_failed.load(Ordering::Relaxed),
            upstream_eofs: self.upstream_eofs.load(Ordering::Relaxed),
            upstream_errors: self.upstream_errors.load(Ordering::Relaxed),
            detach_ttl_expired: self.detach_ttl_expired.load(Ordering::Relaxed),
            preauth_disconnects: self.preauth_disconnects.load(Ordering::Relaxed),
            rejections: RejectionsSnapshot {
                pool_exhausted: self.rejections_pool_exhausted.load(Ordering::Relaxed),
                session_limit: self.rejections_session_limit.load(Ordering::Relaxed),
                target_mismatch: self.rejections_target_mismatch.load(Ordering::Relaxed),
                bad_request: self.rejections_bad_request.load(Ordering::Relaxed),
            },
            cb_trips: self.cb_trips.load(Ordering::Relaxed),
            tap_lag_drops: self.tap_lag_drops.load(Ordering::Relaxed),
            tap_lag_events: self.tap_lag_events.load(Ordering::Relaxed),
            reloads_ok,
            reload_failures,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn parses_linux_proc_status_vmrss() {
        let sample = "\
Name:\tmud-broker
State:\tS (sleeping)
VmPeak:\t   65536 kB
VmRSS:\t   16384 kB
Threads:\t6
";
        assert_eq!(parse_proc_status_vmrss_bytes(sample), Some(16_777_216));
        assert_eq!(parse_proc_status_vmrss_bytes("VmRSS: 0 kB\n"), Some(0));
        assert_eq!(parse_proc_status_vmrss_bytes("Name:\tfoo\n"), None);
        assert_eq!(
            parse_proc_status_vmrss_bytes("VmRSS:\tnotanumber kB\n"),
            None
        );
        assert_eq!(parse_proc_status_vmrss_bytes("VmRSS:\t128 B\n"), Some(128));
    }

    #[test]
    fn broker_metrics_records_and_snapshots_counters() {
        let m = BrokerMetrics::new();
        m.record_dial_ok();
        m.record_dial_ok();
        m.record_dial_failed();
        m.record_upstream_eof();
        m.record_upstream_error();
        m.record_detach_ttl_expired();
        m.record_preauth_disconnect();
        m.record_pool_exhausted();
        m.record_session_limit();
        m.record_target_mismatch();
        m.record_bad_request();
        m.record_cb_trip();
        m.record_tap_lag(7);
        m.record_tap_lag(3);

        let snap = m.snapshot(4, 2);
        assert_eq!(snap.dials_ok, 2);
        assert_eq!(snap.dials_failed, 1);
        assert_eq!(snap.upstream_eofs, 1);
        assert_eq!(snap.upstream_errors, 1);
        assert_eq!(snap.detach_ttl_expired, 1);
        assert_eq!(snap.preauth_disconnects, 1);
        assert_eq!(
            snap.rejections,
            RejectionsSnapshot {
                pool_exhausted: 1,
                session_limit: 1,
                target_mismatch: 1,
                bad_request: 1,
            }
        );
        assert_eq!(snap.cb_trips, 1);
        assert_eq!(snap.tap_lag_drops, 10);
        assert_eq!(snap.tap_lag_events, 2);
        assert_eq!(snap.reloads_ok, 4);
        assert_eq!(snap.reload_failures, 2);
    }
}
