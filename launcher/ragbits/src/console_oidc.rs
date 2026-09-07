//! Redirect sign-in for the console: the launcher runs the OIDC dance itself (ADR 0068).
//!
//! [ADR 0024](../../../docs/adr/0024-remote-launcher-administration-trusts-an-edge-identity.md)
//! gave the launcher one way to learn an external identity — believe headers an authenticating
//! edge injected. That needs an edge in front, which many deployments do not have, and it can
//! only ever assert "administrator", never a finer role. This module is the other way: the
//! launcher is the OAuth2 client, so Cognito, Google and a corporate issuer are three entries in
//! one list rather than three integrations.
//!
//! **A sign-in here never creates an account.** It authenticates an address; the console account
//! must already exist and must name this provider. Otherwise turning on Google would make every
//! Google account an administrator of this launcher — the same reasoning that makes a project's
//! pre-created grant provider-scoped (ADR 0048), one layer up.
//!
//! The rules mirror `ragbits_auth.oidc`, deliberately, because they are the ones that make the
//! discovered URLs trustworthy: the document's own `issuer` must be the one we asked about, every
//! discovered endpoint must be https, the router owns the CSRF `state` and consumes it exactly
//! once, and PKCE rides every exchange.

use std::collections::HashMap;
use std::net::IpAddr;
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant};

use anyhow::{bail, Context, Result};
use base64::Engine;
use serde::Deserialize;
use sha2::{Digest, Sha256};

use crate::config::ConsoleProviderConfig;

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
/// No `nonce`: that claim exists to bind an *ID token* to its request, and this module reads
/// identity from userinfo instead (ADR 0068) — a nonce nothing verifies is not replay
/// protection, it is a field that reads like some. The state's single use is the replay guard.
struct Pending {
    provider: String,
    verifier: String,
    /// When this authorization began, for the TTL that bounds a stolen state.
    started_at: Instant,
    /// Who began it, for the per-address cap. The *throttled* address — the forwarded hop behind a
    /// trusted edge, the TCP peer otherwise — so one edge is not one caller (the keying
    /// `POST /ragbits/api/login` already uses).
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
    pub user_info_url: String,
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
    userinfo_endpoint: Option<String>,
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
/// The issuer-match check is what makes the three URLs below trustworthy: without it, anything
/// that can answer at the well-known path can nominate the endpoint a browser and a client secret
/// are sent to.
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

    match document.issuer.as_deref().map(|declared| declared.trim_end_matches('/')) {
        Some(declared) if declared == issuer => {}
        Some(declared) => {
            bail!(
                "discovery issuer mismatch: the document says {declared:?}, configured {issuer:?}"
            )
        }
        None => bail!("discovery at {url} declares no issuer"),
    }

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
    let user_info_url = endpoint("userinfo_endpoint", document.userinfo_endpoint)?;

    let basic_auth = match document.token_endpoint_auth_methods_supported {
        Some(methods) if !methods.is_empty() => {
            methods.iter().any(|method| method == "client_secret_basic")
        }
        _ => true,
    };
    Ok(Endpoints { authorize_url, token_url, user_info_url, basic_auth })
}

/// One configured provider, with its discovery cached for the process.
pub struct ConsoleProvider {
    config: ConsoleProviderConfig,
    endpoints: tokio::sync::OnceCell<Endpoints>,
}

/// Who the issuer says signed in.
pub struct ExternalIdentity {
    /// The issuer's opaque id for this person — the key of `admin/identities` (ADR 0069).
    pub subject: String,
    pub email: String,
    pub email_verified: bool,
}

#[derive(Deserialize)]
struct TokenResponse {
    access_token: String,
}

#[derive(Deserialize)]
struct UserInfo {
    sub: Option<String>,
    email: Option<String>,
    email_verified: Option<serde_json::Value>,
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
            ..config
        };
        Self { config, endpoints: tokio::sync::OnceCell::new() }
    }

    pub fn name(&self) -> &str {
        &self.config.name
    }

    pub fn display_name(&self) -> &str {
        self.config.display_name.as_deref().unwrap_or(&self.config.name)
    }

    /// Whether this provider can actually sign anyone in. A declared-but-blank entry renders as a
    /// disabled button that says what is missing, rather than a button that fails on click.
    pub fn configured(&self) -> bool {
        !self.config.issuer.trim().is_empty() && !self.config.client_id.trim().is_empty()
    }

    pub fn missing(&self) -> Option<&'static str> {
        if self.config.issuer.trim().is_empty() {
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
            .unwrap_or_else(|| format!("http://127.0.0.1:{port}"));
        format!("{base}/ragbits/api/callback/{}", self.config.name)
    }

    /// Begin a sign-in: mint the state and a PKCE verifier, and build the authorize URL.
    ///
    /// No nonce — that claim binds an *ID token* to its request, and identity here comes from
    /// userinfo (ADR 0068). The state is returned so the router can mirror it into a cookie,
    /// which is what binds the flow to the browser that started it.
    pub async fn start(
        &self,
        client: &reqwest::Client,
        pending: &PendingLogins,
        public_url: Option<&str>,
        port: u16,
        address: IpAddr,
    ) -> std::result::Result<Authorization, StartError> {
        let endpoints = self.endpoints(client).await.map_err(StartError::Issuer)?;
        let state = random_token();
        let verifier = random_token();
        let challenge = base64::engine::general_purpose::URL_SAFE_NO_PAD
            .encode(Sha256::digest(verifier.as_bytes()));
        let scopes = self.config.scopes.as_deref().unwrap_or("openid email profile");
        let url = format!(
            "{}{}response_type=code&client_id={}&redirect_uri={}&scope={}&state={}\
             &code_challenge={}&code_challenge_method=S256",
            endpoints.authorize_url,
            query_separator(&endpoints.authorize_url),
            urlencode(&self.config.client_id),
            urlencode(&self.redirect_uri(public_url, port)),
            urlencode(scopes),
            urlencode(&state),
            urlencode(&challenge),
        );
        let mirrored = state.clone();
        pending
            .put(
                state,
                Pending {
                    provider: self.config.name.clone(),
                    verifier,
                    started_at: Instant::now(),
                    address,
                },
            )
            .map_err(StartError::Full)?;
        Ok(Authorization { url, state: mirrored })
    }

    /// Finish a sign-in: exchange the code and read the identity from userinfo.
    ///
    /// Userinfo rather than a decoded ID token, for the reason ADR 0050 gives: it is one more
    /// round trip and it removes an entire class of "did we validate the signature correctly"
    /// from a security boundary. The exchange itself is over TLS to a discovered, issuer-matched
    /// endpoint, so the answer is the issuer's.
    pub async fn complete(
        &self,
        client: &reqwest::Client,
        code: &str,
        verifier: &str,
        public_url: Option<&str>,
        port: u16,
    ) -> Result<ExternalIdentity> {
        let endpoints = self.endpoints(client).await?;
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
        let response =
            request.form(&form).send().await.with_context(|| {
                format!("the {} token endpoint did not answer", self.config.name)
            })?;
        if !response.status().is_success() {
            bail!("the {} token endpoint answered {}", self.config.name, response.status());
        }
        let token: TokenResponse = response
            .json()
            .await
            .with_context(|| format!("the {} token response is not JSON", self.config.name))?;

        let response = client
            .get(&endpoints.user_info_url)
            .bearer_auth(&token.access_token)
            .header("accept", "application/json")
            .send()
            .await
            .with_context(|| {
                format!("the {} userinfo endpoint did not answer", self.config.name)
            })?;
        if !response.status().is_success() {
            bail!("the {} userinfo endpoint answered {}", self.config.name, response.status());
        }
        let info: UserInfo = response
            .json()
            .await
            .with_context(|| format!("the {} userinfo response is not JSON", self.config.name))?;

        let email = info
            .email
            .map(|email| crate::admin_accounts::normalize_address(&email))
            .unwrap_or_default();
        if email.is_empty() {
            bail!("the {} sign-in returned no email address", self.config.name);
        }
        // Shaped like an address, not merely non-empty. This claim is the whole basis on which
        // `admin_accounts::account_for_claim` hands out an account, and the launcher's most
        // privileged one is keyed by a bare word (`BOOTSTRAP_SUBJECT` is `admin`) — so an issuer
        // asserting `{"email": "admin", "email_verified": true}` would link onto the seeded
        // administrator. An issuer may name whoever it likes; it may not name something that is
        // not an address at all.
        if !crate::admin_accounts::address_shaped(&email) {
            bail!(
                "the {} sign-in returned {email:?}, which is not an email address",
                self.config.name
            );
        }
        let subject = info
            .sub
            .filter(|sub| !sub.is_empty())
            .with_context(|| format!("the {} sign-in returned no `sub` claim", self.config.name))?;
        Ok(ExternalIdentity {
            subject,
            // Anything but a clear yes is a no — but every spelling of yes issuers actually use
            // counts (`rb2.auth.providers.claim_is_true` is the reference): bool `true`, the
            // strings "true"/"1" (trimmed, any case — SAML bridges shout), and the number 1.
            email_verified: info.email_verified.as_ref().is_some_and(claim_is_true),
            email,
        })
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

    pub fn by_name(&self, name: &str) -> Option<&ConsoleProvider> {
        self.providers.iter().find(|provider| provider.name() == name)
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
                })
            })
            .collect()
    }

    /// Consume an in-flight state, returning the provider it belongs to and its PKCE verifier.
    pub fn take_pending(&self, state: &str) -> Option<(&ConsoleProvider, String)> {
        let pending = self.pending.take(state)?;
        let provider = self.by_name(&pending.provider)?;
        Some((provider, pending.verifier))
    }
}

/// One HTTP client for every issuer call, built once: connection reuse across discovery, token and
/// userinfo, and one place the timeout lives.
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

fn urlencode(value: &str) -> String {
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
            display_name: None,
            issuer: "https://issuer.example".into(),
            client_id: "client".into(),
            client_secret: None,
            scopes: None,
        }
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
            "https://ragbits.example.com/ragbits/api/callback/google"
        );
        assert_eq!(
            provider.redirect_uri(None, 8000),
            "http://127.0.0.1:8000/ragbits/api/callback/google"
        );
    }

    fn addr(last: u8) -> IpAddr {
        IpAddr::from([203, 0, 113, last])
    }

    fn pending_from(address: IpAddr) -> Pending {
        Pending {
            provider: "google".into(),
            verifier: "v".into(),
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
            urlencode("http://127.0.0.1:8000/ragbits/api/callback/google"),
            "http%3A%2F%2F127.0.0.1%3A8000%2Frb2%2Fapi%2Fcallback%2Fgoogle"
        );
        assert_eq!(urlencode("safe-._~"), "safe-._~");
    }
}
