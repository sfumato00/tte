//! `mud-broker`: persistent, game-agnostic asynchronous TCP connection broker.

pub mod attach;
pub mod config;
pub mod control;
pub mod metrics;
pub mod pool;
pub mod proxy;
pub mod ring;
pub mod session;
pub mod telnet;

use std::io;
use std::net::SocketAddr;
use std::path::{Path, PathBuf};
use std::sync::Arc;

use tokio::net::TcpListener;
use tokio::sync::watch;
use tokio::task::JoinHandle;
use tracing::info;

use crate::config::BrokerConfig;
use crate::control::bind_control_socket;
use crate::pool::PoolManager;
use crate::session::BrokerRegistry;

/// Handle to a running broker instance (both TCP attach listener and Unix control server).
pub struct RunningBroker {
    tcp_addr: SocketAddr,
    control_sock: PathBuf,
    registry: Arc<BrokerRegistry>,
    shutdown_tx: watch::Sender<bool>,
    tcp_task: JoinHandle<()>,
    ctrl_task: JoinHandle<()>,
}

impl RunningBroker {
    /// Starts the broker using the provided validated configuration.
    pub async fn start(config: BrokerConfig) -> io::Result<Self> {
        config
            .validate()
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidInput, e.to_string()))?;

        let pools = PoolManager::from_config(&config)
            .map_err(|e| io::Error::new(io::ErrorKind::InvalidInput, e.to_string()))?;

        let tcp_listener = TcpListener::bind(&config.listen_addr).await?;
        let tcp_addr = tcp_listener.local_addr()?;

        let control_sock = config.control_sock.clone();
        let unix_listener = bind_control_socket(&control_sock)?;

        let registry = BrokerRegistry::new(Arc::new(config), Arc::new(pools));
        let (shutdown_tx, shutdown_rx) = watch::channel(false);

        let tcp_task = tokio::spawn(attach::serve_attach_listener(
            tcp_listener,
            Arc::clone(&registry),
            shutdown_rx.clone(),
        ));
        let ctrl_task = tokio::spawn(control::serve_control_listener(
            unix_listener,
            Arc::clone(&registry),
            shutdown_rx,
        ));

        info!(
            listen = %tcp_addr,
            control_sock = %control_sock.display(),
            "mud-broker listening"
        );

        Ok(Self {
            tcp_addr,
            control_sock,
            registry,
            shutdown_tx,
            tcp_task,
            ctrl_task,
        })
    }

    pub fn tcp_addr(&self) -> SocketAddr {
        self.tcp_addr
    }

    pub fn control_sock(&self) -> &Path {
        &self.control_sock
    }

    pub fn registry(&self) -> &Arc<BrokerRegistry> {
        &self.registry
    }

    /// Gracefully stops listeners, closes all upstream sessions, and removes the control socket.
    pub async fn shutdown(self) {
        let _ = self.shutdown_tx.send(true);
        let _ = self.tcp_task.await;
        let _ = self.ctrl_task.await;
        self.registry.close_all("broker_shutdown").await;
        let _ = std::fs::remove_file(&self.control_sock);
    }
}
