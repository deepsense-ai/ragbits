//! Verifying a console sign-in's ID token against the keys its issuer publishes (ADR 0072).
//!
//! The Rust twin of `ragbits_auth.id_token`, deliberately: the same checks in the same order against
//! the same spec sections, so that a person reading one can predict the other. They cannot share
//! code — two languages — so what keeps them together is that each names the other at every point
//! where a number or a rule is duplicated, and a test on each side asserts the shared constants.
//!
//! **Where they still differ, and why it is written down rather than smoothed over.** `jsonwebtoken`
//! covers RS/PS 256/384/512, ES256/ES384 and EdDSA; PyJWT also covers ES512, so an issuer signing
//! with ES512 works for a project agent and not for this console — but an issuer merely *publishing*
//! an ES512 key beside the one it signs with is fine on both, because the key set is held as raw
//! JSON and parsed one entry at a time (see [`Fetcher`]). And `jsonwebtoken` does not check `iat` at
//! all, which PyJWT does — so [`verify`] checks it by hand below rather than letting the two planes
//! disagree about a claim OIDC Core §2 makes REQUIRED.
//!
//! **Asymmetric algorithms only, refused before a key is fetched.** Every `HS*` is rejected off the
//! token's own header, before a key lookup and therefore before any outbound request. Handing a
//! published *public* key to an HMAC verifier is the key-confusion attack (RFC 8725 §3.1, §3.2), and
//! it is the one attack a key set makes possible that reading identity off userinfo did not.
//! `jsonwebtoken` has no `none` variant at all, so `alg: none` fails at header parse — asserted in a
//! test rather than assumed.
//!
//! **Rejection is not unavailability.** [`Untrusted`](VerifyError::Untrusted) means the issuer
//! answered and the answer is unacceptable; [`Unavailable`](VerifyError::Unavailable) means no key
//! could be read and nothing is known either way. The callback tells the operator which, because
//! "we could not check" answering the same as "we checked and it failed" is how a validation step
//! quietly becomes optional.

use std::future::Future;
use std::pin::Pin;
use std::time::{Duration, Instant};

use anyhow::{anyhow, bail, Result};
use jsonwebtoken::jwk::{AlgorithmParameters, Jwk};
use jsonwebtoken::{decode, decode_header, Algorithm, DecodingKey, Validation};
use serde_json::Value;

/// How long a fetched key set is used before it is refetched.
///
/// Mirrors `DEFAULT_JWKS_TTL_S` in `extensions/rb2-auth/src/rb2/auth/id_token.py`; a test on each
/// side names the other. A planned rotation publishes the new key beside the old one long before
/// signing with it, so the TTL is for that case and the unknown-`kid` refetch is for the unplanned
/// one.
pub const JWKS_TTL: Duration = Duration::from_secs(3600);

/// The floor under outbound key-set requests: at most one per provider per minute, counted from the
/// last *attempt*.
///
/// Mirrors `DEFAULT_JWKS_MIN_REFETCH_S` in the Python plane. Without it `kid` is an unauthenticated
/// amplifier — three attacker-chosen bytes in a token anyone can mint, each one a cache miss and so
/// a request at the issuer. Counting attempts rather than successes matters: counting successes
/// would leave an issuer that is already down being asked once per forged token.
pub const MIN_JWKS_REFETCH: Duration = Duration::from_secs(60);

/// Clock tolerance on `exp`/`nbf`/`iat`. Mirrors `DEFAULT_CLOCK_SKEW_S`.
pub const DEFAULT_LEEWAY: Duration = Duration::from_secs(60);

/// Every algorithm this launcher will verify an ID token with — an allowlist, every member
/// asymmetric. A key set publishes *public* keys, so the only correct question to ask of one is
/// "did the holder of the matching private key sign this"; `HS*` turns that into "does the caller
/// know this public value", which everyone does.
const ASYMMETRIC: &[Algorithm] = &[
    Algorithm::RS256,
    Algorithm::RS384,
    Algorithm::RS512,
    Algorithm::PS256,
    Algorithm::PS384,
    Algorithm::PS512,
    Algorithm::ES256,
    Algorithm::ES384,
    Algorithm::EdDSA,
];

/// What a token from this issuer, for this client, has to say.
pub struct IdTokenRules {
    /// Accepted `iss` values, compared exactly (OIDC Core §3.1.3.7 step 2). Plural because an issuer
    /// may mint more than one spelling of its own name — Google mints two — and a single-string rule
    /// would refuse real tokens depending on which arrived.
    pub issuers: Vec<String>,
    pub audience: String,
    pub leeway: Duration,
}

/// Why a token did not become an identity. The two have different answers, so the callback can say
/// which rather than blaming the issuer for a token it minted correctly.
#[derive(Debug)]
pub enum VerifyError {
    /// The issuer answered and its assertion cannot be trusted. A refused sign-in.
    Untrusted(anyhow::Error),
    /// No key could be read, so nothing is known about the token. The issuer's bad minute.
    Unavailable(anyhow::Error),
}

impl std::fmt::Display for VerifyError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            VerifyError::Untrusted(err) | VerifyError::Unavailable(err) => write!(f, "{err}"),
        }
    }
}

/// What a verified token asserted: the three claims the console acts on, the issuer that said so, and
/// the rest of the claim set — which is read only through a provider's configured `subject_claim`
/// and `forward_claims` (ADR 0237), never by a caller deciding on its own which claim to trust.
#[derive(Debug)]
pub struct VerifiedClaims {
    pub subject: String,
    pub email: Option<String>,
    pub email_verified: Option<Value>,
    /// `iss`, verbatim — already checked against the provider's issuer.
    pub issuer: String,
    pub claims: serde_json::Map<String, Value>,
}

/// Injected so the cache is testable without a network — which is what keeps every test in this
/// module pure, in a crate with no mock-HTTP infrastructure and a stated preference for not adding
/// a dependency to get some.
///
/// Answers the published entries as *raw JSON objects*, not as a parsed `JwkSet`. That is the same
/// choice `ragbits_auth.id_token` makes, and it is load-bearing: `jsonwebtoken`'s JWK types are closed
/// enums, so one sibling key carrying an `alg` or `crv` the crate does not know (`ES512`, `ECDH-ES`,
/// `ES256K`) would fail the *whole* set and refuse every sign-in — including the RS256 ones this
/// launcher verifies fine. Parsing happens per key, in [`build_key`], for the one entry a token names.
type Fetcher =
    Box<dyn Fn(String) -> Pin<Box<dyn Future<Output = Result<Vec<Value>>> + Send>> + Send + Sync>;

/// The keys one issuer publishes, held for a while and refetched when a token names a new one.
///
/// **Not a `OnceCell`, unlike [`Endpoints`](crate::console_oidc::Endpoints).** Endpoints do not
/// rotate and keys do, so this needs a container that can replace what it holds — and one that
/// bounds how often it tries, because the thing that triggers a refetch is attacker-chosen.
///
/// **Two clocks, deliberately.** `clock` is monotonic and measures the TTL and the floor: a wall
/// clock stepped backwards by NTP would freeze the floor for the length of the step, and one stepped
/// forwards would void it. A token's own `exp`/`nbf`/`iat` are absolute instants the issuer stated,
/// so those are checked against the wall clock inside `jsonwebtoken`.
pub struct Jwks {
    uri: String,
    ttl: Duration,
    min_refetch: Duration,
    state: tokio::sync::Mutex<JwksState>,
    fetch: Fetcher,
    clock: Box<dyn Fn() -> Instant + Send + Sync>,
}

#[derive(Default)]
struct JwksState {
    /// The published entries, verbatim. See [`Fetcher`] for why they are not a `JwkSet`.
    keys: Option<Vec<Value>>,
    fetched_at: Option<Instant>,
    last_attempt_at: Option<Instant>,
}

impl Jwks {
    /// The production constructor: reads the key set over the shared issuer client.
    pub fn over_http(uri: impl Into<String>, ttl: Duration, min_refetch: Duration) -> Self {
        Self {
            uri: uri.into(),
            ttl,
            min_refetch,
            state: tokio::sync::Mutex::new(JwksState::default()),
            fetch: Box::new(|uri| Box::pin(fetch_over_http(uri))),
            clock: Box::new(Instant::now),
        }
    }

    /// The key `kid` names, ready to verify an `alg` signature.
    ///
    /// `alg` is the token's own header algorithm, already checked against [`ASYMMETRIC`] by
    /// [`verify`]. It is passed in rather than inferred so a JWK that declares no `alg` of its own
    /// is not silently built for the wrong one.
    pub async fn key_for(
        &self,
        kid: Option<&str>,
        alg: Algorithm,
    ) -> Result<DecodingKey, VerifyError> {
        let mut state = self.state.lock().await;
        let now = (self.clock)();
        let stale = state.fetched_at.is_none_or(|fetched| now.duration_since(fetched) >= self.ttl);
        if state.keys.is_none() || stale {
            self.refresh_within_floor(&mut state, now).await;
        }

        // Cloned rather than borrowed: the miss path needs `state` mutably for one more fetch, and
        // a JWK is a handful of base64 strings.
        let mut found = lookup(state.keys.as_deref(), kid).cloned();
        if found.is_none() {
            // An unknown key id is the unplanned-rotation signal — and the forged-token signal. One
            // refetch, if the floor allows one, and a refusal either way.
            let now = (self.clock)();
            if self.refresh_within_floor(&mut state, now).await {
                found = lookup(state.keys.as_deref(), kid).cloned();
            }
        }

        let Some(jwk) = found else {
            return Err(if state.keys.is_none() {
                VerifyError::Unavailable(anyhow!("no key set could be read from {}", self.uri))
            } else {
                VerifyError::Untrusted(match kid {
                    Some(kid) => anyhow!("the issuer publishes no key id {kid:?}"),
                    None => anyhow!("the issuer publishes no unnamed key"),
                })
            });
        };
        build_key(&jwk, alg).map_err(VerifyError::Untrusted)
    }

    /// Fetch, unless the floor says not yet. `true` only when a fetch actually replaced the set.
    ///
    /// A failure is warned about and dropped rather than stored: a good key set outlives an issuer's
    /// outage, and a first fetch that failed is retried on the next sign-in.
    async fn refresh_within_floor(&self, state: &mut JwksState, now: Instant) -> bool {
        if let Some(last) = state.last_attempt_at {
            if now.duration_since(last) < self.min_refetch {
                return false;
            }
        }
        state.last_attempt_at = Some(now);
        match (self.fetch)(self.uri.clone()).await {
            Ok(keys) => {
                state.keys = Some(keys);
                state.fetched_at = Some((self.clock)());
                true
            }
            Err(err) => {
                tracing::warn!("could not read the key set at {}: {err:#}", self.uri);
                false
            }
        }
    }
}

fn lookup<'a>(keys: Option<&'a [Value]>, kid: Option<&str>) -> Option<&'a Value> {
    let keys = keys?;
    match kid {
        Some(kid) => keys.iter().find(|key| key.get("kid").and_then(Value::as_str) == Some(kid)),
        // A token naming no key is only answerable when there is nothing to choose between: picking
        // one of several published keys and hoping is not verification.
        None => (keys.len() == 1).then(|| &keys[0]),
    }
}

/// A verifying key from one published JWK.
///
/// Built here, per lookup, rather than eagerly for the whole set: an issuer that publishes one key
/// this launcher cannot use — an unknown curve, an algorithm `jsonwebtoken` has no variant for, an
/// `oct` entry — must break only the tokens that actually name that key, not every sign-in. That is
/// why the entry arrives as raw JSON and is parsed *here*: a `JwkSet` parse would have failed on the
/// unusable sibling before any token was looked at.
fn build_key(raw: &Value, alg: Algorithm) -> Result<DecodingKey> {
    let jwk: Jwk = serde_json::from_value(raw.clone())
        .map_err(|err| anyhow!("the key the token names is unusable for {alg:?}: {err}"))?;
    if matches!(jwk.algorithm, AlgorithmParameters::OctetKey(_)) {
        // A symmetric key in a *published* set. Nothing signed with a value everyone can read proves
        // anything; the allowlist already refuses `HS*`, and this refuses the key behind it.
        bail!("the issuer published a symmetric key, which cannot verify anything");
    }
    if let Some(declared) = jwk.common.key_algorithm {
        if declared.to_string() != format!("{alg:?}") {
            bail!("the token says {alg:?} and the key it names is published for {declared}");
        }
    }
    DecodingKey::from_jwk(&jwk).map_err(|err| anyhow!("the key the token names is unusable: {err}"))
}

async fn fetch_over_http(uri: String) -> Result<Vec<Value>> {
    let response = crate::console_oidc::issuer_client()
        .get(&uri)
        .header("accept", "application/json")
        .send()
        .await?;
    if !response.status().is_success() {
        bail!("{uri} answered {}", response.status());
    }
    let document: Value = response.json().await?;
    published_keys(document).ok_or_else(|| anyhow!("{uri} published no keys"))
}

/// The `keys` array of a JWK Set document, object entries only — or `None` when there is nothing a
/// token could name. Mirrors `ragbits_auth.id_token._fetch_over_http`.
fn published_keys(document: Value) -> Option<Vec<Value>> {
    let keys = document.get("keys")?.as_array()?;
    if keys.is_empty() {
        return None;
    }
    Some(keys.iter().filter(|key| key.is_object()).cloned().collect())
}

/// The claims of `token`, if every one of OIDC Core §3.1.3.7's checks passes.
///
/// The order is not the spec's listing order, and that is the point: the algorithm is checked first,
/// off the token's own header, because reading a header is not trusting it and because refusing the
/// algorithm before a key lookup means a forged `alg: none` token cannot cause an outbound request.
///
/// `at_hash` is deliberately not checked — §3.1.3.7's own note excuses it when the token came from
/// the token endpoint over TLS, which is the only way one reaches this function.
pub async fn verify(
    token: &str,
    rules: &IdTokenRules,
    jwks: &Jwks,
    nonce: &str,
) -> Result<VerifiedClaims, VerifyError> {
    if nonce.is_empty() {
        return Err(VerifyError::Untrusted(anyhow!("no nonce was minted for this sign-in")));
    }

    // Step 6, first: `jsonwebtoken` has no `none` variant, so an unsigned token fails to parse here.
    let header = decode_header(token).map_err(|err| {
        VerifyError::Untrusted(anyhow!("the token is not a well-formed JWS: {err}"))
    })?;
    if !ASYMMETRIC.contains(&header.alg) {
        return Err(VerifyError::Untrusted(anyhow!(
            "{:?} is not an algorithm this launcher verifies with",
            header.alg
        )));
    }

    let key = jwks.key_for(header.kid.as_deref(), header.alg).await?;

    // Steps 1-5, 7, 9, 10.
    let mut validation = Validation::new(header.alg);
    validation.set_issuer(&rules.issuers);
    validation.set_audience(&[&rules.audience]);
    validation.leeway = rules.leeway.as_secs();
    validation.validate_exp = true;
    validation.validate_nbf = true;
    validation.set_required_spec_claims(&["iss", "sub", "aud", "exp"]);
    let claims = decode::<Value>(token, &key, &validation)
        .map_err(|err| VerifyError::Untrusted(anyhow!("the id token did not verify: {err}")))?
        .claims;

    check_issued_at(&claims, rules.leeway).map_err(VerifyError::Untrusted)?;
    check_authorized_party(&claims, &rules.audience).map_err(VerifyError::Untrusted)?;
    check_nonce(&claims, nonce).map_err(VerifyError::Untrusted)?;

    let subject = claims
        .get("sub")
        .and_then(Value::as_str)
        .filter(|sub| !sub.is_empty())
        .ok_or_else(|| VerifyError::Untrusted(anyhow!("the id token carries no `sub` claim")))?
        .to_owned();
    Ok(VerifiedClaims {
        subject,
        email: claims.get("email").and_then(Value::as_str).map(str::to_owned),
        email_verified: claims.get("email_verified").cloned(),
        issuer: claims.get("iss").and_then(Value::as_str).unwrap_or_default().to_owned(),
        claims: match claims {
            Value::Object(map) => map,
            _ => serde_json::Map::new(),
        },
    })
}

/// `iat`, which OIDC Core §2 makes REQUIRED and `jsonwebtoken` does not check at all.
///
/// By hand rather than left out, because leaving it out would be the two planes silently disagreeing
/// about a required claim — PyJWT checks it for free, so the Python side would refuse a token this
/// one accepted.
fn check_issued_at(claims: &Value, leeway: Duration) -> Result<()> {
    // `as_f64`, not `as_i64`: a NumericDate may carry a fraction (RFC 7519 §2), and PyJWT accepts
    // one — refusing it here would be the planes disagreeing over a formatting choice.
    let iat = claims
        .get("iat")
        .and_then(Value::as_f64)
        .ok_or_else(|| anyhow!("the id token carries no `iat` claim"))?;
    let now = chrono::Utc::now().timestamp() as f64;
    if iat > now + leeway.as_secs_f64() {
        bail!("the id token is issued in the future (iat)");
    }
    Ok(())
}

/// OIDC Core §3.1.3.7 steps 4-5, which `jsonwebtoken` does not do.
///
/// `aud` may name several parties; `azp` names the one the token was issued *for*. Without this, a
/// token an issuer minted for another client of the same deployment — one that listed this console
/// among its audiences — would sign that client's user in here.
fn check_authorized_party(claims: &Value, audience: &str) -> Result<()> {
    let azp = claims.get("azp").and_then(Value::as_str);
    if let Some(list) = claims.get("aud").and_then(Value::as_array) {
        if list.len() > 1 && azp.is_none() {
            bail!("the id token names several audiences and no authorized party");
        }
    }
    if let Some(azp) = azp {
        if !ct_eq(azp, audience) {
            bail!("the id token was issued for a different client");
        }
    }
    Ok(())
}

/// Step 11 (§15.5.2): the nonce this flow minted, and no other flow's.
fn check_nonce(claims: &Value, nonce: &str) -> Result<()> {
    match claims.get("nonce").and_then(Value::as_str) {
        Some(presented) if ct_eq(presented, nonce) => Ok(()),
        _ => bail!("the id token carries no nonce, or not the one this sign-in minted"),
    }
}

/// Constant-time equality, to keep parity with the Python plane's `hmac.compare_digest`.
///
/// The length check leaks length, exactly as `compare_digest` does; what neither leaks is *where*
/// two equal-length values first differ, which is what would turn a comparison into an oracle.
fn ct_eq(a: &str, b: &str) -> bool {
    if a.len() != b.len() {
        return false;
    }
    a.bytes().zip(b.bytes()).fold(0u8, |acc, (x, y)| acc | (x ^ y)) == 0
}

#[cfg(test)]
mod tests {
    use super::*;
    use base64::Engine as _;
    use jsonwebtoken::{encode, EncodingKey, Header};
    use serde_json::json;

    /// A fixed key rather than a generated one: these tests are about what the *verifier* refuses,
    /// and a keypair that changes per run adds a variable without adding a case. Rotation is
    /// exercised deliberately, below, by swapping which set the fetcher answers with.
    const SIGNING_PEM: &str = "-----BEGIN PRIVATE KEY-----\n\
MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgQ4fp0eh3ou0SG07x\n\
Gf2TdmDpFpOWu3D80/d3j78/UuqhRANCAATEVrzNlWsxGTVa0lfUKiJwGxh9rHty\n\
EKZBwHXTTb9VMt3w/XZzCSjxPo6YPP8p4cgEcyP5A2jIKwBqK2O6f4l7\n\
-----END PRIVATE KEY-----\n";

    /// A key the issuer never published, for the forged-signature cases.
    const OTHER_PEM: &str = "-----BEGIN PRIVATE KEY-----\n\
MIGHAgEAMBMGByqGSM49AgEGCCqGSM49AwEHBG0wawIBAQQgJ579buZldrO23yUb\n\
zLEmszTPTdj4peiupIMtlYILuY+hRANCAAQ7vvQUo2kdx2svfQnrp7xVov0s518g\n\
JeEFesL6wTmWzUyfnYsph+nIWhN3UIDfBEOZSy5h5Y55li4gvp4rcQLH\n\
-----END PRIVATE KEY-----\n";

    const PUBLISHED_JWK: &str = r#"{"kty":"EC","crv":"P-256","x":"xFa8zZVrMRk1WtJX1CoicBsYfax7chCmQcB1002_VTI","y":"3fD9dnMJKPE-jpg8_ynhyARzI_kDaMgrAGorY7p_iXs","kid":"test-key-1","use":"sig","alg":"ES256"}"#;

    const ISSUER: &str = "https://id.example.com";
    const AUDIENCE: &str = "client-abc";
    const NONCE: &str = "nonce-for-this-flow";

    fn key_set(jwks: &str) -> Vec<Value> {
        published_keys(serde_json::from_str(jwks).expect("the test key set is JSON"))
            .expect("the test key set publishes keys")
    }

    fn published() -> Vec<Value> {
        key_set(&format!("{{\"keys\":[{PUBLISHED_JWK}]}}"))
    }

    fn rules() -> IdTokenRules {
        IdTokenRules {
            issuers: vec![ISSUER.into()],
            audience: AUDIENCE.into(),
            leeway: DEFAULT_LEEWAY,
        }
    }

    fn claims() -> serde_json::Value {
        let now = chrono::Utc::now().timestamp();
        json!({
            "iss": ISSUER,
            "aud": AUDIENCE,
            "sub": "abc",
            "exp": now + 300,
            "iat": now,
            "nonce": NONCE,
            "email": "ada@corp.example",
            "email_verified": true,
        })
    }

    fn mint(claims: &serde_json::Value, pem: &str, kid: &str) -> String {
        let mut header = Header::new(Algorithm::ES256);
        header.kid = Some(kid.into());
        let key = EncodingKey::from_ec_pem(pem.as_bytes()).expect("the test key loads");
        encode(&header, claims, &key).expect("the test token signs")
    }

    fn token() -> String {
        mint(&claims(), SIGNING_PEM, "test-key-1")
    }

    /// What the fetch double answers with, one entry per fetch: a published key set or a failure.
    type Answers = Vec<Result<Vec<Value>, String>>;

    /// A cache over a canned key set, counting its own fetches. No network, no real clock — which is
    /// what lets every test here stay pure in a crate with no mock-HTTP infrastructure.
    struct Double {
        jwks: Jwks,
        calls: std::sync::Arc<std::sync::Mutex<usize>>,
        answers: std::sync::Arc<std::sync::Mutex<Answers>>,
        now: std::sync::Arc<std::sync::Mutex<Instant>>,
    }

    impl Double {
        /// `answers` is consumed one per fetch, the last one repeating — so a test can say "fail,
        /// then succeed" or "always this set" without a callback of its own.
        fn new(answers: Answers) -> Self {
            let calls = std::sync::Arc::new(std::sync::Mutex::new(0usize));
            let queue = std::sync::Arc::new(std::sync::Mutex::new(answers));
            let now = std::sync::Arc::new(std::sync::Mutex::new(Instant::now()));
            let (fetch_calls, fetch_queue) = (calls.clone(), queue.clone());
            let clock_now = now.clone();
            let jwks = Jwks {
                uri: "https://id.example.com/jwks.json".into(),
                ttl: JWKS_TTL,
                min_refetch: MIN_JWKS_REFETCH,
                state: tokio::sync::Mutex::new(JwksState::default()),
                fetch: Box::new(move |_uri| {
                    *fetch_calls.lock().unwrap() += 1;
                    let mut queue = fetch_queue.lock().unwrap();
                    let answer = if queue.len() > 1 { queue.remove(0) } else { queue[0].clone() };
                    Box::pin(async move { answer.map_err(|err| anyhow!(err)) })
                }),
                clock: Box::new(move || *clock_now.lock().unwrap()),
            };
            Self { jwks, calls, answers: queue, now }
        }

        fn serving(jwks: Vec<Value>) -> Self {
            Self::new(vec![Ok(jwks)])
        }

        fn calls(&self) -> usize {
            *self.calls.lock().unwrap()
        }

        fn advance(&self, by: Duration) {
            let mut now = self.now.lock().unwrap();
            *now += by;
        }

        fn now_serves(&self, jwks: Vec<Value>) {
            *self.answers.lock().unwrap() = vec![Ok(jwks)];
        }
    }

    fn untrusted(err: VerifyError) -> String {
        match err {
            VerifyError::Untrusted(err) => format!("{err:#}"),
            VerifyError::Unavailable(err) => panic!("expected a refusal, got unavailable: {err:#}"),
        }
    }

    // -- the checks §3.1.3.7 lists ---------------------------------------------------------------

    #[tokio::test]
    async fn an_id_token_from_a_published_key_is_the_identity() {
        let keys = Double::serving(published());
        let verified = verify(&token(), &rules(), &keys.jwks, NONCE).await.expect("verifies");
        assert_eq!(verified.subject, "abc");
        assert_eq!(verified.email.as_deref(), Some("ada@corp.example"));
    }

    #[tokio::test]
    async fn a_token_signed_by_an_unpublished_key_is_refused() {
        let keys = Double::serving(published());
        let forged = mint(&claims(), OTHER_PEM, "test-key-1");
        let err = untrusted(verify(&forged, &rules(), &keys.jwks, NONCE).await.unwrap_err());
        assert!(err.contains("did not verify"), "{err}");
    }

    #[tokio::test]
    async fn a_token_naming_a_key_the_issuer_does_not_hold_is_refused() {
        let keys = Double::serving(published());
        let forged = mint(&claims(), OTHER_PEM, "never-published");
        let err = untrusted(verify(&forged, &rules(), &keys.jwks, NONCE).await.unwrap_err());
        assert!(err.contains("publishes no key id"), "{err}");
    }

    /// `jsonwebtoken` has no `none` variant at all, so an unsigned token cannot even be parsed.
    /// Asserted rather than assumed: it is the crate's guarantee, not ours, and a version bump that
    /// changed it would otherwise be silent.
    #[tokio::test]
    async fn an_alg_none_token_is_refused() {
        let keys = Double::serving(published());
        let header = base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(r#"{"alg":"none"}"#);
        let payload = base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(claims().to_string());
        let unsigned = format!("{header}.{payload}.");
        let err = untrusted(verify(&unsigned, &rules(), &keys.jwks, NONCE).await.unwrap_err());
        assert!(err.contains("well-formed") || err.contains("not an algorithm"), "{err}");
        assert_eq!(keys.calls(), 0, "an unsigned token must not cost a request at the issuer");
    }

    /// Key confusion (RFC 8725 §3.1): the attack a published key set makes possible and userinfo did
    /// not. Refused off the header, before a key is looked up — so it costs the issuer nothing too.
    #[tokio::test]
    async fn an_hmac_token_cannot_borrow_the_published_public_key() {
        let keys = Double::serving(published());
        let mut header = Header::new(Algorithm::HS256);
        header.kid = Some("test-key-1".into());
        let forged =
            encode(&header, &claims(), &EncodingKey::from_secret(PUBLISHED_JWK.as_bytes()))
                .expect("signs");
        let err = untrusted(verify(&forged, &rules(), &keys.jwks, NONCE).await.unwrap_err());
        assert!(err.contains("not an algorithm"), "{err}");
        assert_eq!(keys.calls(), 0);
    }

    /// Belt to the allowlist's braces: an `oct` entry in a *published* set verifies nothing.
    #[tokio::test]
    async fn a_symmetric_published_key_verifies_nothing() {
        let keys = Double::serving(key_set(
            r#"{"keys":[{"kty":"oct","kid":"test-key-1","k":"YWFhYWFhYWFhYWFhYWFhYWFhYWFhYWFhYQ"}]}"#,
        ));
        let err = untrusted(verify(&token(), &rules(), &keys.jwks, NONCE).await.unwrap_err());
        assert!(err.contains("symmetric"), "{err}");
    }

    /// A JWK Set entry `jsonwebtoken` cannot even parse — ES512 is real (ForgeRock, Authentik, a
    /// Keycloak realm with that provider on) and the crate has no variant for it. Fails only the
    /// tokens naming that key; the RS/ES256 key beside it keeps signing people in.
    const UNPARSEABLE_SIBLING: &str = r#"{"kty":"EC","crv":"P-521","kid":"es512-key","use":"sig","alg":"ES512","x":"AA","y":"AA"}"#;

    #[tokio::test]
    async fn a_sibling_key_the_crate_cannot_parse_does_not_break_the_named_key() {
        let keys = Double::serving(key_set(&format!(
            "{{\"keys\":[{PUBLISHED_JWK},{UNPARSEABLE_SIBLING}]}}"
        )));
        let verified = verify(&token(), &rules(), &keys.jwks, NONCE).await.expect("verifies");
        assert_eq!(verified.subject, "abc");
        assert_eq!(keys.calls(), 1);
    }

    /// The other half of the same rule: naming the unparseable key is a *refusal* of this token,
    /// not an unavailability of the issuer — and it costs no extra request.
    #[tokio::test]
    async fn a_token_naming_an_unparseable_key_is_refused_not_unavailable() {
        let keys = Double::serving(key_set(&format!(
            "{{\"keys\":[{PUBLISHED_JWK},{UNPARSEABLE_SIBLING}]}}"
        )));
        let named = mint(&claims(), SIGNING_PEM, "es512-key");
        let err = untrusted(verify(&named, &rules(), &keys.jwks, NONCE).await.unwrap_err());
        assert!(err.contains("unusable"), "{err}");
        assert_eq!(keys.calls(), 1);
    }

    #[tokio::test]
    async fn a_key_published_for_another_algorithm_is_refused() {
        let keys = Double::serving(key_set(
            r#"{"keys":[{"kty":"EC","crv":"P-256","x":"xFa8zZVrMRk1WtJX1CoicBsYfax7chCmQcB1002_VTI","y":"3fD9dnMJKPE-jpg8_ynhyARzI_kDaMgrAGorY7p_iXs","kid":"test-key-1","alg":"ES384"}]}"#,
        ));
        let err = untrusted(verify(&token(), &rules(), &keys.jwks, NONCE).await.unwrap_err());
        assert!(err.contains("published for"), "{err}");
    }

    #[tokio::test]
    async fn a_token_minted_for_another_audience_is_refused() {
        let keys = Double::serving(published());
        let mut claims = claims();
        claims["aud"] = json!("somebody-elses-client");
        let err = untrusted(
            verify(&mint(&claims, SIGNING_PEM, "test-key-1"), &rules(), &keys.jwks, NONCE)
                .await
                .unwrap_err(),
        );
        assert!(err.contains("did not verify"), "{err}");
    }

    #[tokio::test]
    async fn a_token_from_another_issuer_is_refused() {
        let keys = Double::serving(published());
        let mut claims = claims();
        claims["iss"] = json!("https://evil.example");
        let err = untrusted(
            verify(&mint(&claims, SIGNING_PEM, "test-key-1"), &rules(), &keys.jwks, NONCE)
                .await
                .unwrap_err(),
        );
        assert!(err.contains("did not verify"), "{err}");
    }

    /// `https://id.example.com.attacker.example` starts with the configured issuer and is not it.
    #[tokio::test]
    async fn the_issuer_is_compared_exactly_not_by_prefix() {
        let keys = Double::serving(published());
        let mut claims = claims();
        claims["iss"] = json!(format!("{ISSUER}.attacker.example"));
        assert!(verify(&mint(&claims, SIGNING_PEM, "test-key-1"), &rules(), &keys.jwks, NONCE)
            .await
            .is_err());
    }

    #[tokio::test]
    async fn an_expired_token_is_refused_and_the_leeway_is_the_configured_one() {
        let keys = Double::serving(published());
        let now = chrono::Utc::now().timestamp();
        let mut claims = claims();
        claims["exp"] = json!(now - 30);
        claims["iat"] = json!(now - 330);
        let stale = mint(&claims, SIGNING_PEM, "test-key-1");

        assert!(
            verify(&stale, &rules(), &keys.jwks, NONCE).await.is_ok(),
            "60s of leeway covers it"
        );

        let tight = IdTokenRules { leeway: Duration::from_secs(5), ..rules() };
        assert!(verify(&stale, &tight, &keys.jwks, NONCE).await.is_err());
    }

    /// The gap `jsonwebtoken` leaves: it does not validate `iat` at all. Without this check the two
    /// planes would silently disagree about a claim OIDC Core §2 makes REQUIRED.
    #[tokio::test]
    async fn a_token_with_no_iat_is_refused() {
        let keys = Double::serving(published());
        let mut claims = claims();
        claims.as_object_mut().unwrap().remove("iat");
        let err = untrusted(
            verify(&mint(&claims, SIGNING_PEM, "test-key-1"), &rules(), &keys.jwks, NONCE)
                .await
                .unwrap_err(),
        );
        assert!(err.contains("iat"), "{err}");
    }

    /// RFC 7519 §2 lets a NumericDate carry a fraction, and PyJWT accepts one; so does this.
    #[tokio::test]
    async fn a_fractional_iat_is_accepted_as_the_python_plane_accepts_it() {
        let keys = Double::serving(published());
        let now = chrono::Utc::now().timestamp();
        let mut claims = claims();
        claims["iat"] = json!(now as f64 - 0.5);
        verify(&mint(&claims, SIGNING_PEM, "test-key-1"), &rules(), &keys.jwks, NONCE)
            .await
            .expect("verifies");
    }

    #[tokio::test]
    async fn a_token_issued_in_the_future_is_refused() {
        let keys = Double::serving(published());
        let now = chrono::Utc::now().timestamp();
        let mut claims = claims();
        claims["iat"] = json!(now + 600);
        claims["exp"] = json!(now + 900);
        let err = untrusted(
            verify(&mint(&claims, SIGNING_PEM, "test-key-1"), &rules(), &keys.jwks, NONCE)
                .await
                .unwrap_err(),
        );
        assert!(err.contains("future"), "{err}");
    }

    #[tokio::test]
    async fn a_nonce_that_does_not_match_the_one_minted_at_authorize_is_refused() {
        let keys = Double::serving(published());
        let err = untrusted(
            verify(&token(), &rules(), &keys.jwks, "another-flows-nonce").await.unwrap_err(),
        );
        assert!(err.contains("nonce"), "{err}");
    }

    #[tokio::test]
    async fn a_token_without_a_nonce_is_refused() {
        let keys = Double::serving(published());
        let mut claims = claims();
        claims.as_object_mut().unwrap().remove("nonce");
        let err = untrusted(
            verify(&mint(&claims, SIGNING_PEM, "test-key-1"), &rules(), &keys.jwks, NONCE)
                .await
                .unwrap_err(),
        );
        assert!(err.contains("nonce"), "{err}");
    }

    /// A caller that lost the flow's nonce must not thereby verify without one.
    #[tokio::test]
    async fn a_verification_with_no_nonce_to_compare_is_refused() {
        let keys = Double::serving(published());
        let err = untrusted(verify(&token(), &rules(), &keys.jwks, "").await.unwrap_err());
        assert!(err.contains("no nonce"), "{err}");
    }

    /// §3.1.3.7 steps 4-5, which `jsonwebtoken` does not do.
    #[tokio::test]
    async fn an_aud_list_without_an_azp_is_refused() {
        let keys = Double::serving(published());
        let mut claims = claims();
        claims["aud"] = json!([AUDIENCE, "another-client"]);
        let err = untrusted(
            verify(&mint(&claims, SIGNING_PEM, "test-key-1"), &rules(), &keys.jwks, NONCE)
                .await
                .unwrap_err(),
        );
        assert!(err.contains("authorized party"), "{err}");
    }

    #[tokio::test]
    async fn a_token_authorized_for_another_client_is_refused() {
        let keys = Double::serving(published());
        let mut claims = claims();
        claims["aud"] = json!([AUDIENCE, "another-client"]);
        claims["azp"] = json!("another-client");
        let err = untrusted(
            verify(&mint(&claims, SIGNING_PEM, "test-key-1"), &rules(), &keys.jwks, NONCE)
                .await
                .unwrap_err(),
        );
        assert!(err.contains("different client"), "{err}");
    }

    #[tokio::test]
    async fn an_aud_list_naming_us_as_the_authorized_party_is_accepted() {
        let keys = Double::serving(published());
        let mut claims = claims();
        claims["aud"] = json!([AUDIENCE, "another-client"]);
        claims["azp"] = json!(AUDIENCE);
        assert!(verify(&mint(&claims, SIGNING_PEM, "test-key-1"), &rules(), &keys.jwks, NONCE)
            .await
            .is_ok());
    }

    // -- the key cache ---------------------------------------------------------------------------

    #[tokio::test]
    async fn the_key_set_is_fetched_once_and_reused() {
        let keys = Double::serving(published());
        for _ in 0..3 {
            verify(&token(), &rules(), &keys.jwks, NONCE).await.expect("verifies");
        }
        assert_eq!(keys.calls(), 1);
    }

    /// The unplanned-rotation path: the issuer signed with a key we have never seen.
    #[tokio::test]
    async fn an_unknown_kid_refetches_the_key_set_once() {
        let keys = Double::serving(published());
        verify(&token(), &rules(), &keys.jwks, NONCE).await.expect("verifies");
        assert_eq!(keys.calls(), 1);

        // The same key, republished under a new id — which is what an emergency rotation looks
        // like from here: a token naming a `kid` we do not hold.
        let renamed = PUBLISHED_JWK.replace("test-key-1", "test-key-2");
        keys.now_serves(key_set(&format!("{{\"keys\":[{renamed}]}}")));
        keys.advance(MIN_JWKS_REFETCH + Duration::from_secs(1));
        let rotated = mint(&claims(), SIGNING_PEM, "test-key-2");
        verify(&rotated, &rules(), &keys.jwks, NONCE).await.expect("the new key is picked up");
        assert_eq!(keys.calls(), 2);
    }

    /// The floor. A forged `kid` is three attacker-chosen bytes, so "miss ⇒ fetch" is an amplifier
    /// without it: fifty forged tokens inside one minute cost the issuer one request, not fifty.
    #[tokio::test]
    async fn an_unknown_kid_cannot_hammer_the_issuer() {
        let keys = Double::serving(published());
        let forged = mint(&claims(), OTHER_PEM, "nope");
        for _ in 0..50 {
            assert!(verify(&forged, &rules(), &keys.jwks, NONCE).await.is_err());
            keys.advance(Duration::from_millis(500));
        }
        assert_eq!(keys.calls(), 1);
    }

    /// Counting successes would leave an issuer that is already down being asked once per forged
    /// token, which is exactly the case the floor exists for.
    #[tokio::test]
    async fn the_floor_counts_attempts_not_successes() {
        let keys = Double::new(vec![Err("the issuer is down".into())]);
        for _ in 0..20 {
            assert!(verify(&token(), &rules(), &keys.jwks, NONCE).await.is_err());
            keys.advance(Duration::from_secs(1));
        }
        assert_eq!(keys.calls(), 1);
    }

    /// The planned-rotation path: the same `kid` reused for a new key, so no miss triggers a
    /// refetch and the TTL is what picks it up.
    #[tokio::test]
    async fn a_rotated_key_is_picked_up_after_the_ttl() {
        let keys = Double::serving(published());
        verify(&token(), &rules(), &keys.jwks, NONCE).await.expect("verifies");

        // The *other* key, published under the same id — as an issuer that rotated in place would.
        keys.now_serves(key_set(
            r#"{"keys":[{"kty":"EC","crv":"P-256","x":"O770FKNpHcdrL30J66e8VaL9LOdfICXhBXrC-sE5ls0","y":"TJ-diymH6chaE3dQgN8EQ5lLLmHljnmWLiC-nitxAsc","kid":"test-key-1","alg":"ES256"}]}"#,
        ));
        let rotated = mint(&claims(), OTHER_PEM, "test-key-1");
        assert!(
            verify(&rotated, &rules(), &keys.jwks, NONCE).await.is_err(),
            "inside the TTL the old key is still what we hold"
        );

        keys.advance(JWKS_TTL + Duration::from_secs(1));
        verify(&rotated, &rules(), &keys.jwks, NONCE).await.expect("past the TTL it is refetched");
    }

    /// A first fetch that failed is retried, not stored as an answer.
    #[tokio::test]
    async fn a_failed_fetch_is_not_cached_as_an_answer() {
        let keys = Double::new(vec![Err("down".into()), Ok(published())]);
        match verify(&token(), &rules(), &keys.jwks, NONCE).await.unwrap_err() {
            VerifyError::Unavailable(_) => {}
            VerifyError::Untrusted(err) => panic!("expected unavailable, got a refusal: {err:#}"),
        }
        keys.advance(MIN_JWKS_REFETCH + Duration::from_secs(1));
        verify(&token(), &rules(), &keys.jwks, NONCE).await.expect("the retry succeeds");
    }

    /// A good key set outlives an issuer's bad minute.
    #[tokio::test]
    async fn an_outage_after_a_good_fetch_keeps_signing_people_in() {
        let keys = Double::new(vec![Ok(published()), Err("down".into())]);
        verify(&token(), &rules(), &keys.jwks, NONCE).await.expect("verifies");
        keys.advance(JWKS_TTL * 2);
        verify(&token(), &rules(), &keys.jwks, NONCE).await.expect("the held set still verifies");
    }

    /// Picking one of several published keys and hoping is not verification.
    #[tokio::test]
    async fn a_key_set_with_several_keys_and_no_kid_is_refused() {
        let keys = Double::serving(key_set(&format!(
            r#"{{"keys":[{PUBLISHED_JWK},{{"kty":"EC","crv":"P-256","x":"O770FKNpHcdrL30J66e8VaL9LOdfICXhBXrC-sE5ls0","y":"TJ-diymH6chaE3dQgN8EQ5lLLmHljnmWLiC-nitxAsc","kid":"other"}}]}}"#
        )));
        let unnamed = encode(
            &Header::new(Algorithm::ES256),
            &claims(),
            &EncodingKey::from_ec_pem(SIGNING_PEM.as_bytes()).unwrap(),
        )
        .unwrap();
        let err = untrusted(verify(&unnamed, &rules(), &keys.jwks, NONCE).await.unwrap_err());
        assert!(err.contains("unnamed key"), "{err}");
    }

    /// The launcher runs the same rules in Python and cannot share these constants, so they are
    /// pinned from both sides: `ragbits_auth.id_token` carries `DEFAULT_JWKS_TTL_S`,
    /// `DEFAULT_JWKS_MIN_REFETCH_S` and `DEFAULT_CLOCK_SKEW_S`, and its own test names this one.
    #[test]
    fn the_cache_constants_match_the_python_plane() {
        assert_eq!(JWKS_TTL.as_secs(), 3600);
        assert_eq!(MIN_JWKS_REFETCH.as_secs(), 60);
        assert_eq!(DEFAULT_LEEWAY.as_secs(), 60);
    }
}
