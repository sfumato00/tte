//! Comprehensive end-to-end integration tests for `mud-broker`.

use std::collections::HashMap;
use std::net::SocketAddr;
use std::os::unix::fs::PermissionsExt;
use std::path::PathBuf;
use std::process::Command;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

use base64::Engine as _;
use serde_json::{json, Value};
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::{TcpListener, TcpStream};
use tokio::sync::{broadcast, Notify};

use mud_broker::config::BrokerConfig;
use mud_broker::control::{open_tap_stream, send_control_request};
use mud_broker::pool::{PoolConfig, PoolKind, PoolNodeConfig, PoolStrategy, RouteConfig};
use mud_broker::proxy::{ProxyProfileConfig, SecretString};
use mud_broker::telnet::{DO, DONT, GA, IAC, TELOPT_MCCP2, WILL};
use mud_broker::RunningBroker;

static TEST_COUNTER: AtomicUsize = AtomicUsize::new(1);

fn temp_sock_path(tag: &str) -> PathBuf {
    let n = TEST_COUNTER.fetch_add(1, Ordering::Relaxed);
    let pid = std::process::id();
    std::env::temp_dir().join(format!("mud_broker_test_{pid}_{n}_{tag}.sock"))
}

fn test_config(tag: &str) -> BrokerConfig {
    BrokerConfig {
        listen_addr: "127.0.0.1:0".to_string(),
        control_sock: temp_sock_path(tag),
        default_ttl_secs: 60,
        max_ttl_secs: 3600,
        ring_bytes: 262_144,
        connect_timeout_secs: 5,
        handshake_timeout_secs: 5,
        max_sessions: 64,
        keepalive_idle_secs: 30,
        keepalive_interval_secs: 10,
        tap_channel_capacity: 256,
        display_encoding: "gb18030".to_string(),
        block_mccp: true,
        mss_coalesce_ms: 250,
        ready_patterns: Vec::new(),
        ready_heuristic: true,
        ready_min_secs: 5,
        proxies: HashMap::new(),
        ..BrokerConfig::default()
    }
}

/// Interactive mock MUD server that counts accepted connections, allows pushing arbitrary
/// upstream payloads, echoes received lines, closes on `quit`, and signals upstream EOF.
struct MockMudServer {
    addr: SocketAddr,
    accepts: Arc<AtomicUsize>,
    push_tx: broadcast::Sender<Vec<u8>>,
    closed_notify: Arc<Notify>,
    received_lines: Arc<tokio::sync::Mutex<Vec<Vec<u8>>>>,
}

impl MockMudServer {
    async fn start(banner: &'static [u8]) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let addr = listener.local_addr().unwrap();
        let accepts = Arc::new(AtomicUsize::new(0));
        let (push_tx, _) = broadcast::channel::<Vec<u8>>(1024);
        let closed_notify = Arc::new(Notify::new());
        let received_lines = Arc::new(tokio::sync::Mutex::new(Vec::new()));

        let accepts_bg = Arc::clone(&accepts);
        let push_tx_bg = push_tx.clone();
        let closed_bg = Arc::clone(&closed_notify);
        let recvd_bg = Arc::clone(&received_lines);

        tokio::spawn(async move {
            loop {
                let Ok((mut stream, _)) = listener.accept().await else {
                    break;
                };
                accepts_bg.fetch_add(1, Ordering::SeqCst);
                let mut push_rx = push_tx_bg.subscribe();
                let closed = Arc::clone(&closed_bg);
                let recvd = Arc::clone(&recvd_bg);

                tokio::spawn(async move {
                    if !banner.is_empty() {
                        let _ = stream.write_all(banner).await;
                        let _ = stream.flush().await;
                    }
                    let (mut r, mut w) = stream.into_split();
                    let mut buf = [0u8; 4096];
                    let mut partial = Vec::new();
                    loop {
                        tokio::select! {
                            maybe_push = push_rx.recv() => {
                                match maybe_push {
                                    Ok(bytes) => {
                                        if w.write_all(&bytes).await.is_err() || w.flush().await.is_err() {
                                            break;
                                        }
                                    }
                                    Err(broadcast::error::RecvError::Lagged(_)) => continue,
                                    Err(broadcast::error::RecvError::Closed) => break,
                                }
                            }
                            read_res = r.read(&mut buf) => {
                                match read_res {
                                    Ok(0) | Err(_) => break,
                                    Ok(n) => {
                                        partial.extend_from_slice(&buf[..n]);
                                        while let Some(pos) = partial.iter().position(|&b| b == b'\n') {
                                            let line: Vec<u8> = partial.drain(..=pos).collect();
                                            recvd.lock().await.push(line.clone());
                                            let trimmed = std::str::from_utf8(&line)
                                                .unwrap_or("")
                                                .trim();
                                            if trimmed == "quit" {
                                                let _ = w.write_all(b"BYE\r\n").await;
                                                let _ = w.flush().await;
                                                let _ = w.shutdown().await;
                                                closed.notify_waiters();
                                                return;
                                            } else if trimmed == "login" {
                                                let _ = w.write_all(b"LOGGED_IN\r\n").await;
                                                let _ = w.flush().await;
                                            } else if !trimmed.is_empty() {
                                                let reply = format!("ECHO:{trimmed}\r\n");
                                                let _ = w.write_all(reply.as_bytes()).await;
                                                let _ = w.flush().await;
                                            }
                                        }
                                    }
                                }
                            }
                        }
                    }
                    closed.notify_waiters();
                });
            }
        });

        Self {
            addr,
            accepts,
            push_tx,
            closed_notify,
            received_lines,
        }
    }

    fn accept_count(&self) -> usize {
        self.accepts.load(Ordering::SeqCst)
    }

    fn push(&self, bytes: impl Into<Vec<u8>>) {
        let _ = self.push_tx.send(bytes.into());
    }
}

/// Helper: connects to broker TCP attach port, sends `header_line`, and reads the first reply line.
async fn attach_raw(addr: SocketAddr, header_line: &str) -> (BufReader<TcpStream>, String) {
    let mut stream = TcpStream::connect(addr).await.unwrap();
    stream.write_all(header_line.as_bytes()).await.unwrap();
    stream.flush().await.unwrap();
    let mut reader = BufReader::new(stream);
    let mut reply = String::new();
    reader.read_line(&mut reply).await.unwrap();
    (reader, reply)
}

async fn read_line_timeout(reader: &mut BufReader<TcpStream>, ms: u64) -> Option<String> {
    let mut line = String::new();
    match tokio::time::timeout(Duration::from_millis(ms), reader.read_line(&mut line)).await {
        Ok(Ok(0)) => None,
        Ok(Ok(_)) => Some(line),
        Ok(Err(_)) => None,
        Err(_) => panic!("timed out waiting for line from stream"),
    }
}

async fn read_unix_line_timeout(
    reader: &mut BufReader<tokio::net::UnixStream>,
    ms: u64,
) -> Option<String> {
    let mut line = String::new();
    match tokio::time::timeout(Duration::from_millis(ms), reader.read_line(&mut line)).await {
        Ok(Ok(0)) => None,
        Ok(Ok(_)) => Some(line),
        Ok(Err(_)) => None,
        Err(_) => panic!("timed out waiting for line from unix stream"),
    }
}

/// In-process mock HTTP CONNECT proxy server supporting optional Basic Auth.
async fn start_mock_http_proxy(expected_auth: Option<(&'static str, &'static str)>) -> SocketAddr {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let expected_hdr = expected_auth.map(|(u, p)| {
        let token = base64::engine::general_purpose::STANDARD.encode(format!("{u}:{p}"));
        format!("Basic {token}")
    });

    tokio::spawn(async move {
        while let Ok((mut client, _)) = listener.accept().await {
            let expected_hdr = expected_hdr.clone();
            tokio::spawn(async move {
                let mut hdr = Vec::new();
                let mut b = [0u8; 1];
                while !hdr.ends_with(b"\r\n\r\n") {
                    if client.read(&mut b).await.unwrap_or(0) == 0 {
                        return;
                    }
                    hdr.push(b[0]);
                }
                let text = String::from_utf8_lossy(&hdr);
                let mut lines = text.split("\r\n");
                let first = lines.next().unwrap_or("");
                let mut parts = first.split_whitespace();
                let method = parts.next().unwrap_or("");
                let target = parts.next().unwrap_or("");
                if method != "CONNECT" || target.is_empty() {
                    let _ = client.write_all(b"HTTP/1.1 400 Bad Request\r\n\r\n").await;
                    return;
                }

                if let Some(expected) = expected_hdr {
                    let mut got = None;
                    for line in lines {
                        if let Some((k, v)) = line.split_once(':') {
                            if k.eq_ignore_ascii_case("Proxy-Authorization") {
                                got = Some(v.trim().to_string());
                            }
                        }
                    }
                    if got.as_deref() != Some(expected.as_str()) {
                        let _ = client
                            .write_all(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
                            .await;
                        return;
                    }
                }

                match TcpStream::connect(target).await {
                    Ok(mut upstream) => {
                        let _ = client
                            .write_all(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                            .await;
                        let _ = client.flush().await;
                        let _ = tokio::io::copy_bidirectional(&mut client, &mut upstream).await;
                    }
                    Err(_) => {
                        let _ = client.write_all(b"HTTP/1.1 502 Bad Gateway\r\n\r\n").await;
                    }
                }
            });
        }
    });

    addr
}

/// In-process mock SOCKS5 proxy server (RFC 1928 + RFC 1929 Username/Password).
async fn start_mock_socks5_proxy(
    expected_auth: Option<(&'static str, &'static str)>,
) -> SocketAddr {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();

    tokio::spawn(async move {
        while let Ok((mut client, _)) = listener.accept().await {
            tokio::spawn(async move {
                let mut hdr = [0u8; 2];
                if client.read_exact(&mut hdr).await.is_err() || hdr[0] != 0x05 {
                    return;
                }
                let mut methods = vec![0u8; hdr[1] as usize];
                if client.read_exact(&mut methods).await.is_err() {
                    return;
                }

                if let Some((exp_user, exp_pass)) = expected_auth {
                    if !methods.contains(&0x02) {
                        let _ = client.write_all(&[0x05, 0xFF]).await;
                        return;
                    }
                    let _ = client.write_all(&[0x05, 0x02]).await;
                    let mut u_hdr = [0u8; 2];
                    if client.read_exact(&mut u_hdr).await.is_err() || u_hdr[0] != 0x01 {
                        return;
                    }
                    let mut user = vec![0u8; u_hdr[1] as usize];
                    if client.read_exact(&mut user).await.is_err() {
                        return;
                    }
                    let mut p_len = [0u8; 1];
                    if client.read_exact(&mut p_len).await.is_err() {
                        return;
                    }
                    let mut pass = vec![0u8; p_len[0] as usize];
                    if client.read_exact(&mut pass).await.is_err() {
                        return;
                    }
                    if user != exp_user.as_bytes() || pass != exp_pass.as_bytes() {
                        let _ = client.write_all(&[0x01, 0x01]).await;
                        return;
                    }
                    let _ = client.write_all(&[0x01, 0x00]).await;
                } else {
                    if !methods.contains(&0x00) {
                        let _ = client.write_all(&[0x05, 0xFF]).await;
                        return;
                    }
                    let _ = client.write_all(&[0x05, 0x00]).await;
                }

                let mut req = [0u8; 4];
                if client.read_exact(&mut req).await.is_err() || req[0] != 0x05 || req[1] != 0x01 {
                    return;
                }
                let host = match req[3] {
                    0x01 => {
                        let mut ip = [0u8; 4];
                        if client.read_exact(&mut ip).await.is_err() {
                            return;
                        }
                        std::net::Ipv4Addr::from(ip).to_string()
                    }
                    0x03 => {
                        let mut l = [0u8; 1];
                        if client.read_exact(&mut l).await.is_err() {
                            return;
                        }
                        let mut d = vec![0u8; l[0] as usize];
                        if client.read_exact(&mut d).await.is_err() {
                            return;
                        }
                        String::from_utf8_lossy(&d).to_string()
                    }
                    0x04 => {
                        let mut ip = [0u8; 16];
                        if client.read_exact(&mut ip).await.is_err() {
                            return;
                        }
                        std::net::Ipv6Addr::from(ip).to_string()
                    }
                    _ => return,
                };
                let mut port_b = [0u8; 2];
                if client.read_exact(&mut port_b).await.is_err() {
                    return;
                }
                let port = u16::from_be_bytes(port_b);

                match TcpStream::connect((host.as_str(), port)).await {
                    Ok(mut upstream) => {
                        let _ = client
                            .write_all(&[0x05, 0x00, 0x00, 0x01, 127, 0, 0, 1, 0, 0])
                            .await;
                        let _ = client.flush().await;
                        let _ = tokio::io::copy_bidirectional(&mut client, &mut upstream).await;
                    }
                    Err(_) => {
                        let _ = client
                            .write_all(&[0x05, 0x05, 0x00, 0x01, 0, 0, 0, 0, 0, 0])
                            .await;
                    }
                }
            });
        }
    });

    addr
}

#[tokio::test]
async fn fresh_attach_detach_reattach_preserves_single_upstream_tcp() {
    let mud = MockMudServer::start(b"WELCOME\r\n").await;
    let mut cfg = test_config("reattach");
    cfg.ready_min_secs = 0; // marks ready immediately on first tx_bytes > 0
    let broker = RunningBroker::start(cfg).await.unwrap();

    // Client 1 attaches fresh, logs in, and disconnects.
    let hdr = format!(
        "BROKER ATTACH v1 id=alpha host=127.0.0.1 port={} ttl=30\r\n",
        mud.addr.port()
    );
    let (mut c1, reply1) = attach_raw(broker.tcp_addr(), &hdr).await;
    assert!(
        reply1.starts_with("@BROKER OK FRESH session=alpha "),
        "unexpected reply1: {reply1}"
    );
    assert_eq!(
        read_line_timeout(&mut c1, 2000).await.unwrap(),
        "WELCOME\r\n"
    );

    c1.get_mut().write_all(b"login\r\n").await.unwrap();
    c1.get_mut().flush().await.unwrap();
    assert_eq!(
        read_line_timeout(&mut c1, 2000).await.unwrap(),
        "LOGGED_IN\r\n"
    );

    // Verify status is Attached & Ready, then drop client 1.
    let st1 = send_control_request(
        broker.control_sock(),
        &json!({"cmd": "status", "id": "alpha"}),
    )
    .await
    .unwrap();
    assert_eq!(st1["ok"], true);
    assert_eq!(st1["session"]["state"], "attached");
    assert_eq!(st1["session"]["ready"], true);
    drop(c1);

    // Wait briefly for broker to register client EOF -> Detached.
    let mut detached = false;
    for _ in 0..40 {
        let st = send_control_request(
            broker.control_sock(),
            &json!({"cmd": "status", "id": "alpha"}),
        )
        .await
        .unwrap();
        if st["session"]["state"] == "detached" {
            detached = true;
            break;
        }
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
    assert!(detached, "session did not enter Detached state");

    // Upstream pushes data while detached; broker drains it into ring buffer.
    mud.push(b"WHILE_DETACHED_LINE\r\n".to_vec());
    tokio::time::sleep(Duration::from_millis(100)).await;

    // Client 2 re-attaches with replay=64 -> receives ATTACHED + replay + live I/O.
    let hdr2 = format!(
        "BROKER ATTACH v1 id=alpha host=127.0.0.1 port={} ttl=30 replay=64\r\n",
        mud.addr.port()
    );
    let (mut c2, reply2) = attach_raw(broker.tcp_addr(), &hdr2).await;
    assert!(
        reply2.starts_with("@BROKER OK ATTACHED session=alpha "),
        "unexpected reply2: {reply2}"
    );
    let mut replayed = String::new();
    while !replayed.contains("WHILE_DETACHED_LINE") {
        let line = read_line_timeout(&mut c2, 2000).await.unwrap();
        replayed.push_str(&line);
    }

    c2.get_mut().write_all(b"look\r\n").await.unwrap();
    c2.get_mut().flush().await.unwrap();
    assert_eq!(
        read_line_timeout(&mut c2, 2000).await.unwrap(),
        "ECHO:look\r\n"
    );

    // Upstream MUST have accepted exactly 1 TCP connection across both clients.
    assert_eq!(mud.accept_count(), 1);

    broker.shutdown().await;
}

#[tokio::test]
async fn detached_ttl_expiry_closes_upstream_automatically() {
    let mud = MockMudServer::start(b"HI\r\n").await;
    let cfg = test_config("ttl_expiry");
    let broker = RunningBroker::start(cfg).await.unwrap();

    let hdr = format!(
        "BROKER ATTACH v1 id=ttl_bot host=127.0.0.1 port={} ttl=1\r\n",
        mud.addr.port()
    );
    let (mut c1, reply1) = attach_raw(broker.tcp_addr(), &hdr).await;
    assert!(reply1.starts_with("@BROKER OK FRESH "));
    assert_eq!(read_line_timeout(&mut c1, 2000).await.unwrap(), "HI\r\n");

    let mr = send_control_request(
        broker.control_sock(),
        &json!({"cmd": "mark_ready", "id": "ttl_bot"}),
    )
    .await
    .unwrap();
    assert_eq!(mr["ok"], true);

    let closed_fut = mud.closed_notify.notified();
    tokio::pin!(closed_fut);
    let detach_start = Instant::now();
    drop(c1);

    // Upstream TCP MUST be closed automatically once the 1s TTL expires.
    tokio::time::timeout(Duration::from_secs(4), closed_fut)
        .await
        .expect("upstream was not closed when detach TTL expired");
    assert!(
        detach_start.elapsed() >= Duration::from_millis(800),
        "upstream closed too early before 1s TTL"
    );

    // Wait briefly for actor removal, then confirm session is gone.
    for _ in 0..40 {
        let st = send_control_request(
            broker.control_sock(),
            &json!({"cmd": "status", "id": "ttl_bot"}),
        )
        .await
        .unwrap();
        if st["ok"] == false {
            assert_eq!(st["error"], "not_found");
            broker.shutdown().await;
            return;
        }
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
    panic!("session remained in registry after TTL expiry");
}

#[tokio::test]
async fn upstream_eof_closes_immediately_and_never_reconnects() {
    let mud = MockMudServer::start(b"READY\r\n").await;
    let cfg = test_config("upstream_eof");
    let broker = RunningBroker::start(cfg).await.unwrap();

    let hdr = format!(
        "BROKER ATTACH v1 id=quit_bot host=127.0.0.1 port={} ttl=60\r\n",
        mud.addr.port()
    );
    let (mut c1, reply1) = attach_raw(broker.tcp_addr(), &hdr).await;
    assert!(reply1.starts_with("@BROKER OK FRESH "));
    assert_eq!(read_line_timeout(&mut c1, 2000).await.unwrap(), "READY\r\n");

    let mr = send_control_request(
        broker.control_sock(),
        &json!({"cmd": "mark_ready", "id": "quit_bot"}),
    )
    .await
    .unwrap();
    assert_eq!(mr["ok"], true);

    let mut tap = open_tap_stream(broker.control_sock(), "quit_bot", Some("utf8"), 0)
        .await
        .unwrap();
    let mut tap_first = String::new();
    tap.read_line(&mut tap_first).await.unwrap();
    let attached_evt: Value = serde_json::from_str(&tap_first).unwrap();
    assert_eq!(attached_evt["type"], "attached");

    // Emergency `quit`: upstream responds BYE and closes TCP.
    c1.get_mut().write_all(b"quit\r\n").await.unwrap();
    c1.get_mut().flush().await.unwrap();
    assert_eq!(read_line_timeout(&mut c1, 2000).await.unwrap(), "BYE\r\n");
    assert_eq!(
        read_line_timeout(&mut c1, 2000).await,
        None,
        "expected client EOF"
    );

    // Tap observer must receive `{"type":"closed","reason":"upstream_eof"}`.
    let mut saw_closed = false;
    for _ in 0..20 {
        let mut line = String::new();
        let n = tokio::time::timeout(Duration::from_secs(2), tap.read_line(&mut line))
            .await
            .unwrap()
            .unwrap();
        if n == 0 {
            break;
        }
        let evt: Value = serde_json::from_str(&line).unwrap();
        if evt["type"] == "closed" {
            assert_eq!(evt["reason"], "upstream_eof");
            saw_closed = true;
            break;
        }
    }
    assert!(saw_closed, "tap did not emit closed/upstream_eof");

    tokio::time::sleep(Duration::from_millis(250)).await;
    assert_eq!(
        mud.accept_count(),
        1,
        "broker MUST NEVER auto-reconnect on upstream EOF"
    );

    let list = send_control_request(broker.control_sock(), &json!({"cmd": "list"}))
        .await
        .unwrap();
    assert_eq!(list["sessions"].as_array().unwrap().len(), 0);

    broker.shutdown().await;
}

#[tokio::test]
async fn preauth_detach_and_preauth_preemption_close_upstream() {
    let mud = MockMudServer::start(b"LOGIN:\r\n").await;
    let mut cfg = test_config("preauth");
    cfg.ready_heuristic = false; // explicit mark-ready only
    let broker = RunningBroker::start(cfg).await.unwrap();

    // Case 1: PreAuth detach immediately closes upstream.
    let hdr = format!(
        "BROKER ATTACH v1 id=pre_bot host=127.0.0.1 port={} ttl=60\r\n",
        mud.addr.port()
    );
    let (mut c1, reply1) = attach_raw(broker.tcp_addr(), &hdr).await;
    assert!(reply1.starts_with("@BROKER OK FRESH "));
    assert_eq!(
        read_line_timeout(&mut c1, 2000).await.unwrap(),
        "LOGIN:\r\n"
    );

    let closed_fut = mud.closed_notify.notified();
    tokio::pin!(closed_fut);
    drop(c1);
    tokio::time::timeout(Duration::from_secs(2), closed_fut)
        .await
        .expect("PreAuth detach must close upstream immediately");

    // Next attach gets FRESH on a brand new upstream connection.
    let (mut c2, reply2) = attach_raw(broker.tcp_addr(), &hdr).await;
    assert!(reply2.starts_with("@BROKER OK FRESH "));
    assert_eq!(
        read_line_timeout(&mut c2, 2000).await.unwrap(),
        "LOGIN:\r\n"
    );
    assert_eq!(mud.accept_count(), 2);

    // Case 2: Preempting a still-connected PreAuth session closes old upstream and dials FRESH.
    let (mut c3, reply3) = attach_raw(broker.tcp_addr(), &hdr).await;
    assert!(
        reply3.starts_with("@BROKER OK FRESH "),
        "preempting PreAuth should dial FRESH, got: {reply3}"
    );
    assert_eq!(
        read_line_timeout(&mut c2, 2000).await,
        None,
        "old PreAuth client should get EOF"
    );
    assert_eq!(
        read_line_timeout(&mut c3, 2000).await.unwrap(),
        "LOGIN:\r\n"
    );
    assert_eq!(mud.accept_count(), 3);

    broker.shutdown().await;
}

#[tokio::test]
async fn client_preemption_kicks_old_client_and_keeps_upstream() {
    let mud = MockMudServer::start(b"HELLO\r\n").await;
    let cfg = test_config("preempt");
    let broker = RunningBroker::start(cfg).await.unwrap();

    let hdr = format!(
        "BROKER ATTACH v1 id=hot_bot host=127.0.0.1 port={} ttl=60\r\n",
        mud.addr.port()
    );
    let (mut c1, reply1) = attach_raw(broker.tcp_addr(), &hdr).await;
    assert!(reply1.starts_with("@BROKER OK FRESH "));
    assert_eq!(read_line_timeout(&mut c1, 2000).await.unwrap(), "HELLO\r\n");

    send_control_request(
        broker.control_sock(),
        &json!({"cmd": "mark_ready", "id": "hot_bot"}),
    )
    .await
    .unwrap();

    // Client 2 preempts Client 1 while Client 1 is still connected!
    let (mut c2, reply2) = attach_raw(broker.tcp_addr(), &hdr).await;
    assert!(
        reply2.starts_with("@BROKER OK ATTACHED session=hot_bot "),
        "unexpected reply2: {reply2}"
    );
    assert_eq!(
        read_line_timeout(&mut c1, 2000).await,
        None,
        "old attached client must be kicked (EOF)"
    );

    c2.get_mut().write_all(b"status\r\n").await.unwrap();
    c2.get_mut().flush().await.unwrap();
    assert_eq!(
        read_line_timeout(&mut c2, 2000).await.unwrap(),
        "ECHO:status\r\n"
    );
    assert_eq!(mud.accept_count(), 1, "upstream TCP must stay untouched");

    broker.shutdown().await;
}

#[tokio::test]
async fn target_mismatch_rejected_and_replace_switches_upstream() {
    let mud1 = MockMudServer::start(b"MUD_ONE\r\n").await;
    let mud2 = MockMudServer::start(b"MUD_TWO\r\n").await;
    let cfg = test_config("target_mismatch");
    let broker = RunningBroker::start(cfg).await.unwrap();

    let hdr1 = format!(
        "BROKER ATTACH v1 id=bot_x host=127.0.0.1 port={}\r\n",
        mud1.addr.port()
    );
    let (mut c1, r1) = attach_raw(broker.tcp_addr(), &hdr1).await;
    assert!(r1.starts_with("@BROKER OK FRESH "));
    assert_eq!(
        read_line_timeout(&mut c1, 2000).await.unwrap(),
        "MUD_ONE\r\n"
    );

    send_control_request(
        broker.control_sock(),
        &json!({"cmd": "mark_ready", "id": "bot_x"}),
    )
    .await
    .unwrap();

    // Attaching with mismatched port without replace=1 MUST fail with TARGET_MISMATCH.
    let hdr_bad = format!(
        "BROKER ATTACH v1 id=bot_x host=127.0.0.1 port={}\r\n",
        mud2.addr.port()
    );
    let (mut c_bad, r_bad) = attach_raw(broker.tcp_addr(), &hdr_bad).await;
    assert!(
        r_bad.starts_with("@BROKER ERR TARGET_MISMATCH "),
        "expected TARGET_MISMATCH, got: {r_bad}"
    );
    assert_eq!(read_line_timeout(&mut c_bad, 2000).await, None);

    // Original client 1 is still alive on mud1!
    c1.get_mut().write_all(b"still_here\r\n").await.unwrap();
    c1.get_mut().flush().await.unwrap();
    assert_eq!(
        read_line_timeout(&mut c1, 2000).await.unwrap(),
        "ECHO:still_here\r\n"
    );

    // Now attach with replace=1 -> closes mud1 and dials mud2 as FRESH.
    let hdr_rep = format!(
        "BROKER ATTACH v1 id=bot_x host=127.0.0.1 port={} replace=1\r\n",
        mud2.addr.port()
    );
    let (mut c2, r2) = attach_raw(broker.tcp_addr(), &hdr_rep).await;
    assert!(
        r2.starts_with("@BROKER OK FRESH session=bot_x "),
        "expected FRESH after replace=1, got: {r2}"
    );
    assert_eq!(read_line_timeout(&mut c1, 2000).await, None);
    assert_eq!(
        read_line_timeout(&mut c2, 2000).await.unwrap(),
        "MUD_TWO\r\n"
    );
    assert_eq!(mud1.accept_count(), 1);
    assert_eq!(mud2.accept_count(), 1);

    broker.shutdown().await;
}

#[tokio::test]
async fn ring_buffer_wraparound_and_exact_replay_bytes() {
    let mud = MockMudServer::start(b"").await;
    let mut cfg = test_config("ring_replay");
    cfg.ring_bytes = 1024;
    let broker = RunningBroker::start(cfg).await.unwrap();

    let hdr = format!(
        "BROKER ATTACH v1 id=ring_bot host=127.0.0.1 port={} ttl=30\r\n",
        mud.addr.port()
    );
    let (c1, r1) = attach_raw(broker.tcp_addr(), &hdr).await;
    assert!(r1.starts_with("@BROKER OK FRESH "));
    send_control_request(
        broker.control_sock(),
        &json!({"cmd": "mark_ready", "id": "ring_bot"}),
    )
    .await
    .unwrap();
    drop(c1);

    // Wait for Detached.
    for _ in 0..40 {
        let st = send_control_request(
            broker.control_sock(),
            &json!({"cmd": "status", "id": "ring_bot"}),
        )
        .await
        .unwrap();
        if st["session"]["state"] == "detached" {
            break;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }

    // Push 3500 bytes (3.4x ring capacity) in irregular chunks to exercise wraparound.
    let mut sent = Vec::with_capacity(3500);
    for i in 0..3500usize {
        sent.push(b'A' + (i % 26) as u8);
    }
    for chunk in sent.chunks(277) {
        mud.push(chunk.to_vec());
    }

    // Wait until broker buffered_bytes == 1024 and rx_bytes == 3500.
    for _ in 0..60 {
        let st = send_control_request(
            broker.control_sock(),
            &json!({"cmd": "status", "id": "ring_bot"}),
        )
        .await
        .unwrap();
        if st["session"]["rx_bytes"].as_u64() == Some(3500) {
            assert_eq!(st["session"]["buffered_bytes"].as_u64(), Some(1024));
            break;
        }
        tokio::time::sleep(Duration::from_millis(25)).await;
    }

    // Re-attach requesting 512 trailing bytes.
    let hdr2 = format!(
        "BROKER ATTACH v1 id=ring_bot host=127.0.0.1 port={} replay=512\r\n",
        mud.addr.port()
    );
    let (mut c2, r2) = attach_raw(broker.tcp_addr(), &hdr2).await;
    assert!(r2.contains("buffered=1024"), "unexpected header: {r2}");
    let mut got512 = vec![0u8; 512];
    tokio::time::timeout(Duration::from_secs(2), c2.read_exact(&mut got512))
        .await
        .unwrap()
        .unwrap();
    assert_eq!(got512, &sent[sent.len() - 512..]);

    // Preempt requesting > cap (2048 bytes) -> gets exact 1024 bytes.
    let hdr3 = format!(
        "BROKER ATTACH v1 id=ring_bot host=127.0.0.1 port={} replay=2048\r\n",
        mud.addr.port()
    );
    let (mut c3, r3) = attach_raw(broker.tcp_addr(), &hdr3).await;
    assert!(r3.contains("buffered=1024"));
    let mut got1024 = vec![0u8; 1024];
    tokio::time::timeout(Duration::from_secs(2), c3.read_exact(&mut got1024))
        .await
        .unwrap()
        .unwrap();
    assert_eq!(got1024, &sent[sent.len() - 1024..]);

    broker.shutdown().await;
}

#[tokio::test]
async fn http_connect_and_socks5_proxies_and_credential_redaction() {
    let mud = MockMudServer::start(b"PROXY_BANNER\r\n").await;
    let http_noauth = start_mock_http_proxy(None).await;
    let http_auth = start_mock_http_proxy(Some(("huser", "hsecret99"))).await;
    let socks_noauth = start_mock_socks5_proxy(None).await;
    let socks_auth = start_mock_socks5_proxy(Some(("suser", "ssecret88"))).await;

    let mut cfg = test_config("proxies");
    cfg.proxies.insert(
        "http_prof".to_string(),
        ProxyProfileConfig {
            url: Some(SecretString::new(format!(
                "http://huser:hsecret99@127.0.0.1:{}",
                http_auth.port()
            ))),
            ..Default::default()
        },
    );
    cfg.proxies.insert(
        "socks_prof".to_string(),
        ProxyProfileConfig {
            kind: Some("socks5".to_string()),
            host: Some("127.0.0.1".to_string()),
            port: Some(socks_auth.port()),
            username: Some(SecretString::new("suser")),
            password: Some(SecretString::new("ssecret88")),
            ..Default::default()
        },
    );
    let broker = RunningBroker::start(cfg).await.unwrap();

    // 1. HTTP CONNECT no-auth
    let (mut c1, r1) = attach_raw(
        broker.tcp_addr(),
        &format!(
            "BROKER ATTACH v1 id=p_http_noauth host=127.0.0.1 port={} proxy=http://127.0.0.1:{}\r\n",
            mud.addr.port(),
            http_noauth.port()
        ),
    )
    .await;
    assert!(r1.starts_with("@BROKER OK FRESH "), "got: {r1}");
    assert_eq!(
        read_line_timeout(&mut c1, 2000).await.unwrap(),
        "PROXY_BANNER\r\n"
    );

    // 2. HTTP CONNECT Basic Auth via profile
    let (mut c2, r2) = attach_raw(
        broker.tcp_addr(),
        &format!(
            "BROKER ATTACH v1 id=p_http_auth host=127.0.0.1 port={} proxy=profile:http_prof\r\n",
            mud.addr.port()
        ),
    )
    .await;
    assert!(r2.starts_with("@BROKER OK FRESH "), "got: {r2}");
    assert_eq!(
        read_line_timeout(&mut c2, 2000).await.unwrap(),
        "PROXY_BANNER\r\n"
    );

    // 3. HTTP CONNECT wrong credentials rejected
    let (_, r_bad_http) = attach_raw(
        broker.tcp_addr(),
        &format!(
            "BROKER ATTACH v1 id=p_http_bad host=127.0.0.1 port={} proxy=http://wrong:creds@127.0.0.1:{}\r\n",
            mud.addr.port(),
            http_auth.port()
        ),
    )
    .await;
    assert!(
        r_bad_http.starts_with("@BROKER ERR UPSTREAM_DIAL_FAILED "),
        "got: {r_bad_http}"
    );
    assert!(!r_bad_http.contains("wrong") && !r_bad_http.contains("creds"));

    // 4. SOCKS5 no-auth
    let (mut c3, r3) = attach_raw(
        broker.tcp_addr(),
        &format!(
            "BROKER ATTACH v1 id=p_socks_noauth host=127.0.0.1 port={} proxy=socks5://127.0.0.1:{}\r\n",
            mud.addr.port(),
            socks_noauth.port()
        ),
    )
    .await;
    assert!(r3.starts_with("@BROKER OK FRESH "), "got: {r3}");
    assert_eq!(
        read_line_timeout(&mut c3, 2000).await.unwrap(),
        "PROXY_BANNER\r\n"
    );
    c3.get_mut().write_all(b"via_socks\r\n").await.unwrap();
    c3.get_mut().flush().await.unwrap();
    assert_eq!(
        read_line_timeout(&mut c3, 2000).await.unwrap(),
        "ECHO:via_socks\r\n"
    );

    // 5. SOCKS5 RFC 1929 auth via profile & inline
    let (mut c4, r4) = attach_raw(
        broker.tcp_addr(),
        &format!(
            "BROKER ATTACH v1 id=p_socks_auth host=127.0.0.1 port={} proxy=profile:socks_prof\r\n",
            mud.addr.port()
        ),
    )
    .await;
    assert!(r4.starts_with("@BROKER OK FRESH "), "got: {r4}");
    assert_eq!(
        read_line_timeout(&mut c4, 2000).await.unwrap(),
        "PROXY_BANNER\r\n"
    );

    let (mut c5, r5) = attach_raw(
        broker.tcp_addr(),
        &format!(
            "BROKER ATTACH v1 id=p_socks_inline host=127.0.0.1 port={} proxy=socks5://suser:ssecret88@127.0.0.1:{}\r\n",
            mud.addr.port(),
            socks_auth.port()
        ),
    )
    .await;
    assert!(r5.starts_with("@BROKER OK FRESH "), "got: {r5}");
    assert_eq!(
        read_line_timeout(&mut c5, 2000).await.unwrap(),
        "PROXY_BANNER\r\n"
    );

    // 6. SOCKS5 wrong auth rejected
    let (_, r_bad_s5) = attach_raw(
        broker.tcp_addr(),
        &format!(
            "BROKER ATTACH v1 id=p_socks_bad host=127.0.0.1 port={} proxy=socks5://suser:wrongpass@127.0.0.1:{}\r\n",
            mud.addr.port(),
            socks_auth.port()
        ),
    )
    .await;
    assert!(
        r_bad_s5.starts_with("@BROKER ERR UPSTREAM_DIAL_FAILED "),
        "got: {r_bad_s5}"
    );
    assert!(!r_bad_s5.contains("wrongpass"));

    // 7. Verify `list` and `status` NEVER expose any credentials!
    let list_json = send_control_request(broker.control_sock(), &json!({"cmd": "list"}))
        .await
        .unwrap()
        .to_string();
    for secret in ["huser", "hsecret99", "suser", "ssecret88"] {
        assert!(
            !list_json.contains(secret),
            "credential `{secret}` leaked in list response: {list_json}"
        );
    }

    for id in ["p_http_auth", "p_socks_auth", "p_socks_inline"] {
        let st = send_control_request(broker.control_sock(), &json!({"cmd": "status", "id": id}))
            .await
            .unwrap()
            .to_string();
        for secret in ["huser", "hsecret99", "suser", "ssecret88"] {
            assert!(
                !st.contains(secret),
                "credential `{secret}` leaked in status({id}): {st}"
            );
        }
    }

    broker.shutdown().await;
}

#[tokio::test]
async fn slow_tap_lags_without_stalling_primary_relay() {
    let mud = MockMudServer::start(b"").await;
    let mut cfg = test_config("slow_tap");
    cfg.tap_channel_capacity = 8;
    let broker = RunningBroker::start(cfg).await.unwrap();

    let hdr = format!(
        "BROKER ATTACH v1 id=tap_bot host=127.0.0.1 port={}\r\n",
        mud.addr.port()
    );
    let (mut client, r1) = attach_raw(broker.tcp_addr(), &hdr).await;
    assert!(r1.starts_with("@BROKER OK FRESH "));

    // Open a slow tap consumer and read only the initial `attached` event.
    let mut slow_tap = open_tap_stream(broker.control_sock(), "tap_bot", Some("utf8"), 0)
        .await
        .unwrap();
    let mut first = String::new();
    slow_tap.read_line(&mut first).await.unwrap();
    assert_eq!(
        serde_json::from_str::<Value>(&first).unwrap()["type"],
        "attached"
    );

    // Push 300 large chunks (> socket buffer + broadcast capacity) while slow_tap is NOT reading.
    // Primary client MUST receive all 300 lines swiftly without stalling.
    let pad = "X".repeat(2048);
    let start = Instant::now();
    for i in 0..300 {
        mud.push(format!("MSG-{i:04}-{pad}\r\n").into_bytes());
    }

    for i in 0..300 {
        let line = read_line_timeout(&mut client, 3000)
            .await
            .unwrap_or_else(|| panic!("EOF before message {i}"));
        assert!(
            line.starts_with(&format!("MSG-{i:04}-")),
            "unexpected primary line at {i}: {}",
            &line[..line.len().min(32)]
        );
    }
    assert!(
        start.elapsed() < Duration::from_secs(3),
        "primary relay was stalled by slow tap consumer"
    );

    // Close session so slow_tap terminates after draining buffered frames.
    send_control_request(
        broker.control_sock(),
        &json!({"cmd": "close", "id": "tap_bot", "reason": "done"}),
    )
    .await
    .unwrap();

    // Resume reading slow_tap and assert a `lagged` notification was emitted.
    let mut saw_lagged = false;
    loop {
        let mut line = String::new();
        let n = tokio::time::timeout(Duration::from_secs(3), slow_tap.read_line(&mut line))
            .await
            .unwrap()
            .unwrap();
        if n == 0 {
            break;
        }
        let evt: Value = serde_json::from_str(&line).unwrap();
        if evt["type"] == "lagged" {
            assert!(evt["dropped"].as_u64().unwrap_or(0) > 0);
            saw_lagged = true;
        }
    }
    assert!(saw_lagged, "slow tap observer never received lagged frame");

    broker.shutdown().await;
}

#[tokio::test]
async fn gb18030_decoding_in_tap_send_and_ready_patterns() {
    let mud = MockMudServer::start(b"").await;
    let mut cfg = test_config("gb18030");
    cfg.display_encoding = "gb18030".to_string();
    cfg.ready_patterns = vec!["连接成功".to_string()];
    let broker = RunningBroker::start(cfg).await.unwrap();

    let hdr = format!(
        "BROKER ATTACH v1 id=cn_bot host=127.0.0.1 port={}\r\n",
        mud.addr.port()
    );
    let (mut client, r1) = attach_raw(broker.tcp_addr(), &hdr).await;
    assert!(r1.starts_with("@BROKER OK FRESH "));

    // Open both GB18030-decoded tap and raw base64 tap.
    let mut tap_txt = open_tap_stream(broker.control_sock(), "cn_bot", Some("gb18030"), 0)
        .await
        .unwrap();
    let mut tap_raw = open_tap_stream(broker.control_sock(), "cn_bot", Some("raw"), 0)
        .await
        .unwrap();
    let mut tmp = String::new();
    tap_txt.read_line(&mut tmp).await.unwrap();
    tmp.clear();
    tap_raw.read_line(&mut tmp).await.unwrap();

    // Encode generic Chinese text into GB18030 and split mid-character across two writes.
    let sample = "你好，世界！\r\n连接成功\r\n";
    let (gb_bytes, _, _) = encoding_rs::GB18030.encode(sample);
    let split_at = 3; // splits second 2-byte GB18030 character!
    mud.push(gb_bytes[..split_at].to_vec());
    tokio::time::sleep(Duration::from_millis(30)).await;
    mud.push(gb_bytes[split_at..].to_vec());

    // Raw TCP client receives exact untouched GB18030 bytes.
    let mut got_raw = vec![0u8; gb_bytes.len()];
    tokio::time::timeout(Duration::from_secs(2), client.read_exact(&mut got_raw))
        .await
        .unwrap()
        .unwrap();
    assert_eq!(got_raw, gb_bytes.as_ref());

    // Wait for `ready_patterns` match to flip `ready == true`.
    let mut is_ready = false;
    for _ in 0..40 {
        let st = send_control_request(
            broker.control_sock(),
            &json!({"cmd": "status", "id": "cn_bot"}),
        )
        .await
        .unwrap();
        if st["session"]["ready"] == true {
            is_ready = true;
            break;
        }
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
    assert!(is_ready, "ready_patterns did not mark session ready");

    // Tap (gb18030) must decode split multi-byte text cleanly into UTF-8.
    let mut combined_txt = String::new();
    while !combined_txt.contains("连接成功") {
        let mut line = String::new();
        tokio::time::timeout(Duration::from_secs(2), tap_txt.read_line(&mut line))
            .await
            .unwrap()
            .unwrap();
        let evt: Value = serde_json::from_str(&line).unwrap();
        if evt["type"] == "data" && evt["dir"] == "rx" {
            combined_txt.push_str(evt["text"].as_str().unwrap());
        }
    }
    assert_eq!(combined_txt, sample);

    // Tap (raw) must emit base64 decoding back to exact GB18030 bytes.
    let mut combined_raw = Vec::new();
    while combined_raw.len() < gb_bytes.len() {
        let mut line = String::new();
        tokio::time::timeout(Duration::from_secs(2), tap_raw.read_line(&mut line))
            .await
            .unwrap()
            .unwrap();
        let evt: Value = serde_json::from_str(&line).unwrap();
        if evt["type"] == "data" && evt["dir"] == "rx" {
            let decoded = base64::engine::general_purpose::STANDARD
                .decode(evt["b64"].as_str().unwrap())
                .unwrap();
            combined_raw.extend_from_slice(&decoded);
        }
    }
    assert_eq!(combined_raw, gb_bytes.as_ref());

    // Control `send` encodes UTF-8 into GB18030 with CRLF.
    let send_resp = send_control_request(
        broker.control_sock(),
        &json!({"cmd": "send", "id": "cn_bot", "data": "测试指令", "encoding": "gb18030"}),
    )
    .await
    .unwrap();
    assert_eq!(send_resp["ok"], true);
    let (expected_cmd_gb, _, _) = encoding_rs::GB18030.encode("测试指令\r\n");
    assert_eq!(
        send_resp["bytes"].as_u64(),
        Some(expected_cmd_gb.len() as u64)
    );

    let mut matched = false;
    for _ in 0..40 {
        let lines = mud.received_lines.lock().await;
        if lines.iter().any(|l| l == expected_cmd_gb.as_ref()) {
            matched = true;
            break;
        }
        drop(lines);
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
    assert!(
        matched,
        "upstream did not receive GB18030-encoded send command"
    );

    broker.shutdown().await;
}

#[tokio::test]
async fn control_socket_permissions_validation_and_cli_subcommands() {
    let mud = MockMudServer::start(b"CLI_OK\r\n").await;
    let mut cfg = test_config("cli");
    cfg.handshake_timeout_secs = 1;
    let broker = RunningBroker::start(cfg).await.unwrap();

    // 1. Verify Unix socket permissions are 0600.
    let meta = std::fs::metadata(broker.control_sock()).unwrap();
    assert_eq!(meta.permissions().mode() & 0o777, 0o600);

    // 2. Verify BAD_REQUEST, UNKNOWN_PROXY_PROFILE, oversized line, and HANDSHAKE_TIMEOUT.
    let (_, r_bad) = attach_raw(
        broker.tcp_addr(),
        "BROKER ATTACH v1 id=bad/id host=127.0.0.1 port=1\n",
    )
    .await;
    assert!(
        r_bad.starts_with("@BROKER ERR BAD_REQUEST "),
        "got: {r_bad}"
    );

    let (_, r_prof) = attach_raw(
        broker.tcp_addr(),
        "BROKER ATTACH v1 id=s1 host=127.0.0.1 port=1 proxy=profile:nope\n",
    )
    .await;
    assert!(
        r_prof.starts_with("@BROKER ERR UNKNOWN_PROXY_PROFILE "),
        "got: {r_prof}"
    );

    let huge = format!(
        "BROKER ATTACH v1 id=s1 host=127.0.0.1 port=1 {}\n",
        "a=1 ".repeat(1100)
    );
    let (_, r_huge) = attach_raw(broker.tcp_addr(), &huge).await;
    assert!(
        r_huge.starts_with("@BROKER ERR BAD_REQUEST "),
        "got: {r_huge}"
    );

    // Handshake timeout (connect and send nothing for >1s).
    let slow_cli = TcpStream::connect(broker.tcp_addr()).await.unwrap();
    let mut slow_reader = BufReader::new(slow_cli);
    let mut timeout_line = String::new();
    tokio::time::timeout(
        Duration::from_secs(3),
        slow_reader.read_line(&mut timeout_line),
    )
    .await
    .unwrap()
    .unwrap();
    assert!(
        timeout_line.starts_with("@BROKER ERR HANDSHAKE_TIMEOUT "),
        "expected HANDSHAKE_TIMEOUT, got: {timeout_line}"
    );

    // 3. Attach a live session and exercise `mud-broker ctl` CLI binary directly.
    let hdr = format!(
        "BROKER ATTACH v1 id=cli_bot host=127.0.0.1 port={}\r\n",
        mud.addr.port()
    );
    let (mut c1, r1) = attach_raw(broker.tcp_addr(), &hdr).await;
    assert!(r1.starts_with("@BROKER OK FRESH "));
    assert_eq!(
        read_line_timeout(&mut c1, 2000).await.unwrap(),
        "CLI_OK\r\n"
    );

    let bin = env!("CARGO_BIN_EXE_mud-broker").to_string();
    let sock = broker.control_sock().to_path_buf();

    let run_cli = |args: Vec<&'static str>| {
        let bin = bin.clone();
        let sock = sock.clone();
        async move {
            tokio::task::spawn_blocking(move || {
                let out = Command::new(&bin)
                    .arg("ctl")
                    .arg("--sock")
                    .arg(&sock)
                    .args(&args)
                    .output()
                    .expect("spawn mud-broker ctl");
                let stdout = String::from_utf8_lossy(&out.stdout);
                let parsed: Value = serde_json::from_str(stdout.trim())
                    .unwrap_or_else(|e| panic!("invalid JSON stdout `{stdout}` for {args:?}: {e}"));
                (out.status.success(), parsed)
            })
            .await
            .unwrap()
        }
    };

    let (ok, ping) = run_cli(vec!["ping"]).await;
    assert!(ok && ping["ok"] == true && ping["sessions"] == 1);

    let (ok, list) = run_cli(vec!["list"]).await;
    assert!(ok && list["ok"] == true && list["sessions"].as_array().unwrap().len() == 1);

    let (ok, status) = run_cli(vec!["status", "cli_bot"]).await;
    assert!(ok && status["session"]["id"] == "cli_bot" && status["session"]["ready"] == false);

    let (ok, mr) = run_cli(vec!["mark-ready", "cli_bot"]).await;
    assert!(ok && mr["ok"] == true);

    let (ok, status2) = run_cli(vec!["status", "cli_bot"]).await;
    assert!(ok && status2["session"]["ready"] == true);

    let (ok, send_out) = run_cli(vec!["send", "cli_bot", "hello_cli", "--encoding", "utf8"]).await;
    assert!(ok && send_out["ok"] == true);
    assert_eq!(
        read_line_timeout(&mut c1, 2000).await.unwrap(),
        "ECHO:hello_cli\r\n"
    );

    // Close existing session -> closed: true
    let (ok, close1) = run_cli(vec!["close", "cli_bot", "--reason", "stop"]).await;
    assert!(ok && close1["ok"] == true && close1["closed"] == true);
    assert_eq!(read_line_timeout(&mut c1, 2000).await, None);

    // Idempotent close on already-missing session -> ok: true, closed: false
    let (ok, close2) = run_cli(vec!["close", "cli_bot", "--reason", "stop"]).await;
    assert!(ok && close2["ok"] == true && close2["closed"] == false);

    broker.shutdown().await;
}

#[tokio::test]
async fn mccp_blocker_refuses_upstream_will_and_rewrites_client_do() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let mud_addr = listener.local_addr().unwrap();
    let upstream_rx = Arc::new(tokio::sync::Mutex::new(Vec::<u8>::new()));
    let upstream_rx_bg = Arc::clone(&upstream_rx);

    tokio::spawn(async move {
        let Ok((stream, _)) = listener.accept().await else {
            return;
        };
        let (mut r, mut w) = stream.into_split();

        let reader_rx = Arc::clone(&upstream_rx_bg);
        let reader_task = tokio::spawn(async move {
            let mut buf = [0u8; 1024];
            loop {
                match r.read(&mut buf).await {
                    Ok(0) | Err(_) => break,
                    Ok(n) => reader_rx.lock().await.extend_from_slice(&buf[..n]),
                }
            }
        });

        // 1. Whole IAC WILL MCCP2 interleaved with IAC WILL ECHO, IAC GA, and text.
        let mut first = vec![IAC, WILL, TELOPT_MCCP2, IAC, WILL, 1, IAC, GA];
        first.extend_from_slice(b"BANNER\r\n");
        let _ = w.write_all(&first).await;
        let _ = w.flush().await;

        // 2. Byte-by-byte split IAC WILL MCCP2 across chunks, followed by text.
        tokio::time::sleep(Duration::from_millis(20)).await;
        for byte in [IAC, WILL, TELOPT_MCCP2] {
            let _ = w.write_all(&[byte]).await;
            let _ = w.flush().await;
            tokio::time::sleep(Duration::from_millis(15)).await;
        }
        let _ = w.write_all(b"AFTER_SPLIT\r\n").await;
        let _ = w.flush().await;

        let _ = reader_task.await;
    });

    let mut cfg = test_config("mccp_blocker");
    cfg.block_mccp = true;
    cfg.ready_heuristic = true;
    cfg.ready_min_secs = 0;
    let broker = RunningBroker::start(cfg).await.unwrap();

    let hdr = format!(
        "BROKER ATTACH v1 id=mccp_bot host=127.0.0.1 port={} ttl=30\r\n",
        mud_addr.port()
    );
    let (mut client, reply) = attach_raw(broker.tcp_addr(), &hdr).await;
    assert!(reply.starts_with("@BROKER OK FRESH "), "got: {reply}");

    // Client receives IAC WILL ECHO, IAC GA, BANNER, and AFTER_SPLIT — NEVER IAC WILL 86.
    let mut expected_client = vec![IAC, WILL, 1, IAC, GA];
    expected_client.extend_from_slice(b"BANNER\r\nAFTER_SPLIT\r\n");
    let mut got_client = vec![0u8; expected_client.len()];
    tokio::time::timeout(Duration::from_secs(3), client.read_exact(&mut got_client))
        .await
        .expect("timed out waiting for filtered upstream bytes")
        .unwrap();
    assert_eq!(got_client, expected_client);

    // Broker must have replied with two IAC DONT MCCP2 sequences upstream.
    let expected_dones = vec![IAC, DONT, TELOPT_MCCP2, IAC, DONT, TELOPT_MCCP2];
    let mut saw_dones = false;
    for _ in 0..40 {
        if *upstream_rx.lock().await == expected_dones {
            saw_dones = true;
            break;
        }
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
    assert!(
        saw_dones,
        "upstream did not receive expected IAC DONT MCCP2 replies: {:?}",
        *upstream_rx.lock().await
    );

    // Broker's own IAC DONT replies must NOT bump tx_bytes or falsely flip ready=true.
    let st = send_control_request(
        broker.control_sock(),
        &json!({"cmd": "status", "id": "mccp_bot"}),
    )
    .await
    .unwrap();
    assert_eq!(st["session"]["tx_bytes"], 0);
    assert_eq!(st["session"]["ready"], false);

    // Client sending IAC DO MCCP2 (whole and split byte-by-byte) is rewritten to IAC DONT MCCP2,
    // and plain `quit\r\n` flushes immediately without buffering.
    client
        .get_mut()
        .write_all(&[IAC, DO, TELOPT_MCCP2])
        .await
        .unwrap();
    client.get_mut().flush().await.unwrap();
    for byte in [IAC, DO, TELOPT_MCCP2] {
        client.get_mut().write_all(&[byte]).await.unwrap();
        client.get_mut().flush().await.unwrap();
        tokio::time::sleep(Duration::from_millis(15)).await;
    }
    client.get_mut().write_all(b"quit\r\n").await.unwrap();
    client.get_mut().flush().await.unwrap();

    let mut expected_total_rx = expected_dones;
    expected_total_rx.extend_from_slice(&[IAC, DONT, TELOPT_MCCP2, IAC, DONT, TELOPT_MCCP2]);
    expected_total_rx.extend_from_slice(b"quit\r\n");

    let mut matched = false;
    for _ in 0..60 {
        if *upstream_rx.lock().await == expected_total_rx {
            matched = true;
            break;
        }
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
    assert!(
        matched,
        "upstream did not receive rewritten IAC DONT MCCP2 + quit: {:?}",
        *upstream_rx.lock().await
    );

    broker.shutdown().await;
}

#[tokio::test]
async fn telnet_iac_ga_stripped_for_gb18030_tap_and_ready_patterns_only() {
    let mud = MockMudServer::start(b"").await;
    let mut cfg = test_config("iac_ga_gb18030");
    cfg.display_encoding = "gb18030".to_string();
    cfg.ready_patterns = vec!["太阳升起了".to_string()];
    cfg.ready_heuristic = false;
    let broker = RunningBroker::start(cfg).await.unwrap();

    let hdr = format!(
        "BROKER ATTACH v1 id=ga_bot host=127.0.0.1 port={}\r\n",
        mud.addr.port()
    );
    let (mut client, reply) = attach_raw(broker.tcp_addr(), &hdr).await;
    assert!(reply.starts_with("@BROKER OK FRESH "), "got: {reply}");

    let mut tap_gb = open_tap_stream(broker.control_sock(), "ga_bot", Some("gb18030"), 0)
        .await
        .unwrap();
    let mut tap_raw = open_tap_stream(broker.control_sock(), "ga_bot", Some("raw"), 0)
        .await
        .unwrap();
    let mut init = String::new();
    tap_gb.read_line(&mut init).await.unwrap();
    init.clear();
    tap_raw.read_line(&mut init).await.unwrap();

    let (gb_hello, _, _) = encoding_rs::GB18030.encode("你好世界\r\n");
    let (gb_sun, _, _) = encoding_rs::GB18030.encode("太阳升起了\r\n");

    // Chunk 1: `> \xff\xf9` immediately followed by GB18030 Chinese in one chunk.
    let mut chunk1 = Vec::new();
    chunk1.extend_from_slice(b"> ");
    chunk1.extend_from_slice(&[IAC, GA]);
    chunk1.extend_from_slice(&gb_hello);

    // Chunks 2 & 3: `> \xff\xf9` split right between 0xFF and 0xF9 before GB18030 Chinese.
    let chunk2 = vec![b'>', b' ', IAC];
    let mut chunk3 = vec![GA];
    chunk3.extend_from_slice(&gb_sun);

    let mut expected_raw = Vec::new();
    expected_raw.extend_from_slice(&chunk1);
    expected_raw.extend_from_slice(&chunk2);
    expected_raw.extend_from_slice(&chunk3);

    mud.push(chunk1);
    tokio::time::sleep(Duration::from_millis(25)).await;
    mud.push(chunk2);
    tokio::time::sleep(Duration::from_millis(25)).await;
    mud.push(chunk3);

    // 1. Raw TCP client receives exact untouched wire bytes including IAC GA.
    let mut got_client = vec![0u8; expected_raw.len()];
    tokio::time::timeout(Duration::from_secs(2), client.read_exact(&mut got_client))
        .await
        .unwrap()
        .unwrap();
    assert_eq!(got_client, expected_raw);

    // 2. ReadyPatternMatcher cleanly decoded GB18030 after stripping split IAC GA.
    let mut is_ready = false;
    for _ in 0..40 {
        let st = send_control_request(
            broker.control_sock(),
            &json!({"cmd": "status", "id": "ga_bot"}),
        )
        .await
        .unwrap();
        if st["session"]["ready"] == true {
            is_ready = true;
            break;
        }
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
    assert!(
        is_ready,
        "ready_patterns failed to match GB18030 text after split IAC GA"
    );

    // 3. Live `tap --encoding gb18030` decodes exact UTF-8 with ZERO byte-shift and ZERO U+FFFD.
    let expected_text = "> 你好世界\r\n> 太阳升起了\r\n";
    let mut live_text = String::new();
    while live_text.len() < expected_text.len() {
        let mut line = String::new();
        tokio::time::timeout(Duration::from_secs(2), tap_gb.read_line(&mut line))
            .await
            .unwrap()
            .unwrap();
        let evt: Value = serde_json::from_str(&line).unwrap();
        if evt["type"] == "data" && evt["dir"] == "rx" {
            live_text.push_str(evt["text"].as_str().unwrap());
        }
    }
    assert_eq!(live_text, expected_text);
    assert!(!live_text.contains('\u{FFFD}'));

    // 4. Live `tap --encoding raw` retains exact wire bytes including IAC GA.
    let mut live_raw = Vec::new();
    while live_raw.len() < expected_raw.len() {
        let mut line = String::new();
        tokio::time::timeout(Duration::from_secs(2), tap_raw.read_line(&mut line))
            .await
            .unwrap()
            .unwrap();
        let evt: Value = serde_json::from_str(&line).unwrap();
        if evt["type"] == "data" && evt["dir"] == "rx" {
            let bytes = base64::engine::general_purpose::STANDARD
                .decode(evt["b64"].as_str().unwrap())
                .unwrap();
            live_raw.extend_from_slice(&bytes);
        }
    }
    assert_eq!(live_raw, expected_raw);

    // 5. Replay `tap --encoding gb18030 --replay 4096` also strips IAC GA cleanly.
    let mut tap_replay = open_tap_stream(broker.control_sock(), "ga_bot", Some("gb18030"), 4096)
        .await
        .unwrap();
    let mut r_init = String::new();
    tap_replay.read_line(&mut r_init).await.unwrap();
    let mut r_data = String::new();
    tokio::time::timeout(Duration::from_secs(2), tap_replay.read_line(&mut r_data))
        .await
        .unwrap()
        .unwrap();
    let r_evt: Value = serde_json::from_str(&r_data).unwrap();
    assert_eq!(r_evt["type"], "data");
    assert_eq!(r_evt["dir"], "rx");
    assert_eq!(r_evt["text"].as_str().unwrap(), expected_text);
    assert!(!r_evt["text"].as_str().unwrap().contains('\u{FFFD}'));

    broker.shutdown().await;
}

/// Helper: connects raw `TcpStream` to broker, sends attach header, and reads exactly the single
/// `@BROKER ...` reply line (1 byte at a time so no subsequent upstream bytes are buffered).
async fn attach_unbuffered(addr: SocketAddr, header_line: &str) -> (TcpStream, String) {
    let mut stream = TcpStream::connect(addr).await.unwrap();
    let _ = stream.set_nodelay(true);
    stream.write_all(header_line.as_bytes()).await.unwrap();
    stream.flush().await.unwrap();
    let mut reply = Vec::new();
    let mut b = [0u8; 1];
    loop {
        let n = tokio::time::timeout(Duration::from_secs(2), stream.read(&mut b))
            .await
            .expect("timed out reading broker handshake reply")
            .unwrap();
        assert!(n > 0, "unexpected EOF during broker handshake");
        reply.push(b[0]);
        if b[0] == b'\n' {
            break;
        }
    }
    (stream, String::from_utf8(reply).unwrap())
}

#[tokio::test]
async fn mss_tail_coalescer_merges_split_lines_without_delaying_short_prompts() {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let mud_addr = listener.local_addr().unwrap();

    let step1_go = Arc::new(Notify::new());
    let step2_go = Arc::new(Notify::new());
    let step3_go = Arc::new(Notify::new());
    let step4_go = Arc::new(Notify::new());

    let s1 = Arc::clone(&step1_go);
    let s2 = Arc::clone(&step2_go);
    let s3 = Arc::clone(&step3_go);
    let s4 = Arc::clone(&step4_go);

    let prefix1: Vec<u8> = format!("{}\r\n", "A".repeat(1436)).into_bytes();
    assert_eq!(prefix1.len(), 1438);
    let mut seg1 = prefix1.clone();
    seg1.extend_from_slice(b"SPLIT_HEAD");
    assert_eq!(seg1.len(), 1448);

    let prompt: &'static [u8] = b"Please input encoding: ";

    let prefix3: Vec<u8> = format!("{}\r\n", "B".repeat(1435)).into_bytes();
    assert_eq!(prefix3.len(), 1437);
    let mut seg3 = prefix3.clone();
    seg3.extend_from_slice(b"ORPHAN_TAIL");
    assert_eq!(seg3.len(), 1448);

    let prefix4: Vec<u8> = format!("{}\r\n", "C".repeat(1438)).into_bytes();
    assert_eq!(prefix4.len(), 1440);
    let mut seg4 = prefix4.clone();
    seg4.extend_from_slice(b"EOF_TAIL");
    assert_eq!(seg4.len(), 1448);

    let seg1_srv = seg1.clone();
    let seg3_srv = seg3.clone();
    let seg4_srv = seg4.clone();

    tokio::spawn(async move {
        let Ok((mut stream, _)) = listener.accept().await else {
            return;
        };
        let _ = stream.set_nodelay(true);

        // Step 1: 1,448-byte segment ending mid-line, 100ms gap, then tail completion.
        s1.notified().await;
        stream.write_all(&seg1_srv).await.unwrap();
        stream.flush().await.unwrap();
        tokio::time::sleep(Duration::from_millis(100)).await;
        stream.write_all(b"_TAIL\r\n").await.unwrap();
        stream.flush().await.unwrap();

        // Step 2: short newline-less login prompt.
        s2.notified().await;
        stream.write_all(prompt).await.unwrap();
        stream.flush().await.unwrap();

        // Step 3: 1,448-byte segment ending mid-line with no follow-up (flushes on timer).
        s3.notified().await;
        stream.write_all(&seg3_srv).await.unwrap();
        stream.flush().await.unwrap();

        // Step 4: 1,448-byte segment ending mid-line followed quickly by upstream EOF.
        s4.notified().await;
        stream.write_all(&seg4_srv).await.unwrap();
        stream.flush().await.unwrap();
        tokio::time::sleep(Duration::from_millis(30)).await;
        let _ = stream.shutdown().await;
    });

    let mut cfg = test_config("mss_coalesce");
    cfg.mss_coalesce_ms = 250;
    let broker = RunningBroker::start(cfg).await.unwrap();

    let hdr = format!(
        "BROKER ATTACH v1 id=mss_bot host=127.0.0.1 port={} ttl=30\r\n",
        mud_addr.port()
    );
    let (mut client, reply) = attach_unbuffered(broker.tcp_addr(), &hdr).await;
    assert!(reply.starts_with("@BROKER OK FRESH "), "got: {reply}");

    let mut tmp = [0u8; 4096];

    // 1. Saturated 1,448-byte chunk: complete prefix delivered immediately; split line coalesced
    // into one single read once `_TAIL\r\n` arrives 100ms later.
    let t0 = Instant::now();
    step1_go.notify_one();
    let mut got_prefix1 = Vec::with_capacity(prefix1.len());
    while got_prefix1.len() < prefix1.len() {
        let n = tokio::time::timeout(Duration::from_secs(1), client.read(&mut tmp))
            .await
            .expect("timed out reading step1 prefix")
            .unwrap();
        assert!(n > 0);
        got_prefix1.extend_from_slice(&tmp[..n]);
    }
    let prefix1_elapsed = t0.elapsed();
    assert_eq!(
        got_prefix1, prefix1,
        "first delivery must stop at last newline without leaking SPLIT_HEAD"
    );
    assert!(
        prefix1_elapsed < Duration::from_millis(75),
        "prefix1 was delayed ({prefix1_elapsed:?}); expected immediate delivery"
    );

    let n = tokio::time::timeout(Duration::from_secs(1), client.read(&mut tmp))
        .await
        .expect("timed out reading coalesced split line")
        .unwrap();
    let coalesced_elapsed = t0.elapsed();
    assert_eq!(
        &tmp[..n],
        b"SPLIT_HEAD_TAIL\r\n",
        "expected SPLIT_HEAD + _TAIL\\r\\n as one coalesced read"
    );
    assert!(
        coalesced_elapsed >= Duration::from_millis(80)
            && coalesced_elapsed < Duration::from_millis(230),
        "unexpected coalesced arrival time: {coalesced_elapsed:?}"
    );

    // 2. Short newline-less prompt arrives with zero coalescing delay (< 50ms << 250ms).
    let t1 = Instant::now();
    step2_go.notify_one();
    let n = tokio::time::timeout(Duration::from_secs(1), client.read(&mut tmp))
        .await
        .expect("timed out reading short prompt")
        .unwrap();
    let prompt_elapsed = t1.elapsed();
    assert_eq!(&tmp[..n], prompt);
    assert!(
        prompt_elapsed < Duration::from_millis(50),
        "short prompt was delayed ({prompt_elapsed:?}); expected < 50ms"
    );

    // 3. Unfollowed held tail flushes automatically when `mss_coalesce_ms` fires.
    let t2 = Instant::now();
    step3_go.notify_one();
    let mut got_prefix3 = Vec::with_capacity(prefix3.len());
    while got_prefix3.len() < prefix3.len() {
        let n = tokio::time::timeout(Duration::from_secs(1), client.read(&mut tmp))
            .await
            .expect("timed out reading step3 prefix")
            .unwrap();
        assert!(n > 0);
        got_prefix3.extend_from_slice(&tmp[..n]);
    }
    assert_eq!(got_prefix3, prefix3);
    assert!(t2.elapsed() < Duration::from_millis(75));

    let n = tokio::time::timeout(Duration::from_secs(1), client.read(&mut tmp))
        .await
        .expect("timed out waiting for deadline tail flush")
        .unwrap();
    let deadline_elapsed = t2.elapsed();
    assert_eq!(&tmp[..n], b"ORPHAN_TAIL");
    assert!(
        deadline_elapsed >= Duration::from_millis(200)
            && deadline_elapsed < Duration::from_millis(600),
        "unexpected deadline flush timing: {deadline_elapsed:?}"
    );

    // 4. Upstream EOF flushes held tail immediately before propagating client EOF.
    let t3 = Instant::now();
    step4_go.notify_one();
    let mut got_prefix4 = Vec::with_capacity(prefix4.len());
    while got_prefix4.len() < prefix4.len() {
        let n = tokio::time::timeout(Duration::from_secs(1), client.read(&mut tmp))
            .await
            .expect("timed out reading step4 prefix")
            .unwrap();
        assert!(n > 0);
        got_prefix4.extend_from_slice(&tmp[..n]);
    }
    assert_eq!(got_prefix4, prefix4);

    let mut eof_rest = Vec::new();
    loop {
        let n = tokio::time::timeout(Duration::from_secs(1), client.read(&mut tmp))
            .await
            .expect("timed out waiting for EOF tail flush")
            .unwrap();
        if n == 0 {
            break;
        }
        eof_rest.extend_from_slice(&tmp[..n]);
    }
    let eof_elapsed = t3.elapsed();
    assert_eq!(eof_rest, b"EOF_TAIL");
    assert!(
        eof_elapsed < Duration::from_millis(180),
        "upstream EOF waited too long ({eof_elapsed:?}) before flushing pending tail"
    );

    broker.shutdown().await;
}

#[tokio::test]
async fn ctl_tap_exits_cleanly_on_broken_pipe() {
    use std::io::{BufRead as _, Read as _};
    use std::process::Stdio;

    let mud = MockMudServer::start(b"INIT_OK\r\n").await;
    let cfg = test_config("ctl_epipe");
    let broker = RunningBroker::start(cfg).await.unwrap();

    let hdr = format!(
        "BROKER ATTACH v1 id=pipe_bot host=127.0.0.1 port={} ttl=30\r\n",
        mud.addr.port()
    );
    let (mut client, reply) = attach_raw(broker.tcp_addr(), &hdr).await;
    assert!(reply.starts_with("@BROKER OK FRESH "), "got: {reply}");
    assert_eq!(
        read_line_timeout(&mut client, 2000).await.unwrap(),
        "INIT_OK\r\n"
    );

    let bin = env!("CARGO_BIN_EXE_mud-broker").to_string();
    let sock = broker.control_sock().to_path_buf();

    // 1. NDJSON `ctl tap` piped to a consumer that closes stdout after the first frame.
    let mut child = Command::new(&bin)
        .args(["ctl", "--sock"])
        .arg(&sock)
        .args(["tap", "pipe_bot", "--encoding", "utf8"])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn mud-broker ctl tap");

    let stdout = child.stdout.take().unwrap();
    let first_line = tokio::task::spawn_blocking(move || {
        let mut r = std::io::BufReader::new(stdout);
        let mut line = String::new();
        r.read_line(&mut line).expect("read first tap frame");
        drop(r); // Close pipe read end -> subsequent writes hit EPIPE.
        line
    })
    .await
    .unwrap();
    let attached: Value = serde_json::from_str(first_line.trim()).unwrap();
    assert_eq!(attached["type"], "attached");

    // Push upstream traffic so `ctl tap` writes to the closed stdout pipe and exits cleanly.
    for i in 0..5 {
        mud.push(format!("AFTER_CLOSE_{i}\r\n").into_bytes());
        tokio::time::sleep(Duration::from_millis(20)).await;
    }

    let (status, stderr) = tokio::time::timeout(
        Duration::from_secs(3),
        tokio::task::spawn_blocking(move || {
            let mut err_buf = String::new();
            if let Some(mut err) = child.stderr.take() {
                let _ = err.read_to_string(&mut err_buf);
            }
            let st = child.wait().expect("wait ctl tap");
            (st, err_buf)
        }),
    )
    .await
    .expect("ctl tap did not exit promptly after stdout BrokenPipe")
    .unwrap();
    assert_eq!(
        status.code(),
        Some(0),
        "ctl tap should exit 0 on BrokenPipe, got {status:?}, stderr={stderr:?}"
    );
    assert!(
        stderr.is_empty(),
        "ctl tap should emit no stderr noise on BrokenPipe, got: {stderr:?}"
    );

    // Wait for broker to clean up Subtest 1's tap subscription before starting Subtest 2.
    for _ in 0..40 {
        mud.push(b"FLUSH_TAP_1\r\n".to_vec());
        let st = send_control_request(
            broker.control_sock(),
            &json!({"cmd": "status", "id": "pipe_bot"}),
        )
        .await
        .unwrap();
        if st["session"]["taps"].as_u64() == Some(0) {
            break;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }

    // 2. `--text` mode `ctl tap` closes cleanly on BrokenPipe too.
    let mut child_txt = Command::new(&bin)
        .args(["ctl", "--sock"])
        .arg(&sock)
        .args(["tap", "pipe_bot", "--encoding", "utf8", "--text"])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .expect("spawn mud-broker ctl tap --text");

    let stdout_txt = child_txt.stdout.take().unwrap();
    let read_handle = tokio::task::spawn_blocking(move || {
        let mut r = std::io::BufReader::new(stdout_txt);
        let mut line = String::new();
        r.read_line(&mut line).expect("read first text line");
        drop(r); // Close pipe read end.
        line
    });

    // Wait deterministically until `ctl tap --text` is subscribed before pushing lines.
    for _ in 0..80 {
        let st = send_control_request(
            broker.control_sock(),
            &json!({"cmd": "status", "id": "pipe_bot"}),
        )
        .await
        .unwrap();
        if st["session"]["taps"].as_u64().unwrap_or(0) >= 1 {
            break;
        }
        tokio::time::sleep(Duration::from_millis(20)).await;
    }
    mud.push(b"FIRST_TEXT_LINE\r\n".to_vec());
    let got_txt = tokio::time::timeout(Duration::from_secs(3), read_handle)
        .await
        .expect("timed out reading first text line")
        .unwrap();
    assert_eq!(got_txt, "FIRST_TEXT_LINE\r\n");

    for i in 0..5 {
        mud.push(format!("TEXT_AFTER_CLOSE_{i}\r\n").into_bytes());
        tokio::time::sleep(Duration::from_millis(20)).await;
    }

    let (status_txt, stderr_txt) = tokio::time::timeout(
        Duration::from_secs(3),
        tokio::task::spawn_blocking(move || {
            let mut err_buf = String::new();
            if let Some(mut err) = child_txt.stderr.take() {
                let _ = err.read_to_string(&mut err_buf);
            }
            let st = child_txt.wait().expect("wait ctl tap --text");
            (st, err_buf)
        }),
    )
    .await
    .expect("ctl tap --text did not exit promptly after stdout BrokenPipe")
    .unwrap();
    assert_eq!(
        status_txt.code(),
        Some(0),
        "ctl tap --text should exit 0 on BrokenPipe, got {status_txt:?}, stderr={stderr_txt:?}"
    );
    assert!(
        stderr_txt.is_empty(),
        "ctl tap --text should emit no stderr noise on BrokenPipe, got: {stderr_txt:?}"
    );

    broker.shutdown().await;
}

fn temp_work_dir(tag: &str) -> PathBuf {
    let n = TEST_COUNTER.fetch_add(1, Ordering::Relaxed);
    let pid = std::process::id();
    let dir = std::env::temp_dir().join(format!("mud_broker_pool_e2e_{pid}_{n}_{tag}"));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

/// Counting SOCKS5 mock proxy server (RFC 1928 + optional RFC 1929 Username/Password).
async fn start_counting_socks5_proxy(
    expected_auth: Option<(&'static str, &'static str)>,
) -> (SocketAddr, Arc<AtomicUsize>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let accepts = Arc::new(AtomicUsize::new(0));
    let accepts_bg = Arc::clone(&accepts);

    tokio::spawn(async move {
        while let Ok((mut client, _)) = listener.accept().await {
            accepts_bg.fetch_add(1, Ordering::SeqCst);
            tokio::spawn(async move {
                let mut hdr = [0u8; 2];
                if client.read_exact(&mut hdr).await.is_err() || hdr[0] != 0x05 {
                    return;
                }
                let mut methods = vec![0u8; hdr[1] as usize];
                if client.read_exact(&mut methods).await.is_err() {
                    return;
                }
                if let Some((exp_user, exp_pass)) = expected_auth {
                    if !methods.contains(&0x02) {
                        let _ = client.write_all(&[0x05, 0xFF]).await;
                        return;
                    }
                    let _ = client.write_all(&[0x05, 0x02]).await;
                    let mut u_hdr = [0u8; 2];
                    if client.read_exact(&mut u_hdr).await.is_err() || u_hdr[0] != 0x01 {
                        return;
                    }
                    let mut user = vec![0u8; u_hdr[1] as usize];
                    if client.read_exact(&mut user).await.is_err() {
                        return;
                    }
                    let mut p_len = [0u8; 1];
                    if client.read_exact(&mut p_len).await.is_err() {
                        return;
                    }
                    let mut pass = vec![0u8; p_len[0] as usize];
                    if client.read_exact(&mut pass).await.is_err() {
                        return;
                    }
                    if user != exp_user.as_bytes() || pass != exp_pass.as_bytes() {
                        let _ = client.write_all(&[0x01, 0x01]).await;
                        return;
                    }
                    let _ = client.write_all(&[0x01, 0x00]).await;
                } else {
                    if !methods.contains(&0x00) {
                        let _ = client.write_all(&[0x05, 0xFF]).await;
                        return;
                    }
                    let _ = client.write_all(&[0x05, 0x00]).await;
                }

                let mut req = [0u8; 4];
                if client.read_exact(&mut req).await.is_err() || req[0] != 0x05 || req[1] != 0x01 {
                    return;
                }
                let host = match req[3] {
                    0x01 => {
                        let mut ip = [0u8; 4];
                        if client.read_exact(&mut ip).await.is_err() {
                            return;
                        }
                        std::net::Ipv4Addr::from(ip).to_string()
                    }
                    0x03 => {
                        let mut len = [0u8; 1];
                        if client.read_exact(&mut len).await.is_err() {
                            return;
                        }
                        let mut name = vec![0u8; len[0] as usize];
                        if client.read_exact(&mut name).await.is_err() {
                            return;
                        }
                        String::from_utf8_lossy(&name).into_owned()
                    }
                    _ => return,
                };
                let mut port_b = [0u8; 2];
                if client.read_exact(&mut port_b).await.is_err() {
                    return;
                }
                let port = u16::from_be_bytes(port_b);

                match TcpStream::connect((host.as_str(), port)).await {
                    Ok(mut upstream) => {
                        let _ = client
                            .write_all(&[0x05, 0x00, 0x00, 0x01, 127, 0, 0, 1, 0, 0])
                            .await;
                        let _ = client.flush().await;
                        let _ = tokio::io::copy_bidirectional(&mut client, &mut upstream).await;
                    }
                    Err(_) => {
                        let _ = client
                            .write_all(&[0x05, 0x05, 0x00, 0x01, 0, 0, 0, 0, 0, 0])
                            .await;
                    }
                }
            });
        }
    });

    (addr, accepts)
}

/// Counting HTTP CONNECT mock proxy that can toggle between 502 failure and 200 success.
async fn start_toggleable_http_proxy(
    expected_auth: Option<(&'static str, &'static str)>,
    fail_mode: Arc<AtomicBool>,
) -> (SocketAddr, Arc<AtomicUsize>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let accepts = Arc::new(AtomicUsize::new(0));
    let accepts_bg = Arc::clone(&accepts);
    let expected_hdr = expected_auth.map(|(u, p)| {
        let token = base64::engine::general_purpose::STANDARD.encode(format!("{u}:{p}"));
        format!("Basic {token}")
    });

    tokio::spawn(async move {
        while let Ok((mut client, _)) = listener.accept().await {
            accepts_bg.fetch_add(1, Ordering::SeqCst);
            let fail = Arc::clone(&fail_mode);
            let expected_hdr = expected_hdr.clone();
            tokio::spawn(async move {
                let mut hdr = Vec::new();
                let mut b = [0u8; 1];
                while !hdr.ends_with(b"\r\n\r\n") {
                    if client.read(&mut b).await.unwrap_or(0) == 0 {
                        return;
                    }
                    hdr.push(b[0]);
                }
                if fail.load(Ordering::SeqCst) {
                    let _ = client.write_all(b"HTTP/1.1 502 Bad Gateway\r\n\r\n").await;
                    return;
                }
                let text = String::from_utf8_lossy(&hdr);
                let mut lines = text.split("\r\n");
                let first = lines.next().unwrap_or("");
                let mut parts = first.split_whitespace();
                let method = parts.next().unwrap_or("");
                let target = parts.next().unwrap_or("");
                if method != "CONNECT" || target.is_empty() {
                    let _ = client.write_all(b"HTTP/1.1 400 Bad Request\r\n\r\n").await;
                    return;
                }
                if let Some(expected) = expected_hdr {
                    let mut got = None;
                    for line in lines {
                        if let Some((k, v)) = line.split_once(':') {
                            if k.eq_ignore_ascii_case("Proxy-Authorization") {
                                got = Some(v.trim().to_string());
                            }
                        }
                    }
                    if got.as_deref() != Some(expected.as_str()) {
                        let _ = client
                            .write_all(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
                            .await;
                        return;
                    }
                }
                match TcpStream::connect(target).await {
                    Ok(mut upstream) => {
                        let _ = client
                            .write_all(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                            .await;
                        let _ = client.flush().await;
                        let _ = tokio::io::copy_bidirectional(&mut client, &mut upstream).await;
                    }
                    Err(_) => {
                        let _ = client.write_all(b"HTTP/1.1 502 Bad Gateway\r\n\r\n").await;
                    }
                }
            });
        }
    });

    (addr, accepts)
}

#[tokio::test]
async fn proxy_chain_pool_round_robin_nodes_file_and_redaction() {
    let mud = MockMudServer::start(b"CHAIN_BANNER\r\n").await;
    let (socks1, c1) = start_counting_socks5_proxy(Some(("user_alpha", "pass_alpha"))).await;
    let (socks2, c2) = start_counting_socks5_proxy(Some(("user_beta", "pass_beta"))).await;
    let (http3, c3) = start_toggleable_http_proxy(
        Some(("user_gamma", "pass_gamma")),
        Arc::new(AtomicBool::new(false)),
    )
    .await;

    let work = temp_work_dir("proxy_chain");
    let inv_dir = work.join("inventory");
    let gen_dir = work.join("generated");
    std::fs::create_dir_all(&inv_dir).unwrap();
    std::fs::create_dir_all(&gen_dir).unwrap();

    // Relative `../inventory/proxies.txt` with comments, blanks, host:port:user:pass, and URLs.
    std::fs::write(
        inv_dir.join("proxies.txt"),
        format!(
            "# comment\n\n{}:user_alpha:pass_alpha\nsocks5://user_beta:pass_beta@{}\nhttp://user_gamma:pass_gamma@{}\n",
            socks1, socks2, http3
        ),
    )
    .unwrap();

    let pools_file = gen_dir.join("broker-pools.toml");
    std::fs::write(
        &pools_file,
        r#"
[pools.chain_pool]
kind = "proxy_chain"
connector = "socks5"
strategy = "round_robin"
nodes_file = "../inventory/proxies.txt"
max_fails = 3
fail_timeout_secs = 30
"#,
    )
    .unwrap();

    let mut cfg = test_config("proxy_chain_rr");
    cfg.pools_file = Some(pools_file);
    let broker = RunningBroker::start(cfg).await.unwrap();

    // Unknown pool must return UNKNOWN_POOL.
    let (_, err_reply) = attach_raw(
        broker.tcp_addr(),
        &format!(
            "BROKER ATTACH v1 id=bad_p host=127.0.0.1 port={} proxy=pool:no_such_pool\r\n",
            mud.addr.port()
        ),
    )
    .await;
    assert!(
        err_reply.starts_with("@BROKER ERR UNKNOWN_POOL "),
        "expected UNKNOWN_POOL, got: {err_reply}"
    );

    // Attach 3 bots -> round-robin distributes 1 per proxy node.
    let mut clients = Vec::new();
    for i in 1..=3 {
        let (mut cli, reply) = attach_raw(
            broker.tcp_addr(),
            &format!(
                "BROKER ATTACH v1 id=cbot_{i} host=127.0.0.1 port={} proxy=pool:chain_pool\r\n",
                mud.addr.port()
            ),
        )
        .await;
        assert!(
            reply.starts_with(&format!("@BROKER OK FRESH session=cbot_{i} ")),
            "unexpected reply: {reply}"
        );
        assert_eq!(
            read_line_timeout(&mut cli, 2000).await.unwrap(),
            "CHAIN_BANNER\r\n"
        );
        cli.get_mut()
            .write_all(format!("hello_{i}\r\n").as_bytes())
            .await
            .unwrap();
        assert_eq!(
            read_line_timeout(&mut cli, 2000).await.unwrap(),
            format!("ECHO:hello_{i}\r\n")
        );
        clients.push(cli);
    }

    assert_eq!(c1.load(Ordering::SeqCst), 1);
    assert_eq!(c2.load(Ordering::SeqCst), 1);
    assert_eq!(c3.load(Ordering::SeqCst), 1);

    // Verify `ctl pools`, `ctl list`, and `ctl status` expose metadata with ZERO credentials.
    let pools_resp = send_control_request(broker.control_sock(), &json!({"cmd": "pools"}))
        .await
        .unwrap();
    let list_resp = send_control_request(broker.control_sock(), &json!({"cmd": "list"}))
        .await
        .unwrap();
    let status_resp = send_control_request(
        broker.control_sock(),
        &json!({"cmd": "status", "id": "cbot_1"}),
    )
    .await
    .unwrap();

    assert_eq!(pools_resp["ok"], true);
    assert_eq!(pools_resp["generation"], 1);
    assert!(pools_resp["reloaded_at"].as_u64().unwrap_or(0) > 0);
    let pool = &pools_resp["pools"][0];
    assert_eq!(pool["name"], "chain_pool");
    assert_eq!(pool["kind"], "proxy_chain");
    assert_eq!(pool["strategy"], "round_robin");
    assert_eq!(pool["total_nodes"], 3);
    assert_eq!(pool["healthy_nodes"], 3);
    assert_eq!(pool["available_nodes"], 3);
    assert_eq!(pool["active_conns"], 3);
    assert_eq!(status_resp["session"]["pool"], "chain_pool");
    assert!(status_resp["session"]["pool_node"].is_string());

    for payload in [
        pools_resp.to_string(),
        list_resp.to_string(),
        status_resp.to_string(),
    ] {
        for secret in [
            "user_alpha",
            "pass_alpha",
            "user_beta",
            "pass_beta",
            "user_gamma",
            "pass_gamma",
        ] {
            assert!(
                !payload.contains(secret),
                "control output leaked secret `{secret}`: {payload}"
            );
        }
    }

    drop(clients);
    broker.shutdown().await;
    let _ = std::fs::remove_dir_all(&work);
}

#[tokio::test]
async fn forwarder_pool_least_conn_max_conns_exhausted_and_raii_exit_paths() {
    let fwd1 = MockMudServer::start(b"FWD1\r\n").await;
    let fwd2 = MockMudServer::start(b"FWD2\r\n").await;

    // Reserve a refusing port to test RAII lease release on dial failure.
    let dead_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let dead_addr = dead_listener.local_addr().unwrap();
    drop(dead_listener);

    let mut cfg = test_config("fwd_pool_raii");
    cfg.ready_patterns = vec!["LOGGED_IN".to_string()];
    cfg.pools.insert(
        "fwd_pool".to_string(),
        PoolConfig {
            kind: PoolKind::Forwarder,
            connector: None,
            strategy: Some(PoolStrategy::LeastConn),
            nodes_file: None,
            default_max_conns: 1,
            max_fails: 3,
            fail_timeout_secs: 30,
            nodes: vec![
                PoolNodeConfig {
                    name: Some("node-1".to_string()),
                    addr: SecretString::new(fwd1.addr.to_string()),
                    max_conns: None,
                },
                PoolNodeConfig {
                    name: Some("node-2".to_string()),
                    addr: SecretString::new(fwd2.addr.to_string()),
                    max_conns: None,
                },
            ],
        },
    );
    cfg.pools.insert(
        "dead_pool".to_string(),
        PoolConfig {
            kind: PoolKind::Forwarder,
            connector: None,
            strategy: None,
            nodes_file: None,
            default_max_conns: 1,
            max_fails: 3,
            fail_timeout_secs: 30,
            nodes: vec![PoolNodeConfig {
                name: Some("dead-1".to_string()),
                addr: SecretString::new(dead_addr.to_string()),
                max_conns: None,
            }],
        },
    );

    let broker = RunningBroker::start(cfg).await.unwrap();

    // Exit path 1: dial failure immediately releases RAII lease.
    let (_, dead_reply) = attach_raw(
        broker.tcp_addr(),
        "BROKER ATTACH v1 id=dead_bot host=127.0.0.1 port=18888 proxy=pool:dead_pool\r\n",
    )
    .await;
    assert!(
        dead_reply.starts_with("@BROKER ERR UPSTREAM_DIAL_FAILED "),
        "expected dial failure, got: {dead_reply}"
    );
    let snap_dead = send_control_request(broker.control_sock(), &json!({"cmd": "pools"}))
        .await
        .unwrap();
    let dead_pool = snap_dead["pools"]
        .as_array()
        .unwrap()
        .iter()
        .find(|p| p["name"] == "dead_pool")
        .unwrap();
    assert_eq!(dead_pool["active_conns"], 0);
    assert_eq!(dead_pool["nodes"][0]["total_dials"], 1);
    assert_eq!(dead_pool["nodes"][0]["total_fails"], 1);

    // Fill both slots of fwd_pool (`default_max_conns = 1`).
    let (mut cli_a, r_a) = attach_raw(
        broker.tcp_addr(),
        "BROKER ATTACH v1 id=bot_a host=127.0.0.1 port=18888 proxy=pool:fwd_pool\r\n",
    )
    .await;
    assert!(r_a.starts_with("@BROKER OK FRESH session=bot_a "));
    let _ = read_line_timeout(&mut cli_a, 2000).await.unwrap();

    let (mut cli_b, r_b) = attach_raw(
        broker.tcp_addr(),
        "BROKER ATTACH v1 id=bot_b host=127.0.0.1 port=18888 proxy=pool:fwd_pool ttl=1\r\n",
    )
    .await;
    assert!(r_b.starts_with("@BROKER OK FRESH session=bot_b "));
    let _ = read_line_timeout(&mut cli_b, 2000).await.unwrap();

    assert_eq!(fwd1.accept_count(), 1);
    assert_eq!(fwd2.accept_count(), 1);

    // 3rd attach while both nodes at max_conns -> POOL_EXHAUSTED!
    let (_, r_c) = attach_raw(
        broker.tcp_addr(),
        "BROKER ATTACH v1 id=bot_c host=127.0.0.1 port=18888 proxy=pool:fwd_pool\r\n",
    )
    .await;
    assert!(
        r_c.starts_with("@BROKER ERR POOL_EXHAUSTED "),
        "expected POOL_EXHAUSTED, got: {r_c}"
    );

    let get_fwd_active = || async {
        let s = send_control_request(broker.control_sock(), &json!({"cmd": "pools"}))
            .await
            .unwrap();
        let p = s["pools"]
            .as_array()
            .unwrap()
            .iter()
            .find(|p| p["name"] == "fwd_pool")
            .unwrap();
        (
            p["active_conns"].as_u64().unwrap(),
            p["available_nodes"].as_u64().unwrap(),
        )
    };
    assert_eq!(get_fwd_active().await, (2, 0));

    // Exit path 2: `ctl close` releases lease synchronously before returning.
    let close_resp = send_control_request(
        broker.control_sock(),
        &json!({"cmd": "close", "id": "bot_a", "reason": "test_close"}),
    )
    .await
    .unwrap();
    assert_eq!(close_resp["closed"], true);
    assert_eq!(get_fwd_active().await, (1, 1));
    drop(cli_a);

    // Exit path 3: PreAuth client EOF closes upstream immediately and releases lease.
    let (mut cli_pre, r_pre) = attach_raw(
        broker.tcp_addr(),
        "BROKER ATTACH v1 id=bot_pre host=127.0.0.1 port=18888 proxy=pool:fwd_pool\r\n",
    )
    .await;
    assert!(r_pre.starts_with("@BROKER OK FRESH session=bot_pre "));
    let _ = read_line_timeout(&mut cli_pre, 2000).await.unwrap();
    assert_eq!(get_fwd_active().await, (2, 0));
    drop(cli_pre); // PreAuth disconnect!
    for _ in 0..40 {
        if get_fwd_active().await.0 == 1 {
            break;
        }
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
    assert_eq!(get_fwd_active().await, (1, 1));

    // Exit path 4: Upstream EOF (`quit`) closes immediately (never reconnects) and releases lease.
    let (mut cli_eof, r_eof) = attach_raw(
        broker.tcp_addr(),
        "BROKER ATTACH v1 id=bot_eof host=127.0.0.1 port=18888 proxy=pool:fwd_pool\r\n",
    )
    .await;
    assert!(r_eof.starts_with("@BROKER OK FRESH session=bot_eof "));
    let _ = read_line_timeout(&mut cli_eof, 2000).await.unwrap();
    assert_eq!(get_fwd_active().await, (2, 0));
    cli_eof.get_mut().write_all(b"quit\r\n").await.unwrap();
    assert_eq!(
        read_line_timeout(&mut cli_eof, 2000).await.unwrap(),
        "BYE\r\n"
    );
    assert!(read_line_timeout(&mut cli_eof, 2000).await.is_none());
    assert_eq!(get_fwd_active().await, (1, 1));

    // Exit path 5: Detach TTL expiry closes upstream and releases lease.
    cli_b.get_mut().write_all(b"login\r\n").await.unwrap();
    assert_eq!(
        read_line_timeout(&mut cli_b, 2000).await.unwrap(),
        "LOGGED_IN\r\n"
    );
    drop(cli_b); // Ready session enters Detached(1s) -> lease held while Detached.
    tokio::time::sleep(Duration::from_millis(150)).await;
    assert_eq!(get_fwd_active().await, (1, 1));

    for _ in 0..60 {
        if get_fwd_active().await.0 == 0 {
            break;
        }
        tokio::time::sleep(Duration::from_millis(50)).await;
    }
    assert_eq!(get_fwd_active().await, (0, 2));

    broker.shutdown().await;
}

#[tokio::test]
async fn circuit_breaker_dial_failover_cooldown_and_half_open_recovery() {
    let mud = MockMudServer::start(b"CB_BANNER\r\n").await;

    let dead_listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let dead_addr = dead_listener.local_addr().unwrap();
    drop(dead_listener);

    let toggle_fail = Arc::new(AtomicBool::new(true));
    let (toggle_proxy_addr, toggle_accepts) =
        start_toggleable_http_proxy(None, Arc::clone(&toggle_fail)).await;

    let mut cfg = test_config("cb_failover");
    cfg.pools.insert(
        "cb_fwd".to_string(),
        PoolConfig {
            kind: PoolKind::Forwarder,
            connector: None,
            strategy: Some(PoolStrategy::RoundRobin),
            nodes_file: None,
            default_max_conns: 0,
            max_fails: 2,
            fail_timeout_secs: 30,
            nodes: vec![
                PoolNodeConfig {
                    name: Some("bad-node".to_string()),
                    addr: SecretString::new(dead_addr.to_string()),
                    max_conns: None,
                },
                PoolNodeConfig {
                    name: Some("good-node".to_string()),
                    addr: SecretString::new(mud.addr.to_string()),
                    max_conns: None,
                },
            ],
        },
    );
    cfg.pools.insert(
        "all_cooling".to_string(),
        PoolConfig {
            kind: PoolKind::ProxyChain,
            connector: Some("http".to_string()),
            strategy: Some(PoolStrategy::RoundRobin),
            nodes_file: None,
            default_max_conns: 0,
            max_fails: 1,
            fail_timeout_secs: 30,
            nodes: vec![PoolNodeConfig {
                name: Some("flaky-proxy".to_string()),
                addr: SecretString::new(toggle_proxy_addr.to_string()),
                max_conns: None,
            }],
        },
    );

    let broker = RunningBroker::start(cfg).await.unwrap();

    // Dial 1: RR picks bad-node -> fails (fail #1) -> automatic failover picks good-node -> OK!
    let (mut c1, r1) = attach_raw(
        broker.tcp_addr(),
        "BROKER ATTACH v1 id=cb1 host=127.0.0.1 port=18888 proxy=pool:cb_fwd\r\n",
    )
    .await;
    assert!(r1.starts_with("@BROKER OK FRESH session=cb1 "), "got: {r1}");
    assert_eq!(
        read_line_timeout(&mut c1, 2000).await.unwrap(),
        "CB_BANNER\r\n"
    );

    // Dial 2: RR picks good-node directly.
    let (mut c2, r2) = attach_raw(
        broker.tcp_addr(),
        "BROKER ATTACH v1 id=cb2 host=127.0.0.1 port=18888 proxy=pool:cb_fwd\r\n",
    )
    .await;
    assert!(r2.starts_with("@BROKER OK FRESH session=cb2 "));
    assert_eq!(
        read_line_timeout(&mut c2, 2000).await.unwrap(),
        "CB_BANNER\r\n"
    );

    // Dial 3: RR wraps to bad-node -> fail #2 >= max_fails -> trips cooldown -> fails over to good-node!
    let (mut c3, r3) = attach_raw(
        broker.tcp_addr(),
        "BROKER ATTACH v1 id=cb3 host=127.0.0.1 port=18888 proxy=pool:cb_fwd\r\n",
    )
    .await;
    assert!(r3.starts_with("@BROKER OK FRESH session=cb3 "));
    assert_eq!(
        read_line_timeout(&mut c3, 2000).await.unwrap(),
        "CB_BANNER\r\n"
    );

    let snap = send_control_request(broker.control_sock(), &json!({"cmd": "pools"}))
        .await
        .unwrap();
    let cb_pool = snap["pools"]
        .as_array()
        .unwrap()
        .iter()
        .find(|p| p["name"] == "cb_fwd")
        .unwrap();
    assert_eq!(cb_pool["healthy_nodes"], 1);
    let bad_node = &cb_pool["nodes"][0];
    assert_eq!(bad_node["name"], "bad-node");
    assert_eq!(bad_node["healthy"], false);
    assert!(bad_node["cooldown_remaining_s"].as_u64().unwrap() >= 1);
    assert_eq!(bad_node["total_dials"], 2);
    assert_eq!(bad_node["total_fails"], 2);

    // Dial 4 while bad-node is cooling: bad-node is skipped completely (total_dials stays 2).
    let (mut c4, r4) = attach_raw(
        broker.tcp_addr(),
        "BROKER ATTACH v1 id=cb4 host=127.0.0.1 port=18888 proxy=pool:cb_fwd\r\n",
    )
    .await;
    assert!(r4.starts_with("@BROKER OK FRESH session=cb4 "));
    let _ = read_line_timeout(&mut c4, 2000).await.unwrap();
    let snap2 = send_control_request(broker.control_sock(), &json!({"cmd": "pools"}))
        .await
        .unwrap();
    let cb_pool2 = snap2["pools"]
        .as_array()
        .unwrap()
        .iter()
        .find(|p| p["name"] == "cb_fwd")
        .unwrap();
    assert_eq!(cb_pool2["nodes"][0]["total_dials"], 2);

    // All-nodes-cooling half-open retry: trip `all_cooling` with 502, then recover proxy and retry!
    let (_, fail_reply) = attach_raw(
        broker.tcp_addr(),
        &format!(
            "BROKER ATTACH v1 id=ho1 host=127.0.0.1 port={} proxy=pool:all_cooling\r\n",
            mud.addr.port()
        ),
    )
    .await;
    assert!(fail_reply.starts_with("@BROKER ERR UPSTREAM_DIAL_FAILED "));
    assert_eq!(toggle_accepts.load(Ordering::SeqCst), 1);

    let snap_cool = send_control_request(broker.control_sock(), &json!({"cmd": "pools"}))
        .await
        .unwrap();
    let cool_pool = snap_cool["pools"]
        .as_array()
        .unwrap()
        .iter()
        .find(|p| p["name"] == "all_cooling")
        .unwrap();
    assert_eq!(cool_pool["healthy_nodes"], 0);
    assert_eq!(cool_pool["available_nodes"], 0);

    // Flip proxy back to healthy while still inside 30s cooldown -> half-open retry succeeds!
    toggle_fail.store(false, Ordering::SeqCst);
    let (mut ho_cli, ho_reply) = attach_raw(
        broker.tcp_addr(),
        &format!(
            "BROKER ATTACH v1 id=ho2 host=127.0.0.1 port={} proxy=pool:all_cooling\r\n",
            mud.addr.port()
        ),
    )
    .await;
    assert!(
        ho_reply.starts_with("@BROKER OK FRESH session=ho2 "),
        "half-open retry should succeed, got: {ho_reply}"
    );
    assert_eq!(
        read_line_timeout(&mut ho_cli, 2000).await.unwrap(),
        "CB_BANNER\r\n"
    );

    let snap_rec = send_control_request(broker.control_sock(), &json!({"cmd": "pools"}))
        .await
        .unwrap();
    let rec_pool = snap_rec["pools"]
        .as_array()
        .unwrap()
        .iter()
        .find(|p| p["name"] == "all_cooling")
        .unwrap();
    assert_eq!(rec_pool["healthy_nodes"], 1);
    assert_eq!(rec_pool["nodes"][0]["consecutive_fails"], 0);
    assert_eq!(rec_pool["nodes"][0]["cooldown_remaining_s"], 0);

    drop((c1, c2, c3, c4, ho_cli));
    broker.shutdown().await;
}

#[tokio::test]
async fn transparent_routes_logical_reattach_and_replace() {
    let mud = MockMudServer::start(b"ROUTE_BANNER\r\n").await;
    let (socks1, s1_cnt) = start_counting_socks5_proxy(None).await;
    let (socks2, s2_cnt) = start_counting_socks5_proxy(None).await;
    let fwd1 = MockMudServer::start(b"RFWD1\r\n").await;

    let mut cfg = test_config("routes_logical");
    cfg.ready_patterns = vec!["LOGGED_IN".to_string()];
    cfg.pools.insert(
        "chain".to_string(),
        PoolConfig {
            kind: PoolKind::ProxyChain,
            connector: Some("socks5".to_string()),
            strategy: Some(PoolStrategy::RoundRobin),
            nodes_file: None,
            default_max_conns: 0,
            max_fails: 3,
            fail_timeout_secs: 30,
            nodes: vec![
                PoolNodeConfig {
                    name: Some("s1".to_string()),
                    addr: SecretString::new(socks1.to_string()),
                    max_conns: None,
                },
                PoolNodeConfig {
                    name: Some("s2".to_string()),
                    addr: SecretString::new(socks2.to_string()),
                    max_conns: None,
                },
            ],
        },
    );
    cfg.pools.insert(
        "fwd".to_string(),
        PoolConfig {
            kind: PoolKind::Forwarder,
            connector: None,
            strategy: None,
            nodes_file: None,
            default_max_conns: 1,
            max_fails: 3,
            fail_timeout_secs: 30,
            nodes: vec![PoolNodeConfig {
                name: Some("f1".to_string()),
                addr: SecretString::new(fwd1.addr.to_string()),
                max_conns: None,
            }],
        },
    );
    cfg.routes.insert(
        "r_chain".to_string(),
        RouteConfig {
            match_addr: "127.0.0.1:10000".to_string(),
            pool: "chain".to_string(),
            target: Some(mud.addr.to_string()),
        },
    );
    cfg.routes.insert(
        "r_fwd".to_string(),
        RouteConfig {
            match_addr: "127.0.0.1:18888".to_string(),
            pool: "fwd".to_string(),
            target: None,
        },
    );

    let broker = RunningBroker::start(cfg).await.unwrap();

    // Transparent route without `proxy=` -> matches r_chain and dials mud via socks1.
    let (mut cli1, reply1) = attach_raw(
        broker.tcp_addr(),
        "BROKER ATTACH v1 id=rbot host=127.0.0.1 port=10000\r\n",
    )
    .await;
    assert_eq!(
        reply1,
        format!("@BROKER OK FRESH session=rbot upstream={}\r\n", mud.addr)
    );
    assert_eq!(
        read_line_timeout(&mut cli1, 2000).await.unwrap(),
        "ROUTE_BANNER\r\n"
    );
    cli1.get_mut().write_all(b"login\r\n").await.unwrap();
    assert_eq!(
        read_line_timeout(&mut cli1, 2000).await.unwrap(),
        "LOGGED_IN\r\n"
    );
    assert_eq!(mud.accept_count(), 1);
    assert_eq!(s1_cnt.load(Ordering::SeqCst), 1);
    assert_eq!(s2_cnt.load(Ordering::SeqCst), 0);

    // Detach and re-attach using same route -> MUST succeed with ATTACHED (zero TARGET_MISMATCH)!
    drop(cli1);
    tokio::time::sleep(Duration::from_millis(80)).await;
    let (cli2, reply2) = attach_raw(
        broker.tcp_addr(),
        "BROKER ATTACH v1 id=rbot host=127.0.0.1 port=10000\r\n",
    )
    .await;
    assert!(
        reply2.starts_with("@BROKER OK ATTACHED session=rbot "),
        "re-attach on route should succeed without TARGET_MISMATCH, got: {reply2}"
    );
    assert_eq!(mud.accept_count(), 1);

    // Hot preemption with same route -> still ATTACHED, 1 upstream accept!
    let (cli3, reply3) = attach_raw(
        broker.tcp_addr(),
        "BROKER ATTACH v1 id=rbot host=127.0.0.1 port=10000\r\n",
    )
    .await;
    assert!(reply3.starts_with("@BROKER OK ATTACHED session=rbot "));
    assert_eq!(mud.accept_count(), 1);
    drop(cli2);

    // `replace=1` closes old upstream, releases old lease, and dials FRESH through route/pool (now socks2)!
    let (mut cli4, reply4) = attach_raw(
        broker.tcp_addr(),
        "BROKER ATTACH v1 id=rbot host=127.0.0.1 port=10000 replace=1\r\n",
    )
    .await;
    assert_eq!(
        reply4,
        format!("@BROKER OK FRESH session=rbot upstream={}\r\n", mud.addr)
    );
    assert_eq!(
        read_line_timeout(&mut cli4, 2000).await.unwrap(),
        "ROUTE_BANNER\r\n"
    );
    assert_eq!(mud.accept_count(), 2);
    assert_eq!(s2_cnt.load(Ordering::SeqCst), 1);
    drop(cli3);

    // Forwarder route (`max_conns = 1`) + `replace=1` works without hitting POOL_EXHAUSTED!
    let (mut fcli1, freply1) = attach_raw(
        broker.tcp_addr(),
        "BROKER ATTACH v1 id=fbot host=127.0.0.1 port=18888\r\n",
    )
    .await;
    assert_eq!(
        freply1,
        format!("@BROKER OK FRESH session=fbot upstream={}\r\n", fwd1.addr)
    );
    assert_eq!(
        read_line_timeout(&mut fcli1, 2000).await.unwrap(),
        "RFWD1\r\n"
    );
    fcli1.get_mut().write_all(b"login\r\n").await.unwrap();
    assert_eq!(
        read_line_timeout(&mut fcli1, 2000).await.unwrap(),
        "LOGGED_IN\r\n"
    );

    let (mut fcli2, freply2) = attach_raw(
        broker.tcp_addr(),
        "BROKER ATTACH v1 id=fbot host=127.0.0.1 port=18888 replace=1\r\n",
    )
    .await;
    assert!(
        freply2.starts_with("@BROKER OK FRESH session=fbot "),
        "replace=1 on max_conns=1 forwarder should release old lease before dialing, got: {freply2}"
    );
    assert_eq!(
        read_line_timeout(&mut fcli2, 2000).await.unwrap(),
        "RFWD1\r\n"
    );

    let snap = send_control_request(broker.control_sock(), &json!({"cmd": "pools"}))
        .await
        .unwrap();
    let routes = snap["routes"].as_array().unwrap();
    assert_eq!(routes.len(), 2);
    assert_eq!(routes[0]["name"], "r_chain");
    assert_eq!(routes[0]["target"], mud.addr.to_string());
    assert_eq!(routes[1]["name"], "r_fwd");
    assert!(routes[1]["target"].is_null());

    drop((cli4, fcli1, fcli2));
    broker.shutdown().await;
}

#[tokio::test]
async fn hot_reload_ctl_and_sighup_draining_and_error_isolation() {
    let fwd1 = MockMudServer::start(b"NODE1\r\n").await;
    let fwd2 = MockMudServer::start(b"NODE2\r\n").await;

    // Pick a free loopback TCP port for the spawned `mud-broker serve` process.
    let probe = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let listen_addr = probe.local_addr().unwrap();
    drop(probe);

    let work = temp_work_dir("hot_reload");
    let sock_path = work.join("broker.sock");
    let pools_path = work.join("broker-pools.toml");
    let broker_toml = work.join("broker.toml");

    std::fs::write(
        &pools_path,
        format!(
            r#"
[pools.fwd]
kind = "forwarder"
strategy = "least_conn"
default_max_conns = 9
max_fails = 2
fail_timeout_secs = 30

[[pools.fwd.nodes]]
name = "node-1"
addr = "{}"

[routes.r_fwd]
match_addr = "127.0.0.1:18888"
pool = "fwd"
"#,
            fwd1.addr
        ),
    )
    .unwrap();

    std::fs::write(
        &broker_toml,
        format!(
            r#"
listen_addr = "{}"
control_sock = "{}"
pools_file = "broker-pools.toml"
ready_patterns = ["LOGGED_IN"]
"#,
            listen_addr,
            sock_path.display()
        ),
    )
    .unwrap();

    let bin = env!("CARGO_BIN_EXE_mud-broker").to_string();
    let mut daemon = Command::new(&bin)
        .args(["serve", "--config"])
        .arg(&broker_toml)
        .spawn()
        .expect("spawn mud-broker serve");
    let daemon_pid = daemon.id();

    // Wait for daemon control socket to become ready.
    let mut ready = false;
    for _ in 0..80 {
        if let Ok(resp) = send_control_request(&sock_path, &json!({"cmd": "ping"})).await {
            if resp["ok"] == true {
                ready = true;
                break;
            }
        }
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
    assert!(ready, "spawned mud-broker did not become ready");

    // 1. Attach live_bot on node-1.
    let (mut live_cli, r1) = attach_raw(
        listen_addr,
        "BROKER ATTACH v1 id=live_bot host=127.0.0.1 port=18888\r\n",
    )
    .await;
    assert!(r1.starts_with("@BROKER OK FRESH session=live_bot "));
    assert_eq!(
        read_line_timeout(&mut live_cli, 2000).await.unwrap(),
        "NODE1\r\n"
    );
    live_cli.get_mut().write_all(b"PING1\r\n").await.unwrap();
    assert_eq!(
        read_line_timeout(&mut live_cli, 2000).await.unwrap(),
        "ECHO:PING1\r\n"
    );

    // 2. Update broker-pools.toml removing node-1 and replacing with node-2, then run `ctl reload`.
    std::fs::write(
        &pools_path,
        format!(
            r#"
[pools.fwd]
kind = "forwarder"
strategy = "least_conn"
default_max_conns = 9
max_fails = 2
fail_timeout_secs = 30

[[pools.fwd.nodes]]
name = "node-2"
addr = "{}"

[routes.r_fwd]
match_addr = "127.0.0.1:18888"
pool = "fwd"
"#,
            fwd2.addr
        ),
    )
    .unwrap();

    let reload_out = Command::new(&bin)
        .args(["ctl", "--sock"])
        .arg(&sock_path)
        .arg("reload")
        .output()
        .expect("run ctl reload");
    assert!(
        reload_out.status.success(),
        "ctl reload failed: stdout={} stderr={}",
        String::from_utf8_lossy(&reload_out.stdout),
        String::from_utf8_lossy(&reload_out.stderr)
    );
    let reload_json: Value = serde_json::from_slice(&reload_out.stdout).unwrap();
    assert_eq!(reload_json["ok"], true);
    assert_eq!(reload_json["generation"], 2);
    assert_eq!(reload_json["pools"], 1);
    assert_eq!(reload_json["routes"], 1);

    // Live socket on removed node-1 MUST stay 100% alive!
    live_cli
        .get_mut()
        .write_all(b"STILL_ALIVE\r\n")
        .await
        .unwrap();
    assert_eq!(
        read_line_timeout(&mut live_cli, 2000).await.unwrap(),
        "ECHO:STILL_ALIVE\r\n"
    );

    // `ctl pools` CLI shows node-1 draining=true (active=1) and node-2 active=0.
    let pools_out = Command::new(&bin)
        .args(["ctl", "--sock"])
        .arg(&sock_path)
        .arg("pools")
        .output()
        .expect("run ctl pools");
    assert!(pools_out.status.success());
    let pools_json: Value = serde_json::from_slice(&pools_out.stdout).unwrap();
    assert_eq!(pools_json["generation"], 2);
    let fwd_pool = &pools_json["pools"][0];
    assert_eq!(fwd_pool["total_nodes"], 1);
    assert_eq!(fwd_pool["healthy_nodes"], 1);
    assert_eq!(fwd_pool["available_nodes"], 1);
    assert_eq!(fwd_pool["active_conns"], 1);
    let nodes = fwd_pool["nodes"].as_array().unwrap();
    assert_eq!(nodes.len(), 2);
    let draining_n1 = nodes.iter().find(|n| n["name"] == "node-1").unwrap();
    assert_eq!(draining_n1["draining"], true);
    assert_eq!(draining_n1["active_conns"], 1);

    // New attach MUST dial node-2 (NOT draining node-1).
    let (mut new_cli, r2) = attach_raw(
        listen_addr,
        "BROKER ATTACH v1 id=new_bot host=127.0.0.1 port=18888\r\n",
    )
    .await;
    assert!(r2.starts_with("@BROKER OK FRESH session=new_bot "));
    assert_eq!(
        read_line_timeout(&mut new_cli, 2000).await.unwrap(),
        "NODE2\r\n"
    );

    // Closing live_bot auto-prunes draining node-1!
    let close_live = send_control_request(
        &sock_path,
        &json!({"cmd": "close", "id": "live_bot", "reason": "done"}),
    )
    .await
    .unwrap();
    assert_eq!(close_live["closed"], true);
    let snap_pruned = send_control_request(&sock_path, &json!({"cmd": "pools"}))
        .await
        .unwrap();
    let pruned_nodes = snap_pruned["pools"][0]["nodes"].as_array().unwrap();
    assert_eq!(pruned_nodes.len(), 1);
    assert_eq!(pruned_nodes[0]["name"], "node-2");
    assert_eq!(pruned_nodes[0]["draining"], false);
    assert_eq!(pruned_nodes[0]["active_conns"], 1);

    // 3. Corrupt broker-pools.toml with secret -> `ctl reload` exits non-zero, preserves live state, redacts secret!
    std::fs::write(
        &pools_path,
        "broken = \"socks5://secret_reload_user:secret_reload_pass@1.2.3.4:1080\n",
    )
    .unwrap();
    let bad_reload = Command::new(&bin)
        .args(["ctl", "--sock"])
        .arg(&sock_path)
        .arg("reload")
        .output()
        .expect("run bad ctl reload");
    assert!(
        !bad_reload.status.success(),
        "bad ctl reload must exit non-zero"
    );
    let bad_str = String::from_utf8_lossy(&bad_reload.stdout);
    let bad_json: Value = serde_json::from_str(bad_str.trim()).unwrap();
    assert_eq!(bad_json["ok"], false);
    assert!(!bad_str.contains("secret_reload_user"));
    assert!(!bad_str.contains("secret_reload_pass"));

    let snap_after_bad = send_control_request(&sock_path, &json!({"cmd": "pools"}))
        .await
        .unwrap();
    assert_eq!(snap_after_bad["generation"], 2);
    assert_eq!(snap_after_bad["reloads_ok"], 1);
    assert_eq!(snap_after_bad["reload_failures"], 1);
    assert!(snap_after_bad["last_reload_failed_at"].as_u64().is_some());
    let last_err = snap_after_bad["last_reload_error"].as_str().unwrap();
    assert!(!last_err.is_empty());
    assert!(!last_err.contains("secret_reload_user"));
    assert!(!last_err.contains("secret_reload_pass"));
    assert_eq!(snap_after_bad["pools"][0]["total_nodes"], 1);

    // 4. Write valid 2-node broker-pools.toml and send SIGHUP to running daemon!
    std::fs::write(
        &pools_path,
        format!(
            r#"
[pools.fwd]
kind = "forwarder"
strategy = "least_conn"
default_max_conns = 9
max_fails = 2
fail_timeout_secs = 30

[[pools.fwd.nodes]]
name = "node-1"
addr = "{}"

[[pools.fwd.nodes]]
name = "node-2"
addr = "{}"

[routes.r_fwd]
match_addr = "127.0.0.1:18888"
pool = "fwd"
"#,
            fwd1.addr, fwd2.addr
        ),
    )
    .unwrap();

    let hup_status = Command::new("kill")
        .args(["-HUP", &daemon_pid.to_string()])
        .status()
        .expect("send SIGHUP");
    assert!(hup_status.success());

    let mut reloaded_gen3 = false;
    for _ in 0..60 {
        let s = send_control_request(&sock_path, &json!({"cmd": "pools"}))
            .await
            .unwrap();
        if s["generation"] == 3 && s["pools"][0]["total_nodes"] == 2 {
            assert_eq!(s["pools"][0]["active_conns"], 1);
            assert_eq!(s["reloads_ok"], 2);
            assert_eq!(s["reload_failures"], 1);
            assert!(s.get("last_reload_error").is_none());
            reloaded_gen3 = true;
            break;
        }
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
    assert!(reloaded_gen3, "SIGHUP did not reload pools to generation 3");

    // Existing socket on node-2 survived SIGHUP completely untouched!
    new_cli
        .get_mut()
        .write_all(b"AFTER_SIGHUP\r\n")
        .await
        .unwrap();
    assert_eq!(
        read_line_timeout(&mut new_cli, 2000).await.unwrap(),
        "ECHO:AFTER_SIGHUP\r\n"
    );

    // Cleanly terminate daemon with SIGTERM.
    drop((live_cli, new_cli));
    let _ = Command::new("kill")
        .args(["-TERM", &daemon_pid.to_string()])
        .status();
    let _ = daemon.wait();
    let _ = std::fs::remove_dir_all(&work);
}

/// Counting SOCKS5 mock proxy that injects a fixed delay during RFC 1928 CONNECT
/// to simulate a higher-latency upstream route.
async fn start_delayed_socks5_proxy(connect_delay: Duration) -> (SocketAddr, Arc<AtomicUsize>) {
    let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let addr = listener.local_addr().unwrap();
    let accepts = Arc::new(AtomicUsize::new(0));
    let accepts_bg = Arc::clone(&accepts);

    tokio::spawn(async move {
        while let Ok((mut client, _)) = listener.accept().await {
            accepts_bg.fetch_add(1, Ordering::SeqCst);
            tokio::spawn(async move {
                let mut hdr = [0u8; 2];
                if client.read_exact(&mut hdr).await.is_err() || hdr[0] != 0x05 {
                    return;
                }
                let mut methods = vec![0u8; hdr[1] as usize];
                if client.read_exact(&mut methods).await.is_err() || !methods.contains(&0x00) {
                    return;
                }
                if client.write_all(&[0x05, 0x00]).await.is_err() {
                    return;
                }

                let mut req = [0u8; 4];
                if client.read_exact(&mut req).await.is_err() || req[0] != 0x05 || req[1] != 0x01 {
                    return;
                }
                let host = match req[3] {
                    0x01 => {
                        let mut ip = [0u8; 4];
                        if client.read_exact(&mut ip).await.is_err() {
                            return;
                        }
                        std::net::Ipv4Addr::from(ip).to_string()
                    }
                    0x03 => {
                        let mut len = [0u8; 1];
                        if client.read_exact(&mut len).await.is_err() {
                            return;
                        }
                        let mut name = vec![0u8; len[0] as usize];
                        if client.read_exact(&mut name).await.is_err() {
                            return;
                        }
                        String::from_utf8_lossy(&name).into_owned()
                    }
                    _ => return,
                };
                let mut port_b = [0u8; 2];
                if client.read_exact(&mut port_b).await.is_err() {
                    return;
                }
                let port = u16::from_be_bytes(port_b);

                if !connect_delay.is_zero() {
                    tokio::time::sleep(connect_delay).await;
                }

                match TcpStream::connect((host.as_str(), port)).await {
                    Ok(mut upstream) => {
                        let _ = client
                            .write_all(&[0x05, 0x00, 0x00, 0x01, 127, 0, 0, 1, 0, 0])
                            .await;
                        let _ = client.flush().await;
                        let _ = tokio::io::copy_bidirectional(&mut client, &mut upstream).await;
                    }
                    Err(_) => {
                        let _ = client
                            .write_all(&[0x05, 0x05, 0x00, 0x01, 0, 0, 0, 0, 0, 0])
                            .await;
                    }
                }
            });
        }
    });

    (addr, accepts)
}

#[tokio::test]
async fn lowest_rtt_pool_measures_dial_rtt_and_prefers_fast_node() {
    let mud = MockMudServer::start(b"RTT_BANNER\r\n").await;
    let (fast_addr, fast_cnt) = start_delayed_socks5_proxy(Duration::ZERO).await;
    let (slow_addr, slow_cnt) = start_delayed_socks5_proxy(Duration::from_millis(120)).await;

    let work = temp_work_dir("lowest_rtt");
    let pools_file = work.join("broker-pools.toml");
    std::fs::write(
        &pools_file,
        format!(
            r#"
[pools.rtt_pool]
kind = "proxy_chain"
connector = "socks5"
strategy = "lowest_rtt"
default_max_conns = 9
max_fails = 3
fail_timeout_secs = 30

[[pools.rtt_pool.nodes]]
name = "fast-node"
addr = "{}"

[[pools.rtt_pool.nodes]]
name = "slow-node"
addr = "{}"
"#,
            fast_addr, slow_addr
        ),
    )
    .unwrap();

    let mut cfg = test_config("lowest_rtt_e2e");
    cfg.pools_file = Some(pools_file);
    let broker = RunningBroker::start(cfg).await.unwrap();

    // First 2 attaches probe both unmeasured nodes once (1 fast, 1 slow).
    let (mut c1, r1) = attach_raw(
        broker.tcp_addr(),
        &format!(
            "BROKER ATTACH v1 id=probe_1 host=127.0.0.1 port={} proxy=pool:rtt_pool\r\n",
            mud.addr.port()
        ),
    )
    .await;
    assert!(
        r1.starts_with("@BROKER OK FRESH session=probe_1 "),
        "got: {r1}"
    );
    assert_eq!(
        read_line_timeout(&mut c1, 2000).await.unwrap(),
        "RTT_BANNER\r\n"
    );

    let (mut c2, r2) = attach_raw(
        broker.tcp_addr(),
        &format!(
            "BROKER ATTACH v1 id=probe_2 host=127.0.0.1 port={} proxy=pool:rtt_pool\r\n",
            mud.addr.port()
        ),
    )
    .await;
    assert!(
        r2.starts_with("@BROKER OK FRESH session=probe_2 "),
        "got: {r2}"
    );
    assert_eq!(
        read_line_timeout(&mut c2, 2000).await.unwrap(),
        "RTT_BANNER\r\n"
    );

    assert_eq!(fast_cnt.load(Ordering::SeqCst), 1);
    assert_eq!(slow_cnt.load(Ordering::SeqCst), 1);

    let snap = send_control_request(broker.control_sock(), &json!({"cmd": "pools"}))
        .await
        .unwrap();
    let pool = &snap["pools"][0];
    assert_eq!(pool["name"], "rtt_pool");
    assert_eq!(pool["strategy"], "lowest_rtt");
    let nodes = pool["nodes"].as_array().unwrap();
    let fast_node = nodes.iter().find(|n| n["name"] == "fast-node").unwrap();
    let slow_node = nodes.iter().find(|n| n["name"] == "slow-node").unwrap();
    assert!(fast_node["rtt_samples"].as_u64().unwrap() >= 1);
    assert!(slow_node["rtt_samples"].as_u64().unwrap() >= 1);
    let fast_rtt = fast_node["ewma_rtt_ms"].as_f64().unwrap();
    let slow_rtt = slow_node["ewma_rtt_ms"].as_f64().unwrap();
    assert!(
        slow_rtt >= 100.0 && fast_rtt < 60.0 && slow_rtt > fast_rtt,
        "expected slow_rtt ({slow_rtt}) >> fast_rtt ({fast_rtt})"
    );

    // Next 3 attaches (with active_conns on fast going 1->4, score <= fast_rtt + 45ms << slow_rtt + 15ms)
    // MUST all prefer fast-node over slow-node.
    let mut extras = Vec::new();
    for i in 1..=3 {
        let (mut cli, reply) = attach_raw(
            broker.tcp_addr(),
            &format!(
                "BROKER ATTACH v1 id=fast_{i} host=127.0.0.1 port={} proxy=pool:rtt_pool\r\n",
                mud.addr.port()
            ),
        )
        .await;
        assert!(reply.starts_with(&format!("@BROKER OK FRESH session=fast_{i} ")));
        assert_eq!(
            read_line_timeout(&mut cli, 2000).await.unwrap(),
            "RTT_BANNER\r\n"
        );
        extras.push(cli);
    }

    assert_eq!(fast_cnt.load(Ordering::SeqCst), 4);
    assert_eq!(slow_cnt.load(Ordering::SeqCst), 1);

    let snap2 = send_control_request(broker.control_sock(), &json!({"cmd": "pools"}))
        .await
        .unwrap();
    let nodes2 = snap2["pools"][0]["nodes"].as_array().unwrap();
    let fast_node2 = nodes2.iter().find(|n| n["name"] == "fast-node").unwrap();
    let slow_node2 = nodes2.iter().find(|n| n["name"] == "slow-node").unwrap();
    assert!(fast_node2["rtt_samples"].as_u64().unwrap() >= 4);
    assert_eq!(slow_node2["rtt_samples"].as_u64().unwrap(), 1);

    drop((c1, c2, extras));
    broker.shutdown().await;
    let _ = std::fs::remove_dir_all(&work);
}

#[tokio::test]
async fn telemetry_metrics_rejections_cb_trips_eof_and_tap_lag_counters() {
    let mud = MockMudServer::start(b"METRICS_BANNER\r\n").await;

    // Bind and immediately drop a loopback port to guarantee a refused dial for CB trip testing.
    let dead_probe = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let dead_addr = dead_probe.local_addr().unwrap();
    drop(dead_probe);

    let mut cfg = test_config("telemetry_metrics");
    cfg.max_sessions = 2;
    cfg.tap_channel_capacity = 2;
    cfg.ready_patterns = vec!["METRICS_BANNER".to_string()];
    cfg.pools.insert(
        "single".to_string(),
        PoolConfig {
            kind: PoolKind::Forwarder,
            connector: None,
            strategy: Some(PoolStrategy::LeastConn),
            nodes_file: None,
            default_max_conns: 1,
            max_fails: 2,
            fail_timeout_secs: 30,
            nodes: vec![PoolNodeConfig {
                name: Some("live-1".to_string()),
                addr: SecretString::new(mud.addr.to_string()),
                max_conns: Some(1),
            }],
        },
    );
    cfg.pools.insert(
        "broken".to_string(),
        PoolConfig {
            kind: PoolKind::Forwarder,
            connector: None,
            strategy: Some(PoolStrategy::RoundRobin),
            nodes_file: None,
            default_max_conns: 1,
            max_fails: 1,
            fail_timeout_secs: 30,
            nodes: vec![PoolNodeConfig {
                name: Some("dead-1".to_string()),
                addr: SecretString::new(dead_addr.to_string()),
                max_conns: Some(1),
            }],
        },
    );

    let broker = RunningBroker::start(cfg).await.unwrap();

    // 1. BAD_REQUEST rejection
    let (_, bad_r) = attach_raw(broker.tcp_addr(), "NOT_A_BROKER_HEADER\r\n").await;
    assert!(bad_r.starts_with("@BROKER ERR BAD_REQUEST "));

    // 2. Dial broken pool -> dial failure + circuit breaker trip (max_fails = 1)
    let (_, dead_r) = attach_raw(
        broker.tcp_addr(),
        "BROKER ATTACH v1 id=dead_bot host=127.0.0.1 port=1 proxy=pool:broken\r\n",
    )
    .await;
    assert!(dead_r.starts_with("@BROKER ERR UPSTREAM_DIAL_FAILED "));

    // 3. Fill single-node max_conns=1 pool -> available_slots becomes 0; second attach hits POOL_EXHAUSTED
    let (mut c1, r1) = attach_raw(
        broker.tcp_addr(),
        &format!(
            "BROKER ATTACH v1 id=bot_1 host=127.0.0.1 port={} proxy=pool:single\r\n",
            mud.addr.port()
        ),
    )
    .await;
    assert!(r1.starts_with("@BROKER OK FRESH session=bot_1 "));
    assert_eq!(
        read_line_timeout(&mut c1, 2000).await.unwrap(),
        "METRICS_BANNER\r\n"
    );

    let pools_full = send_control_request(broker.control_sock(), &json!({"cmd": "pools"}))
        .await
        .unwrap();
    let single_pool = pools_full["pools"]
        .as_array()
        .unwrap()
        .iter()
        .find(|p| p["name"] == "single")
        .unwrap();
    assert_eq!(single_pool["healthy_nodes"], 1);
    assert_eq!(single_pool["available_nodes"], 0);
    assert_eq!(single_pool["available_slots"], 0);
    assert!(single_pool["nodes"][0]["last_rtt_at"].as_u64().is_some());
    assert!(single_pool["nodes"][0]["rtt_age_s"].as_u64().is_some());
    let broken_pool = pools_full["pools"]
        .as_array()
        .unwrap()
        .iter()
        .find(|p| p["name"] == "broken")
        .unwrap();
    assert_eq!(broken_pool["cb_trips"], 1);
    assert_eq!(broken_pool["nodes"][0]["cb_trips"], 1);

    let (_, exh_r) = attach_raw(
        broker.tcp_addr(),
        &format!(
            "BROKER ATTACH v1 id=bot_exh host=127.0.0.1 port={} proxy=pool:single\r\n",
            mud.addr.port()
        ),
    )
    .await;
    assert!(exh_r.starts_with("@BROKER ERR POOL_EXHAUSTED "));

    // 4. TARGET_MISMATCH on bot_1
    let (_, mm_r) = attach_raw(
        broker.tcp_addr(),
        "BROKER ATTACH v1 id=bot_1 host=127.0.0.1 port=9999\r\n",
    )
    .await;
    assert!(mm_r.starts_with("@BROKER ERR TARGET_MISMATCH "));

    // 5. Detach and reattach bot_1 -> detach_count >= 1, reattach_count >= 1
    drop(c1);
    tokio::time::sleep(Duration::from_millis(60)).await;
    let (mut c1_re, r1_re) = attach_raw(
        broker.tcp_addr(),
        &format!(
            "BROKER ATTACH v1 id=bot_1 host=127.0.0.1 port={} proxy=pool:single\r\n",
            mud.addr.port()
        ),
    )
    .await;
    assert!(r1_re.starts_with("@BROKER OK ATTACHED session=bot_1 "));

    // 6. Fill max_sessions=2 with direct session bot_2, then trigger SESSION_LIMIT on bot_3
    let (mut c2, r2) = attach_raw(
        broker.tcp_addr(),
        &format!(
            "BROKER ATTACH v1 id=bot_2 host=127.0.0.1 port={}\r\n",
            mud.addr.port()
        ),
    )
    .await;
    assert!(r2.starts_with("@BROKER OK FRESH session=bot_2 "));
    assert_eq!(
        read_line_timeout(&mut c2, 2000).await.unwrap(),
        "METRICS_BANNER\r\n"
    );
    let (_, lim_r) = attach_raw(
        broker.tcp_addr(),
        &format!(
            "BROKER ATTACH v1 id=bot_3 host=127.0.0.1 port={}\r\n",
            mud.addr.port()
        ),
    )
    .await;
    assert!(lim_r.starts_with("@BROKER ERR SESSION_LIMIT "));

    // 7. Slow tap consumer lags (capacity = 2) -> increments global & per-session tap_lag_drops
    let mut slow_tap = open_tap_stream(broker.control_sock(), "bot_1", Some("utf8"), 0)
        .await
        .unwrap();
    let attached_tap = read_unix_line_timeout(&mut slow_tap, 2000).await.unwrap();
    assert!(attached_tap.contains("\"type\":\"attached\""));
    let pad = "X".repeat(2048);
    for i in 0..200 {
        mud.push(format!("BURST_{i:04}_{pad}\r\n").into_bytes());
    }
    for i in 0..200 {
        let ln = read_line_timeout(&mut c1_re, 3000)
            .await
            .unwrap_or_else(|| panic!("EOF before burst line {i}"));
        assert!(ln.starts_with(&format!("BURST_{i:04}_")));
    }
    let mut saw_lag = false;
    for _ in 0..250 {
        let Some(ln) = read_unix_line_timeout(&mut slow_tap, 1000).await else {
            break;
        };
        if ln.contains("\"type\":\"lagged\"") {
            saw_lag = true;
            break;
        }
    }
    assert!(saw_lag, "expected slow tap to observe lagged frame");
    drop(slow_tap);

    let list_snap = send_control_request(broker.control_sock(), &json!({"cmd": "list"}))
        .await
        .unwrap();
    let b1 = list_snap["sessions"]
        .as_array()
        .unwrap()
        .iter()
        .find(|s| s["id"] == "bot_1")
        .unwrap();
    assert!(b1["tap_lag_drops"].as_u64().unwrap() >= 1);
    assert_eq!(b1["detach_count"], 1);
    assert_eq!(b1["reattach_count"], 1);
    assert!(b1["last_rtt_ms"].as_f64().is_some());
    assert!(b1["last_rtt_at"].as_u64().is_some());

    // 8. Trigger upstream EOF on bot_2 by sending "quit"
    c2.get_mut().write_all(b"quit\r\n").await.unwrap();
    let mut closed_eof = false;
    for _ in 0..40 {
        let p = send_control_request(broker.control_sock(), &json!({"cmd": "ping"}))
            .await
            .unwrap();
        if p["metrics"]["upstream_eofs"].as_u64().unwrap() >= 1 {
            closed_eof = true;
            break;
        }
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
    assert!(closed_eof, "expected upstream_eofs counter to increment");

    let ping = send_control_request(broker.control_sock(), &json!({"cmd": "ping"}))
        .await
        .unwrap();
    assert_eq!(ping["ok"], true);
    assert_eq!(ping["max_sessions"], 2);
    assert!(ping["metrics"]["dials_ok"].as_u64().unwrap() >= 2);
    assert!(ping["metrics"]["dials_failed"].as_u64().unwrap() >= 1);
    assert_eq!(ping["metrics"]["upstream_eofs"], 1);
    assert_eq!(ping["metrics"]["cb_trips"], 1);
    assert!(ping["metrics"]["tap_lag_drops"].as_u64().unwrap() >= 1);
    assert!(ping["metrics"]["tap_lag_events"].as_u64().unwrap() >= 1);
    assert_eq!(ping["metrics"]["rejections"]["pool_exhausted"], 1);
    assert_eq!(ping["metrics"]["rejections"]["session_limit"], 1);
    assert_eq!(ping["metrics"]["rejections"]["target_mismatch"], 1);
    assert_eq!(ping["metrics"]["rejections"]["bad_request"], 1);
    assert!(ping["process"].is_object());
    assert!(ping["process"].get("open_fds").is_some());
    assert!(ping["process"].get("rss_bytes").is_some());

    drop((c1_re, c2));
    broker.shutdown().await;
}

#[tokio::test]
async fn ctl_send_tap_and_reload_emit_structured_audit_logs_without_payload_leak() {
    let mud = MockMudServer::start(b"AUDIT_BANNER\r\n").await;
    let probe = TcpListener::bind("127.0.0.1:0").await.unwrap();
    let listen_addr = probe.local_addr().unwrap();
    drop(probe);

    let work = temp_work_dir("audit_logs");
    let sock_path = work.join("broker.sock");
    let pools_path = work.join("pools.toml");
    let broker_toml = work.join("broker.toml");
    std::fs::write(
        &pools_path,
        format!(
            r#"
[pools.p1]
kind = "forwarder"
[[pools.p1.nodes]]
name = "n1"
addr = "{}"
"#,
            mud.addr
        ),
    )
    .unwrap();
    std::fs::write(
        &broker_toml,
        format!(
            r#"
listen_addr = "{}"
control_sock = "{}"
pools_file = "pools.toml"
"#,
            listen_addr,
            sock_path.display()
        ),
    )
    .unwrap();

    let bin = env!("CARGO_BIN_EXE_mud-broker").to_string();
    let daemon = Command::new(&bin)
        .args(["serve", "--config"])
        .arg(&broker_toml)
        .env("NO_COLOR", "1")
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .expect("spawn mud-broker serve");
    let daemon_pid = daemon.id();

    let mut ready = false;
    for _ in 0..80 {
        if let Ok(resp) = send_control_request(&sock_path, &json!({"cmd": "ping"})).await {
            if resp["ok"] == true {
                ready = true;
                break;
            }
        }
        tokio::time::sleep(Duration::from_millis(25)).await;
    }
    assert!(ready, "daemon did not become ready");

    let (mut cli, r1) = attach_raw(
        listen_addr,
        &format!(
            "BROKER ATTACH v1 id=audit_bot host=127.0.0.1 port={}\r\n",
            mud.addr.port()
        ),
    )
    .await;
    assert!(r1.starts_with("@BROKER OK FRESH session=audit_bot "));
    assert_eq!(
        read_line_timeout(&mut cli, 2000).await.unwrap(),
        "AUDIT_BANNER\r\n"
    );

    // 1. Open and close ctl tap
    let mut tap = open_tap_stream(&sock_path, "audit_bot", Some("utf8"), 64)
        .await
        .unwrap();
    let _ = read_unix_line_timeout(&mut tap, 2000).await.unwrap();
    drop(tap);

    // 2. ctl send with sensitive payload (must NEVER appear in logs)
    let secret_payload = "SUPER_SECRET_CMD_PAYLOAD_999";
    let send_resp = send_control_request(
        &sock_path,
        &json!({"cmd": "send", "id": "audit_bot", "data": secret_payload, "encoding": "utf8"}),
    )
    .await
    .unwrap();
    assert_eq!(send_resp["ok"], true);
    assert_eq!(
        read_line_timeout(&mut cli, 2000).await.unwrap(),
        format!("ECHO:{secret_payload}\r\n")
    );

    // 3. Failing ctl reload logs event=ctl_reload_failed
    std::fs::write(&pools_path, "invalid toml = [\n").unwrap();
    let bad_reload = send_control_request(&sock_path, &json!({"cmd": "reload"}))
        .await
        .unwrap();
    assert_eq!(bad_reload["ok"], false);

    drop(cli);
    let _ = Command::new("kill")
        .args(["-TERM", &daemon_pid.to_string()])
        .status();
    let output = daemon.wait_with_output().expect("collect daemon output");
    let raw_combined = format!(
        "{}\n{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    let mut combined = String::with_capacity(raw_combined.len());
    let mut chars = raw_combined.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch == '\x1b' && chars.peek() == Some(&'[') {
            chars.next();
            for c in chars.by_ref() {
                if ('@'..='~').contains(&c) {
                    break;
                }
            }
        } else {
            combined.push(ch);
        }
    }

    assert!(
        combined.contains("event=\"ctl_send\"") || combined.contains("event=ctl_send"),
        "missing ctl_send audit log: {combined}"
    );
    assert!(
        combined.contains("session=audit_bot") && combined.contains("bytes=30"),
        "missing session/bytes audit fields: {combined}"
    );
    assert!(
        !combined.contains(secret_payload),
        "ctl send audit log leaked raw command payload: {combined}"
    );
    assert!(
        combined.contains("event=\"ctl_tap_open\"") || combined.contains("event=ctl_tap_open"),
        "missing ctl_tap_open audit log: {combined}"
    );
    assert!(
        combined.contains("event=\"ctl_tap_close\"") || combined.contains("event=ctl_tap_close"),
        "missing ctl_tap_close audit log: {combined}"
    );
    assert!(
        combined.contains("event=\"ctl_reload_failed\"")
            || combined.contains("event=ctl_reload_failed"),
        "missing ctl_reload_failed audit log: {combined}"
    );

    let _ = std::fs::remove_dir_all(&work);
}
