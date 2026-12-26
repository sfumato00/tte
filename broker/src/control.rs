//! Unix Domain Socket (`0600`) NDJSON control, inspection, command injection, and
//! non-blocking `tap` streaming API.

use std::io;
use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::Duration;

use base64::Engine as _;
use encoding_rs::Decoder;
use serde::{Deserialize, Serialize};
use serde_json::json;
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::{UnixListener, UnixStream};
use tokio::sync::{broadcast, watch};
use tracing::{debug, info, warn};

use crate::config::TextEncoding;
use crate::metrics::ProcessStats;
use crate::session::{BrokerRegistry, TapDirection, TapEvent};
use crate::telnet::TelnetStripper;

const MAX_CTRL_REQUEST_BYTES: usize = 64 * 1024;
const CTRL_READ_TIMEOUT: Duration = Duration::from_secs(5);
const BROKER_VERSION: &str = env!("CARGO_PKG_VERSION");

/// Binds a Unix domain socket with `0600` permissions, creating parent directories and
/// removing a stale socket file if no live process is listening on it.
pub fn bind_control_socket(path: &Path) -> io::Result<UnixListener> {
    if let Some(parent) = path.parent() {
        if !parent.as_os_str().is_empty() {
            std::fs::create_dir_all(parent)?;
        }
    }

    if std::fs::symlink_metadata(path).is_ok() {
        match std::os::unix::net::UnixStream::connect(path) {
            Ok(_) => {
                return Err(io::Error::new(
                    io::ErrorKind::AddrInUse,
                    format!(
                        "control socket {} is already in use by another process",
                        path.display()
                    ),
                ));
            }
            Err(_) => {
                std::fs::remove_file(path)?;
            }
        }
    }

    let listener = UnixListener::bind(path)?;
    std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600))?;
    Ok(listener)
}

/// Runs the Unix socket control accept loop until `shutdown` signals `true`.
pub async fn serve_control_listener(
    listener: UnixListener,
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
                    Ok((stream, _addr)) => {
                        let reg = Arc::clone(&registry);
                        tokio::spawn(async move {
                            handle_control_conn(stream, reg).await;
                        });
                    }
                    Err(err) => {
                        warn!(error = %err, "control socket accept error");
                    }
                }
            }
        }
    }
}

#[derive(Debug, Deserialize)]
#[serde(tag = "cmd", rename_all = "snake_case")]
enum ControlRequest {
    Ping,
    List,
    Pools,
    Reload,
    Status {
        id: String,
    },
    Close {
        id: String,
        #[serde(default)]
        reason: Option<String>,
    },
    MarkReady {
        id: String,
    },
    Send {
        id: String,
        #[serde(default)]
        data: Option<String>,
        #[serde(default)]
        data_b64: Option<String>,
        #[serde(default)]
        encoding: Option<String>,
        #[serde(default)]
        newline: Option<bool>,
    },
    Tap {
        id: String,
        #[serde(default)]
        encoding: Option<String>,
        #[serde(default)]
        replay: usize,
    },
}

async fn handle_control_conn(stream: UnixStream, registry: Arc<BrokerRegistry>) {
    let (read_half, mut write_half) = stream.into_split();
    let mut reader = BufReader::new(read_half.take(MAX_CTRL_REQUEST_BYTES as u64 + 1));
    let mut line = String::new();

    match tokio::time::timeout(CTRL_READ_TIMEOUT, reader.read_line(&mut line)).await {
        Ok(Ok(0)) => return,
        Ok(Ok(n)) if n > MAX_CTRL_REQUEST_BYTES => {
            let _ = write_json_line(
                &mut write_half,
                &json!({"ok": false, "error": "request line too large"}),
            )
            .await;
            return;
        }
        Ok(Ok(_)) => {}
        Ok(Err(err)) => {
            debug!(error = %err, "control read error");
            return;
        }
        Err(_) => {
            let _ = write_json_line(
                &mut write_half,
                &json!({"ok": false, "error": "request read timed out"}),
            )
            .await;
            return;
        }
    }

    let req: ControlRequest = match serde_json::from_str(line.trim()) {
        Ok(r) => r,
        Err(err) => {
            let _ = write_json_line(
                &mut write_half,
                &json!({"ok": false, "error": format!("invalid request json: {err}")}),
            )
            .await;
            return;
        }
    };

    match req {
        ControlRequest::Ping => {
            let metrics = registry.metrics_snapshot();
            let process = ProcessStats::collect();
            let resp = json!({
                "ok": true,
                "version": BROKER_VERSION,
                "sessions": registry.session_count(),
                "max_sessions": registry.config().max_sessions,
                "uptime_s": registry.uptime_secs(),
                "metrics": metrics,
                "process": process,
            });
            let _ = write_json_line(&mut write_half, &resp).await;
        }

        ControlRequest::List => {
            let sessions = registry.list_sessions().await;
            let _ =
                write_json_line(&mut write_half, &json!({"ok": true, "sessions": sessions})).await;
        }

        ControlRequest::Pools => {
            let snap = registry.pools_snapshot();
            let _ = write_json_line(&mut write_half, &snap).await;
        }

        ControlRequest::Reload => match registry.reload_pools().await {
            Ok(summary) => {
                info!(
                    event = "ctl_reload",
                    generation = summary.generation,
                    pools = summary.pools,
                    routes = summary.routes,
                    "reloaded pools and routes via control API"
                );
                let _ = write_json_line(
                    &mut write_half,
                    &json!({
                        "ok": true,
                        "generation": summary.generation,
                        "pools": summary.pools,
                        "routes": summary.routes,
                    }),
                )
                .await;
            }
            Err(err) => {
                warn!(
                    event = "ctl_reload_failed",
                    error = %err,
                    "control API reload failed; keeping existing pools and routes"
                );
                let _ = write_json_line(
                    &mut write_half,
                    &json!({"ok": false, "error": err.to_string()}),
                )
                .await;
            }
        },

        ControlRequest::Status { id } => match registry.status(&id).await {
            Some(session) => {
                let _ = write_json_line(&mut write_half, &json!({"ok": true, "session": session}))
                    .await;
            }
            None => {
                let _ =
                    write_json_line(&mut write_half, &json!({"ok": false, "error": "not_found"}))
                        .await;
            }
        },

        ControlRequest::Close { id, reason } => {
            let why = reason
                .filter(|r| !r.trim().is_empty())
                .unwrap_or_else(|| "control_close".to_string());
            let closed = registry.close(&id, why).await;
            let _ = write_json_line(&mut write_half, &json!({"ok": true, "closed": closed})).await;
        }

        ControlRequest::MarkReady { id } => {
            if registry.mark_ready(&id).await {
                let _ = write_json_line(&mut write_half, &json!({"ok": true})).await;
            } else {
                let _ =
                    write_json_line(&mut write_half, &json!({"ok": false, "error": "not_found"}))
                        .await;
            }
        }

        ControlRequest::Send {
            id,
            data,
            data_b64,
            encoding,
            newline,
        } => {
            let payload = match build_send_payload(
                data,
                data_b64,
                encoding.as_deref(),
                newline,
                registry.config().display_encoding_enum(),
            ) {
                Ok(bytes) => bytes,
                Err(msg) => {
                    warn!(
                        event = "ctl_send_rejected",
                        session = %id,
                        error = %msg,
                        "control API send request rejected"
                    );
                    let _ =
                        write_json_line(&mut write_half, &json!({"ok": false, "error": msg})).await;
                    return;
                }
            };

            match registry.send_bytes(&id, payload).await {
                Ok(bytes) => {
                    let _ = write_json_line(&mut write_half, &json!({"ok": true, "bytes": bytes}))
                        .await;
                }
                Err(err) => {
                    warn!(
                        event = "ctl_send_rejected",
                        session = %id,
                        error = %err,
                        "control API send failed"
                    );
                    let _ =
                        write_json_line(&mut write_half, &json!({"ok": false, "error": err})).await;
                }
            }
        }

        ControlRequest::Tap {
            id,
            encoding,
            replay,
        } => {
            let enc = match encoding {
                Some(name) => match TextEncoding::parse(&name) {
                    Ok(e) => e,
                    Err(msg) => {
                        let _ =
                            write_json_line(&mut write_half, &json!({"ok": false, "error": msg}))
                                .await;
                        return;
                    }
                },
                None => registry.config().display_encoding_enum(),
            };

            let Some(mut sub) = registry.subscribe_tap(&id, replay).await else {
                let _ =
                    write_json_line(&mut write_half, &json!({"ok": false, "error": "not_found"}))
                        .await;
                return;
            };

            info!(
                event = "ctl_tap_open",
                session = %id,
                encoding = %enc.as_str(),
                replay_requested = replay,
                replay_bytes = sub.replay.len(),
                "control API tap attached"
            );

            if write_json_line(
                &mut write_half,
                &json!({"type": "attached", "session": sub.info}),
            )
            .await
            .is_err()
            {
                info!(
                    event = "ctl_tap_close",
                    session = %id,
                    reason = "client_disconnected",
                    "control API tap closed"
                );
                return;
            }

            let mut decoders = TapDecoders::new(enc);

            if !sub.replay.is_empty()
                && emit_tap_data(
                    &mut write_half,
                    enc,
                    &mut decoders,
                    TapDirection::Rx,
                    &sub.replay,
                )
                .await
                .is_err()
            {
                info!(
                    event = "ctl_tap_close",
                    session = %id,
                    reason = "client_disconnected",
                    "control API tap closed"
                );
                return;
            }

            let exit_reason: String = loop {
                match sub.rx.recv().await {
                    Ok(TapEvent::Data { dir, bytes }) => {
                        if emit_tap_data(&mut write_half, enc, &mut decoders, dir, &bytes)
                            .await
                            .is_err()
                        {
                            break "client_disconnected".to_string();
                        }
                    }
                    Ok(TapEvent::Closed { reason }) => {
                        let _ = write_json_line(
                            &mut write_half,
                            &json!({"type": "closed", "reason": reason}),
                        )
                        .await;
                        break reason;
                    }
                    Err(broadcast::error::RecvError::Lagged(dropped)) => {
                        sub.tap_lag_drops.fetch_add(dropped, Ordering::Relaxed);
                        registry.metrics().record_tap_lag(dropped);
                        warn!(
                            event = "ctl_tap_lagged",
                            session = %id,
                            dropped = dropped,
                            "control API tap subscriber lagged and dropped events"
                        );
                        decoders = TapDecoders::new(enc);
                        if write_json_line(
                            &mut write_half,
                            &json!({"type": "lagged", "dropped": dropped}),
                        )
                        .await
                        .is_err()
                        {
                            break "client_disconnected".to_string();
                        }
                    }
                    Err(broadcast::error::RecvError::Closed) => {
                        let _ = write_json_line(
                            &mut write_half,
                            &json!({"type": "closed", "reason": "session_closed"}),
                        )
                        .await;
                        break "session_closed".to_string();
                    }
                }
            };
            info!(
                event = "ctl_tap_close",
                session = %id,
                reason = %exit_reason,
                "control API tap closed"
            );
        }
    }
}

struct TapStreamDecoder {
    stripper: TelnetStripper,
    decoder: Decoder,
}

impl TapStreamDecoder {
    fn new(decoder: Decoder) -> Self {
        Self {
            stripper: TelnetStripper::new(),
            decoder,
        }
    }

    fn decode(&mut self, bytes: &[u8]) -> String {
        let clean = self.stripper.strip(bytes);
        if clean.is_empty() {
            return String::new();
        }
        let cap = self
            .decoder
            .max_utf8_buffer_length(clean.len())
            .unwrap_or(clean.len() * 4);
        let mut out = String::with_capacity(cap);
        let (_, _, _) = self.decoder.decode_to_string(&clean, &mut out, false);
        out
    }
}

struct TapDecoders {
    rx: Option<TapStreamDecoder>,
    tx: Option<TapStreamDecoder>,
}

impl TapDecoders {
    fn new(enc: TextEncoding) -> Self {
        let mk = || match enc {
            TextEncoding::Gb18030 => {
                Some(TapStreamDecoder::new(encoding_rs::GB18030.new_decoder()))
            }
            TextEncoding::Utf8 => Some(TapStreamDecoder::new(encoding_rs::UTF_8.new_decoder())),
            TextEncoding::Raw => None,
        };
        Self { rx: mk(), tx: mk() }
    }

    fn decode(&mut self, dir: TapDirection, bytes: &[u8]) -> String {
        let decoder = match dir {
            TapDirection::Rx => self.rx.as_mut(),
            TapDirection::Tx => self.tx.as_mut(),
        };
        let Some(dec) = decoder else {
            return String::new();
        };
        dec.decode(bytes)
    }
}

async fn emit_tap_data<W: AsyncWriteExt + Unpin>(
    writer: &mut W,
    enc: TextEncoding,
    decoders: &mut TapDecoders,
    dir: TapDirection,
    bytes: &[u8],
) -> io::Result<()> {
    match enc {
        TextEncoding::Raw => {
            let b64 = base64::engine::general_purpose::STANDARD.encode(bytes);
            write_json_line(writer, &json!({"type": "data", "dir": dir, "b64": b64})).await
        }
        TextEncoding::Gb18030 | TextEncoding::Utf8 => {
            let text = decoders.decode(dir, bytes);
            if text.is_empty() {
                return Ok(());
            }
            write_json_line(writer, &json!({"type": "data", "dir": dir, "text": text})).await
        }
    }
}

fn build_send_payload(
    data: Option<String>,
    data_b64: Option<String>,
    encoding: Option<&str>,
    newline: Option<bool>,
    default_enc: TextEncoding,
) -> Result<Vec<u8>, String> {
    match (data, data_b64) {
        (Some(_), Some(_)) | (None, None) => {
            Err("provide exactly one of `data` or `data_b64`".to_string())
        }
        (None, Some(b64)) => {
            let mut bytes = base64::engine::general_purpose::STANDARD
                .decode(b64.trim())
                .map_err(|e| format!("invalid base64 in `data_b64`: {e}"))?;
            if newline.unwrap_or(false) && !bytes.ends_with(b"\n") {
                bytes.extend_from_slice(b"\r\n");
            }
            Ok(bytes)
        }
        (Some(mut text), None) => {
            let enc = match encoding {
                Some(name) => TextEncoding::parse(name)?,
                None => default_enc,
            };
            if newline.unwrap_or(true) && !text.ends_with('\n') {
                text.push_str("\r\n");
            }
            let bytes = match enc {
                TextEncoding::Gb18030 => encoding_rs::GB18030.encode(&text).0.into_owned(),
                TextEncoding::Utf8 | TextEncoding::Raw => text.into_bytes(),
            };
            Ok(bytes)
        }
    }
}

async fn write_json_line<W: AsyncWriteExt + Unpin, T: Serialize>(
    writer: &mut W,
    value: &T,
) -> io::Result<()> {
    let mut line = serde_json::to_vec(value)
        .map_err(|e| io::Error::new(io::ErrorKind::InvalidData, e.to_string()))?;
    line.push(b'\n');
    writer.write_all(&line).await?;
    writer.flush().await
}

/// Sends a single NDJSON control request to the broker Unix socket and parses one JSON reply.
pub async fn send_control_request(
    sock_path: &Path,
    request: &serde_json::Value,
) -> io::Result<serde_json::Value> {
    let mut stream = UnixStream::connect(sock_path).await?;
    write_json_line(&mut stream, request).await?;

    let mut reader = BufReader::new(stream);
    let mut resp_line = String::new();
    let n = reader.read_line(&mut resp_line).await?;
    if n == 0 {
        return Err(io::Error::new(
            io::ErrorKind::UnexpectedEof,
            "broker closed control connection without reply",
        ));
    }
    serde_json::from_str(resp_line.trim()).map_err(|e| {
        io::Error::new(
            io::ErrorKind::InvalidData,
            format!("invalid reply json: {e}"),
        )
    })
}

/// Opens a streaming `tap` subscription over the Unix control socket and returns a buffered line reader.
pub async fn open_tap_stream(
    sock_path: &Path,
    id: &str,
    encoding: Option<&str>,
    replay: usize,
) -> io::Result<BufReader<UnixStream>> {
    let mut stream = UnixStream::connect(sock_path).await?;
    let mut req = json!({
        "cmd": "tap",
        "id": id,
        "replay": replay,
    });
    if let Some(enc) = encoding {
        req["encoding"] = json!(enc);
    }
    write_json_line(&mut stream, &req).await?;
    Ok(BufReader::new(stream))
}
