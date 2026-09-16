//! The host-to-launcher placement handoff (ADR 0127 §6): three routes a project's host calls to
//! get a runtime for a run it has already admitted, to say the run is over, and to see what its
//! project is running.
//!
//! Authenticated the way a project's other launcher-facing route is
//! ([`crate::project_config`]): the bearer is the project-scope token the launcher minted into the
//! host's environment, and the project is taken from the credential, never from the path. A host
//! can only ever place for itself.
//!
//! **This is not the console's API and not a proxy.** The answer is a fact about where a process
//! is — the same kind of fact `list_instances` has always been — plus the generation that fences
//! it. It carries no database scope, no conversation capability and no secret of the host's; the
//! only credential minted in the whole flow is the runtime's bootstrap token, and that goes to the
//! provider, not to the caller.

use axum::body::Body;
use axum::extract::{Request, State};
use axum::http::{header, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::{get, post};
use axum::{middleware, Extension, Json, Router};
use serde::{Deserialize, Serialize};

use crate::scheduler::{PlacementRequest, Refusal};
use crate::server::AppState;

/// Where these routes live. Mounted ahead of the `/{agent}` proxy, like the
/// project configuration's, so a project named `ragbits` never shadows them.
pub const ROUTE_PREFIX: &str = "/ragbits/runtime";

/// The project a verified token speaks for.
#[derive(Clone, Debug)]
struct Caller {
    project: String,
}

/// `POST /ragbits/runtime/placements` — "I admitted this run; where does it go?"
#[derive(Debug, Clone, Deserialize)]
struct PlaceBody {
    /// The tenant the run belongs to; opaque to the launcher.
    #[serde(default)]
    tenant: String,
    /// The host-derived, domain-separated scope key. Required for the dedicated modes, ignored for
    /// a pool. Never a conversation id, a user id or an e-mail.
    #[serde(default)]
    scope_key: String,
    /// The conversation's persisted `assigned_revision`.
    revision: String,
    run_id: String,
}

/// `POST /ragbits/runtime/placements/release` — "that run is done."
#[derive(Debug, Clone, Deserialize)]
struct ReleaseBody {
    scope_id: String,
    run_id: String,
}

/// A refusal on the wire: the code the host branches on, and a sentence for its logs.
#[derive(Debug, Serialize)]
struct RefusalBody {
    error: Refusal,
}

pub fn router(state: AppState) -> Router<AppState> {
    let routes = Router::new()
        .route("/placements", post(place))
        .route("/placements/release", post(release))
        .route("/placements/failed", post(failed))
        .route("/scopes/{scope_id}", get(scope))
        .route("/scopes", get(scopes))
        .route_layer(middleware::from_fn_with_state(state, require_project));
    Router::new().nest(ROUTE_PREFIX, routes)
}

/// `Authorization: Bearer <project token>`, minted by this launcher. Fail-closed on anything else.
async fn require_project(
    State(state): State<AppState>,
    mut request: Request<Body>,
    next: middleware::Next,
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

async fn place(
    State(state): State<AppState>,
    Extension(caller): Extension<Caller>,
    Json(body): Json<PlaceBody>,
) -> Response {
    let Some(policy) = crate::scheduler::policy_for(&state, &caller.project).await else {
        return refused(Refusal::RevisionRetired {
            message: format!("project {:?} is not registered", caller.project),
        });
    };
    let request = PlacementRequest {
        project: caller.project.clone(),
        tenant: body.tenant,
        scope_key: body.scope_key,
        revision: body.revision,
        run_id: body.run_id,
    };
    match state.scheduler.place(&request, &policy).await {
        Ok(placement) => (StatusCode::OK, Json(placement)).into_response(),
        Err(refusal) => refused(refusal),
    }
}

async fn release(
    State(state): State<AppState>,
    Extension(caller): Extension<Caller>,
    Json(body): Json<ReleaseBody>,
) -> Response {
    state.scheduler.release(&caller.project, &body.scope_id, &body.run_id).await;
    StatusCode::NO_CONTENT.into_response()
}

/// `GET /ragbits/runtime/scopes/{scope_id}` — the provider's view of one scope, for a host waiting
/// on a runtime that has not registered yet. The launcher is the only caller a provider accepts,
/// so the contract's `inspect_runtime` poll reaches it through this route.
async fn scope(
    State(state): State<AppState>,
    Extension(caller): Extension<Caller>,
    axum::extract::Path(scope_id): axum::extract::Path<String>,
) -> Response {
    match state.scheduler.inspect(&caller.project, &scope_id).await {
        Ok(status) => Json(status).into_response(),
        Err(refusal) => refused(refusal),
    }
}

/// `POST /ragbits/runtime/placements/failed` — "the runtime you gave me is unusable." Releases the
/// run and marks the scope, so the next placement replaces it under a new generation.
async fn failed(
    State(state): State<AppState>,
    Extension(caller): Extension<Caller>,
    Json(body): Json<ReleaseBody>,
) -> Response {
    state.scheduler.report_failure(&caller.project, &body.scope_id, Some(&body.run_id)).await;
    StatusCode::NO_CONTENT.into_response()
}

async fn scopes(State(state): State<AppState>, Extension(caller): Extension<Caller>) -> Response {
    let Some(policy) = crate::scheduler::policy_for(&state, &caller.project).await else {
        return (StatusCode::NOT_FOUND, "no such project\n").into_response();
    };
    Json(state.scheduler.snapshot(&caller.project, &policy).await).into_response()
}

/// The status each refusal travels as. A capacity refusal is `429` because the caller may try
/// again later; an unready scope is `503` with a `Retry-After`-shaped meaning; a mode or a retired
/// revision is `409`, because retrying changes nothing until an operator acts.
fn refused(refusal: Refusal) -> Response {
    let status = match refusal {
        Refusal::Capacity { .. } => StatusCode::TOO_MANY_REQUESTS,
        Refusal::NotReady { .. } | Refusal::Unavailable { .. } => StatusCode::SERVICE_UNAVAILABLE,
        Refusal::UnsupportedMode { .. } | Refusal::RevisionRetired { .. } => StatusCode::CONFLICT,
        Refusal::Invalid { .. } => StatusCode::BAD_REQUEST,
    };
    (status, Json(RefusalBody { error: refusal })).into_response()
}
