//! `mud-broker` CLI entrypoint providing `serve` (daemon) and `ctl` (Unix socket client).

use std::io::{self, Write};
use std::path::{Path, PathBuf};
use std::process::ExitCode;

use clap::{Args, Parser, Subcommand};
use serde_json::json;
use tokio::io::AsyncBufReadExt;
use tracing::{error, info, warn};
use tracing_subscriber::EnvFilter;

use mud_broker::config::{BrokerConfig, DEFAULT_CONTROL_SOCK};
use mud_broker::control::{open_tap_stream, send_control_request};
use mud_broker::RunningBroker;

#[derive(Debug, Parser)]
#[command(
    name = "mud-broker",
    version,
    about = "Persistent asynchronous TCP connection broker for MUD clients"
)]
struct Cli {
    #[command(subcommand)]
    command: Command,
}

#[derive(Debug, Subcommand)]
enum Command {
    /// Run the connection broker daemon
    Serve(ServeArgs),
    /// Send control or tap commands to a running broker over its Unix socket
    Ctl(CtlArgs),
}

#[derive(Debug, Args)]
struct ServeArgs {
    /// Path to TOML configuration file
    #[arg(long)]
    config: Option<PathBuf>,

    /// Override TCP attach listener bind address (e.g. 127.0.0.1:17700)
    #[arg(long)]
    listen: Option<String>,

    /// Override Unix domain socket path for control/tap API
    #[arg(long)]
    control_sock: Option<PathBuf>,

    /// Override default detached session TTL in seconds
    #[arg(long)]
    default_ttl: Option<u64>,

    /// Override per-session ring buffer size in bytes
    #[arg(long)]
    ring_bytes: Option<usize>,

    /// Tracing log level filter (e.g. info, debug, warn)
    #[arg(long)]
    log_level: Option<String>,
}

#[derive(Debug, Args)]
struct CtlArgs {
    /// Path to broker Unix domain socket (defaults to $MUD_BROKER_SOCK or /tmp/mud-broker.sock)
    #[arg(long)]
    sock: Option<PathBuf>,

    #[command(subcommand)]
    action: CtlAction,
}

#[derive(Debug, Subcommand)]
enum CtlAction {
    /// Check daemon health, version, session count, and uptime
    Ping,
    /// List all active sessions
    List,
    /// Inspect configured proxy pools, node health/load, and routes
    Pools,
    /// Atomically hot-reload pools and routes from disk without dropping active sockets
    Reload,
    /// Inspect a single session's status
    Status {
        /// Session identifier
        id: String,
    },
    /// Close an active session immediately (idempotent if missing)
    Close {
        /// Session identifier
        id: String,
        /// Optional close reason recorded for logs and tap consumers
        #[arg(long)]
        reason: Option<String>,
    },
    /// Explicitly mark a session Ready so subsequent client disconnects keep upstream alive
    MarkReady {
        /// Session identifier
        id: String,
    },
    /// Send a command or raw base64 payload directly to a session's upstream TCP socket
    Send {
        /// Session identifier
        id: String,
        /// Text payload (or base64 payload when --b64 is set)
        data: String,
        /// Treat `data` as base64-encoded raw bytes
        #[arg(long)]
        b64: bool,
        /// Text encoding when sending text (`gb18030`, `utf8`, `raw`)
        #[arg(long)]
        encoding: Option<String>,
        /// Do not append trailing CRLF newline
        #[arg(long)]
        no_newline: bool,
    },
    /// Subscribe to a non-blocking read-only stream of session traffic
    Tap {
        /// Session identifier
        id: String,
        /// Output encoding (`gb18030`, `utf8`, `raw`)
        #[arg(long)]
        encoding: Option<String>,
        /// Number of trailing ring-buffer bytes to replay before live stream
        #[arg(long, default_value_t = 0)]
        replay: usize,
        /// Print decoded text chunks directly instead of NDJSON frames
        #[arg(long)]
        text: bool,
    },
}

#[tokio::main]
async fn main() -> ExitCode {
    let cli = Cli::parse();
    match cli.command {
        Command::Serve(args) => run_serve(args).await,
        Command::Ctl(args) => run_ctl(args).await,
    }
}

async fn run_serve(args: ServeArgs) -> ExitCode {
    let env_filter = match &args.log_level {
        Some(lvl) => EnvFilter::new(lvl),
        None => EnvFilter::try_from_default_env().unwrap_or_else(|_| EnvFilter::new("info")),
    };
    tracing_subscriber::fmt()
        .with_env_filter(env_filter)
        .with_target(false)
        .init();

    let mut config = match &args.config {
        Some(path) => match BrokerConfig::from_file(path) {
            Ok(cfg) => cfg,
            Err(err) => {
                error!("{err}");
                return ExitCode::FAILURE;
            }
        },
        None => BrokerConfig::default(),
    };

    if let Some(listen) = args.listen {
        config.listen_addr = listen;
    }
    if let Some(sock) = args.control_sock {
        config.control_sock = sock;
    }
    if let Some(ttl) = args.default_ttl {
        config.default_ttl_secs = ttl;
    }
    if let Some(ring) = args.ring_bytes {
        config.ring_bytes = ring;
    }

    let broker = match RunningBroker::start(config).await {
        Ok(b) => b,
        Err(err) => {
            error!("failed to start mud-broker: {err}");
            return ExitCode::FAILURE;
        }
    };

    wait_for_signals(&broker).await;
    info!("received shutdown signal; draining active sessions");
    broker.shutdown().await;
    info!("mud-broker stopped cleanly");
    ExitCode::SUCCESS
}

async fn wait_for_signals(broker: &RunningBroker) {
    #[cfg(unix)]
    {
        use tokio::signal::unix::{signal, SignalKind};
        let mut sigterm = signal(SignalKind::terminate()).expect("register SIGTERM handler");
        let mut sighup = signal(SignalKind::hangup()).expect("register SIGHUP handler");
        loop {
            tokio::select! {
                _ = tokio::signal::ctrl_c() => break,
                _ = sigterm.recv() => break,
                Some(()) = sighup.recv() => {
                    info!("received SIGHUP; reloading pools and routes");
                    match broker.registry().reload_pools().await {
                        Ok(summary) => {
                            info!(
                                generation = summary.generation,
                                pools = summary.pools,
                                routes = summary.routes,
                                "reloaded pools and routes via SIGHUP"
                            );
                        }
                        Err(err) => {
                            warn!(error = %err, "SIGHUP reload failed; keeping existing pools and routes");
                        }
                    }
                }
            }
        }
    }
    #[cfg(not(unix))]
    {
        let _ = broker;
        let _ = tokio::signal::ctrl_c().await;
    }
}

async fn run_ctl(args: CtlArgs) -> ExitCode {
    let sock = args.sock.unwrap_or_else(|| {
        std::env::var_os("MUD_BROKER_SOCK")
            .map(PathBuf::from)
            .unwrap_or_else(|| PathBuf::from(DEFAULT_CONTROL_SOCK))
    });
    match args.action {
        CtlAction::Tap {
            id,
            encoding,
            replay,
            text,
        } => run_ctl_tap(&sock, &id, encoding.as_deref(), replay, text).await,
        action => {
            let req = match action {
                CtlAction::Ping => json!({"cmd": "ping"}),
                CtlAction::List => json!({"cmd": "list"}),
                CtlAction::Pools => json!({"cmd": "pools"}),
                CtlAction::Reload => json!({"cmd": "reload"}),
                CtlAction::Status { id } => json!({"cmd": "status", "id": id}),
                CtlAction::Close { id, reason } => {
                    let mut v = json!({"cmd": "close", "id": id});
                    if let Some(r) = reason {
                        v["reason"] = json!(r);
                    }
                    v
                }
                CtlAction::MarkReady { id } => json!({"cmd": "mark_ready", "id": id}),
                CtlAction::Send {
                    id,
                    data,
                    b64,
                    encoding,
                    no_newline,
                } => {
                    let mut v = json!({"cmd": "send", "id": id});
                    if b64 {
                        v["data_b64"] = json!(data);
                        v["newline"] = json!(false);
                    } else {
                        v["data"] = json!(data);
                        v["newline"] = json!(!no_newline);
                    }
                    if let Some(enc) = encoding {
                        v["encoding"] = json!(enc);
                    }
                    v
                }
                CtlAction::Tap { .. } => unreachable!(),
            };

            match send_control_request(&sock, &req).await {
                Ok(resp) => match write_stdout_line(&resp.to_string()) {
                    Ok(StdoutWriteStatus::BrokenPipe) => ExitCode::SUCCESS,
                    Ok(StdoutWriteStatus::Written) => {
                        if resp.get("ok").and_then(|v| v.as_bool()) == Some(true) {
                            ExitCode::SUCCESS
                        } else {
                            ExitCode::FAILURE
                        }
                    }
                    Err(err) => {
                        eprintln!("mud-broker ctl stdout error: {err}");
                        ExitCode::FAILURE
                    }
                },
                Err(err) => {
                    eprintln!("mud-broker ctl error: {err}");
                    ExitCode::FAILURE
                }
            }
        }
    }
}

async fn run_ctl_tap(
    sock: &Path,
    id: &str,
    encoding: Option<&str>,
    replay: usize,
    text_only: bool,
) -> ExitCode {
    let mut reader = match open_tap_stream(sock, id, encoding, replay).await {
        Ok(r) => r,
        Err(err) => {
            eprintln!("mud-broker ctl tap error: {err}");
            return ExitCode::FAILURE;
        }
    };

    let mut line = String::new();
    let mut first = true;
    loop {
        line.clear();
        match reader.read_line(&mut line).await {
            Ok(0) => break,
            Ok(_) => {
                let trimmed = line.trim_end_matches(['\r', '\n']);
                if first {
                    first = false;
                    if let Ok(val) = serde_json::from_str::<serde_json::Value>(trimmed) {
                        if val.get("ok").and_then(|v| v.as_bool()) == Some(false) {
                            return match write_stdout_line(trimmed) {
                                Ok(StdoutWriteStatus::BrokenPipe) => ExitCode::SUCCESS,
                                Ok(StdoutWriteStatus::Written) => ExitCode::FAILURE,
                                Err(err) => {
                                    eprintln!("mud-broker ctl tap stdout error: {err}");
                                    ExitCode::FAILURE
                                }
                            };
                        }
                    }
                }
                let write_res = if text_only {
                    if let Ok(val) = serde_json::from_str::<serde_json::Value>(trimmed) {
                        if val.get("type").and_then(|v| v.as_str()) == Some("data") {
                            if let Some(t) = val.get("text").and_then(|v| v.as_str()) {
                                write_stdout_chunk(t)
                            } else {
                                Ok(StdoutWriteStatus::Written)
                            }
                        } else {
                            Ok(StdoutWriteStatus::Written)
                        }
                    } else {
                        Ok(StdoutWriteStatus::Written)
                    }
                } else {
                    write_stdout_line(trimmed)
                };

                match write_res {
                    Ok(StdoutWriteStatus::Written) => {}
                    Ok(StdoutWriteStatus::BrokenPipe) => return ExitCode::SUCCESS,
                    Err(err) => {
                        eprintln!("mud-broker ctl tap stdout error: {err}");
                        return ExitCode::FAILURE;
                    }
                }
            }
            Err(err) => {
                eprintln!("mud-broker ctl tap read error: {err}");
                return ExitCode::FAILURE;
            }
        }
    }
    ExitCode::SUCCESS
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum StdoutWriteStatus {
    Written,
    BrokenPipe,
}

fn write_line_to<W: Write>(writer: &mut W, text: &str) -> io::Result<StdoutWriteStatus> {
    match writeln!(writer, "{text}").and_then(|()| writer.flush()) {
        Ok(()) => Ok(StdoutWriteStatus::Written),
        Err(err) if err.kind() == io::ErrorKind::BrokenPipe => Ok(StdoutWriteStatus::BrokenPipe),
        Err(err) => Err(err),
    }
}

fn write_chunk_to<W: Write>(writer: &mut W, text: &str) -> io::Result<StdoutWriteStatus> {
    match write!(writer, "{text}").and_then(|()| writer.flush()) {
        Ok(()) => Ok(StdoutWriteStatus::Written),
        Err(err) if err.kind() == io::ErrorKind::BrokenPipe => Ok(StdoutWriteStatus::BrokenPipe),
        Err(err) => Err(err),
    }
}

fn write_stdout_line(text: &str) -> io::Result<StdoutWriteStatus> {
    let mut out = io::stdout().lock();
    write_line_to(&mut out, text)
}

fn write_stdout_chunk(text: &str) -> io::Result<StdoutWriteStatus> {
    let mut out = io::stdout().lock();
    write_chunk_to(&mut out, text)
}

#[cfg(test)]
mod tests {
    use super::*;

    struct FailingWriter {
        kind: io::ErrorKind,
    }

    impl Write for FailingWriter {
        fn write(&mut self, _buf: &[u8]) -> io::Result<usize> {
            Err(io::Error::new(self.kind, "simulated write failure"))
        }

        fn flush(&mut self) -> io::Result<()> {
            Err(io::Error::new(self.kind, "simulated flush failure"))
        }
    }

    #[test]
    fn stdout_helpers_handle_broken_pipe_cleanly() {
        let mut pipe = FailingWriter {
            kind: io::ErrorKind::BrokenPipe,
        };
        assert_eq!(
            write_line_to(&mut pipe, r#"{"ok":true}"#).unwrap(),
            StdoutWriteStatus::BrokenPipe
        );
        assert_eq!(
            write_chunk_to(&mut pipe, "hello").unwrap(),
            StdoutWriteStatus::BrokenPipe
        );

        let mut other = FailingWriter {
            kind: io::ErrorKind::PermissionDenied,
        };
        assert_eq!(
            write_line_to(&mut other, "x").unwrap_err().kind(),
            io::ErrorKind::PermissionDenied
        );
        assert_eq!(
            write_chunk_to(&mut other, "x").unwrap_err().kind(),
            io::ErrorKind::PermissionDenied
        );

        let mut buf = Vec::new();
        assert_eq!(
            write_line_to(&mut buf, "line1").unwrap(),
            StdoutWriteStatus::Written
        );
        assert_eq!(
            write_chunk_to(&mut buf, "part2").unwrap(),
            StdoutWriteStatus::Written
        );
        assert_eq!(buf, b"line1\npart2");
    }
}
