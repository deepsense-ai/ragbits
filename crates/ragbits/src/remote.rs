//! Remote launchers (@nb/adr/0034): a remote is a named URL in `config.toml`, the CLI reaches it
//! through the deployment's authenticating edge with an OAuth bearer token obtained by
//! `ragbits login`, and every remote call goes through one [`RemoteClient`] that attaches the token
//! and refreshes it once on 401. The launcher itself never sees a credential it has to validate —
//! the edge injects the same identity headers it injects for a browser session.
//!
//! Tokens live in `credentials.toml` (0600) in the ragbits home, keyed by remote name, never in
//! `config.toml`.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::time::{Duration, SystemTime, UNIX_EPOCH};

use anyhow::{anyhow, bail, Context, Result};
use serde::{Deserialize, Serialize};

use crate::{brand, config};

/// `RAGBITS_REMOTE`: the remote used when a command carries no `--remote` value.
pub const ENV_REMOTE: &str = "RAGBITS_REMOTE";
/// Open launcher route serving the device-code parameters (`server.admin_auth.cli`).
pub const CLI_AUTH_PATH: &str = "/ragbits/cli-auth";
/// A remote that has not answered in this long is shown as unreachable, not waited for.
pub const PROBE_TIMEOUT: Duration = Duration::from_millis(1500);

/// A resolved remote: where to call and what to key credentials by.
#[derive(Debug, Clone, PartialEq)]
pub struct Remote {
    /// The `[remotes.<name>]` key, or the literal URL when one was passed instead of a name.
    pub name: String,
    /// Origin without a trailing slash.
    pub url: String,
}

/// What the command line said. `None` — no flag: local unless `RAGBITS_REMOTE` is set.
/// `Some(None)` — bare `--remote`: the env var, then `default_remote`. `Some(Some(x))` — a name
/// or a URL. Kept distinct because "silently hits loopback while `RAGBITS_REMOTE` is set" and
/// "silently goes remote on a bare command" are both bugs under ADR 0034.
pub fn resolve(cfg: &config::Config, flag: Option<Option<&str>>) -> Result<Option<Remote>> {
    let env = std::env::var(ENV_REMOTE).ok().filter(|value| !value.trim().is_empty());
    let selector = match flag {
        Some(Some(value)) => value.to_string(),
        Some(None) => match env.or_else(|| cfg.default_remote.clone()) {
            Some(value) => value,
            None => bail!(
                "--remote given without a name and neither {ENV_REMOTE} nor `default_remote` in \
                 config.toml names one"
            ),
        },
        None => match env {
            Some(value) => value,
            None => return Ok(None),
        },
    };
    resolve_selector(cfg, &selector).map(Some)
}

/// Resolve a remote that must exist (`ragbits login <remote>`); a bare name defaults like the flag.
pub fn resolve_required(cfg: &config::Config, selector: Option<&str>) -> Result<Remote> {
    resolve(cfg, Some(selector))?.ok_or_else(|| anyhow!("no remote selected"))
}

fn resolve_selector(cfg: &config::Config, selector: &str) -> Result<Remote> {
    if let Some(entry) = cfg.remotes.get(selector) {
        return checked(selector, &entry.url, entry.insecure);
    }
    if selector.contains("://") {
        return checked(selector, selector, false);
    }
    let known: Vec<&str> = cfg.remotes.keys().map(String::as_str).collect();
    if known.is_empty() {
        bail!(
            "unknown remote {selector:?} — add `[remotes.{selector}] url = \"https://…\"` to {}",
            config::config_path()?.display()
        );
    }
    bail!("unknown remote {selector:?}; configured remotes: {}", known.join(", "))
}

/// The https rule: a bearer token in the clear is an Administrator session in the clear.
fn checked(name: &str, url: &str, insecure: bool) -> Result<Remote> {
    let url = url.trim().trim_end_matches('/');
    if url.starts_with("https://") {
        return Ok(Remote { name: name.to_string(), url: url.to_string() });
    }
    if url.starts_with("http://") {
        if insecure {
            return Ok(Remote { name: name.to_string(), url: url.to_string() });
        }
        bail!(
            "remote {name:?} is plain http:// — the bearer token would travel unencrypted; use \
             https://, or set `insecure = true` on the entry if this is a port-forward or a lab"
        );
    }
    bail!("remote {name:?}: {url:?} is not an http(s):// URL")
}

// --- credentials.toml ------------------------------------------------------------------------

#[derive(Debug, Clone, Serialize, Deserialize, Default)]
struct CredentialsFile {
    #[serde(default)]
    remotes: BTreeMap<String, Credential>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Credential {
    pub access_token: String,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub refresh_token: Option<String>,
    /// Unix seconds; informational — the edge is the judge, a 401 triggers the refresh.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub expires_at: Option<u64>,
    /// Who logged in, as the launcher reported it, for the home menu's section header.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub subject: Option<String>,
}

pub fn credentials_path() -> Result<PathBuf> {
    Ok(config::home_dir()?.join("credentials.toml"))
}

fn load_credentials() -> Result<CredentialsFile> {
    let path = credentials_path()?;
    if !path.exists() {
        return Ok(CredentialsFile::default());
    }
    let raw =
        std::fs::read_to_string(&path).with_context(|| format!("reading {}", path.display()))?;
    toml::from_str(&raw).with_context(|| format!("parsing {}", path.display()))
}

fn save_credentials(file: &CredentialsFile) -> Result<()> {
    let path = credentials_path()?;
    if let Some(parent) = path.parent() {
        config::create_private_dir(parent)?;
    }
    std::fs::write(&path, toml::to_string_pretty(file)?)
        .with_context(|| format!("writing {}", path.display()))?;
    config::restrict_to_owner(&path).with_context(|| format!("restricting {}", path.display()))?;
    Ok(())
}

pub fn credential_for(remote: &Remote) -> Result<Option<Credential>> {
    Ok(load_credentials()?.remotes.remove(&remote.name))
}

fn store_credential(remote: &Remote, credential: Credential) -> Result<()> {
    let mut file = load_credentials()?;
    file.remotes.insert(remote.name.clone(), credential);
    save_credentials(&file)
}

pub fn forget_credential(remote: &Remote) -> Result<bool> {
    let mut file = load_credentials()?;
    let had = file.remotes.remove(&remote.name).is_some();
    if had {
        save_credentials(&file)?;
    }
    Ok(had)
}

// --- device-code login -----------------------------------------------------------------------

#[derive(Debug, Deserialize)]
struct Discovery {
    device_authorization_endpoint: Option<String>,
    token_endpoint: String,
}

#[derive(Debug, Deserialize)]
struct DeviceAuthorization {
    device_code: String,
    user_code: String,
    verification_uri: String,
    #[serde(default)]
    verification_uri_complete: Option<String>,
    #[serde(default = "default_device_interval")]
    interval: u64,
    #[serde(default = "default_device_expiry")]
    expires_in: u64,
}

fn default_device_interval() -> u64 {
    5
}
fn default_device_expiry() -> u64 {
    600
}

#[derive(Debug, Deserialize)]
struct TokenResponse {
    access_token: Option<String>,
    refresh_token: Option<String>,
    expires_in: Option<u64>,
    error: Option<String>,
    error_description: Option<String>,
}

fn now_secs() -> u64 {
    SystemTime::now().duration_since(UNIX_EPOCH).map(|d| d.as_secs()).unwrap_or(0)
}

fn http() -> Result<reqwest::Client> {
    reqwest::Client::builder()
        .user_agent(format!("{}/{}", brand::BRAND, env!("CARGO_PKG_VERSION")))
        .connect_timeout(Duration::from_secs(10))
        .build()
        .context("building the HTTP client")
}

/// Fetch the launcher's `server.admin_auth.cli` block. A launcher without one answers 404 — the
/// error says so in terms of what the operator has to configure.
async fn cli_auth_params(
    client: &reqwest::Client,
    remote: &Remote,
) -> Result<config::CliAuthConfig> {
    let response = client
        .get(format!("{}{CLI_AUTH_PATH}", remote.url))
        .send()
        .await
        .with_context(|| format!("reaching {} ({})", remote.name, remote.url))?;
    match response.status() {
        status if status.is_success() => {
            response.json().await.context("parsing the launcher's CLI login parameters")
        }
        reqwest::StatusCode::NOT_FOUND => bail!(
            "{} offers no CLI login: its operator has not configured `server.admin_auth.cli` \
             (issuer, client_id, audience) — see the Helm chart's `adminAuth.cli`",
            remote.name
        ),
        status if status.is_redirection() || status == reqwest::StatusCode::UNAUTHORIZED => bail!(
            "{} answered {status} for {CLI_AUTH_PATH}: the edge is gating the open login route — \
             it must be exempted from browser login (oauth2-proxy `--skip-auth-route`)",
            remote.name
        ),
        status => bail!("{} answered {status} for {CLI_AUTH_PATH}", remote.name),
    }
}

async fn discover(client: &reqwest::Client, issuer: &str) -> Result<Discovery> {
    let url = format!("{}/.well-known/openid-configuration", issuer.trim_end_matches('/'));
    client
        .get(&url)
        .send()
        .await
        .and_then(reqwest::Response::error_for_status)
        .with_context(|| format!("fetching {url}"))?
        .json()
        .await
        .with_context(|| format!("parsing {url}"))
}

/// `ragbits login <remote>`: the OAuth device-code flow, then a `/ragbits/api/me` round trip so the
/// token is proven against the edge before it is called a login.
pub async fn login(remote: &Remote) -> Result<()> {
    let client = http()?;
    let params = cli_auth_params(&client, remote).await?;
    let discovery = discover(&client, &params.issuer).await?;
    let device_endpoint = discovery.device_authorization_endpoint.clone().with_context(|| {
        format!("{} does not advertise a device-authorization endpoint", params.issuer)
    })?;

    let mut form = vec![("client_id", params.client_id.clone()), ("scope", params.scopes.clone())];
    if let Some(audience) = &params.audience {
        form.push(("audience", audience.clone()));
    }
    let grant: DeviceAuthorization = client
        .post(&device_endpoint)
        .form(&form)
        .send()
        .await
        .and_then(reqwest::Response::error_for_status)
        .context("starting the device-code flow")?
        .json()
        .await
        .context("parsing the device-code response")?;

    println!("To log in to {} ({}), open", remote.name, remote.url);
    match &grant.verification_uri_complete {
        Some(url) => println!("\n    {url}\n\nand confirm the code {}.", grant.user_code),
        None => {
            println!("\n    {}\n\nand enter the code {}.", grant.verification_uri, grant.user_code)
        }
    }
    println!("Waiting for the sign-in to complete (ctrl-c to give up)…");

    let deadline = tokio::time::Instant::now() + Duration::from_secs(grant.expires_in);
    let mut interval = Duration::from_secs(grant.interval.max(1));
    let token = loop {
        tokio::time::sleep(interval).await;
        if tokio::time::Instant::now() > deadline {
            bail!("the device code expired before the sign-in completed — run login again");
        }
        let answer: TokenResponse = client
            .post(&discovery.token_endpoint)
            .form(&[
                ("grant_type", "urn:ietf:params:oauth:grant-type:device_code"),
                ("device_code", grant.device_code.as_str()),
                ("client_id", params.client_id.as_str()),
            ])
            .send()
            .await
            .context("polling the token endpoint")?
            .json()
            .await
            .context("parsing the token endpoint's answer")?;
        match answer.error.as_deref() {
            None if answer.access_token.is_some() => break answer,
            None => bail!("the token endpoint answered without a token or an error"),
            Some("authorization_pending") => continue,
            Some("slow_down") => interval += Duration::from_secs(5),
            Some("expired_token") => bail!("the device code expired — run login again"),
            Some("access_denied") => bail!("the sign-in was denied"),
            Some(other) => bail!(
                "the identity provider answered {other}: {}",
                answer.error_description.unwrap_or_default()
            ),
        }
    };

    let mut credential = Credential {
        access_token: token.access_token.expect("checked above"),
        refresh_token: token.refresh_token,
        expires_at: token.expires_in.map(|secs| now_secs() + secs),
        subject: None,
    };
    // Prove the token against the edge before calling this a login: an IdP can mint a token the
    // edge then refuses (wrong audience, missing role), and that is better said now than at the
    // first `submit`.
    let me = client
        .get(format!("{}/ragbits/api/me", remote.url))
        .bearer_auth(&credential.access_token)
        .send()
        .await
        .context("checking the token against the launcher")?;
    if !me.status().is_success() {
        let status = me.status();
        let body = me.text().await.unwrap_or_default();
        bail!(
            "signed in, but {} refused the token with {status}: {} — the edge must accept JWT \
             bearer tokens for this audience, and the account needs the launcher's admin role",
            remote.name,
            body.trim()
        );
    }
    let principal: serde_json::Value = me.json().await.unwrap_or_default();
    credential.subject = principal["subject"].as_str().map(str::to_owned);
    store_credential(remote, credential.clone())?;
    println!(
        "logged in to {} as {} — tokens in {}",
        remote.name,
        credential.subject.as_deref().unwrap_or("?"),
        credentials_path()?.display()
    );
    if credential.refresh_token.is_none() {
        println!(
            "note: no refresh token was issued (the client may lack `offline_access`); you will \
             have to log in again when this token expires"
        );
    }
    Ok(())
}

async fn refresh(
    client: &reqwest::Client,
    remote: &Remote,
    credential: &Credential,
) -> Result<Credential> {
    let refresh_token = credential.refresh_token.as_deref().context("no refresh token stored")?;
    let params = cli_auth_params(client, remote).await?;
    let discovery = discover(client, &params.issuer).await?;
    let answer: TokenResponse = client
        .post(&discovery.token_endpoint)
        .form(&[
            ("grant_type", "refresh_token"),
            ("refresh_token", refresh_token),
            ("client_id", params.client_id.as_str()),
        ])
        .send()
        .await
        .context("refreshing the token")?
        .json()
        .await
        .context("parsing the refresh answer")?;
    match (answer.access_token, answer.error) {
        (Some(access_token), _) => Ok(Credential {
            access_token,
            refresh_token: answer.refresh_token.or_else(|| credential.refresh_token.clone()),
            expires_at: answer.expires_in.map(|secs| now_secs() + secs),
            subject: credential.subject.clone(),
        }),
        (None, error) => bail!(
            "refresh refused: {} {}",
            error.unwrap_or_default(),
            answer.error_description.unwrap_or_default()
        ),
    }
}

// --- the request helper ----------------------------------------------------------------------

/// The one way a CLI command talks to a remote launcher. Holds the remote's credential and
/// applies ADR 0034's retry rule: on 401, refresh once and replay; on a second 401, tell the user
/// to log in again.
pub struct RemoteClient {
    pub remote: Remote,
    http: reqwest::Client,
    credential: Credential,
}

/// A response, collected: the status and the raw body.
pub struct Answer {
    pub status: reqwest::StatusCode,
    pub body: bytes::Bytes,
}

impl Answer {
    pub fn text(&self) -> String {
        String::from_utf8_lossy(&self.body).trim_end().to_string()
    }
    pub fn json(&self) -> Result<serde_json::Value> {
        serde_json::from_slice(&self.body).context("parsing the launcher's answer")
    }
}

impl RemoteClient {
    /// Fails before any network call when the remote has never been logged in to.
    pub fn open(remote: Remote) -> Result<Self> {
        let credential = credential_for(&remote)?.with_context(|| {
            format!(
                "not logged in to {} — run `{} login {}`",
                remote.name,
                brand::BRAND,
                remote.name
            )
        })?;
        Ok(Self { remote, http: http()?, credential })
    }

    /// The probe the home menu runs: `Ok(subject)`, or a one-line reason it cannot be used.
    pub async fn probe(remote: Remote) -> std::result::Result<String, String> {
        let Ok(Some(credential)) = credential_for(&remote) else {
            return Err(format!("not logged in — `{} login {}`", brand::BRAND, remote.name));
        };
        let Ok(http) = http() else { return Err("HTTP client unavailable".into()) };
        let client = Self { remote, http, credential };
        match tokio::time::timeout(PROBE_TIMEOUT, client.get("/ragbits/api/me")).await {
            Ok(Ok(answer)) if answer.status.is_success() => Ok(answer
                .json()
                .ok()
                .and_then(|me| me["subject"].as_str().map(str::to_owned))
                .or(client.credential.subject)
                .unwrap_or_else(|| "?".into())),
            Ok(Ok(answer)) if answer.status == reqwest::StatusCode::UNAUTHORIZED => {
                Err(format!("session expired — `{} login {}`", brand::BRAND, client.remote.name))
            }
            Ok(Ok(answer)) => Err(format!("answered {}", answer.status)),
            Ok(Err(_)) => Err(format!("unreachable at {}", client.remote.url)),
            Err(_) => Err(format!("no answer within {} ms", PROBE_TIMEOUT.as_millis())),
        }
    }

    pub async fn get(&self, path: &str) -> Result<Answer> {
        self.send(path, |http, url| http.get(url)).await
    }

    pub async fn post_json(&self, path: &str, body: &serde_json::Value) -> Result<Answer> {
        self.send(path, |http, url| http.post(url).json(body)).await
    }

    pub async fn post(&self, path: &str) -> Result<Answer> {
        self.send(path, |http, url| http.post(url)).await
    }

    pub async fn delete(&self, path: &str) -> Result<Answer> {
        self.send(path, |http, url| http.delete(url)).await
    }

    /// `build` is called again for the replay after a refresh, which is what lets a body that
    /// cannot be cloned (a multipart upload) still be retried once.
    pub async fn send<F>(&self, path: &str, build: F) -> Result<Answer>
    where
        F: Fn(&reqwest::Client, String) -> reqwest::RequestBuilder,
    {
        let url = format!("{}{path}", self.remote.url);
        let first =
            self.dispatch(build(&self.http, url.clone()), &self.credential.access_token).await?;
        if first.status != reqwest::StatusCode::UNAUTHORIZED {
            return Ok(first);
        }
        let refreshed = match refresh(&self.http, &self.remote, &self.credential).await {
            Ok(credential) => credential,
            Err(err) => bail!(
                "{} rejected the session and it could not be refreshed ({err:#}) — run `{} login {}`",
                self.remote.name,
                brand::BRAND,
                self.remote.name
            ),
        };
        store_credential(&self.remote, refreshed.clone())?;
        let second = self.dispatch(build(&self.http, url), &refreshed.access_token).await?;
        if second.status == reqwest::StatusCode::UNAUTHORIZED {
            bail!(
                "{} still rejects the session after a refresh — run `{} login {}`",
                self.remote.name,
                brand::BRAND,
                self.remote.name
            );
        }
        Ok(second)
    }

    async fn dispatch(&self, request: reqwest::RequestBuilder, token: &str) -> Result<Answer> {
        let response = request
            .bearer_auth(token)
            .send()
            .await
            .with_context(|| format!("calling {} ({})", self.remote.name, self.remote.url))?;
        let status = response.status();
        let body = response.bytes().await.context("reading the launcher's answer")?;
        Ok(Answer { status, body })
    }
}

// --- build context upload --------------------------------------------------------------------

/// Tar + gzip a project root for `ragbits submit --remote --context <dir>`, honouring its
/// `.dockerignore`. The launcher re-runs the mandatory ignore check and the secret scan on what
/// arrives (@nb/adr/0033); this is the courtesy pass that keeps `.git` and `.venv` off the wire.
pub fn pack_context(root: &Path) -> Result<Vec<u8>> {
    let root = root.canonicalize().with_context(|| format!("context dir {}", root.display()))?;
    if !root.is_dir() {
        bail!("{} is not a directory", root.display());
    }
    let ignore = DockerIgnore::load(&root)?;
    let encoder = flate2::write::GzEncoder::new(Vec::new(), flate2::Compression::default());
    let mut archive = tar::Builder::new(encoder);
    archive.follow_symlinks(false);
    let mut stack = vec![root.clone()];
    while let Some(dir) = stack.pop() {
        let mut entries: Vec<_> = std::fs::read_dir(&dir)
            .with_context(|| format!("reading {}", dir.display()))?
            .collect::<std::io::Result<_>>()?;
        entries.sort_by_key(|entry| entry.file_name());
        for entry in entries {
            let path = entry.path();
            let relative = path.strip_prefix(&root).expect("inside root");
            let file_type = entry.file_type()?;
            if ignore.excludes(relative, file_type.is_dir()) {
                continue;
            }
            if file_type.is_dir() {
                archive.append_dir(relative, &path)?;
                stack.push(path);
            } else {
                archive.append_path_with_name(&path, relative)?;
            }
        }
    }
    let encoder = archive.into_inner()?;
    encoder.finish().context("compressing the context")
}

/// The subset of `.dockerignore` a build context needs: one pattern per line, `#` comments, `!`
/// negation, `*`, `?`, `**`, patterns anchored at the context root (Go `filepath.Match` with the
/// `**` extension, as the Docker reference describes). A directory excluded is pruned whole.
struct DockerIgnore {
    rules: Vec<(bool, Vec<String>)>,
}

impl DockerIgnore {
    fn load(root: &Path) -> Result<Self> {
        let raw = std::fs::read_to_string(root.join(".dockerignore")).unwrap_or_default();
        let rules = raw
            .lines()
            .map(str::trim)
            .filter(|line| !line.is_empty() && !line.starts_with('#'))
            .map(|line| {
                let (negate, pattern) = match line.strip_prefix('!') {
                    Some(rest) => (true, rest),
                    None => (false, line),
                };
                let pattern = pattern.trim_start_matches("./").trim_end_matches('/');
                (negate, pattern.split('/').map(str::to_owned).collect())
            })
            .collect();
        Ok(Self { rules })
    }

    fn excludes(&self, relative: &Path, _is_dir: bool) -> bool {
        let segments: Vec<&str> =
            relative.components().filter_map(|c| c.as_os_str().to_str()).collect();
        let mut excluded = false;
        for (negate, pattern) in &self.rules {
            // A pattern matches a path or any of its parents — that is what prunes a directory and
            // everything below it.
            let hit = (1..=segments.len()).any(|n| match_segments(pattern, &segments[..n]));
            if hit {
                excluded = !negate;
            }
        }
        excluded
    }
}

fn match_segments(pattern: &[String], path: &[&str]) -> bool {
    match (pattern.first(), path.first()) {
        (None, None) => true,
        (None, Some(_)) => false,
        (Some(_), None) => pattern.iter().all(|segment| segment == "**"),
        (Some(segment), Some(_)) if segment == "**" => {
            match_segments(&pattern[1..], path) || match_segments(pattern, &path[1..])
        }
        (Some(segment), Some(head)) => {
            glob_segment(segment, head) && match_segments(&pattern[1..], &path[1..])
        }
    }
}

/// `*` and `?` within one path segment, never crossing a `/`.
fn glob_segment(pattern: &str, text: &str) -> bool {
    let (p, t): (Vec<char>, Vec<char>) = (pattern.chars().collect(), text.chars().collect());
    let (mut pi, mut ti, mut star, mut backtrack) = (0usize, 0usize, None::<usize>, 0usize);
    while ti < t.len() {
        if pi < p.len() && (p[pi] == '?' || p[pi] == t[ti]) {
            pi += 1;
            ti += 1;
        } else if pi < p.len() && p[pi] == '*' {
            star = Some(pi);
            backtrack = ti;
            pi += 1;
        } else if let Some(s) = star {
            pi = s + 1;
            backtrack += 1;
            ti = backtrack;
        } else {
            return false;
        }
    }
    while pi < p.len() && p[pi] == '*' {
        pi += 1;
    }
    pi == p.len()
}
