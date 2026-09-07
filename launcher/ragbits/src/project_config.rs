//! What an instance reads back about itself: the configuration an operator set for its project.
//!
//! The launcher has no way to *push* anything into a running instance. Its only channels are the
//! environment at spawn, which is fixed for the life of the process, and a relay that reaches one
//! healthy instance rather than all of them — fine for amending a user directory, useless for a
//! setting every replica must agree on. So the instance pulls: it asks at boot and again on a
//! timer, replicas converge on their own, one that starts an hour later reads the same document,
//! and an operator can edit a project that is stopped.
//!
//! Today the answer is the annotation dimensions of ADR 0010. The route is named for the general
//! case because the shape is the general one — a project asking the launcher what it was configured
//! with — but nothing else rides it yet, and a second reader should be a second field rather than a
//! second credential.
//!
//! **This is not the console's API.** These routes sit outside `require_admin`, beside the
//! aggregate's and before the `/{agent}` proxy, and they authenticate a *project* rather than an
//! operator: the bearer is the project-scope token the launcher minted into the instance's
//! environment (`crate::identity`). An instance is not an administrator, and the console's edge
//! never sees these calls.

use axum::body::Body;
use axum::extract::{Request, State};
use axum::http::{header, HeaderValue, StatusCode};
use axum::middleware::{self, Next};
use axum::response::{IntoResponse, Response};
use axum::routing::get;
use axum::{Extension, Json, Router};

use crate::server::AppState;

/// Where these routes live; every path below is relative to it.
pub const ROUTE_PREFIX: &str = "/ragbits/project";

/// The project a verified token speaks for, handed to the handlers by the middleware. A project
/// never names itself in a path here: it can only ever read its own configuration, so taking the
/// name from anywhere but the credential would be an authorization decision made twice.
#[derive(Clone, Debug)]
struct Caller {
    project: String,
}

/// What a provider puts in an instance's environment so it can read its own configuration: the
/// launcher URL reachable *from the instance*, and a project-scoped token. The twin of
/// `crate::aggregate::AggregateHandoff`, and deliberately not folded into it — that one exists only
/// where an aggregate is configured, and this must exist everywhere.
#[derive(Clone)]
pub struct ProjectHandoff {
    url: String,
    identity: std::sync::Arc<crate::identity::LauncherIdentity>,
}

impl ProjectHandoff {
    pub fn new(url: String, identity: std::sync::Arc<crate::identity::LauncherIdentity>) -> Self {
        Self { url, identity }
    }

    /// The two variables, applied after every other env source like the rest of the launcher's
    /// facts about a deployment.
    pub fn env_for(&self, project: &str) -> [(&'static str, String); 2] {
        [
            (crate::brand::ENV_LAUNCHER_URL, self.url.clone()),
            (crate::brand::ENV_PROJECT_TOKEN, self.identity.mint_project(project)),
        ]
    }
}

pub fn router(state: AppState) -> Router<AppState> {
    let routes = Router::new()
        .route("/annotations", get(annotations))
        .route_layer(middleware::from_fn_with_state(state, require_project));
    Router::new().nest(ROUTE_PREFIX, routes)
}

/// `Authorization: Bearer <token>`, the token one this launcher minted for a project. Fail-closed
/// on anything else; the project it names travels to the handler as [`Caller`].
async fn require_project(
    State(state): State<AppState>,
    mut request: Request<Body>,
    next: Next,
) -> Response {
    let token = request
        .headers()
        .get(header::AUTHORIZATION)
        .and_then(|value| value.to_str().ok())
        .and_then(|value| value.strip_prefix("Bearer "))
        .map(str::trim);
    match token.and_then(|token| state.identity.verify_project(token)) {
        Some(project) => {
            request.extensions_mut().insert(Caller { project });
            next.run(request).await
        }
        None => (
            StatusCode::UNAUTHORIZED,
            "this route accepts only a project token minted by this launcher\n",
        )
            .into_response(),
    }
}

/// `GET /ragbits/project/annotations` — the calling project's annotation dimensions.
///
/// The document's revision is the `ETag`, so a poller that asks every half-minute sends one
/// conditional request and gets 304 with no body until an operator actually changes something.
/// A project with nothing configured reads the empty document rather than a 404: "nobody has
/// configured any dimensions" is an answer, and making the instance tell it apart from "this route
/// does not exist" would buy nothing.
async fn annotations(
    State(state): State<AppState>,
    Extension(caller): Extension<Caller>,
    request: Request<Body>,
) -> Response {
    let registry = state.registry.clone();
    let project = caller.project.clone();
    let document = match tokio::task::spawn_blocking(move || {
        crate::admin_annotations::get(&registry, &project)
    })
    .await
    {
        Ok(Ok(document)) => document,
        Ok(Err(err)) => {
            tracing::warn!(project = %caller.project, "reading annotation dimensions failed: {err:#}");
            return (StatusCode::SERVICE_UNAVAILABLE, "could not read the annotation dimensions\n")
                .into_response();
        }
        Err(err) => {
            tracing::warn!(project = %caller.project, "reading annotation dimensions failed: {err}");
            return (StatusCode::SERVICE_UNAVAILABLE, "could not read the annotation dimensions\n")
                .into_response();
        }
    };
    let etag = format!("\"{}\"", document.revision);
    if if_none_match_matches(&request, &etag) {
        return (StatusCode::NOT_MODIFIED, [(header::ETAG, etag)]).into_response();
    }
    (StatusCode::OK, [(header::ETAG, etag)], Json(document)).into_response()
}

/// Whether the request's `If-None-Match` names this version.
///
/// Deliberately small: a client sends back exactly the `ETag` it was given, so the comparison is
/// over a comma-separated list with optional `W/` prefixes and nothing else. `*` matches anything
/// that exists, which this always is.
fn if_none_match_matches(request: &Request<Body>, etag: &str) -> bool {
    let Some(header) =
        request.headers().get(header::IF_NONE_MATCH).and_then(|v: &HeaderValue| v.to_str().ok())
    else {
        return false;
    };
    header
        .split(',')
        .map(|candidate| candidate.trim().trim_start_matches("W/"))
        .any(|candidate| candidate == "*" || candidate == etag)
}

#[cfg(test)]
mod tests {
    use super::*;
    use axum::http::Request as HttpRequest;
    use tower::ServiceExt;

    fn request(uri: &str, token: Option<&str>, if_none_match: Option<&str>) -> HttpRequest<Body> {
        let mut builder = HttpRequest::builder().uri(uri);
        if let Some(token) = token {
            builder = builder.header(header::AUTHORIZATION, format!("Bearer {token}"));
        }
        if let Some(value) = if_none_match {
            builder = builder.header(header::IF_NONE_MATCH, value);
        }
        builder.body(Body::empty()).unwrap()
    }

    async fn body_of(response: Response) -> serde_json::Value {
        let bytes = axum::body::to_bytes(response.into_body(), usize::MAX).await.unwrap();
        serde_json::from_slice(&bytes).unwrap()
    }

    async fn call(state: &AppState, request: HttpRequest<Body>) -> Response {
        router(state.clone()).with_state(state.clone()).oneshot(request).await.unwrap()
    }

    #[tokio::test]
    async fn a_project_reads_its_own_dimensions_with_the_revision_as_the_etag() {
        let state = crate::admin_auth::test_state();
        let saved = crate::admin_annotations::put(
            &state.registry,
            "shop",
            0,
            &[serde_json::from_value(serde_json::json!({
                "name": "mood", "labels": ["happy", "upset"], "prompt": "pick one"
            }))
            .unwrap()],
            "operator",
            "now",
        )
        .unwrap();
        assert!(matches!(saved, crate::admin_annotations::PutOutcome::Saved(_)));
        let token = state.identity.mint_project("shop");

        let response =
            call(&state, request("/ragbits/project/annotations", Some(&token), None)).await;

        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(response.headers().get(header::ETAG).unwrap(), "\"1\"");
        assert_eq!(body_of(response).await["dimensions"][0]["name"], "mood");
    }

    /// The point of the ETag: a poller asking every half-minute costs a revision comparison, not a
    /// document, until an operator changes something.
    #[tokio::test]
    async fn an_unchanged_document_answers_not_modified() {
        let state = crate::admin_auth::test_state();
        let token = state.identity.mint_project("shop");

        let response =
            call(&state, request("/ragbits/project/annotations", Some(&token), Some("\"0\""))).await;

        assert_eq!(response.status(), StatusCode::NOT_MODIFIED);
        let bytes = axum::body::to_bytes(response.into_body(), usize::MAX).await.unwrap();
        assert!(bytes.is_empty());
    }

    #[tokio::test]
    async fn a_project_with_nothing_configured_reads_the_empty_document() {
        let state = crate::admin_auth::test_state();
        let token = state.identity.mint_project("unconfigured");

        let response =
            call(&state, request("/ragbits/project/annotations", Some(&token), None)).await;

        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(body_of(response).await["dimensions"], serde_json::json!([]));
    }

    /// One project's token reads one project's document. The name comes from the credential, so
    /// there is no path to point somewhere else.
    #[tokio::test]
    async fn a_token_reads_only_the_project_it_names() {
        let state = crate::admin_auth::test_state();
        for project in ["shop", "desk"] {
            crate::admin_annotations::put(
                &state.registry,
                project,
                0,
                &[serde_json::from_value(serde_json::json!({
                    "name": project, "labels": ["a", "b"], "prompt": "pick one"
                }))
                .unwrap()],
                "operator",
                "now",
            )
            .unwrap();
        }

        let response = call(
            &state,
            request("/ragbits/project/annotations", Some(&state.identity.mint_project("desk")), None),
        )
        .await;

        assert_eq!(body_of(response).await["dimensions"][0]["name"], "desk");
    }

    #[tokio::test]
    async fn nothing_but_a_project_token_opens_the_route() {
        let state = crate::admin_auth::test_state();
        // An aggregate token is the closest thing to a valid one: same audience, same signature,
        // same lifetime — and a different scope, which is the whole point of checking it.
        let aggregate = state.identity.mint_aggregate("shop");

        for token in [None, Some("nonsense"), Some(aggregate.as_str())] {
            let response = call(&state, request("/ragbits/project/annotations", token, None)).await;
            assert_eq!(response.status(), StatusCode::UNAUTHORIZED, "{token:?}");
        }
    }
}
