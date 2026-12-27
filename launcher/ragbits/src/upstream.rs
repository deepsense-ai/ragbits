//! Where a project's server listens — a loopback TCP port, a unix socket (same host only), or an
//! origin somewhere else on the network — plus whether anything is answering there.
//!
//! One hyper client serves all three. Unix upstreams are smuggled through hyper's URI-shaped
//! connector interface by hex-encoding the socket path into the authority under a `unix` scheme
//! (the hyperlocal convention), so the proxy, health probe, and admin fetch build URIs the same
//! way for every transport and the connector routes on the scheme alone.

use std::future::Future;
use std::path::{Path, PathBuf};
use std::pin::Pin;
use std::task::{Context, Poll};
use std::time::Duration;

use hyper::Uri;
use hyper_util::client::legacy::connect::{Connected, Connection, HttpConnector};
use hyper_util::rt::TokioIo;
use tokio::net::{TcpStream, UnixStream};
use tower_service::Service;

const UNIX_SCHEME: &str = "unix";

/// The upstream address the launcher dials a project's server at.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Upstream {
    /// A loopback port: a child process this launcher started.
    Tcp(u16),
    /// A unix socket, same host only.
    Unix(PathBuf),
    /// An origin (`http://host:port`) reported by an execution provider for an instance that does
    /// not live on this machine: the `endpoint` of `list_instances`, constructed
    /// by `provider::remote`.
    Url(String),
}

impl Upstream {
    /// A request URI for this upstream. `path_and_query` must start with `/`.
    pub fn uri(&self, path_and_query: &str) -> Result<Uri, hyper::http::uri::InvalidUri> {
        match self {
            Upstream::Tcp(port) => format!("http://127.0.0.1:{port}{path_and_query}").parse(),
            Upstream::Unix(path) => {
                format!("{UNIX_SCHEME}://{}{path_and_query}", hex_encode(path)).parse()
            }
            Upstream::Url(origin) => {
                format!("{}{path_and_query}", origin.trim_end_matches('/')).parse()
            }
        }
    }

    /// Host and port for a bare TCP reachability check, or `None` for a transport where opening a
    /// socket is not the right question.
    ///
    /// This is where "loopback" lives, rather than at the call site, so the proxy does not have to
    /// hard-code `127.0.0.1` for a set of transports that no longer all point at this machine.
    pub fn tcp_target(&self) -> Option<(String, u16)> {
        match self {
            Upstream::Tcp(port) => Some(("127.0.0.1".to_string(), *port)),
            Upstream::Unix(_) => None,
            Upstream::Url(origin) => {
                let uri: Uri = origin.parse().ok()?;
                let port = uri.port_u16().unwrap_or(match uri.scheme_str() {
                    Some("https") => 443,
                    _ => 80,
                });
                Some((uri.host()?.to_string(), port))
            }
        }
    }
}

impl std::fmt::Display for Upstream {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Upstream::Tcp(port) => write!(f, "port {port}"),
            Upstream::Unix(path) => write!(f, "socket {}", path.display()),
            Upstream::Url(origin) => write!(f, "{origin}"),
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

/// Whether anything answers `/health` at this address within `timeout`.
///
/// The budget is the caller's to set — it belongs to the provider whose instance this is
/// (`crate::provider::Timeouts`).
pub async fn probe_health(
    client: &crate::proxy::HttpClient,
    upstream: &crate::upstream::Upstream,
    timeout: Duration,
) -> bool {
    let uri: hyper::Uri = match upstream.uri("/health") {
        Ok(uri) => uri,
        Err(_) => return false,
    };
    let request = hyper::Request::builder()
        .method(hyper::Method::GET)
        .uri(uri)
        .body(axum::body::Body::empty())
        .expect("static request");
    match tokio::time::timeout(timeout, client.request(request)).await {
        Ok(Ok(response)) => response.status().is_success(),
        _ => false,
    }
}

/// Whose server answered `/health`.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Answer {
    /// The instance asked for, or a server that does not say which instance it is.
    Expected,
    /// A server that names another instance, or says no launcher started it (`None`).
    Another(Option<String>),
    /// Nothing healthy answered.
    Nothing,
}

/// Probe `/health` and check that `instance` is the one answering. A port two processes were told
/// to use answers for whichever bound it, so a bare 200 does not prove the instance is up
/// (`contract/agent-image/v1.md`: the answer names `RAGBITS_INSTANCE_ID`).
pub async fn probe_instance(
    client: &crate::proxy::HttpClient,
    upstream: &Upstream,
    instance: &str,
    timeout: Duration,
) -> Answer {
    match tokio::time::timeout(timeout, fetch_health(client, upstream)).await {
        Ok(Some(body)) => attribute(&body, instance),
        _ => Answer::Nothing,
    }
}

fn attribute(body: &[u8], instance: &str) -> Answer {
    let health: serde_json::Value = serde_json::from_slice(body).unwrap_or_default();
    match health.get("instance") {
        None => Answer::Expected,
        Some(serde_json::Value::String(id)) if id == instance => Answer::Expected,
        Some(other) => Answer::Another(other.as_str().map(str::to_owned)),
    }
}

/// The body of a successful `/health` answer.
async fn fetch_health(client: &crate::proxy::HttpClient, upstream: &Upstream) -> Option<Vec<u8>> {
    use http_body_util::BodyExt;

    let uri: hyper::Uri = upstream.uri("/health").ok()?;
    let request = hyper::Request::builder()
        .method(hyper::Method::GET)
        .uri(uri)
        .body(axum::body::Body::empty())
        .ok()?;
    let response = client.request(request).await.ok()?;
    if !response.status().is_success() {
        return None;
    }
    // Whatever listens on the port may answer without end.
    let body = http_body_util::Limited::new(response.into_body(), 64 * 1024);
    Some(body.collect().await.ok()?.to_bytes().to_vec())
}

/// What `/health` says beyond "alive": the installed `ragbits` version of the process that answered
/// (`contract/agent-image/v1.md`), or `None` when the instance is down, answered something other
/// than JSON, or predates the field. The console turns that `None` into "unknown", never "stale".
pub async fn fetch_ragbits_version(
    client: &crate::proxy::HttpClient,
    upstream: &crate::upstream::Upstream,
    timeout: Duration,
) -> Option<String> {
    let bytes = tokio::time::timeout(timeout, fetch_health(client, upstream)).await.ok()??;
    let health: serde_json::Value = serde_json::from_slice(&bytes).ok()?;
    health.get("ragbits_version")?.as_str().map(str::to_owned)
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

    /// A provider off this machine reports an origin, and the launcher dials it with the same
    /// client and the same URI shape as a child process on loopback.
    #[test]
    fn a_url_upstream_keeps_its_origin_and_takes_the_path() {
        let upstream = Upstream::Url("http://travel-canary-0.travel.svc:8000".into());
        assert_eq!(
            upstream.uri("/api/config?x=1").unwrap().to_string(),
            "http://travel-canary-0.travel.svc:8000/api/config?x=1"
        );
        // A trailing slash on the origin must not double up against the path's leading one.
        let slashed = Upstream::Url("http://host:8000/".into());
        assert_eq!(slashed.uri("/health").unwrap().to_string(), "http://host:8000/health");
    }

    /// The proxy's reachability probe dials whatever this returns, so every transport has to
    /// answer it — including an origin that omits its port.
    #[test]
    fn tcp_target_answers_per_transport() {
        assert_eq!(Upstream::Tcp(8101).tcp_target(), Some(("127.0.0.1".to_string(), 8101)));
        assert_eq!(Upstream::Unix(PathBuf::from("/tmp/x.sock")).tcp_target(), None);

        let cases = [
            ("http://host:8000", ("host", 8000)),
            ("http://host", ("host", 80)),
            ("https://host", ("host", 443)),
        ];
        for (origin, (host, port)) in cases {
            assert_eq!(
                Upstream::Url(origin.into()).tcp_target(),
                Some((host.to_string(), port)),
                "origin {origin}"
            );
        }
    }

    #[test]
    fn tcp_uri_is_loopback() {
        let uri = Upstream::Tcp(8101).uri("/api/config?x=1").expect("valid uri");
        assert_eq!(uri.to_string(), "http://127.0.0.1:8101/api/config?x=1");
    }

    #[test]
    fn a_health_answer_is_attributed_to_the_instance_it_names() {
        let answer = |body: &str| attribute(body.as_bytes(), "shop");
        assert_eq!(answer(r#"{"status": "ok", "instance": "shop"}"#), Answer::Expected);
        assert_eq!(
            answer(r#"{"status": "ok", "instance": "desk"}"#),
            Answer::Another(Some("desk".into()))
        );
        assert_eq!(answer(r#"{"status": "ok", "instance": null}"#), Answer::Another(None));
        // A server that is not ragbits's own says nothing about it.
        assert_eq!(answer("ok\n"), Answer::Expected);
        assert_eq!(answer(r#"{"status": "ok"}"#), Answer::Expected);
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
