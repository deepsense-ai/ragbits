//! Signing in: the app as a public OAuth client of the project's authorization server (ADR 0267),
//! when the server serves one (`auth(authorization_server=True)`).
//!
//! The app registers itself with a loopback redirect (RFC 8252 §7.3), sends the person to the
//! consent page in the default browser — and catches the code on `127.0.0.1`. The token it asks for names the
//! project's `/api` as its resource (RFC 8707): the desktop channel's routes, the person's pet and
//! voice, and nothing outside `/api` (ADR 0273).
//!
//! What the sign-in leaves is a [`Credentials`] file next to `config.toml`, readable only by the
//! person: the client registration, the access token and the refresh token. A refresh token is
//! single-use on the server — presenting one twice revokes the whole grant — so every refresh runs
//! under one lock and the rotated token is written back before the lock is released.

use std::io::{BufRead, BufReader, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use base64::Engine;
use reqwest::blocking::Client;
use reqwest::Url;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};

pub const CLIENT_NAME: &str = "ragbits desktop";
const CALLBACK_PATH: &str = "/callback";
/// Refresh this long before the access token runs out, so a turn never starts on a dying token.
const EXPIRY_SLACK: u64 = 60;

/// The authorization server's metadata (RFC 8414), the parts the app uses.
#[derive(Debug, Clone, Deserialize)]
pub struct Metadata {
    pub issuer: String,
    pub authorization_endpoint: String,
    pub token_endpoint: String,
    pub registration_endpoint: String,
}

/// What a sign-in leaves on disk, for one server.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub struct Credentials {
    /// The server these were issued by; never presented to another.
    pub server: String,
    pub client_id: String,
    pub redirect_uri: String,
    pub access_token: String,
    /// Unix seconds.
    pub expires_at: u64,
    pub refresh_token: String,
}

impl Credentials {
    pub fn expiring(&self) -> bool {
        now() + EXPIRY_SLACK >= self.expires_at
    }
}

pub fn now() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0)
}

/// The resource every token names: the server's `/api`.
pub fn resource(server: &str) -> String {
    format!("{}/api", server.trim_end_matches('/'))
}

// ---- the credentials file ----

pub fn credentials_path() -> Option<PathBuf> {
    crate::config::config_dir().map(|dir| dir.join("credentials.json"))
}

/// The credentials saved for `server`, if any. A file for another server is ignored, not deleted:
/// pointing the app elsewhere for a moment must not sign the person out of their own server.
pub fn load(server: &str) -> Option<Credentials> {
    let path = credentials_path()?;
    let text = std::fs::read_to_string(path).ok()?;
    let saved: Credentials = serde_json::from_str(&text).ok()?;
    (saved.server == server).then_some(saved)
}

pub fn save(credentials: &Credentials) -> Result<(), String> {
    let path = credentials_path().ok_or("no config directory on this system")?;
    write_private(&path, &serde_json::to_vec_pretty(credentials).expect("credentials serialize"))
}

pub fn forget() {
    if let Some(path) = credentials_path() {
        let _ = std::fs::remove_file(path);
    }
}

/// Write `bytes` to `path`, readable and writable by the owner only, replacing it atomically.
fn write_private(path: &Path, bytes: &[u8]) -> Result<(), String> {
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir).map_err(|e| format!("{}: {e}", dir.display()))?;
    }
    let partial = path.with_extension("json.partial");
    {
        let mut options = std::fs::OpenOptions::new();
        options.write(true).create(true).truncate(true);
        #[cfg(unix)]
        {
            use std::os::unix::fs::OpenOptionsExt;
            options.mode(0o600);
        }
        let mut file = options.open(&partial).map_err(|e| format!("{}: {e}", partial.display()))?;
        file.write_all(bytes).map_err(|e| format!("{}: {e}", partial.display()))?;
    }
    std::fs::rename(&partial, path).map_err(|e| format!("{}: {e}", path.display()))
}

// ---- PKCE ----

/// A code verifier: 64 characters of `[0-9a-f]` from two v4 UUIDs (244 random bits).
pub fn verifier() -> String {
    format!("{}{}", uuid::Uuid::new_v4().simple(), uuid::Uuid::new_v4().simple())
}

/// The S256 challenge for `verifier`: base64url of its SHA-256, unpadded — 43 characters.
pub fn challenge(verifier: &str) -> String {
    base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(Sha256::digest(verifier.as_bytes()))
}

// ---- the flow ----

/// Whether the server serves an authorization server, and its endpoints. `Ok(None)`: it does not
/// (the person pastes a token instead, or the server needs none).
pub fn discover(http: &Client, server: &str) -> Result<Option<Metadata>, String> {
    let response = http
        .get(format!("{server}/.well-known/oauth-authorization-server"))
        .timeout(Duration::from_secs(15))
        .send()
        .map_err(|e| format!("Could not reach {server}: {e}"))?;
    if !response.status().is_success() {
        return Ok(None);
    }
    // A server without one may still answer 200 here: the web channel serves its app shell for any
    // path it does not know. Only metadata that reads is an authorization server.
    Ok(response.json::<Metadata>().ok())
}

/// One sign-in in progress: the loopback listener waiting for the code and the URL to send the
/// person to.
pub struct Pending {
    pub authorize_url: String,
    listener: TcpListener,
    server: String,
    metadata: Metadata,
    client_id: String,
    redirect_uri: String,
    verifier: String,
    state: String,
}

/// Register (or reuse the registration in `previous`), bind the loopback listener and build the
/// authorization URL.
pub fn begin(
    http: &Client,
    server: &str,
    metadata: Metadata,
    previous: Option<&Credentials>,
) -> Result<Pending, String> {
    // The server matches redirect URIs exactly, port included, so a registration is reused only
    // when its port is free again.
    let reused = previous.and_then(|creds| {
        let port = Url::parse(&creds.redirect_uri).ok()?.port()?;
        let listener = TcpListener::bind(("127.0.0.1", port)).ok()?;
        Some((listener, creds.client_id.clone(), creds.redirect_uri.clone()))
    });
    let (listener, client_id, redirect_uri) = match reused {
        Some(parts) => parts,
        None => {
            let listener = TcpListener::bind("127.0.0.1:0")
                .map_err(|e| format!("could not listen for the sign-in: {e}"))?;
            let port = listener.local_addr().map_err(|e| e.to_string())?.port();
            let redirect_uri = format!("http://127.0.0.1:{port}{CALLBACK_PATH}");
            let client_id = register(http, &metadata, &redirect_uri)?;
            (listener, client_id, redirect_uri)
        }
    };
    let verifier = verifier();
    let state = uuid::Uuid::new_v4().simple().to_string();
    let authorize_url = Url::parse_with_params(
        &metadata.authorization_endpoint,
        &[
            ("response_type", "code"),
            ("client_id", client_id.as_str()),
            ("redirect_uri", redirect_uri.as_str()),
            ("code_challenge", challenge(&verifier).as_str()),
            ("code_challenge_method", "S256"),
            ("state", state.as_str()),
            ("resource", resource(server).as_str()),
        ],
    )
    .map_err(|e| format!("authorization endpoint: {e}"))?
    .to_string();
    Ok(Pending {
        authorize_url,
        listener,
        server: server.to_string(),
        metadata,
        client_id,
        redirect_uri,
        verifier,
        state,
    })
}

fn register(http: &Client, metadata: &Metadata, redirect_uri: &str) -> Result<String, String> {
    let response = http
        .post(&metadata.registration_endpoint)
        .timeout(Duration::from_secs(15))
        .json(&json!({
            "client_name": CLIENT_NAME,
            "redirect_uris": [redirect_uri],
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": "none",
        }))
        .send()
        .map_err(|e| format!("registration: {e}"))?;
    let status = response.status();
    let body: Value = response.json().unwrap_or(Value::Null);
    if !status.is_success() {
        return Err(oauth_error("registration", status.as_u16(), &body));
    }
    body.get("client_id")
        .and_then(Value::as_str)
        .map(str::to_string)
        .ok_or_else(|| "registration: no client_id in the answer".to_string())
}

impl Pending {
    /// Wait for the browser to come back with the code, exchange it and save the credentials, then
    /// tell the browser how it went. Blocks; run it on a worker thread. Gives up when `cancelled` is
    /// set, or after ten minutes, as the server forgets the request then.
    ///
    /// The browser's page is answered only once the outcome is known: a page saying "you can go
    /// back" while the app is still exchanging the code — or failed to — is a sign-in that looks
    /// finished in one window and hangs in the other.
    pub fn finish(self, http: &Client, cancelled: &AtomicBool) -> Result<Credentials, String> {
        self.listener
            .set_nonblocking(true)
            .map_err(|e| format!("could not listen for the sign-in: {e}"))?;
        let deadline = std::time::Instant::now() + Duration::from_secs(600);
        // Each connection is read on its own thread: a browser opens speculative connections it may
        // never send on, and one of those must not hold up the one carrying the code.
        let (requests, arrived) = std::sync::mpsc::channel::<(TcpStream, String)>();
        let (stream, query) = loop {
            if cancelled.load(Ordering::SeqCst) {
                return Err("The sign-in was cancelled.".to_string());
            }
            if std::time::Instant::now() > deadline {
                return Err("The sign-in took too long — start it again.".to_string());
            }
            match self.listener.accept() {
                Ok((stream, _)) => {
                    let requests = requests.clone();
                    std::thread::spawn(move || {
                        if let Some(read) = read_request(stream) {
                            let _ = requests.send(read);
                        }
                    });
                    continue;
                }
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {}
                Err(e) => return Err(format!("the sign-in listener failed: {e}")),
            }
            if let Ok((stream, target)) = arrived.recv_timeout(Duration::from_millis(100)) {
                let (path, query) = target.split_once('?').unwrap_or((target.as_str(), ""));
                if path == CALLBACK_PATH {
                    eprintln!("ragbits-desktop: sign-in: the browser came back");
                    break (stream, query.to_string());
                }
                // A favicon request or a probe is answered and the wait goes on.
                respond(stream, "404 Not Found", None);
            }
        };
        let result = self.complete(http, &query);
        match &result {
            Ok(_) => {
                eprintln!("ragbits-desktop: sign-in: signed in");
                respond(stream, "200 OK", Some(Ok(())));
            }
            Err(e) => {
                eprintln!("ragbits-desktop: sign-in failed: {e}");
                respond(stream, "400 Bad Request", Some(Err(e)));
            }
        }
        result
    }

    /// Check what the browser brought back, exchange the code and save what it bought.
    fn complete(self, http: &Client, query: &str) -> Result<Credentials, String> {
        let params: Vec<(String, String)> = url_query(query);
        let get = |key: &str| params.iter().find(|(k, _)| k == key).map(|(_, v)| v.clone());
        if get("state").as_deref() != Some(self.state.as_str()) {
            return Err("The sign-in came back for another request — start it again.".to_string());
        }
        if let Some(issuer) = get("iss") {
            if issuer.trim_end_matches('/') != self.metadata.issuer.trim_end_matches('/') {
                return Err("The sign-in came back from another server.".to_string());
            }
        }
        if let Some(error) = get("error") {
            return Err(match error.as_str() {
                "access_denied" => "You declined the sign-in.".to_string(),
                other => format!("The sign-in failed: {other}"),
            });
        }
        let code = get("code").ok_or("The sign-in came back without a code.")?;
        let tokens = token_call(
            http,
            &self.metadata.token_endpoint,
            &[
                ("grant_type", "authorization_code"),
                ("code", code.as_str()),
                ("redirect_uri", self.redirect_uri.as_str()),
                ("client_id", self.client_id.as_str()),
                ("code_verifier", self.verifier.as_str()),
                ("resource", resource(&self.server).as_str()),
            ],
        )?;
        let credentials = Credentials {
            server: self.server,
            client_id: self.client_id,
            redirect_uri: self.redirect_uri,
            access_token: tokens.access_token,
            expires_at: now() + tokens.expires_in.unwrap_or(3600),
            refresh_token: tokens.refresh_token.ok_or("the server issued no refresh token")?,
        };
        save(&credentials)?;
        Ok(credentials)
    }
}

/// Read one request's line and headers off a loopback connection: its stream and request target.
/// `None` when nothing complete arrives within ten seconds (a speculative connection left idle).
fn read_request(stream: TcpStream) -> Option<(TcpStream, String)> {
    let _ = stream.set_nonblocking(false);
    let _ = stream.set_read_timeout(Some(Duration::from_secs(10)));
    let mut reader = BufReader::new(&stream);
    let mut first = String::new();
    reader.read_line(&mut first).ok()?;
    let target = first.split_whitespace().nth(1)?.to_string();
    // Drain the headers, so closing the connection after the answer is not a reset the browser
    // shows instead of the page.
    let mut line = String::new();
    loop {
        line.clear();
        match reader.read_line(&mut line) {
            Ok(0) | Err(_) => break,
            Ok(_) if line == "\r\n" || line == "\n" => break,
            Ok(_) => {}
        }
    }
    drop(reader);
    Some((stream, target))
}

/// Answer a loopback request: `outcome` is the sign-in's, shown as a page; `None` sends no body.
fn respond(mut stream: TcpStream, status: &str, outcome: Option<Result<(), &String>>) {
    let page = match outcome {
        None => String::new(),
        Some(outcome) => callback_page(outcome),
    };
    let _ = write!(
        stream,
        "HTTP/1.1 {status}\r\ncontent-type: text/html; charset=utf-8\r\ncache-control: no-store\r\n\
         content-length: {}\r\nconnection: close\r\n\r\n{page}",
        page.len()
    );
    let _ = stream.flush();
}

/// The page the browser shows when the app has finished with the sign-in: a blue check (or an
/// orange mark) over what happened, on the design system's light ground.
fn callback_page(outcome: Result<(), &String>) -> String {
    let (title, body, mark, fill) = match outcome {
        Ok(()) => (
            "Signed in to ragbits desktop",
            "You can close this tab and go back to ragbits desktop.".to_string(),
            "<path d='M10 21l7 7 15-15'/>",
            "#1b54ff",
        ),
        Err(e) => (
            "Sign-in did not finish",
            format!("{} Start the sign-in again from ragbits desktop.", html_escape(e)),
            "<path d='M21 12v11M21 29.5v.5'/>",
            "#ff9601",
        ),
    };
    format!(
        "<!doctype html><meta charset=utf-8><meta name=viewport content=\"width=device-width\">\
         <title>{title}</title><style>*{{box-sizing:border-box}}\
         body{{margin:0;min-height:100vh;display:grid;place-items:center;padding:16px;\
         background:#f7f7f7;color:#1a1a1a;font:16px/1.5 Outfit,\"Segoe UI\",system-ui,sans-serif}}\
         main{{display:flex;flex-direction:column;align-items:center;gap:16px;text-align:center;\
         max-width:380px}}\
         .mark{{width:56px;height:56px;border-radius:999px;background:{fill};display:grid;\
         place-items:center}}\
         h1{{margin:0;font-size:32px;font-weight:600;letter-spacing:-.02em;line-height:1.2}}\
         p{{margin:0;font-weight:300;color:#444}}</style>\
         <main><div class=mark><svg width=28 height=28 viewBox=\"0 0 42 42\" fill=none \
         stroke=#fff stroke-width=2.5 stroke-linecap=round stroke-linejoin=round>{mark}</svg></div>\
         <h1>{title}</h1><p>{body}</p></main>"
    )
}

fn html_escape(text: &str) -> String {
    text.replace('&', "&amp;").replace('<', "&lt;").replace('>', "&gt;").replace('"', "&quot;")
}

fn url_query(query: &str) -> Vec<(String, String)> {
    Url::parse(&format!("http://callback/?{query}"))
        .map(|url| url.query_pairs().map(|(k, v)| (k.into_owned(), v.into_owned())).collect())
        .unwrap_or_default()
}

#[derive(Deserialize)]
struct TokenAnswer {
    access_token: String,
    #[serde(default)]
    refresh_token: Option<String>,
    #[serde(default)]
    expires_in: Option<u64>,
}

fn token_call(http: &Client, endpoint: &str, form: &[(&str, &str)]) -> Result<TokenAnswer, String> {
    let response = http
        .post(endpoint)
        .timeout(Duration::from_secs(20))
        .form(form)
        .send()
        .map_err(|e| format!("sign-in: {e}"))?;
    let status = response.status();
    let body: Value = response.json().unwrap_or(Value::Null);
    if !status.is_success() {
        return Err(oauth_error("sign-in", status.as_u16(), &body));
    }
    serde_json::from_value(body).map_err(|e| format!("sign-in: {e}"))
}

/// Why a refresh failed: the grant is gone (sign in again) or the server could not be asked.
#[derive(Debug)]
pub enum RefreshError {
    SignInAgain(String),
    Failed(String),
}

/// Exchange the refresh token in `creds` for a new pair, in place. The caller holds the lock that
/// makes this the only refresh of these credentials in flight, and saves them afterwards.
pub fn refresh(http: &Client, creds: &mut Credentials) -> Result<(), RefreshError> {
    let metadata = discover(http, &creds.server)
        .map_err(RefreshError::Failed)?
        .ok_or_else(|| RefreshError::SignInAgain("The server no longer offers sign-in.".into()))?;
    let response = http
        .post(&metadata.token_endpoint)
        .timeout(Duration::from_secs(20))
        .form(&[
            ("grant_type", "refresh_token"),
            ("refresh_token", creds.refresh_token.as_str()),
            ("client_id", creds.client_id.as_str()),
            ("resource", resource(&creds.server).as_str()),
        ])
        .send()
        .map_err(|e| RefreshError::Failed(format!("Could not reach {}: {e}", creds.server)))?;
    let status = response.status();
    let body: Value = response.json().unwrap_or(Value::Null);
    if status.as_u16() == 400 || status.as_u16() == 401 {
        return Err(RefreshError::SignInAgain(
            "Your sign-in has ended — sign in again from the settings.".into(),
        ));
    }
    if !status.is_success() {
        return Err(RefreshError::Failed(oauth_error("sign-in", status.as_u16(), &body)));
    }
    let tokens: TokenAnswer =
        serde_json::from_value(body).map_err(|e| RefreshError::Failed(format!("sign-in: {e}")))?;
    creds.access_token = tokens.access_token;
    creds.expires_at = now() + tokens.expires_in.unwrap_or(3600);
    if let Some(rotated) = tokens.refresh_token {
        creds.refresh_token = rotated;
    }
    Ok(())
}

fn oauth_error(what: &str, status: u16, body: &Value) -> String {
    let text = |key: &str| body.get(key).and_then(Value::as_str).map(str::to_string);
    match (text("error_description"), text("error"), text("detail")) {
        (Some(description), _, _) => format!("{what}: {description}"),
        (None, Some(code), _) => format!("{what}: {code}"),
        (None, None, Some(detail)) => format!("{what}: {detail}"),
        _ => format!("{what}: the server answered {status}"),
    }
}

/// Open `url` in the person's default browser.
pub fn open_in_browser(url: &str) -> Result<(), String> {
    webbrowser::open(url).map_err(|e| format!("could not open the browser: {e}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_challenge_is_the_rfc_7636_example() {
        // RFC 7636 appendix B.
        assert_eq!(
            challenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk"),
            "E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM"
        );
        assert_eq!(challenge(&verifier()).len(), 43);
        assert_eq!(verifier().len(), 64);
    }

    #[test]
    fn every_token_names_the_api() {
        assert_eq!(resource("https://a.example/proj/"), "https://a.example/proj/api");
    }

    #[test]
    fn the_callback_is_read_and_answered() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let client = std::thread::spawn(move || {
            let mut stream = TcpStream::connect(("127.0.0.1", port)).unwrap();
            stream
                .write_all(b"GET /callback?code=c%2B1&state=s HTTP/1.1\r\nhost: x\r\n\r\n")
                .unwrap();
            let mut answer = String::new();
            std::io::Read::read_to_string(&mut stream, &mut answer).unwrap();
            answer
        });
        let (stream, _) = listener.accept().unwrap();
        let (stream, target) = read_request(stream).unwrap();
        respond(stream, "200 OK", Some(Ok(())));
        let answer = client.join().unwrap();
        assert!(answer.starts_with("HTTP/1.1 200"));
        assert!(answer.contains("Signed in to ragbits desktop"));
        let params = url_query(target.split_once('?').unwrap().1);
        assert!(params.contains(&("code".to_string(), "c+1".to_string())));
        assert!(params.contains(&("state".to_string(), "s".to_string())));
    }

    #[test]
    fn an_idle_connection_does_not_hold_up_the_callback() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let metadata = Metadata {
            issuer: "http://127.0.0.1:1".into(),
            authorization_endpoint: "http://127.0.0.1:1/authorize".into(),
            token_endpoint: "http://127.0.0.1:1/token".into(),
            registration_endpoint: "http://127.0.0.1:1/register".into(),
        };
        let pending = Pending {
            authorize_url: String::new(),
            listener,
            server: "http://127.0.0.1:1".into(),
            metadata,
            client_id: "c".into(),
            redirect_uri: format!("http://127.0.0.1:{port}/callback"),
            verifier: verifier(),
            state: "s".into(),
        };
        // A preconnect that never speaks, then the real callback — declined, so no token call.
        let _idle = TcpStream::connect(("127.0.0.1", port)).unwrap();
        let browser = std::thread::spawn(move || {
            let mut stream = TcpStream::connect(("127.0.0.1", port)).unwrap();
            stream
                .write_all(b"GET /callback?error=access_denied&state=s HTTP/1.1\r\nhost: x\r\n\r\n")
                .unwrap();
            let mut answer = String::new();
            std::io::Read::read_to_string(&mut stream, &mut answer).unwrap();
            answer
        });
        let started = std::time::Instant::now();
        let http = Client::new();
        let result = pending.finish(&http, &AtomicBool::new(false));
        assert_eq!(result.unwrap_err(), "You declined the sign-in.");
        assert!(started.elapsed() < Duration::from_secs(5), "{:?}", started.elapsed());
        let answer = browser.join().unwrap();
        assert!(answer.starts_with("HTTP/1.1 400"), "{answer}");
        assert!(answer.contains("Sign-in did not finish"));
    }

    #[test]
    fn credentials_expire_a_minute_early() {
        let mut creds = Credentials {
            server: "https://a.example".into(),
            client_id: "c".into(),
            redirect_uri: "http://127.0.0.1:1/callback".into(),
            access_token: "a".into(),
            expires_at: now() + 30,
            refresh_token: "r".into(),
        };
        assert!(creds.expiring());
        creds.expires_at = now() + 3600;
        assert!(!creds.expiring());
    }
}
