//! Redirect sign-in for the console: the launcher runs the OIDC dance itself (ADR 0068).
//!
//! [ADR 0024](../../../docs/adr/0024-remote-launcher-administration-trusts-an-edge-identity.md)
//! gave the launcher one way to learn an external identity — believe headers an authenticating
//! edge injected. That needs an edge in front, which many deployments do not have, and it can
//! only ever assert "administrator", never a finer role. This module is the other way: the
//! launcher is the OAuth2 client, so Cognito, Google and a corporate issuer are three entries in
//! one list rather than three integrations.
//!
//! Shared authentication (ADR 0144) can create application accounts without console permissions.
//! Installation ownership requires a valid one-time setup capability; a verified address alone
//! never grants administration. Legacy console-only sign-in still requires a provisioned account.
//!
//! The rules mirror `ragbits_auth.oidc`, deliberately, because they are the ones that make the
//! discovered URLs trustworthy: the document's own `issuer` must be the one we asked about, every
//! discovered endpoint must be https, the router owns the CSRF `state` and consumes it exactly
//! once, and PKCE rides every exchange.
//!
//! **Identity comes from the ID token, verified against the issuer's published keys** (ADR 0072,
//! amending ADR 0055's userinfo rule). See [`crate::console_id_token`] for the checks and the key
//! cache; what lives here is the flow that feeds it — the nonce minted at `start`, held server-side
//! beside the PKCE verifier, and required to come back inside the token. Userinfo is not read
//! anywhere, and there is no fallback to it: a path that reads identity from an unsigned body when
//! verification does not work out is a path that makes verification optional.

use std::collections::HashMap;
use std::net::IpAddr;
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use anyhow::{anyhow, bail, Context, Result};
use base64::Engine;
use serde::Deserialize;
use sha2::{Digest, Sha256};

use crate::config::{ConsoleProviderConfig, ConsoleProviderKind};
use crate::console_id_token::{
    IdTokenRules, Jwks, VerifiedClaims, VerifyError, DEFAULT_LEEWAY, JWKS_TTL, MIN_JWKS_REFETCH,
};

/// How long an in-flight authorization may take. Long enough to type a password and answer an MFA
/// prompt, short enough that a stolen `state` is worthless by the time it is found.
const STATE_TTL: Duration = Duration::from_secs(600);

/// Ceiling on the whole map, so nothing can grow it without bound. With the per-address cap below
/// doing the fairness work, this is a memory bound and nothing else — reaching it means many
/// distinct addresses are mid-sign-in at once, which is a real load signal rather than one caller.
const MAX_PENDING: usize = 4096;

/// How many sign-ins one address may have in flight at once.
///
/// This is the cap that matters. The global ceiling alone made an unauthenticated flood a denial
/// of service on *everyone*: 256 GETs from one address filled the map, and every operator — on
/// every configured provider, since the map is shared — was refused until the states aged out.
/// Refusing the newcomer rather than evicting the oldest was the right half of the answer; the
/// missing half is that the flood must only ever exhaust its own share. Generous enough for a
/// person with several tabs and a stale flow or two, small enough that one address can never
/// crowd the map.
const MAX_PENDING_PER_ADDRESS: usize = 8;

/// What `start` hands the router: where to send the browser, and the state to mirror into a
/// cookie so the callback can prove the *same browser* began this sign-in.
///
/// Without that binding, an attacker can begin a sign-in, authenticate as **their own** account,
/// and feed the victim the callback URL — the victim's browser lands signed in as the attacker
/// (login CSRF / session fixation). The state alone proves only that *someone* started a flow.
pub struct Authorization {
    pub url: String,
    pub state: String,
}

/// One in-flight authorization, held between the redirect and the callback.
///
/// The `nonce` is back (ADR 0072). It was removed when nothing verified it — "a nonce nothing
/// verifies is not replay protection, it is a field that reads like some" — and that objection is
/// spent now that the ID token is checked for it. Note what it is and is not: it binds *this token*
/// to *this authorization request* (OIDC Core §15.5.2), which the single-use state does not do,
/// because the state proves only that some flow was started. It is not login-CSRF protection —
/// that is the job of the state cookie the router mirrors.
struct Pending {
    application: bool,
    /// Where an application sign-in lands once it succeeds, already vetted by [`safe_return_to`].
    return_to: Option<String>,
    link_session: Option<String>,
    provider: String,
    verifier: String,
    /// Minted at `start`, sent to the issuer in the clear, and compared against the ID token's own.
    /// What makes it binding is that *this* copy never left the launcher.
    nonce: String,
    /// When this authorization began, for the TTL that bounds a stolen state.
    started_at: Instant,
    /// Who began it, for the per-address cap. The *throttled* address — the forwarded hop behind a
    /// trusted edge, the TCP peer otherwise — so one edge is not one caller (the keying
    /// `POST /api/login` already uses).
    address: IpAddr,
}

/// Why [`ConsoleProvider::start`] could not begin a sign-in.
///
/// Two kinds, because the operator's next move differs: an issuer that will not answer is the
/// issuer's problem, and a full map is this caller's own. Collapsing them was how a flood came to
/// report itself as "that sign-in provider is not answering".
#[derive(Debug)]
pub enum StartError {
    Full(Full),
    Issuer(anyhow::Error),
}

/// Why an in-flight authorization could not be stored — the two have different answers, so the
/// route can say "you have too many open" rather than blaming the issuer.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Full {
    /// This address already holds [`MAX_PENDING_PER_ADDRESS`] in flight.
    ThisAddress,
    /// The whole map is at [`MAX_PENDING`] — genuine load, not one caller.
    Everyone,
}

#[derive(Default)]
pub struct PendingLogins {
    inner: Mutex<HashMap<String, Pending>>,
}

impl PendingLogins {
    pub fn for_link(&self, state: &str, session: String) {
        if let Some(pending) = self.inner.lock().expect("pending-login lock").get_mut(state) {
            pending.link_session = Some(session);
        }
    }

    /// Mark a live state as begun by the application, with where its success lands. A
    /// `return_to` that is not a same-origin relative path ([`safe_return_to`]) is dropped, and the
    /// flow lands on the application's root as before.
    pub fn for_application(&self, state: &str, return_to: Option<&str>) {
        if let Some(pending) = self.inner.lock().expect("pending-login lock").get_mut(state) {
            pending.application = true;
            pending.return_to = return_to.and_then(safe_return_to).map(str::to_owned);
        }
    }

    pub fn is_link(&self, state: &str) -> bool {
        self.inner
            .lock()
            .expect("pending-login lock")
            .get(state)
            .is_some_and(|held| held.link_session.is_some())
    }

    /// Whether a live state was begun by the application, without consuming it: a refused callback
    /// still lands where its flow began.
    pub fn is_application(&self, state: &str) -> bool {
        self.inner
            .lock()
            .expect("pending-login lock")
            .get(state)
            .is_some_and(|held| held.application)
    }

    /// Store an in-flight authorization, or refuse it.
    ///
    /// Refusing the *newcomer* rather than evicting the oldest is deliberate: eviction handed a
    /// flood a lever to expel every real operator mid-sign-in, and the person furthest through
    /// typing their password was always the one dropped. But refusing the newcomer against a
    /// *global* ceiling only moved the denial of service — the flood filled the one shared map and
    /// every operator, on every provider, was refused instead. So the cap that decides is
    /// per-address: a flood exhausts its own share and nobody else's, and the TTL drains it.
    fn put(&self, state: String, pending: Pending) -> Result<(), Full> {
        let mut map = self.inner.lock().expect("pending-login lock");
        map.retain(|_, held| held.started_at.elapsed() < STATE_TTL);
        if map.values().filter(|held| held.address == pending.address).count()
            >= MAX_PENDING_PER_ADDRESS
        {
            return Err(Full::ThisAddress);
        }
        if map.len() >= MAX_PENDING {
            return Err(Full::Everyone);
        }
        map.insert(state, pending);
        Ok(())
    }

    /// Take the state, or `None` if it was never issued, already used, or has expired. Consumed
    /// exactly once — that single-use is what stops a callback being replayed.
    fn take(&self, state: &str) -> Option<Pending> {
        let mut map = self.inner.lock().expect("pending-login lock");
        let pending = map.remove(state)?;
        (pending.started_at.elapsed() < STATE_TTL).then_some(pending)
    }
}

// --- discovery ---------------------------------------------------------------------------------

#[derive(Clone, Debug)]
pub struct Endpoints {
    pub authorize_url: String,
    pub token_url: String,
    /// Where this issuer publishes the keys its ID tokens are signed with. Required: OIDC Discovery
    /// §3 marks `jwks_uri` REQUIRED, and an issuer whose keys cannot be read is one nobody can be
    /// signed in against now that the token is the identity.
    pub jwks_url: String,
    /// The issuer's own name for itself, **verbatim** — kept, not merely compared. The check below
    /// normalizes a trailing slash so an operator's `issuer` need not match to the byte; `iss` in an
    /// ID token does have to (OIDC Core §3.1.3.7 step 2), and it is this string it must equal.
    pub issuer: String,
    /// How the token endpoint wants this client authenticated. OIDC Discovery §3 makes
    /// `client_secret_basic` the meaning of an absent list, and OAuth 2.0 §2.3.1 the method a
    /// server must support — so silence and "either" both mean Basic, and only an issuer that
    /// rules Basic out gets the secret in the form.
    pub basic_auth: bool,
}

#[derive(Deserialize)]
struct DiscoveryDocument {
    issuer: Option<String>,
    authorization_endpoint: Option<String>,
    token_endpoint: Option<String>,
    // No `userinfo_endpoint`: identity comes from the ID token (ADR 0072), so the field is not
    // read, and serde ignores a claim the struct does not name — an issuer publishing one is fine.
    jwks_uri: Option<String>,
    token_endpoint_auth_methods_supported: Option<Vec<String>>,
}

fn is_https(url: &str) -> bool {
    url.starts_with("https://")
}

/// Loopback issuers over plain http are allowed, for a local Keycloak or a test double. Nothing
/// else: a browser and a client secret are sent to these URLs.
///
/// The *host* is parsed and compared exactly — a prefix match accepted
/// `http://localhost.attacker.com` and `http://127.0.0.1.evil.io`, which is
/// how a suffix turns an exemption into a hole. Mirrors `ragbits_auth.oidc._INSECURE_OK_HOSTS`.
fn insecure_allowed(url: &str) -> bool {
    let Some(rest) = url.strip_prefix("http://") else {
        return false;
    };
    let authority = rest.split(['/', '?', '#']).next().unwrap_or("");
    // `[::1]:9000` keeps its brackets through the port split; a bare host splits on ':'.
    let host = if let Some(bracketed) = authority.strip_prefix('[') {
        match bracketed.split_once(']') {
            Some((inside, _port)) => inside,
            None => return false,
        }
    } else {
        authority.split(':').next().unwrap_or("")
    };
    matches!(host, "localhost" | "127.0.0.1" | "::1")
}

fn endpoint_ok(url: &str) -> bool {
    is_https(url) || insecure_allowed(url)
}

/// Fetch and check the issuer's discovery document.
///
/// The issuer-match check is what makes every URL below trustworthy: without it, anything that can
/// answer at the well-known path can nominate the endpoint a browser and a client secret are sent
/// to — and, now, the key set an ID token is verified against, which would make the signature check
/// theatre.
async fn discover(client: &reqwest::Client, issuer: &str) -> Result<Endpoints> {
    let issuer = issuer.trim_end_matches('/');
    let url = format!("{issuer}/.well-known/openid-configuration");
    let response = client
        .get(&url)
        .header("accept", "application/json")
        .send()
        .await
        .with_context(|| format!("could not reach the issuer at {url}"))?;
    if !response.status().is_success() {
        bail!("discovery at {url} answered {}", response.status());
    }
    let document: DiscoveryDocument =
        response.json().await.with_context(|| format!("discovery at {url} is not JSON"))?;
    endpoints_from(issuer, document)
}

/// The checking half of discovery, over a document that has already been fetched.
///
/// Split out from [`discover`] so it can be tested without a network — and because it is the half
/// that carries the security rules. Every one of them was untested until it was: the issuer match,
/// the https gate, and the requirement that a key set be published at all.
fn endpoints_from(issuer: &str, document: DiscoveryDocument) -> Result<Endpoints> {
    let declared_issuer = match document.issuer.as_deref() {
        Some(declared) if declared.trim_end_matches('/') == issuer => declared.to_owned(),
        Some(declared) => {
            bail!(
                "discovery issuer mismatch: the document says {declared:?}, configured {issuer:?}"
            )
        }
        None => bail!("the {issuer} discovery document declares no issuer"),
    };

    let endpoint = |claim: &str, value: Option<String>| -> Result<String> {
        let url = value
            .filter(|url| !url.is_empty())
            .with_context(|| format!("the {issuer} discovery document is missing {claim:?}"))?;
        if !endpoint_ok(&url) {
            bail!("{issuer} {claim} is not https: {url:?}");
        }
        Ok(url)
    };
    let authorize_url = endpoint("authorization_endpoint", document.authorization_endpoint)?;
    let token_url = endpoint("token_endpoint", document.token_endpoint)?;
    // Required, and held to the same https gate as the rest: an ID token verified against a key set
    // fetched over plaintext is verified against whatever the path attacker chose to publish.
    let jwks_url = endpoint("jwks_uri", document.jwks_uri)?;

    let basic_auth = match document.token_endpoint_auth_methods_supported {
        Some(methods) if !methods.is_empty() => {
            methods.iter().any(|method| method == "client_secret_basic")
        }
        _ => true,
    };
    Ok(Endpoints { authorize_url, token_url, jwks_url, issuer: declared_issuer, basic_auth })
}

/// One configured provider, with its discovery cached for the process.
pub struct ConsoleProvider {
    config: ConsoleProviderConfig,
    endpoints: tokio::sync::OnceCell<Endpoints>,
    /// The *cell* is once-only; the keys inside it are not. Endpoints do not rotate and keys do, so
    /// `Jwks` owns its own TTL and refetch floor (ADR 0072).
    jwks: tokio::sync::OnceCell<Jwks>,
    /// Where GitHub is, for a `kind = "github"` provider (ADR 0276). Fixed, not discovered.
    github: crate::console_github::Endpoints,
}

/// Who the issuer says signed in.
pub struct ExternalIdentity {
    pub access_token: Option<String>,
    pub refresh_token: Option<String>,
    pub expires_in: Option<u64>,
    /// The issuer's opaque id for this person — the key of `admin/identities` (retired record 0069; current contract: ADR 0233).
    pub subject: String,
    pub email: String,
    pub email_verified: bool,
    /// What the developer sign-in page said about this person (ADR 0167); `None` on every other
    /// path. Handed to the application's login hook, never stored in a launcher session.
    pub developer: Option<crate::developer_sign_in::DeveloperRecord>,
    /// The verified token's `iss`, which the application pins the identity to (ADR 0237). `None`
    /// on a path with no issuer (the password form, the developer sign-in).
    pub issuer: Option<String>,
    /// The verified claims the provider is configured to forward (`forward_claims`, ADR 0237);
    /// handed to the application's login hook only.
    pub forwarded_claims: serde_json::Map<String, serde_json::Value>,
    /// The token's `sub` when a configured `subject_claim` named a different id. An identity stored
    /// under it is re-keyed to `subject` at sign-in, so switching an existing provider to
    /// `subject_claim` keeps the people who signed in before (ADR 0237). `None` everywhere else.
    pub previous_subject: Option<String>,
}

/// Provider tokens accompany the verified identity only for the private application hook.
/// They are not part of the launcher session mapping or a browser response.
#[derive(Deserialize)]
struct TokenResponse {
    access_token: Option<String>,
    refresh_token: Option<String>,
    expires_in: Option<u64>,
    /// The issuer's signed statement about who signed in — the identity (ADR 0072). OIDC Core
    /// §3.1.3.3 makes it REQUIRED, so a response without one is not an OIDC token response at all.
    id_token: Option<String>,
}

/// Expand `${VAR}` against the process environment.
///
/// A client secret belongs in one place. This repo already keeps them in `.env`, which `mise`
/// loads (redacted) into the environment every task runs under, so `client_secret = "${OIDC_CLIENT_SECRET}"`
/// lets `config.toml` *name* a secret without holding a copy that would go stale the moment the
/// real one is rotated. An unset variable expands to empty, which reads downstream as
/// "not configured" — the provider is shown disabled saying what it needs, rather than sent to an
/// issuer with the literal string `${OIDC_CLIENT_SECRET}` as its credential.
fn expand_env(value: &str) -> String {
    let Some(name) = value.strip_prefix("${").and_then(|rest| rest.strip_suffix('}')) else {
        return value.to_owned();
    };
    std::env::var(name).unwrap_or_default()
}

impl ConsoleProvider {
    pub fn new(config: ConsoleProviderConfig) -> Self {
        let config = ConsoleProviderConfig {
            issuer: expand_env(&config.issuer).trim_end_matches('/').to_owned(),
            client_id: expand_env(&config.client_id),
            client_secret: config
                .client_secret
                .as_deref()
                .map(expand_env)
                .filter(|secret| !secret.is_empty()),
            organization: config
                .organization
                .as_deref()
                // Read literally, never through `${VAR}`: an unset variable expands to empty, and an
                // empty organization would silently lift the restriction it was written to impose.
                // Boot validation refuses anything that is not an organization login.
                .map(|organization| organization.trim().to_lowercase())
                .filter(|organization| !organization.is_empty()),
            ..config
        };
        Self {
            config,
            endpoints: tokio::sync::OnceCell::new(),
            jwks: tokio::sync::OnceCell::new(),
            github: crate::console_github::Endpoints::default(),
        }
    }

    pub fn name(&self) -> &str {
        &self.config.name
    }

    pub fn display_name(&self) -> &str {
        self.config.display_name.as_deref().unwrap_or(&self.config.name)
    }

    /// The developer sign-in (ADR 0167): no issuer to redirect to, so `/api/auth/login/{name}`
    /// sends the browser to the launcher's own sign-in page instead of [`Self::start`].
    pub fn is_developer(&self) -> bool {
        self.config.kind == ConsoleProviderKind::Developer
    }

    /// Sign in with GitHub (ADR 0276): a redirect like an issuer's, with fixed endpoints and
    /// identity read from GitHub's API instead of an ID token.
    pub fn is_github(&self) -> bool {
        self.config.kind == ConsoleProviderKind::Github
    }

    /// What `describe` and the project's `RAGBITS_AUTH_PROVIDERS` call this provider's kind.
    pub fn kind(&self) -> &'static str {
        match self.config.kind {
            ConsoleProviderKind::Oidc => "oidc",
            ConsoleProviderKind::Developer => "developer",
            ConsoleProviderKind::Github => "github",
        }
    }

    /// Whether this provider can actually sign anyone in. A declared-but-blank entry renders as a
    /// disabled button that says what is missing, rather than a button that fails on click.
    pub fn configured(&self) -> bool {
        self.missing().is_none()
    }

    pub fn missing(&self) -> Option<&'static str> {
        if self.is_developer() {
            None
        } else if self.is_github() {
            // No issuer to name, and GitHub's token endpoint takes no public client: without the
            // secret the exchange cannot succeed, so say so on the button rather than after it.
            if self.config.client_id.trim().is_empty() {
                Some("client_id")
            } else if self.config.client_secret.is_none() {
                Some("client_secret")
            } else {
                None
            }
        } else if self.config.issuer.trim().is_empty() {
            Some("issuer")
        } else if self.config.client_id.trim().is_empty() {
            Some("client_id")
        } else {
            None
        }
    }

    async fn endpoints(&self, client: &reqwest::Client) -> Result<&Endpoints> {
        // `OnceCell::get_or_try_init` re-checks under its own lock, so two racing sign-ins do one
        // fetch and a failed discovery is not cached — the issuer may simply have been restarting.
        self.endpoints.get_or_try_init(|| discover(client, &self.config.issuer)).await
    }

    /// Where this launcher receives the callback. Derived from `server.public_url` when the
    /// deployment states one, because that is the string already registered in someone else's
    /// OAuth2 client config; loopback otherwise, for local development.
    fn redirect_uri(&self, public_url: Option<&str>, port: u16) -> String {
        let base = public_url
            .map(|url| url.trim_end_matches('/').to_owned())
            .unwrap_or_else(|| crate::config::loopback_origin(port));
        format!("{base}/api/auth/callback/{}", self.config.name)
    }

    /// Begin a sign-in: mint the state, a PKCE verifier and a nonce, and build the authorize URL.
    ///
    /// Three secrets for three different jobs, and it is worth keeping them apart. The *state* is
    /// returned so the router can mirror it into a cookie, which binds the flow to the browser that
    /// started it. The *verifier* never leaves the launcher and proves the redemption comes from the
    /// caller who began the flow. The *nonce* travels in the clear and comes back inside the ID
    /// token, which is what stops a token minted for one sign-in completing another (ADR 0072).
    pub async fn start(
        &self,
        client: &reqwest::Client,
        pending: &PendingLogins,
        public_url: Option<&str>,
        port: u16,
        address: IpAddr,
    ) -> std::result::Result<Authorization, StartError> {
        let state = random_token();
        let verifier = random_token();
        let nonce = random_token();
        let challenge = base64::engine::general_purpose::URL_SAFE_NO_PAD
            .encode(Sha256::digest(verifier.as_bytes()));
        if self.is_github() {
            // No discovery and no nonce (ADR 0276); the state, the verifier and the per-address
            // cap are the same as an issuer's.
            let scopes = crate::console_github::scopes(
                self.config.scopes.as_deref(),
                self.config.organization.as_deref(),
            );
            let url = crate::console_github::authorize_url(
                &self.github,
                &self.config.client_id,
                &self.redirect_uri(public_url, port),
                &scopes,
                &state,
                &challenge,
            );
            let mirrored = state.clone();
            pending
                .put(
                    state,
                    Pending {
                        application: false,
                        return_to: None,
                        link_session: None,
                        provider: self.config.name.clone(),
                        verifier,
                        nonce,
                        started_at: Instant::now(),
                        address,
                    },
                )
                .map_err(StartError::Full)?;
            return Ok(Authorization { url, state: mirrored });
        }
        let endpoints = self.endpoints(client).await.map_err(StartError::Issuer)?;
        let scopes = self.config.scopes.as_deref().unwrap_or("openid email profile");
        let url = format!(
            "{}{}response_type=code&client_id={}&redirect_uri={}&scope={}&state={}&nonce={}\
             &code_challenge={}&code_challenge_method=S256",
            endpoints.authorize_url,
            query_separator(&endpoints.authorize_url),
            urlencode(&self.config.client_id),
            urlencode(&self.redirect_uri(public_url, port)),
            urlencode(scopes),
            urlencode(&state),
            urlencode(&nonce),
            urlencode(&challenge),
        );
        let mirrored = state.clone();
        pending
            .put(
                state,
                Pending {
                    application: false,
                    return_to: None,
                    link_session: None,
                    provider: self.config.name.clone(),
                    verifier,
                    nonce,
                    started_at: Instant::now(),
                    address,
                },
            )
            .map_err(StartError::Full)?;
        let url = if self.config.issuer.trim_end_matches('/') == "https://accounts.google.com" {
            format!("{url}&access_type=offline&prompt=consent")
        } else {
            url
        };
        Ok(Authorization { url, state: mirrored })
    }

    /// The keys this provider's ID tokens are verified against, built on first use.
    async fn keys(&self, endpoints: &Endpoints) -> &Jwks {
        self.jwks
            .get_or_init(|| async {
                Jwks::over_http(
                    endpoints.jwks_url.clone(),
                    self.config.jwks_cache_secs.map_or(JWKS_TTL, Duration::from_secs),
                    self.config.jwks_min_refetch_secs.map_or(MIN_JWKS_REFETCH, Duration::from_secs),
                )
            })
            .await
    }

    /// What an ID token from this issuer, for this client, has to say.
    ///
    /// The issuer compared against is the one the *document* declared, verbatim — not the one an
    /// operator configured. Discovery already pinned the two to each other modulo a trailing slash
    /// (a spelling, not a different issuer); `iss` is compared exactly, so the byte-exact string has
    /// to come from the issuer's own mouth.
    fn rules(&self, endpoints: &Endpoints) -> IdTokenRules {
        IdTokenRules {
            issuers: vec![endpoints.issuer.clone()],
            // The client id, unless this issuer is configured to mint tokens for a named resource
            // instead — some are, and then `aud` is that name and the client id is only in `azp`.
            audience: self.config.audience.clone().unwrap_or_else(|| self.config.client_id.clone()),
            leeway: self.config.clock_skew_secs.map_or(DEFAULT_LEEWAY, Duration::from_secs),
        }
    }

    /// Finish a sign-in: exchange the code, then verify the ID token it bought (ADR 0072).
    ///
    /// The exchange is over TLS to a discovered, issuer-matched endpoint, so what comes back is the
    /// issuer's — but "came over a channel we trust" and "was signed by the party we trust" are
    /// different facts, and only the second survives a compromised or misconfigured hop. Identity
    /// therefore comes from the verified token. Userinfo is not called, here or anywhere: a fallback
    /// to it would make this verification optional for anyone able to break it.
    pub async fn complete(
        &self,
        client: &reqwest::Client,
        code: &str,
        flow: &ResumedFlow,
        public_url: Option<&str>,
        port: u16,
    ) -> std::result::Result<ExternalIdentity, CompleteError> {
        let verifier = &flow.verifier;
        if self.is_github() {
            // The one provider with no ID token to verify: identity comes from GitHub's API, in
            // `console_github` and nowhere else (ADR 0276).
            let github = crate::console_github::Client {
                name: &self.config.name,
                client_id: &self.config.client_id,
                client_secret: self.config.client_secret.as_deref().unwrap_or_default(),
                organization: self.config.organization.as_deref(),
            };
            return crate::console_github::complete(
                client,
                &self.github,
                &github,
                code,
                verifier,
                &self.redirect_uri(public_url, port),
            )
            .await;
        }
        let endpoints = self.endpoints(client).await.map_err(CompleteError::Issuer)?;
        let redirect_uri = self.redirect_uri(public_url, port);
        let mut form = vec![
            ("grant_type", "authorization_code".to_owned()),
            ("code", code.to_owned()),
            ("redirect_uri", redirect_uri),
            ("code_verifier", verifier.to_owned()),
        ];
        let mut request = client.post(&endpoints.token_url);
        match (&self.config.client_secret, endpoints.basic_auth) {
            (Some(secret), true) if !secret.is_empty() => {
                request = request.basic_auth(&self.config.client_id, Some(secret));
            }
            (Some(secret), false) if !secret.is_empty() => {
                form.push(("client_id", self.config.client_id.clone()));
                form.push(("client_secret", secret.clone()));
            }
            // A public client: PKCE is the whole proof, and the client id still identifies it.
            _ => form.push(("client_id", self.config.client_id.clone())),
        }
        let response = request.form(&form).send().await.map_err(|err| {
            CompleteError::Issuer(
                anyhow::Error::new(err)
                    .context(format!("the {} token endpoint did not answer", self.config.name)),
            )
        })?;
        if !response.status().is_success() {
            return Err(CompleteError::Issuer(anyhow!(
                "the {} token endpoint answered {}",
                self.config.name,
                response.status()
            )));
        }
        let token: TokenResponse = response.json().await.map_err(|err| {
            CompleteError::Issuer(
                anyhow::Error::new(err)
                    .context(format!("the {} token response is not JSON", self.config.name)),
            )
        })?;
        // OIDC Core §3.1.3.3 makes `id_token` REQUIRED, so its absence is a broken *exchange*
        // rather than an untrustworthy identity — a different fact, and a different thing to tell
        // the operator to go and look at.
        let id_token = token.id_token.filter(|token| !token.is_empty()).ok_or_else(|| {
            CompleteError::Issuer(anyhow!(
                "the {} token response carries no id_token",
                self.config.name
            ))
        })?;

        let claims: VerifiedClaims = crate::console_id_token::verify(
            &id_token,
            &self.rules(endpoints),
            self.keys(endpoints).await,
            &flow.nonce,
        )
        .await
        .map_err(|err| match err {
            VerifyError::Untrusted(err) => CompleteError::Untrusted(err),
            VerifyError::Unavailable(err) => CompleteError::Issuer(err),
        })?;

        let email = claims
            .email
            .as_deref()
            .map(crate::admin_accounts::normalize_address)
            .unwrap_or_default();
        if email.is_empty() {
            return Err(CompleteError::Untrusted(anyhow!(
                "the {} id token carries no email address",
                self.config.name
            )));
        }
        // Shaped like an address, not merely non-empty. This claim is the whole basis on which
        // `admin_accounts::account_for_claim` hands out an account, and the launcher's most
        // privileged one is keyed by a bare word (`BOOTSTRAP_SUBJECT` is `admin`) — so an issuer
        // asserting `{"email": "admin", "email_verified": true}` would link onto the seeded
        // administrator. An issuer may name whoever it likes; it may not name something that is
        // not an address at all.
        if !crate::admin_accounts::address_shaped(&email) {
            return Err(CompleteError::Untrusted(anyhow!(
                "the {} id token asserts {email:?}, which is not an email address",
                self.config.name
            )));
        }
        let subject = subject_for(&self.config, &claims).map_err(CompleteError::Untrusted)?;
        let previous_subject = Some(claims.subject.clone()).filter(|sub| *sub != subject);
        let email_verified = email_is_verified(&self.config, &claims, &email);
        let forwarded_claims = self
            .config
            .forward_claims
            .iter()
            .filter_map(|name| claims.claims.get(name).map(|value| (name.clone(), value.clone())))
            .collect();
        Ok(ExternalIdentity {
            access_token: token.access_token,
            refresh_token: token.refresh_token,
            expires_in: token.expires_in,
            subject,
            email_verified,
            email,
            developer: None,
            previous_subject,
            issuer: Some(claims.issuer).filter(|issuer| !issuer.is_empty()),
            forwarded_claims,
        })
    }
}

/// The person's id at this issuer: `sub`, or the provider's `subject_claim` (ADR 0237). A configured
/// claim that is absent or not a non-empty string refuses the sign-in rather than falling back to
/// `sub` — two ids for one person under one provider would be two identities.
fn subject_for(config: &ConsoleProviderConfig, claims: &VerifiedClaims) -> Result<String> {
    let Some(name) = config.subject_claim.as_deref().filter(|name| !name.is_empty()) else {
        return Ok(claims.subject.clone());
    };
    claims
        .claims
        .get(name)
        .and_then(serde_json::Value::as_str)
        .filter(|value| !value.is_empty() && !value.chars().any(char::is_control))
        .map(str::to_owned)
        .ok_or_else(|| anyhow!("the {} id token carries no `{name}` claim", config.name))
}

/// Whether the address counts as verified: the token says so in any spelling issuers use, or its
/// domain is one this provider's issuer controls (`verified_email_domains`, ADR 0237).
fn email_is_verified(config: &ConsoleProviderConfig, claims: &VerifiedClaims, email: &str) -> bool {
    // Entra B2B guests do not inherit the tenant's authority over an email domain.
    // Apply this before forwarding a verification verdict to the application, too.
    if claims.claims.get("acct").is_some_and(|value| {
        value.as_i64() == Some(1) || value.as_str().is_some_and(|value| value.trim() == "1")
    }) {
        return false;
    }
    if claims.email_verified.as_ref().is_some_and(claim_is_true) {
        return true;
    }
    let domain = email.rsplit_once('@').map(|(_, domain)| domain).unwrap_or("");
    !domain.is_empty()
        && config
            .verified_email_domains
            .iter()
            .any(|allowed| allowed.trim().eq_ignore_ascii_case(domain))
}

/// Why a sign-in could not be finished. Two kinds, because the operator's next move differs and the
/// console says which: an issuer that will not answer is a retry, an assertion that did not verify
/// is a client id, a clock or an attack.
#[derive(Debug)]
pub enum CompleteError {
    /// The issuer would not complete the exchange, or its keys could not be read at all.
    Issuer(anyhow::Error),
    /// The exchange worked and the identity it bought did not survive checking.
    Untrusted(anyhow::Error),
    /// The person is who the provider says and this provider does not admit them: not an active
    /// member of the organization a GitHub sign-in is restricted to (ADR 0276).
    Refused(anyhow::Error),
}

impl CompleteError {
    /// What the console is bounced back with. A distinct value for an unverifiable identity, so the
    /// sign-in screen does not blame an issuer that answered perfectly well.
    pub fn refusal_query(&self) -> &'static str {
        match self {
            CompleteError::Issuer(_) => "?signin=exchange_failed",
            CompleteError::Untrusted(_) => "?signin=untrusted_token",
            // The words the console has for "you are known and not let in" already say what the
            // person should do next, whoever it was that refused.
            CompleteError::Refused(_) => "?signin=application_refused",
        }
    }
}

impl std::fmt::Display for CompleteError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            CompleteError::Issuer(err)
            | CompleteError::Untrusted(err)
            | CompleteError::Refused(err) => write!(f, "{err:#}"),
        }
    }
}

fn claim_is_true(value: &serde_json::Value) -> bool {
    match value {
        serde_json::Value::Bool(flag) => *flag,
        serde_json::Value::String(text) => {
            let text = text.trim();
            text.eq_ignore_ascii_case("true") || text == "1"
        }
        serde_json::Value::Number(number) => number.as_i64() == Some(1),
        _ => false,
    }
}

/// The two secrets a callback needs back out of the pending map: what proves the redemption is this
/// caller's, and what the ID token has to carry. A struct rather than a tuple because a bare
/// `(String, String)` of two same-typed secrets is one refactor away from being handed over swapped.
pub struct ResumedFlow {
    pub application: bool,
    /// Where a successful application sign-in lands instead of `/` — vetted when it was stored.
    pub return_to: Option<String>,
    pub link_session: Option<String>,
    pub verifier: String,
    pub nonce: String,
}

/// The providers this launcher serves, in declared order — which is the order the sign-in screen
/// offers them.
pub struct ConsoleProviders {
    providers: Vec<ConsoleProvider>,
    pub pending: PendingLogins,
}

impl ConsoleProviders {
    /// Build the registry, refusing two providers that claim one name: one of them would be
    /// unreachable, and finding that out from a login that silently went to the wrong issuer is
    /// worse than not starting (the rule ADR 0049 sets on the project side).
    pub fn build(configs: &[ConsoleProviderConfig]) -> Result<Self> {
        let mut seen = std::collections::BTreeSet::new();
        for config in configs {
            let name = config.name.trim();
            // A configured issuer must be https, loopback-http excepted — checked HERE, at boot,
            // not merely on the discovered endpoints: a plaintext discovery fetch lets anyone on
            // the path answer it, echo the configured issuer back, and nominate https endpoints
            // of their own — which passes every later check and walks off with the client secret
            // `ragbits_auth.oidc` refuses the same way at construction.
            let issuer = expand_env(&config.issuer);
            let issuer = issuer.trim();
            if !issuer.is_empty() && !issuer.starts_with("https://") && !insecure_allowed(issuer) {
                bail!(
                    "console sign-in provider {name:?}: issuer must be https (got {issuer:?}); \
                     http is accepted only on localhost, 127.0.0.1 and ::1 for local development"
                );
            }
            if name.is_empty() {
                bail!("a console sign-in provider needs a name");
            }
            if name.contains('/')
                || name.contains(char::is_whitespace)
                || name.contains(char::is_control)
            {
                // Control characters included deliberately: the launcher's identity keys are
                // NUL-joined (`admin_accounts::IDENTITIES`), and a provider name is one half of
                // that key — the no-straddle promise is enforced at both ends.
                bail!("console sign-in provider {name:?} must be one path-safe word");
            }
            if !seen.insert(name.to_owned()) {
                bail!("two console sign-in providers are both named {name:?}");
            }
        }
        // One developer sign-in at most: its page and routes are the launcher's, not a provider's,
        // and two would leave the page to guess which name to hand the application's hook.
        if configs.iter().filter(|config| config.kind == ConsoleProviderKind::Developer).count() > 1
        {
            bail!("at most one console sign-in provider may be kind = \"developer\"");
        }
        Ok(Self {
            providers: configs
                .iter()
                .map(|config| {
                    // Trimmed at construction so validation and the stored name cannot disagree:
                    // `name = " google"` used to pass the checks and then build
                    // `/callback/ google`.
                    ConsoleProvider::new(ConsoleProviderConfig {
                        name: config.name.trim().to_owned(),
                        ..config.clone()
                    })
                })
                .collect(),
            pending: PendingLogins::default(),
        })
    }

    /// Whether no redirect provider is configured. The launcher then claims no sign-in routes:
    /// a project served at the root owns `/api/auth/*`, its own OAuth callback included. A
    /// declared-but-blank provider counts: it is on the sign-in screen, so its routes are claimed.
    pub fn is_empty(&self) -> bool {
        self.providers.is_empty()
    }

    pub fn by_name(&self, name: &str) -> Option<&ConsoleProvider> {
        self.providers.iter().find(|provider| provider.name() == name)
    }

    /// The developer sign-in, when this launcher declares one (ADR 0167).
    pub fn developer(&self) -> Option<&ConsoleProvider> {
        self.providers.iter().find(|provider| provider.is_developer())
    }

    /// What the sign-in screen renders from: a button per provider, and whether it can be used.
    pub fn describe(&self) -> Vec<serde_json::Value> {
        self.providers
            .iter()
            .map(|provider| {
                serde_json::json!({
                    "name": provider.name(),
                    "display_name": provider.display_name(),
                    "configured": provider.configured(),
                    "missing": provider.missing(),
                    "kind": provider.kind(),
                })
            })
            .collect()
    }

    /// Consume an in-flight state, returning the provider it belongs to and its PKCE verifier.
    pub fn take_pending(&self, state: &str) -> Option<(&ConsoleProvider, ResumedFlow)> {
        let pending = self.pending.take(state)?;
        let provider = self.by_name(&pending.provider)?;
        Some((
            provider,
            ResumedFlow {
                application: pending.application,
                return_to: pending.return_to,
                link_session: pending.link_session,
                verifier: pending.verifier,
                nonce: pending.nonce,
            },
        ))
    }
}

/// One HTTP client for every issuer call, built once: connection reuse across discovery, the token
/// exchange and the key set, and one place the timeout lives.
pub fn issuer_client() -> &'static reqwest::Client {
    static CLIENT: OnceLock<reqwest::Client> = OnceLock::new();
    CLIENT.get_or_init(|| {
        reqwest::Client::builder()
            .timeout(Duration::from_secs(10))
            .build()
            .expect("building the issuer HTTP client")
    })
}

fn random_token() -> String {
    base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(rand::random::<[u8; 32]>())
}

/// Percent-encode a query value. Hand-rolled rather than another dependency: the set of
/// characters that may appear unescaped in a query value is small and fixed.
/// `&` when a URL already carries a query, `?` otherwise.
///
/// The parameters below are all escaped, but the base is the issuer's own discovered
/// `authorization_endpoint`, spliced whole. Published as `https://idp.example/auth?realm=corp` —
/// the shape Keycloak-style and some legacy deployments serve — an unconditional `?` yields
/// `...?realm=corp?response_type=code`, where `response_type` is read as part of `realm`'s value
/// and the authorization request is malformed. A fragment cannot appear here: `endpoint()` refuses
/// anything but an absolute https URL from discovery.
fn query_separator(url: &str) -> &'static str {
    if url.contains('?') {
        "&"
    } else {
        "?"
    }
}

/// The longest `return_to` an application sign-in keeps.
const MAX_RETURN_TO: usize = 2048;

/// A `return_to` an application sign-in may land on, or `None` to fall back to the default landing.
///
/// Only a same-origin relative path passes: it starts with one `/` (not `//` nor `/\`, which
/// browsers read as another host), holds no backslash, whitespace or control character, and is at
/// most [`MAX_RETURN_TO`] bytes. Anything else would make the sign-in an open redirect, so it is
/// ignored rather than refused — the person is mid-sign-in and still lands somewhere useful.
pub fn safe_return_to(value: &str) -> Option<&str> {
    let ok = value.len() <= MAX_RETURN_TO
        && value.starts_with('/')
        && !value.starts_with("//")
        && !value.contains('\\')
        && !value.chars().any(|c| c.is_whitespace() || c.is_control());
    ok.then_some(value)
}

pub(crate) fn urlencode(value: &str) -> String {
    let mut out = String::with_capacity(value.len());
    for byte in value.bytes() {
        match byte {
            b'A'..=b'Z' | b'a'..=b'z' | b'0'..=b'9' | b'-' | b'_' | b'.' | b'~' => {
                out.push(byte as char)
            }
            _ => out.push_str(&format!("%{byte:02X}")),
        }
    }
    out
}

#[cfg(test)]
mod tests {
    /// An issuer may publish an `authorization_endpoint` that already carries a query — the shape
    /// Keycloak-style deployments serve. Splicing `?` onto it folds `response_type` into the last
    /// parameter's value and the authorization request is malformed.
    #[test]
    fn an_endpoint_that_already_has_a_query_gains_parameters_rather_than_a_second_question_mark() {
        assert_eq!(super::query_separator("https://idp.example/auth"), "?");
        assert_eq!(super::query_separator("https://idp.example/auth?realm=corp"), "&");
    }

    use super::*;

    fn config(name: &str) -> ConsoleProviderConfig {
        ConsoleProviderConfig {
            name: name.into(),
            kind: ConsoleProviderKind::Oidc,
            display_name: None,
            issuer: "https://issuer.example".into(),
            client_id: "client".into(),
            client_secret: None,
            scopes: None,
            audience: None,
            clock_skew_secs: None,
            jwks_cache_secs: None,
            jwks_min_refetch_secs: None,
            subject_claim: None,
            verified_email_domains: Vec::new(),
            forward_claims: Vec::new(),
            organization: None,
        }
    }

    fn github(organization: Option<&str>) -> ConsoleProviderConfig {
        ConsoleProviderConfig {
            kind: ConsoleProviderKind::Github,
            issuer: String::new(),
            client_secret: Some("secret".into()),
            organization: organization.map(str::to_owned),
            ..config("github")
        }
    }

    /// GitHub has no issuer to name, and its token endpoint takes no public client (ADR 0276).
    #[test]
    fn a_github_provider_needs_a_client_and_its_secret_and_no_issuer() {
        let providers = ConsoleProviders::build(&[github(None)]).unwrap();
        let described = providers.describe();
        assert_eq!(described[0]["kind"], "github");
        assert_eq!(described[0]["configured"], true);

        let mut secretless = github(None);
        secretless.client_secret = None;
        assert_eq!(ConsoleProvider::new(secretless).missing(), Some("client_secret"));
        let mut clientless = github(None);
        clientless.client_id = String::new();
        assert_eq!(ConsoleProvider::new(clientless).missing(), Some("client_id"));
    }

    /// No discovery round trip: the URL is built from GitHub's fixed endpoint, and the flow is held
    /// in the same pending map, under the same state, as an issuer's.
    #[tokio::test]
    async fn a_github_sign_in_starts_at_githubs_own_endpoint_without_discovery() {
        let provider = ConsoleProvider::new(github(Some(" Acme ")));
        let pending = PendingLogins::default();

        let authorization = provider
            .start(issuer_client(), &pending, Some("https://ragbits.example.com"), 8000, addr(1))
            .await
            .unwrap();

        assert!(
            authorization
                .url
                .starts_with("https://github.com/login/oauth/authorize?client_id=client&"),
            "{}",
            authorization.url
        );
        let callback = urlencode("https://ragbits.example.com/api/auth/callback/github");
        assert!(authorization.url.contains(&format!("&redirect_uri={callback}&")));
        // The organization is trimmed and lower-cased once, at construction, and asks for read:org.
        assert_eq!(provider.config.organization.as_deref(), Some("acme"));
        assert!(authorization.url.contains("&scope=read%3Auser%20user%3Aemail%20read%3Aorg&"));
        assert!(!authorization.url.contains("nonce="));
        let flow = pending.take(&authorization.state).expect("the flow is pending under its state");
        assert_eq!(flow.provider, "github");
    }

    #[test]
    fn two_providers_with_one_name_are_a_boot_error_naming_it() {
        let built = ConsoleProviders::build(&[config("google"), config("google")]);
        let err = match built {
            Ok(_) => panic!("two providers named google were accepted"),
            Err(err) => err,
        };
        assert!(err.to_string().contains("google"), "{err}");
    }

    /// A secret named rather than copied: `.env` stays the one place it lives.
    #[test]
    fn a_dollar_brace_value_is_read_from_the_environment() {
        std::env::set_var("RAGBITS_TEST_CLIENT_ID", "from-the-environment");
        let mut referenced = config("google");
        referenced.client_id = "${RAGBITS_TEST_CLIENT_ID}".into();
        referenced.client_secret = Some("${RAGBITS_TEST_ABSENT}".into());

        let provider = ConsoleProvider::new(referenced);

        assert_eq!(provider.config.client_id, "from-the-environment");
        // An unset variable is "not configured", never the literal `${...}` sent as a credential.
        assert_eq!(provider.config.client_secret, None);
        assert!(provider.configured());
        std::env::remove_var("RAGBITS_TEST_CLIENT_ID");
    }

    /// An unset variable leaves the provider visibly unconfigured rather than silently broken.
    #[test]
    fn an_unset_variable_reads_as_missing_not_as_a_literal() {
        let mut referenced = config("cognito");
        referenced.client_id = "${RAGBITS_TEST_DEFINITELY_ABSENT}".into();

        let provider = ConsoleProvider::new(referenced);

        assert!(!provider.configured());
        assert_eq!(provider.missing(), Some("client_id"));
    }

    /// A plain value is left exactly as written; only `${VAR}` is special.
    #[test]
    fn a_literal_value_is_untouched() {
        let provider = ConsoleProvider::new(config("google"));
        assert_eq!(provider.config.client_id, "client");
        assert_eq!(provider.config.issuer, "https://issuer.example");
    }

    #[test]
    fn a_provider_name_must_be_one_path_safe_word() {
        assert!(ConsoleProviders::build(&[config("corp sso")]).is_err());
        assert!(ConsoleProviders::build(&[config("corp/sso")]).is_err());
        assert!(ConsoleProviders::build(&[config("corp-sso")]).is_ok());
        assert!(ConsoleProviders::build(&[config("")]).is_err());
    }

    #[test]
    fn a_registry_without_providers_is_empty_and_one_with_any_is_not() {
        assert!(ConsoleProviders::build(&[]).unwrap().is_empty());
        assert!(!ConsoleProviders::build(&[config("google")]).unwrap().is_empty());
    }

    /// A declared-but-blank provider is describable and refusable, never silently absent: an
    /// operator who wrote it into `config.toml` should see it on the screen, saying what it needs.
    #[test]
    fn a_blank_provider_is_described_as_unconfigured_and_names_what_is_missing() {
        let mut blank = config("cognito");
        blank.client_id = String::new();
        let providers = ConsoleProviders::build(&[blank]).unwrap();
        let described = providers.describe();

        assert_eq!(described[0]["configured"], serde_json::json!(false));
        assert_eq!(described[0]["missing"], serde_json::json!("client_id"));
        assert!(!providers.by_name("cognito").unwrap().configured());
    }

    #[test]
    fn the_display_name_falls_back_to_the_name() {
        let mut named = config("cognito");
        named.display_name = Some("Cognito".into());
        let providers = ConsoleProviders::build(&[named, config("google")]).unwrap();

        assert_eq!(providers.by_name("cognito").unwrap().display_name(), "Cognito");
        assert_eq!(providers.by_name("google").unwrap().display_name(), "google");
    }

    /// The callback URL is what a deployment registered in someone else's OAuth2 client config, so
    /// it follows `public_url` when there is one and loopback when there is not.
    #[test]
    fn the_redirect_uri_follows_the_public_url() {
        let provider = ConsoleProvider::new(config("google"));
        assert_eq!(
            provider.redirect_uri(Some("https://ragbits.example.com/"), 8000),
            "https://ragbits.example.com/api/auth/callback/google"
        );
        assert_eq!(
            provider.redirect_uri(None, 8000),
            "http://localhost:8000/api/auth/callback/google"
        );
    }

    fn addr(last: u8) -> IpAddr {
        IpAddr::from([203, 0, 113, last])
    }

    fn pending_from(address: IpAddr) -> Pending {
        Pending {
            application: false,
            return_to: None,
            link_session: None,
            provider: "google".into(),
            verifier: "v".into(),
            nonce: "n".into(),
            started_at: Instant::now(),
            address,
        }
    }

    /// Single-use is what stops a callback being replayed; expiry bounds a stolen one.
    #[test]
    fn a_state_is_consumed_exactly_once() {
        let pending = PendingLogins::default();
        let _ = pending.put("state-1".into(), pending_from(addr(1)));

        assert!(pending.take("state-1").is_some());
        assert!(pending.take("state-1").is_none());
        assert!(pending.take("never-issued").is_none());
    }

    #[test]
    fn only_a_same_origin_relative_return_to_is_kept() {
        for good in ["/", "/oauth/authorize?request=abc", "/a/b#frag", "/%2F%2Fevil"] {
            assert_eq!(safe_return_to(good), Some(good), "{good}");
        }
        let long = format!("/{}", "a".repeat(MAX_RETURN_TO));
        for bad in [
            "",
            "oauth/authorize",
            "https://evil.example/",
            "//evil.example/",
            "/\\evil.example",
            "/a\\b",
            "/a b",
            "/a\tb",
            "/a\nb",
            "/a\u{7f}",
            "/a\u{a0}b",
            "javascript:alert(1)",
            long.as_str(),
        ] {
            assert_eq!(safe_return_to(bad), None, "{bad:?}");
        }
        assert!(safe_return_to(&format!("/{}", "a".repeat(MAX_RETURN_TO - 1))).is_some());
    }

    #[test]
    fn an_application_flow_keeps_only_a_safe_return_to() {
        let pending = PendingLogins::default();
        let _ = pending.put("safe".into(), pending_from(addr(1)));
        let _ = pending.put("unsafe".into(), pending_from(addr(1)));
        pending.for_application("safe", Some("/oauth/authorize?request=abc"));
        pending.for_application("unsafe", Some("//evil.example/"));
        let safe = pending.take("safe").unwrap();
        assert!(safe.application);
        assert_eq!(safe.return_to.as_deref(), Some("/oauth/authorize?request=abc"));
        let unsafe_ = pending.take("unsafe").unwrap();
        assert!(unsafe_.application);
        assert_eq!(unsafe_.return_to, None);
    }

    #[test]
    fn an_expired_state_is_refused() {
        let pending = PendingLogins::default();
        let _ = pending.put(
            "old".into(),
            Pending {
                started_at: Instant::now() - (STATE_TTL + Duration::from_secs(1)),
                ..pending_from(addr(1))
            },
        );

        assert!(pending.take("old").is_none());
    }

    #[test]
    fn only_https_endpoints_pass_except_on_loopback() {
        assert!(endpoint_ok("https://issuer.example/authorize"));
        assert!(endpoint_ok("http://127.0.0.1:9000/authorize"));
        assert!(endpoint_ok("http://localhost:9000/authorize"));
        assert!(endpoint_ok("http://[::1]:9000/authorize"));
        assert!(!endpoint_ok("http://issuer.example/authorize"));
    }

    /// A prefix match accepted any host that merely *starts* like loopback,
    /// which is a hole any attacker can register a domain into. The host is parsed exactly.
    #[test]
    fn a_lookalike_loopback_host_is_not_loopback() {
        assert!(!insecure_allowed("http://localhost.attacker.com/token"));
        assert!(!insecure_allowed("http://127.0.0.1.evil.io/t"));
        assert!(!insecure_allowed("http://[::1"));
        assert!(insecure_allowed("http://localhost:9000/t"));
        assert!(insecure_allowed("http://127.0.0.1/t"));
        assert!(insecure_allowed("http://[::1]:9000/t"));
    }

    /// A plaintext issuer lets anyone on the path serve discovery and walk
    /// off with the client secret, so the configured issuer is refused at boot, not at sign-in.
    #[test]
    fn a_plain_http_issuer_off_loopback_is_a_boot_error() {
        let mut insecure = config("corp");
        insecure.issuer = "http://sso.corp.internal".into();
        let err = match ConsoleProviders::build(&[insecure]) {
            Ok(_) => panic!("a plaintext issuer was accepted"),
            Err(err) => err,
        };
        assert!(err.to_string().contains("https"), "{err}");

        let mut local = config("dev");
        local.issuer = "http://localhost:9000".into();
        assert!(ConsoleProviders::build(&[local]).is_ok(), "loopback http stays usable");
    }

    /// Every spelling of "verified" issuers actually send counts, and the
    /// dangerous direction — a falsey meaning in a truthy value — stays false.
    fn verified(claims: serde_json::Value) -> VerifiedClaims {
        let map = claims.as_object().cloned().unwrap_or_default();
        VerifiedClaims {
            subject: map.get("sub").and_then(|v| v.as_str()).unwrap_or_default().to_owned(),
            email: map.get("email").and_then(|v| v.as_str()).map(str::to_owned),
            email_verified: map.get("email_verified").cloned(),
            issuer: map.get("iss").and_then(|v| v.as_str()).unwrap_or_default().to_owned(),
            claims: map,
        }
    }

    #[test]
    fn the_subject_is_sub_unless_the_provider_names_another_claim() {
        let claims = verified(serde_json::json!({"sub": "pairwise-1", "oid": "object-1"}));
        assert_eq!(subject_for(&config("corp"), &claims).unwrap(), "pairwise-1");
        let entra = ConsoleProviderConfig { subject_claim: Some("oid".into()), ..config("corp") };
        assert_eq!(subject_for(&entra, &claims).unwrap(), "object-1");
    }

    #[test]
    fn a_named_subject_claim_that_is_missing_refuses_rather_than_falling_back_to_sub() {
        let entra = ConsoleProviderConfig { subject_claim: Some("oid".into()), ..config("corp") };
        assert!(subject_for(&entra, &verified(serde_json::json!({"sub": "pairwise-1"}))).is_err());
        assert!(subject_for(&entra, &verified(serde_json::json!({"sub": "s", "oid": 7}))).is_err());
        assert!(subject_for(&entra, &verified(serde_json::json!({"sub": "s", "oid": ""}))).is_err());
    }

    #[test]
    fn a_listed_domain_counts_as_verified_only_when_the_token_does_not_say_so() {
        let corp = ConsoleProviderConfig {
            verified_email_domains: vec!["corp.example".into()],
            ..config("corp")
        };
        let silent = verified(serde_json::json!({"sub": "s"}));
        assert!(email_is_verified(&corp, &silent, "ada@corp.example"));
        assert!(email_is_verified(&corp, &silent, "ada@CORP.example"));
        assert!(!email_is_verified(&corp, &silent, "ada@other.example"));
        assert!(
            !email_is_verified(&corp, &silent, "ada@sub.corp.example"),
            "a domain, not a suffix"
        );
        assert!(!email_is_verified(&config("corp"), &silent, "ada@corp.example"));
        let said = verified(serde_json::json!({"sub": "s", "email_verified": true}));
        assert!(email_is_verified(&config("corp"), &said, "ada@other.example"));
    }

    #[test]
    fn a_guest_address_is_not_verified_by_the_tenant_or_a_forwarded_verdict() {
        let corp = ConsoleProviderConfig {
            verified_email_domains: vec!["corp.example".into()],
            ..config("corp")
        };
        for acct in [serde_json::json!(1), serde_json::json!("1"), serde_json::json!(" 1 ")] {
            for email_verified in [false, true] {
                let claims =
                    verified(serde_json::json!({"acct": acct, "email_verified": email_verified}));
                assert!(!email_is_verified(&corp, &claims, "ada@corp.example"));
            }
        }
        let member = verified(serde_json::json!({"acct": 0}));
        assert!(email_is_verified(&corp, &member, "ada@corp.example"));
    }

    #[test]
    fn email_verified_coercion_matches_the_python_reference() {
        use serde_json::json;
        for (value, expected) in [
            (json!(true), true),
            (json!("true"), true),
            (json!("TRUE"), true),
            (json!(" true "), true),
            (json!("1"), true),
            (json!(1), true),
            (json!(false), false),
            (json!("false"), false),
            (json!("0"), false),
            (json!(0), false),
            (json!("yes"), false),
            (json!(null), false),
        ] {
            assert_eq!(claim_is_true(&value), expected, "for {value}");
        }
    }

    /// A flooding address refuses the NEWCOMER — the flood pays with its own failed starts
    /// instead of expelling the operator who is mid-password at the issuer.
    #[test]
    fn an_address_at_its_cap_refuses_the_newcomer_not_the_oldest() {
        let pending = PendingLogins::default();
        for index in 0..MAX_PENDING_PER_ADDRESS {
            assert_eq!(pending.put(format!("state-{index}"), pending_from(addr(1))), Ok(()));
        }

        assert_eq!(
            pending.put("state-flood".into(), pending_from(addr(1))),
            Err(Full::ThisAddress),
            "the newcomer is refused"
        );
        assert!(pending.take("state-0").is_some(), "the oldest real sign-in survived");
    }

    /// The finding this cap exists for: one address flooding used to fill the single shared map
    /// and refuse *everyone*, on every configured provider. Its share is now its own.
    #[test]
    fn a_flooding_address_cannot_refuse_anybody_else() {
        let pending = PendingLogins::default();
        for index in 0..MAX_PENDING_PER_ADDRESS * 4 {
            let _ = pending.put(format!("flood-{index}"), pending_from(addr(1)));
        }

        assert_eq!(
            pending.put("operator".into(), pending_from(addr(2))),
            Ok(()),
            "another address is still admitted while one floods"
        );
        assert!(pending.take("operator").is_some());
    }

    /// The global ceiling still exists, and reports itself as everyone's problem rather than as
    /// the caller's — it can only be reached by many distinct addresses at once.
    #[test]
    fn the_global_ceiling_is_reported_as_load_not_as_the_callers_fault() {
        let pending = PendingLogins::default();
        let mut stored = 0usize;
        'fill: for third in 0..=255u8 {
            for fourth in 0..=255u8 {
                let address = IpAddr::from([203, 0, third, fourth]);
                for index in 0..MAX_PENDING_PER_ADDRESS {
                    if pending.put(format!("s-{third}-{fourth}-{index}"), pending_from(address))
                        != Ok(())
                    {
                        break 'fill;
                    }
                    stored += 1;
                }
            }
        }
        assert_eq!(stored, MAX_PENDING, "the ceiling is the map's, not one address's");
        assert_eq!(
            pending.put("late".into(), pending_from(IpAddr::from([198, 51, 100, 1]))),
            Err(Full::Everyone)
        );
    }

    #[test]
    fn a_query_value_is_percent_encoded() {
        assert_eq!(urlencode("openid email profile"), "openid%20email%20profile");
        assert_eq!(
            urlencode("http://127.0.0.1:8000/api/auth/callback/google"),
            "http%3A%2F%2F127.0.0.1%3A8000%2Fapi%2Fauth%2Fcallback%2Fgoogle"
        );
        assert_eq!(urlencode("safe-._~"), "safe-._~");
    }

    // -- discovery, checked without a network ---------------------------------------------------

    fn document() -> DiscoveryDocument {
        DiscoveryDocument {
            issuer: Some("https://issuer.example".into()),
            authorization_endpoint: Some("https://issuer.example/authorize".into()),
            token_endpoint: Some("https://issuer.example/token".into()),
            jwks_uri: Some("https://issuer.example/jwks.json".into()),
            token_endpoint_auth_methods_supported: None,
        }
    }

    #[test]
    fn discovery_reads_the_endpoints_and_the_key_set() {
        let endpoints = endpoints_from("https://issuer.example", document()).unwrap();
        assert_eq!(endpoints.jwks_url, "https://issuer.example/jwks.json");
        assert_eq!(endpoints.token_url, "https://issuer.example/token");
    }

    /// `iss` is compared exactly (OIDC Core §3.1.3.7 step 2), so the string it is compared against
    /// has to be the issuer's own — not the one an operator typed, which discovery only pins
    /// modulo a trailing slash.
    #[test]
    fn discovery_keeps_the_issuers_own_spelling_of_its_name() {
        let mut document = document();
        document.issuer = Some("https://issuer.example/".into());
        let endpoints = endpoints_from("https://issuer.example", document).unwrap();
        assert_eq!(endpoints.issuer, "https://issuer.example/");
    }

    #[test]
    fn a_document_naming_another_issuer_is_refused() {
        let mut document = document();
        document.issuer = Some("https://evil.example".into());
        let err = endpoints_from("https://issuer.example", document).unwrap_err();
        assert!(err.to_string().contains("issuer mismatch"), "{err}");
    }

    #[test]
    fn a_document_without_a_jwks_uri_is_refused() {
        let mut document = document();
        document.jwks_uri = None;
        let err = endpoints_from("https://issuer.example", document).unwrap_err();
        assert!(err.to_string().contains("jwks_uri"), "{err}");
    }

    /// An ID token verified against a key set fetched over plaintext is verified against whatever a
    /// path attacker chose to publish.
    #[test]
    fn a_plaintext_jwks_uri_is_refused() {
        let mut document = document();
        document.jwks_uri = Some("http://issuer.example/jwks.json".into());
        let err = endpoints_from("https://issuer.example", document).unwrap_err();
        assert!(err.to_string().contains("not https"), "{err}");
    }

    // -- the nonce (ADR 0072) --------------------------------------------------------------------

    /// It binds *this token* to *this authorization request*, which the single-use state does not:
    /// the state proves only that some flow was started.
    #[test]
    fn a_pending_login_carries_the_nonce_it_minted() {
        let pending = PendingLogins::default();
        let mut held = pending_from(addr(1));
        held.nonce = "the-nonce".into();
        pending.put("state-1".into(), held).unwrap();
        let taken = pending.take("state-1").expect("the state was stored");
        assert_eq!(taken.nonce, "the-nonce");
    }

    /// The two refusals a callback can end in are told apart on the way out, so the sign-in screen
    /// does not blame an issuer that answered perfectly well.
    #[test]
    fn an_untrusted_token_and_an_unreachable_issuer_are_different_refusals() {
        let unreachable = CompleteError::Issuer(anyhow!("the token endpoint did not answer"));
        let forged = CompleteError::Untrusted(anyhow!("the id token did not verify"));
        assert_eq!(unreachable.refusal_query(), "?signin=exchange_failed");
        assert_eq!(forged.refusal_query(), "?signin=untrusted_token");
    }
}
