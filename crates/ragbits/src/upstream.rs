//! Where an agent server listens: a loopback TCP port, or — same-host only — a unix socket.
//!
//! One hyper client serves both transports. Unix upstreams are smuggled through hyper's
//! URI-shaped connector interface by hex-encoding the socket path into the authority under a
//! `unix` scheme (the hyperlocal convention), so the proxy, health probe, and admin fetch build
//! URIs the same way for either transport and the connector routes on the scheme alone.

use std::future::Future;
use std::path::{Path, PathBuf};
use std::pin::Pin;
use std::task::{Context, Poll};

use hyper::Uri;
use hyper_util::client::legacy::connect::{Connected, Connection, HttpConnector};
use hyper_util::rt::TokioIo;
use tokio::net::{TcpStream, UnixStream};
use tower_service::Service;

const UNIX_SCHEME: &str = "unix";

/// The upstream address the launcher dials an agent at.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Upstream {
    Tcp(u16),
    Unix(PathBuf),
}

impl Upstream {
    /// A request URI for this upstream. `path_and_query` must start with `/`.
    pub fn uri(&self, path_and_query: &str) -> Result<Uri, hyper::http::uri::InvalidUri> {
        match self {
            Upstream::Tcp(port) => format!("http://127.0.0.1:{port}{path_and_query}").parse(),
            Upstream::Unix(path) => {
                format!("{UNIX_SCHEME}://{}{path_and_query}", hex_encode(path)).parse()
            }
        }
    }
}

impl std::fmt::Display for Upstream {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Upstream::Tcp(port) => write!(f, "port {port}"),
            Upstream::Unix(path) => write!(f, "socket {}", path.display()),
        }
    }
}

fn hex_encode(path: &Path) -> String {
    use std::fmt::Write;
    use std::os::unix::ffi::OsStrExt;
    path.as_os_str().as_bytes().iter().fold(String::new(), |mut out, b| {
        let _ = write!(out, "{b:02x}");
        out
    })
}

fn hex_decode(authority: &str) -> Option<PathBuf> {
    use std::os::unix::ffi::OsStringExt;
    if !authority.len().is_multiple_of(2) {
        return None;
    }
    let bytes: Option<Vec<u8>> = (0..authority.len())
        .step_by(2)
        .map(|i| u8::from_str_radix(authority.get(i..i + 2)?, 16).ok())
        .collect();
    Some(PathBuf::from(std::ffi::OsString::from_vec(bytes?)))
}

type BoxError = Box<dyn std::error::Error + Send + Sync>;

/// A connector that dials `unix://<hex path>` URIs as unix sockets and everything else as TCP.
#[derive(Debug, Clone)]
pub struct AgentConnector {
    tcp: HttpConnector,
}

impl AgentConnector {
    pub fn new() -> Self {
        Self { tcp: HttpConnector::new() }
    }
}

impl Service<Uri> for AgentConnector {
    type Response = AgentStream;
    type Error = BoxError;
    type Future = Pin<Box<dyn Future<Output = Result<AgentStream, BoxError>> + Send>>;

    fn poll_ready(&mut self, cx: &mut Context<'_>) -> Poll<Result<(), BoxError>> {
        self.tcp.poll_ready(cx).map_err(Into::into)
    }

    fn call(&mut self, uri: Uri) -> Self::Future {
        if uri.scheme_str() == Some(UNIX_SCHEME) {
            Box::pin(async move {
                let path = uri
                    .authority()
                    .and_then(|a| hex_decode(a.as_str()))
                    .ok_or_else(|| format!("malformed unix upstream uri {uri}"))?;
                let stream = UnixStream::connect(&path)
                    .await
                    .map_err(|err| format!("connecting unix socket {}: {err}", path.display()))?;
                Ok(AgentStream::Unix(TokioIo::new(stream)))
            })
        } else {
            let connect = self.tcp.call(uri);
            Box::pin(async move {
                let stream = connect.await.map_err(|err| Box::new(err) as BoxError)?;
                Ok(AgentStream::Tcp(stream))
            })
        }
    }
}

/// The connector's stream type: either transport, one client.
pub enum AgentStream {
    Tcp(TokioIo<TcpStream>),
    Unix(TokioIo<UnixStream>),
}

impl Connection for AgentStream {
    fn connected(&self) -> Connected {
        match self {
            AgentStream::Tcp(stream) => stream.connected(),
            AgentStream::Unix(_) => Connected::new(),
        }
    }
}

impl hyper::rt::Read for AgentStream {
    fn poll_read(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: hyper::rt::ReadBufCursor<'_>,
    ) -> Poll<std::io::Result<()>> {
        match self.get_mut() {
            AgentStream::Tcp(stream) => Pin::new(stream).poll_read(cx, buf),
            AgentStream::Unix(stream) => Pin::new(stream).poll_read(cx, buf),
        }
    }
}

impl hyper::rt::Write for AgentStream {
    fn poll_write(
        self: Pin<&mut Self>,
        cx: &mut Context<'_>,
        buf: &[u8],
    ) -> Poll<std::io::Result<usize>> {
        match self.get_mut() {
            AgentStream::Tcp(stream) => Pin::new(stream).poll_write(cx, buf),
            AgentStream::Unix(stream) => Pin::new(stream).poll_write(cx, buf),
        }
    }

    fn poll_flush(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<std::io::Result<()>> {
        match self.get_mut() {
            AgentStream::Tcp(stream) => Pin::new(stream).poll_flush(cx),
            AgentStream::Unix(stream) => Pin::new(stream).poll_flush(cx),
        }
    }

    fn poll_shutdown(self: Pin<&mut Self>, cx: &mut Context<'_>) -> Poll<std::io::Result<()>> {
        match self.get_mut() {
            AgentStream::Tcp(stream) => Pin::new(stream).poll_shutdown(cx),
            AgentStream::Unix(stream) => Pin::new(stream).poll_shutdown(cx),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn uri_round_trips_a_socket_path() {
        let upstream = Upstream::Unix(PathBuf::from("/tmp/agents/travel.sock"));
        let uri = upstream.uri("/health").expect("valid uri");
        assert_eq!(uri.scheme_str(), Some(UNIX_SCHEME));
        assert_eq!(uri.path(), "/health");
        let decoded = hex_decode(uri.authority().unwrap().as_str()).unwrap();
        assert_eq!(decoded, PathBuf::from("/tmp/agents/travel.sock"));
    }

    #[test]
    fn tcp_uri_is_loopback() {
        let uri = Upstream::Tcp(8101).uri("/api/config?x=1").expect("valid uri");
        assert_eq!(uri.to_string(), "http://127.0.0.1:8101/api/config?x=1");
    }

    #[tokio::test]
    async fn client_speaks_http_over_a_unix_socket() {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};

        let dir = std::env::temp_dir().join(format!("ragbits-uds-test-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("echo.sock");
        let _ = std::fs::remove_file(&path);
        let listener = tokio::net::UnixListener::bind(&path).unwrap();
        tokio::spawn(async move {
            let (mut stream, _) = listener.accept().await.unwrap();
            let mut buf = [0u8; 1024];
            let _ = stream.read(&mut buf).await.unwrap();
            stream.write_all(b"HTTP/1.1 200 OK\r\ncontent-length: 3\r\n\r\nok\n").await.unwrap();
        });

        let client = crate::proxy::http_client();
        let uri = Upstream::Unix(path.clone()).uri("/health").unwrap();
        let request = hyper::Request::builder()
            .method(hyper::Method::GET)
            .uri(uri)
            .body(axum::body::Body::empty())
            .unwrap();
        let response = client.request(request).await.expect("request over uds");
        assert!(response.status().is_success());
        let _ = std::fs::remove_file(&path);
    }
}
