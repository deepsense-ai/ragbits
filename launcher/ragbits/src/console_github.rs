//! Sign in with GitHub, run by the launcher (ADR 0276).
//!
//! GitHub's OAuth apps speak OAuth 2.0 and not OpenID Connect: the token endpoint answers with an
//! access token and nothing signed about who the person is. Every other redirect provider here is
//! an issuer whose ID token is verified (ADR 0072), so GitHub is a provider kind of its own,
//! `kind = "github"`, with fixed endpoints and no discovery. Identity is read from GitHub's API
//! with the token the exchange just bought: `/user` for the stable numeric id, `/user/emails` for
//! the primary address and whether GitHub verified it, and, when the entry names an
//! `organization`, `/user/memberships/orgs/{org}` for an active membership.
//!
//! That is a weaker assertion than a verified ID token, and it stays confined to this module:
//! nothing here is reachable for a provider of another kind, and no OIDC provider falls back to an
//! API call. The access token is dropped when the sign-in ends; it is never handed to the
//! application's hook or stored.

use anyhow::{anyhow, Context};
use serde::Deserialize;

use crate::console_oidc::{urlencode, CompleteError, ExternalIdentity};

/// What a sign-in needs to read a profile and its addresses.
pub const DEFAULT_SCOPES: &str = "read:user user:email";
/// Asked for only when an organization is named: a scope the sign-in does not use is consent the
/// person is asked for and nothing is done with.
pub const ORGANIZATION_SCOPE: &str = "read:org";
/// The forwarded claim that says which organization the launcher checked membership of. The
/// application's `GitHubSignInProvider` reads it for the tenant and for its own `GITHUB_ORG` rule.
pub const ORGANIZATION_CLAIM: &str = "organization";

/// GitHub answers an API request with no `User-Agent` with 403, whatever the token.
const USER_AGENT: &str = "ragbits-launcher";
const API_ACCEPT: &str = "application/vnd.github+json";
const API_VERSION: &str = "2022-11-28";

/// Where GitHub is. Constants in production; a test points them at a local server.
#[derive(Debug, Clone)]
pub struct Endpoints {
    pub authorize_url: String,
    pub token_url: String,
    pub api_url: String,
}

impl Default for Endpoints {
    fn default() -> Self {
        Self {
            authorize_url: "https://github.com/login/oauth/authorize".into(),
            token_url: "https://github.com/login/oauth/access_token".into(),
            api_url: "https://api.github.com".into(),
        }
    }
}

/// GitHub's organization login shape. Checked at boot because the name is a path segment of the
/// membership request, and a slash in it would ask GitHub a different question.
pub fn organization_login_ok(name: &str) -> bool {
    let mut chars = name.chars();
    let Some(first) = chars.next() else {
        return false;
    };
    first.is_ascii_alphanumeric()
        && name.len() <= 39
        && chars.all(|ch| ch.is_ascii_alphanumeric() || ch == '-')
}

/// The scopes the authorization request asks for: the entry's own, or the defaults, with
/// `read:org` added when membership will be checked.
pub fn scopes(configured: Option<&str>, organization: Option<&str>) -> String {
    let mut scopes: Vec<&str> = configured.unwrap_or(DEFAULT_SCOPES).split_whitespace().collect();
    if organization.is_some() && !scopes.contains(&ORGANIZATION_SCOPE) {
        scopes.push(ORGANIZATION_SCOPE);
    }
    scopes.join(" ")
}

/// The URL the browser is sent to. No nonce: there is no ID token for GitHub to copy it into. The
/// PKCE challenge is sent because GitHub honours it and an authorization server ignores a parameter
/// it does not know (RFC 6749 §3.1).
pub fn authorize_url(
    endpoints: &Endpoints,
    client_id: &str,
    redirect_uri: &str,
    scopes: &str,
    state: &str,
    challenge: &str,
) -> String {
    format!(
        "{}?client_id={}&redirect_uri={}&scope={}&state={}&code_challenge={}\
         &code_challenge_method=S256",
        endpoints.authorize_url,
        urlencode(client_id),
        urlencode(redirect_uri),
        urlencode(scopes),
        urlencode(state),
        urlencode(challenge),
    )
}

/// GitHub answers a refused exchange with HTTP 200 and an `error` member, so both are read.
#[derive(Deserialize)]
struct TokenResponse {
    access_token: Option<String>,
    error: Option<String>,
    error_description: Option<String>,
}

/// One sign-in's worth of configuration, already expanded and trimmed by the provider.
pub struct Client<'a> {
    pub name: &'a str,
    pub client_id: &'a str,
    pub client_secret: &'a str,
    pub organization: Option<&'a str>,
}

/// Finish a sign-in: exchange the code, then ask GitHub's API who the token belongs to.
pub async fn complete(
    http: &reqwest::Client,
    endpoints: &Endpoints,
    client: &Client<'_>,
    code: &str,
    verifier: &str,
    redirect_uri: &str,
) -> Result<ExternalIdentity, CompleteError> {
    let name = client.name;
    let form = [
        ("client_id", client.client_id),
        ("client_secret", client.client_secret),
        ("code", code),
        ("redirect_uri", redirect_uri),
        ("code_verifier", verifier),
    ];
    let response = http
        .post(&endpoints.token_url)
        .header(reqwest::header::ACCEPT, "application/json")
        .header(reqwest::header::USER_AGENT, USER_AGENT)
        .form(&form)
        .send()
        .await
        .map_err(|err| issuer(err, format!("the {name} token endpoint did not answer")))?;
    if !response.status().is_success() {
        return Err(CompleteError::Issuer(anyhow!(
            "the {name} token endpoint answered {}",
            response.status()
        )));
    }
    let token: TokenResponse = response
        .json()
        .await
        .map_err(|err| issuer(err, format!("the {name} token response is not JSON")))?;
    let Some(access_token) = token.access_token.filter(|token| !token.is_empty()) else {
        return Err(CompleteError::Issuer(anyhow!(
            "the {name} token endpoint refused the code: {}",
            token.error_description.or(token.error).unwrap_or_else(|| "no access_token".into())
        )));
    };

    let profile = api_json(http, endpoints, &access_token, "/user", name).await?;
    let emails = api_json(http, endpoints, &access_token, "/user/emails", name).await?;
    if let Some(organization) = client.organization {
        require_membership(http, endpoints, &access_token, organization, name).await?;
    }
    // The token has answered its three questions and is dropped here: it goes neither into the
    // identity nor to the application's hook.
    identity_from(&profile, &emails, client.organization).map_err(CompleteError::Untrusted)
}

fn issuer(err: reqwest::Error, context: String) -> CompleteError {
    CompleteError::Issuer(anyhow::Error::new(err).context(context))
}

fn api_request(
    http: &reqwest::Client,
    endpoints: &Endpoints,
    access_token: &str,
    path: &str,
) -> reqwest::RequestBuilder {
    http.get(format!("{}{path}", endpoints.api_url.trim_end_matches('/')))
        .bearer_auth(access_token)
        .header(reqwest::header::ACCEPT, API_ACCEPT)
        .header(reqwest::header::USER_AGENT, USER_AGENT)
        .header("X-GitHub-Api-Version", API_VERSION)
}

async fn api_json(
    http: &reqwest::Client,
    endpoints: &Endpoints,
    access_token: &str,
    path: &str,
    name: &str,
) -> Result<serde_json::Value, CompleteError> {
    let response = api_request(http, endpoints, access_token, path)
        .send()
        .await
        .map_err(|err| issuer(err, format!("the {name} API did not answer {path}")))?;
    // Any failure here is "we could not ask", never "the person is somebody else": a refused token
    // (401), a rate limit or an outage all leave the identity unknown, so none of them is a verdict
    // on it.
    if !response.status().is_success() {
        return Err(CompleteError::Issuer(anyhow!(
            "the {name} API answered {} for {path}",
            response.status()
        )));
    }
    response.json().await.map_err(|err| issuer(err, format!("the {name} API's {path} is not JSON")))
}

async fn require_membership(
    http: &reqwest::Client,
    endpoints: &Endpoints,
    access_token: &str,
    organization: &str,
    name: &str,
) -> Result<(), CompleteError> {
    let path = format!("/user/memberships/orgs/{organization}");
    let response = api_request(http, endpoints, access_token, &path)
        .send()
        .await
        .map_err(|err| issuer(err, format!("the {name} API did not answer {path}")))?;
    let status = response.status();
    // 404 and 403 are both "not a member, as far as this token can tell": GitHub answers 404 for an
    // organization the person cannot see, and 403 when the organization restricts OAuth apps.
    if status == reqwest::StatusCode::NOT_FOUND || status == reqwest::StatusCode::FORBIDDEN {
        return Err(not_a_member(organization));
    }
    if !status.is_success() {
        return Err(CompleteError::Issuer(anyhow!("the {name} API answered {status} for {path}")));
    }
    let membership: serde_json::Value = response
        .json()
        .await
        .map_err(|err| issuer(err, format!("the {name} API's {path} is not JSON")))?;
    if membership_is_active(&membership) {
        Ok(())
    } else {
        Err(not_a_member(organization))
    }
}

fn not_a_member(organization: &str) -> CompleteError {
    CompleteError::Refused(anyhow!(
        "this sign-in admits active members of the {organization} GitHub organization only"
    ))
}

/// A pending invitation is not a membership: only `active` is admitted.
fn membership_is_active(membership: &serde_json::Value) -> bool {
    membership.get("state").and_then(serde_json::Value::as_str) == Some("active")
}

/// The primary address and whether GitHub verified it. Never another address: the primary is the
/// one GitHub sends mail to and the one a person controls today; a secondary may be an address they
/// have long since left.
fn primary_address(emails: &serde_json::Value) -> anyhow::Result<(String, bool)> {
    let entries = emails.as_array().context("GitHub's address answer is not a list")?;
    let primary = entries
        .iter()
        .find(|entry| entry.get("primary").and_then(serde_json::Value::as_bool) == Some(true))
        .context("GitHub shared no primary address (the user:email scope is required)")?;
    let email = primary
        .get("email")
        .and_then(serde_json::Value::as_str)
        .map(crate::admin_accounts::normalize_address)
        .filter(|email| !email.is_empty())
        .context("GitHub's primary address is empty")?;
    // Only GitHub's own `true` counts: an absent or string-typed flag is not a verification.
    let verified = primary.get("verified").and_then(serde_json::Value::as_bool) == Some(true);
    Ok((email, verified))
}

/// Who GitHub's API says the token belongs to, as the identity every sign-in path shares.
///
/// The forwarded claims are the ones the application's `github_user_factory` reads (`login`,
/// `name`, `picture`), plus the organization whose membership was checked. They are forwarded
/// always, not through `forward_claims`: there is no token whose claims an operator could name.
fn identity_from(
    profile: &serde_json::Value,
    emails: &serde_json::Value,
    organization: Option<&str>,
) -> anyhow::Result<ExternalIdentity> {
    // The numeric id, never the login: a login can be renamed and then claimed by somebody else.
    let subject = match profile.get("id") {
        Some(serde_json::Value::Number(id)) if id.as_u64().is_some_and(|id| id > 0) => {
            id.to_string()
        }
        _ => anyhow::bail!("GitHub's profile answer names no account"),
    };
    let login = profile
        .get("login")
        .and_then(serde_json::Value::as_str)
        .filter(|login| !login.is_empty())
        .context("GitHub's profile answer names no login")?;
    let (email, email_verified) = primary_address(emails)?;
    // Shaped like an address, for the reason `ConsoleProvider::complete` gives: the address is the
    // whole basis on which an account is handed out, and the seeded administrator is a bare word.
    if !crate::admin_accounts::address_shaped(&email) {
        anyhow::bail!("GitHub asserts {email:?}, which is not an email address");
    }
    let mut forwarded_claims = serde_json::Map::new();
    forwarded_claims.insert("login".into(), serde_json::json!(login));
    let name = profile.get("name").and_then(serde_json::Value::as_str).filter(|n| !n.is_empty());
    forwarded_claims.insert("name".into(), serde_json::json!(name.unwrap_or(login)));
    if let Some(picture) = profile.get("avatar_url").and_then(serde_json::Value::as_str) {
        forwarded_claims.insert("picture".into(), serde_json::json!(picture));
    }
    if let Some(organization) = organization {
        forwarded_claims.insert(ORGANIZATION_CLAIM.into(), serde_json::json!(organization));
    }
    Ok(ExternalIdentity {
        access_token: None,
        refresh_token: None,
        expires_in: None,
        subject,
        email,
        email_verified,
        developer: None,
        // No issuer: nothing signed named one. The identity is keyed by the provider's name and
        // GitHub's numeric id, as the developer sign-in's is by its name and address.
        issuer: None,
        forwarded_claims,
        previous_subject: None,
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::extract::Path;
    use axum::http::{HeaderMap, StatusCode};
    use axum::routing::{get, post};
    use axum::{Form, Json, Router};
    use serde_json::json;

    fn profile() -> serde_json::Value {
        json!({"id": 583231, "login": "octocat", "name": "The Octocat",
               "avatar_url": "https://avatars.example/u/583231"})
    }

    fn addresses(primary: &str, verified: bool) -> serde_json::Value {
        json!([
            {"email": "old@elsewhere.example", "primary": false, "verified": true},
            {"email": primary, "primary": true, "verified": verified},
        ])
    }

    #[test]
    fn the_identity_is_the_numeric_id_and_the_primary_address() {
        let identity =
            identity_from(&profile(), &addresses("Octo@GitHub.example", true), None).unwrap();

        assert_eq!(identity.subject, "583231");
        assert_eq!(identity.email, "octo@github.example");
        assert!(identity.email_verified);
        assert_eq!(identity.issuer, None);
        assert_eq!(identity.forwarded_claims["login"], "octocat");
        assert_eq!(identity.forwarded_claims["name"], "The Octocat");
        assert_eq!(identity.forwarded_claims["picture"], "https://avatars.example/u/583231");
        assert!(identity.forwarded_claims.get(ORGANIZATION_CLAIM).is_none());
        // The token bought identity and nothing else: none of it travels on.
        assert!(identity.access_token.is_none() && identity.refresh_token.is_none());
    }

    #[test]
    fn a_checked_organization_is_forwarded_and_an_unnamed_person_falls_back_to_the_login() {
        let mut nameless = profile();
        nameless["name"] = serde_json::Value::Null;

        let identity =
            identity_from(&nameless, &addresses("octo@github.example", true), Some("acme"))
                .unwrap();

        assert_eq!(identity.forwarded_claims[ORGANIZATION_CLAIM], "acme");
        assert_eq!(identity.forwarded_claims["name"], "octocat");
    }

    #[test]
    fn only_githubs_own_true_verifies_the_primary_address() {
        let unverified =
            identity_from(&profile(), &addresses("octo@github.example", false), None).unwrap();
        assert!(!unverified.email_verified);

        let stringly =
            json!([{"email": "octo@github.example", "primary": true, "verified": "true"}]);
        assert!(!identity_from(&profile(), &stringly, None).unwrap().email_verified);
    }

    #[test]
    fn a_secondary_address_is_never_used() {
        let only_secondary = json!([{"email": "x@y.example", "primary": false, "verified": true}]);
        assert!(identity_from(&profile(), &only_secondary, None).is_err());
        assert!(identity_from(&profile(), &json!({"message": "Not Found"}), None).is_err());
    }

    #[test]
    fn a_profile_without_an_id_or_an_address_that_is_not_one_is_refused() {
        let ok = addresses("octo@github.example", true);
        assert!(identity_from(&json!({"login": "octocat"}), &ok, None).is_err());
        assert!(identity_from(&json!({"id": "583231", "login": "octocat"}), &ok, None).is_err());
        assert!(identity_from(&json!({"id": 583231}), &ok, None).is_err());
        // The seeded administrator is the bare word `admin`; an address claim may not be one.
        assert!(identity_from(&profile(), &addresses("admin", true), None).is_err());
    }

    #[test]
    fn read_org_is_asked_for_only_when_membership_is_checked() {
        assert_eq!(scopes(None, None), "read:user user:email");
        assert_eq!(scopes(None, Some("acme")), "read:user user:email read:org");
        assert_eq!(scopes(Some("user:email read:org"), Some("acme")), "user:email read:org");
        assert_eq!(scopes(Some("user:email"), None), "user:email");
    }

    #[test]
    fn an_organization_login_is_one_path_safe_segment() {
        assert!(organization_login_ok("acme"));
        assert!(organization_login_ok("Acme-Corp-2"));
        assert!(!organization_login_ok(""));
        assert!(!organization_login_ok("-acme"));
        assert!(!organization_login_ok("acme/teams"));
        assert!(!organization_login_ok("acme corp"));
        assert!(!organization_login_ok(&"a".repeat(40)));
    }

    #[test]
    fn only_an_active_membership_is_one() {
        assert!(membership_is_active(&json!({"state": "active", "role": "member"})));
        assert!(!membership_is_active(&json!({"state": "pending"})));
        assert!(!membership_is_active(&json!({})));
    }

    #[test]
    fn the_authorize_url_carries_the_state_and_the_challenge_and_no_nonce() {
        let url = authorize_url(
            &Endpoints::default(),
            "client id",
            "https://ragbits.example/api/auth/callback/github",
            "read:user user:email",
            "the-state",
            "the-challenge",
        );

        assert!(url.starts_with("https://github.com/login/oauth/authorize?client_id=client%20id&"));
        assert!(url.contains("&scope=read%3Auser%20user%3Aemail&state=the-state&"));
        assert!(url.ends_with("&code_challenge=the-challenge&code_challenge_method=S256"));
        assert!(!url.contains("nonce"));
    }

    /// A stand-in for GitHub: the token endpoint and the three API routes, answering one person.
    async fn github(membership: (StatusCode, serde_json::Value)) -> Endpoints {
        fn bearer_ok(headers: &HeaderMap) -> bool {
            headers.get("authorization").is_some_and(|value| value == "Bearer gho_test")
                && headers.contains_key("user-agent")
        }
        let app = Router::new()
            .route(
                "/login/oauth/access_token",
                post(|Form(form): Form<std::collections::HashMap<String, String>>| async move {
                    let good = form.get("code").is_some_and(|code| code == "good-code")
                        && form.get("client_secret").is_some_and(|secret| secret == "secret")
                        && form.get("code_verifier").is_some_and(|verifier| verifier == "verifier");
                    if good {
                        Json(json!({"access_token": "gho_test", "token_type": "bearer"}))
                    } else {
                        // GitHub's own shape for a refused exchange: 200 with an error member.
                        Json(json!({"error": "bad_verification_code",
                                    "error_description": "The code passed is incorrect or expired."}))
                    }
                }),
            )
            .route(
                "/user",
                get(|headers: HeaderMap| async move {
                    if bearer_ok(&headers) {
                        (StatusCode::OK, Json(profile()))
                    } else {
                        (StatusCode::UNAUTHORIZED, Json(json!({"message": "Bad credentials"})))
                    }
                }),
            )
            .route(
                "/user/emails",
                get(|| async { Json(addresses("octo@github.example", true)) }),
            )
            .route(
                "/user/memberships/orgs/{org}",
                get(move |Path(org): Path<String>| async move {
                    if org == "acme" {
                        (membership.0, Json(membership.1))
                    } else {
                        (StatusCode::NOT_FOUND, Json(json!({"message": "Not Found"})))
                    }
                }),
            );
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let base = format!("http://{}", listener.local_addr().unwrap());
        tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        Endpoints {
            authorize_url: format!("{base}/login/oauth/authorize"),
            token_url: format!("{base}/login/oauth/access_token"),
            api_url: base,
        }
    }

    fn client(organization: Option<&'static str>) -> Client<'static> {
        Client { name: "github", client_id: "id", client_secret: "secret", organization }
    }

    async fn sign_in(
        endpoints: &Endpoints,
        organization: Option<&'static str>,
        code: &str,
    ) -> Result<ExternalIdentity, CompleteError> {
        let http = reqwest::Client::new();
        let redirect = "http://localhost:8000/api/auth/callback/github";
        complete(&http, endpoints, &client(organization), code, "verifier", redirect).await
    }

    #[tokio::test]
    async fn a_sign_in_exchanges_the_code_and_reads_identity_from_the_api() {
        let endpoints = github((StatusCode::OK, json!({"state": "active"}))).await;

        let identity = sign_in(&endpoints, None, "good-code").await.unwrap();

        assert_eq!(identity.subject, "583231");
        assert_eq!(identity.email, "octo@github.example");
        assert!(identity.email_verified);
        assert!(identity.forwarded_claims.get(ORGANIZATION_CLAIM).is_none());
    }

    #[tokio::test]
    async fn a_refused_code_is_an_exchange_failure_not_an_identity() {
        let endpoints = github((StatusCode::OK, json!({"state": "active"}))).await;

        let Err(refusal) = sign_in(&endpoints, None, "stale-code").await else {
            panic!("a refused code signed somebody in");
        };

        assert_eq!(refusal.refusal_query(), "?signin=exchange_failed");
        assert!(refusal.to_string().contains("incorrect or expired"), "{refusal}");
    }

    #[tokio::test]
    async fn an_active_member_is_admitted_and_the_organization_is_forwarded() {
        let endpoints = github((StatusCode::OK, json!({"state": "active"}))).await;

        let identity = sign_in(&endpoints, Some("acme"), "good-code").await.unwrap();

        assert_eq!(identity.forwarded_claims[ORGANIZATION_CLAIM], "acme");
    }

    #[tokio::test]
    async fn anyone_but_an_active_member_is_refused_as_not_admitted() {
        for membership in [
            (StatusCode::OK, json!({"state": "pending"})),
            (StatusCode::NOT_FOUND, json!({"message": "Not Found"})),
            (StatusCode::FORBIDDEN, json!({"message": "OAuth App access restrictions"})),
        ] {
            let endpoints = github(membership).await;

            let Err(refusal) = sign_in(&endpoints, Some("acme"), "good-code").await else {
                panic!("somebody who is not an active member was signed in");
            };

            assert!(matches!(refusal, CompleteError::Refused(_)), "{refusal}");
            assert_eq!(refusal.refusal_query(), "?signin=application_refused");
        }
    }

    #[tokio::test]
    async fn an_api_outage_while_checking_membership_is_a_retry_not_a_refusal() {
        let endpoints = github((StatusCode::BAD_GATEWAY, json!({}))).await;

        let Err(refusal) = sign_in(&endpoints, Some("acme"), "good-code").await else {
            panic!("a membership that could not be read signed somebody in");
        };

        assert!(matches!(refusal, CompleteError::Issuer(_)), "{refusal}");
    }
}
