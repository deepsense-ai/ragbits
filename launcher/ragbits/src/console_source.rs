//! The console's reads, answered by the project's host
//! ([ADR 0127](docs/adr/0127-the-host-owns-persistence-and-a-conversation-session-scopes-the-runtime.md)).
//!
//! The console's analytics, conversation index, transcript, linked blobs, reports and per-user
//! usage were once folds over a replica the launcher kept of every instance's turns. There is no
//! replica any more: the record store is the host's, it is the only authority, and the launcher
//! *asks* for those answers over `crate::host_reads`. The host arm of each console read lives here
//! so the handlers in `crate::admin` keep one shape.
//!
//! **No silent fallback.** A read the host cannot answer is reported as unavailable — it never
//! reaches for a launcher-side copy, and never relays to the project's own `/api/analytics/*`
//! routes, which would answer from a second reader with its own rules. An operator must be able to
//! tell "this project has no conversations" from "this project's record could not be read", so
//! every failure below carries a status and a sentence, and none of them is an empty page.

use std::time::Duration;

use axum::http::StatusCode;
use axum::response::{IntoResponse, Response};
use axum::Json;
use serde_json::{json, Value};

use crate::host_reads::{Blob, HostReadError, HostReads};
use crate::server::AppState;
use ragbits_analytics_core::{DEFAULT_LIMIT, MAX_LIMIT};

/// A host scan reads every row of the project's store under the host's own deadline
/// (`rb2.host.console_reads.DEADLINE_SECONDS`). The launcher outwaits it, or it would turn a
/// scan that finished into a gateway error.
const SCAN_TIMEOUT: Duration = Duration::from_secs(15);

/// A keyed read — one transcript, one page of the index, one table page, one blob. Bounded work,
/// but a blob is bytes over a network the provider chose, so it is not the tight budget a health
/// probe uses.
const READ_TIMEOUT: Duration = Duration::from_secs(30);

/// The `limit` an analytics call asked for, as the console spells it in its query string.
///
/// Parsed on this side as well as on the host's so an operator's own mistake is a `422` from the
/// launcher rather than a round trip that fails somewhere else. The bounds are the shared
/// calculation's (ADR 0077), which is what the host applies.
pub fn parse_limit(query: Option<&str>) -> anyhow::Result<usize> {
    let Some(query) = query else { return Ok(DEFAULT_LIMIT) };
    for pair in query.split('&') {
        if let Some(raw) = pair.strip_prefix("limit=") {
            let limit: usize =
                raw.parse().map_err(|_| anyhow::anyhow!("limit must be an integer"))?;
            if !(1..=MAX_LIMIT).contains(&limit) {
                return Err(anyhow::anyhow!("limit must be between 1 and {MAX_LIMIT}"));
            }
            return Ok(limit);
        }
    }
    Ok(DEFAULT_LIMIT)
}

/// One project's host, dialled for a console read: a reachable instance and the budget to ask it.
///
/// Held as a value rather than a borrowed client because an instance's address changes under the
/// launcher whenever a provider moves one; the address is resolved per request, as every relayed
/// admin call resolves it.
pub struct HostConsole {
    instance: crate::routing::Instance,
    timeout: Duration,
}

/// A relay failure, boxed: `Response` is wide enough that returning it by value makes every
/// success carry the error's size too (`clippy::result_large_err`).
fn refuse(status: StatusCode, message: String) -> Box<Response> {
    Box::new((status, message).into_response())
}

impl HostConsole {
    /// Reach the project's host, or say why not.
    ///
    /// A project the launcher does not have registered is a `404` exactly as it is for a relayed
    /// call: under the host authority the record lives behind the project's own host, so an
    /// unregistered project is not a project this launcher can read at all. A registered project
    /// whose host is down is a `503` — the record exists and is temporarily unreadable, which is
    /// a different thing from a project with nothing in it.
    pub async fn open(
        state: &AppState,
        project: &str,
        timeout: Duration,
    ) -> Result<Self, Box<Response>> {
        let Some(record) = state.config.read().await.projects.get(project).cloned() else {
            return Err(refuse(StatusCode::NOT_FOUND, "unknown project\n".into()));
        };
        match state.provider.healthy_upstream(project, &record).await {
            Some(instance) => Ok(Self { instance, timeout }),
            None => Err(refuse(
                StatusCode::SERVICE_UNAVAILABLE,
                format!(
                    "{project}: the project's host is not answering, and under [storage] \
                     authority = \"host\" its record is readable only through it\n"
                ),
            )),
        }
    }

    /// One project's host at a known address — the seam the module's own tests dial a stub
    /// through, so every arm below is exercised without a provider to supervise it.
    #[cfg(test)]
    pub fn at(instance: crate::routing::Instance, timeout: Duration) -> Self {
        Self { instance, timeout }
    }

    fn reads<'a>(&'a self, state: &'a AppState) -> HostReads<'a> {
        HostReads::new(
            &state.client,
            state.identity.as_ref(),
            &self.instance.upstream,
            &self.instance.id,
            self.timeout,
        )
    }

    /// The answer's body, stamped with the instance that gave it — the same header a relayed
    /// admin call carries, so an operator reading a revisioned project knows which host answered.
    fn answer(&self, body: Value) -> Response {
        (StatusCode::OK, [(crate::brand::INSTANCE_HEADER, self.instance.id.as_str())], Json(body))
            .into_response()
    }

    /// A failed read as a response. Never an empty page: each arm names what the operator is
    /// looking at and what went wrong with it.
    ///
    /// `NotFound` lands here only from a route where the host has no record-level 404 to give —
    /// the analytics grains, the index, the reports listing — so on those routes it means the
    /// route itself is absent, which is an image that predates the surface.
    fn failure(&self, project: &str, what: &str, err: HostReadError) -> Response {
        let (status, message) = match err {
            HostReadError::Unreachable(why) => (
                StatusCode::SERVICE_UNAVAILABLE,
                format!("{project}: the host did not answer {what} ({why})\n"),
            ),
            HostReadError::Unauthorized => (
                StatusCode::SERVICE_UNAVAILABLE,
                format!(
                    "{project}: the host refused this launcher's token for {what}; the launcher \
                     and the project image disagree about the launcher's key\n"
                ),
            ),
            HostReadError::Unsupported | HostReadError::NotFound => (
                StatusCode::SERVICE_UNAVAILABLE,
                format!(
                    "{project}: this project's image does not serve the host console read \
                     surface, so {what} cannot be read from it\n"
                ),
            ),
            // The host validated the request and refused it: an invalid page or cursor is the
            // operator's own parameter and must reach them as such, not as an outage.
            HostReadError::Refused { status: 422, detail } => {
                (StatusCode::UNPROCESSABLE_ENTITY, format!("{detail}\n"))
            }
            HostReadError::Refused { status, detail } => (
                StatusCode::SERVICE_UNAVAILABLE,
                format!("{project}: the host could not serve {what} ({status}): {detail}\n"),
            ),
            HostReadError::Malformed(why) => (
                StatusCode::SERVICE_UNAVAILABLE,
                format!("{project}: the host's answer for {what} was not readable ({why})\n"),
            ),
        };
        if status == StatusCode::SERVICE_UNAVAILABLE {
            tracing::warn!(project, "host console read unavailable: {}", message.trim_end());
        }
        (status, message).into_response()
    }

    /// Tell a record that is not there from a route that is not there.
    ///
    /// `GET /api/host/conversations/<tenant>/<id>` answers `404` for a conversation the record has
    /// never seen — and an image that does not mount the surface answers `404` for the same URL.
    /// Rendering the second as the first would tell an operator their conversation does not exist
    /// because their deployment is old, so the ambiguous case (and only that case) costs one probe
    /// of `/api/host/capabilities`.
    async fn missing(&self, state: &AppState, project: &str, what: &str) -> Response {
        match self.reads(state).capabilities().await {
            Ok(_) => (StatusCode::NOT_FOUND, format!("no such {what}\n")).into_response(),
            Err(HostReadError::NotFound | HostReadError::Unsupported) => {
                self.failure(project, what, HostReadError::Unsupported)
            }
            Err(err) => self.failure(project, what, err),
        }
    }
}

/// The host arm of each console read, once the project's host has been reached.
///
/// Split from the `open` + call pair below so the two halves are separately answerable: "the host
/// is not there" is a deployment state, and everything here is what the host said.
impl HostConsole {
    async fn analytics_facts(&self, state: &AppState, project: &str, limit: usize) -> Response {
        match self.reads(state).analytics_facts(limit, None).await {
            Ok(payload) => self.answer(payload),
            Err(err) => self.failure(project, "the analytics facts", err),
        }
    }

    async fn analytics_pulse(&self, state: &AppState, project: &str) -> Response {
        match self.reads(state).analytics_pulse(None).await {
            Ok(payload) => self.answer(payload),
            Err(err) => self.failure(project, "the analytics pulse", err),
        }
    }

    async fn analytics_users(&self, state: &AppState, project: &str) -> Usage {
        match self.reads(state).analytics_users(None).await {
            Ok(payload) => Usage { payload: Some(payload), reason: None },
            Err(err) => {
                tracing::warn!(project, "per-user usage from the host failed: {err}");
                Usage::unavailable(err.to_string())
            }
        }
    }

    async fn browse_table(
        &self,
        state: &AppState,
        project: &str,
        table: &str,
        after: Option<&[Value]>,
        limit: usize,
    ) -> Response {
        match self.reads(state).browse_table(table, after, limit).await {
            Ok(page) => self.answer(json!({
                "source": "host",
                "table": page.table,
                "rows": page.rows,
                "next": page.next,
            })),
            // The host knows a closed list of browsable tables; one it does not know is a `404`
            // from the route, and so is an image with no route at all.
            Err(HostReadError::NotFound) => self.missing(state, project, "history table").await,
            Err(err) => self.failure(project, "the history table", err),
        }
    }

    async fn conversations(
        &self,
        state: &AppState,
        project: &str,
        query: &crate::conversation::ListQuery,
    ) -> Response {
        match self.reads(state).conversations(query).await {
            Ok(payload) => self.answer(payload),
            Err(err) => self.failure(project, "the conversation index", err),
        }
    }

    async fn conversation(
        &self,
        state: &AppState,
        project: &str,
        tenant: &str,
        conversation_id: &str,
        owners: bool,
    ) -> Response {
        match self.reads(state).conversation(tenant, conversation_id, owners).await {
            Ok(payload) => self.answer(crate::host_reads::stamp_project(project, payload)),
            Err(HostReadError::NotFound) => self.missing(state, project, "conversation").await,
            Err(err) => self.failure(project, "the transcript", err),
        }
    }

    async fn conversation_blob(
        &self,
        state: &AppState,
        project: &str,
        tenant: &str,
        conversation_id: &str,
        digest: &str,
    ) -> Response {
        match self.reads(state).conversation_blob(tenant, conversation_id, digest).await {
            Ok(Blob { data, media_type }) => (
                StatusCode::OK,
                [
                    (axum::http::header::CONTENT_TYPE, media_type),
                    (axum::http::header::CACHE_CONTROL, "private, immutable".to_string()),
                    // The media type is client-supplied, so the operator console's own origin
                    // must never be persuaded to sniff an upload into something executable.
                    (axum::http::header::X_CONTENT_TYPE_OPTIONS, "nosniff".to_string()),
                ],
                data,
            )
                .into_response(),
            // A blob this conversation never linked and a blob whose bytes are gone answer alike:
            // the reader learns nothing about a digest they were not shown.
            Err(HostReadError::NotFound) => {
                (StatusCode::NOT_FOUND, "no such blob for this conversation\n").into_response()
            }
            Err(err) => self.failure(project, "the blob", err),
        }
    }

    /// One project's slice of the merged reports listing, or the sentence that goes in its place.
    async fn reports_page(
        &self,
        state: &AppState,
        project: &str,
        query: &crate::reports::ReportQuery,
    ) -> Result<Value, String> {
        self.reads(state).reports(query).await.map_err(|err| {
            tracing::warn!(project, "reading a project's reports from its host failed: {err}");
            err.to_string()
        })
    }
}

// --- analytics --------------------------------------------------------------------------------

/// The project's analytics grains, from its host.
pub async fn analytics_facts(state: &AppState, project: &str, limit: usize) -> Response {
    match HostConsole::open(state, project, SCAN_TIMEOUT).await {
        Ok(host) => host.analytics_facts(state, project, limit).await,
        Err(response) => *response,
    }
}

/// The rollup behind the console's project card, from its host.
pub async fn analytics_pulse(state: &AppState, project: &str) -> Response {
    match HostConsole::open(state, project, SCAN_TIMEOUT).await {
        Ok(host) => host.analytics_pulse(state, project).await,
        Err(response) => *response,
    }
}

/// Why the Access tab's usage column is not showing, when it is not.
///
/// The directory is what makes that tab actionable, so a usage read that failed degrades the
/// column rather than failing the listing — but it says so in one sentence, because an operator
/// looking at a column of blanks would otherwise read them as "nobody has spent anything".
pub struct Usage {
    pub payload: Option<Value>,
    pub reason: Option<String>,
}

impl Usage {
    pub fn unavailable(reason: impl Into<String>) -> Self {
        Self { payload: None, reason: Some(reason.into()) }
    }
}

/// Per-user usage for the Access tab, from the project's host.
pub async fn analytics_users(state: &AppState, project: &str) -> Usage {
    match HostConsole::open(state, project, SCAN_TIMEOUT).await {
        Ok(host) => host.analytics_users(state, project).await,
        Err(_) => Usage::unavailable(
            "the project's host is not answering, and under host storage authority its usage is \
             readable only through it",
        ),
    }
}

// --- the operator's history-table browser -------------------------------------------------------

/// One page of a history table, from the project's host.
pub async fn browse_table(
    state: &AppState,
    project: &str,
    table: &str,
    after: Option<&[Value]>,
    limit: usize,
) -> Response {
    match HostConsole::open(state, project, READ_TIMEOUT).await {
        Ok(host) => host.browse_table(state, project, table, after, limit).await,
        Err(response) => *response,
    }
}

// --- conversations ------------------------------------------------------------------------------

/// One project's conversation index, from its host.
pub async fn conversations(
    state: &AppState,
    project: &str,
    query: &crate::conversation::ListQuery,
) -> Response {
    match HostConsole::open(state, project, SCAN_TIMEOUT).await {
        Ok(host) => host.conversations(state, project, query).await,
        Err(response) => *response,
    }
}

/// One conversation's transcript, from its host, stamped with what the host cannot know.
pub async fn conversation(
    state: &AppState,
    project: &str,
    tenant: &str,
    conversation_id: &str,
    owners: bool,
) -> Response {
    match HostConsole::open(state, project, READ_TIMEOUT).await {
        Ok(host) => host.conversation(state, project, tenant, conversation_id, owners).await,
        Err(response) => *response,
    }
}

/// The bytes of a blob this conversation links, from its host.
///
/// The link rule is the host's and stays there: a digest merely quoted in transcript text is not a
/// link, and the host answers `404` for it exactly as it does for a digest it has never held, so a
/// reader learns nothing about a blob they were not shown.
pub async fn conversation_blob(
    state: &AppState,
    project: &str,
    tenant: &str,
    conversation_id: &str,
    digest: &str,
) -> Response {
    match HostConsole::open(state, project, READ_TIMEOUT).await {
        Ok(host) => host.conversation_blob(state, project, tenant, conversation_id, digest).await,
        Err(response) => *response,
    }
}

// --- reports --------------------------------------------------------------------------------

/// Every project the console may read, as the Conversations and Reports tabs enumerate them.
///
/// The launcher-side replica this replaced answered with the set of projects the *record* held
/// something for, which kept a deleted registration's conversations reachable. A host holds its own
/// record behind its own process, so the launcher can only name the projects it still has
/// registered: an unregistered project is not merely unlisted here, it is unreachable, which is the
/// retention question ADR 0127 leaves to the deployment rather than to this route.
pub fn projects(registered: Vec<String>) -> Response {
    let rows: Vec<Value> =
        registered.into_iter().map(|name| json!({"name": name, "registered": true})).collect();
    Json(json!({"projects": rows, "source": "host"})).into_response()
}

/// What users reported, merged across the projects the operator may read.
///
/// The merge stays here for the reason it always did: an operator reads every project at once, so
/// a page of one project's reports is not a page of the listing. Each host answers for itself,
/// filtered over its own whole record and with its own `total`; the launcher sorts the union,
/// cuts the page, and sums the totals.
///
/// **Where this is bounded.** The launcher asks each host for at most one
/// maximum page, so a listing whose filter matches more than `reports::PAGE_MAX` rows in a single
/// project is merged from that project's newest ones only. The listing says so in a notice rather
/// than paging silently past the seam, and `total` stays the true filtered count.
pub async fn reports(
    state: &AppState,
    projects: &[String],
    query: &crate::reports::ReportQuery,
) -> Response {
    // One whole page per project, unfiltered by offset: the offset applies to the merged listing,
    // and applying it per project would skip a different set of rows in each.
    let per_project = crate::reports::ReportQuery {
        kinds: query.kinds.clone(),
        from: query.from.clone(),
        to: query.to.clone(),
        from_hour: query.from_hour.clone(),
        to_hour: query.to_hour.clone(),
        tz_offset_minutes: query.tz_offset_minutes,
        offset: 0,
        limit: crate::reports::PAGE_MAX,
    };

    // Sequentially: these are scans, and asking every host of a
    // deployment at once would let one console tab open a connection to each of them.
    let mut answers: Vec<(String, Result<Value, String>)> = Vec::new();
    for project in projects {
        let answer = match HostConsole::open(state, project, SCAN_TIMEOUT).await {
            Ok(host) => host.reports_page(state, project, &per_project).await,
            Err(_) => Err("the project's host is not answering".to_string()),
        };
        answers.push((project.clone(), answer));
    }
    // The launcher's own record over the projects' copies, in one read for the whole page (ADR
    // 0146). A registry that cannot be read is not a reason to refuse the listing: the reports are
    // the answer, and every row simply reads at the status its project stored.
    let triage = crate::admin_report_triage::all(&state.registry).unwrap_or_else(|err| {
        tracing::error!("reading the triage record failed: {err:#}");
        Default::default()
    });
    Json(merge_reports(answers, &triage, query)).into_response()
}

/// Fold each host's answer into the one listing the Reports tab reads.
///
/// Newest first across every project, `total` the sum of the filtered counts each host reported,
/// and a notice for every project that could not answer or has no reporting extension — the same
/// three-way distinction the console renders, because "nobody filed
/// anything", "nothing here can receive a report" and "this project could not be read" are three
/// different answers to the operator's question.
fn merge_reports(
    answers: Vec<(String, Result<Value, String>)>,
    triage: &crate::admin_report_triage::TriageIndex,
    query: &crate::reports::ReportQuery,
) -> Value {
    let mut rows: Vec<Value> = Vec::new();
    let mut notices: Vec<String> = Vec::new();
    let mut installed = false;
    let mut total = 0usize;

    for (project, answer) in answers {
        let payload = match answer {
            Ok(payload) => payload,
            Err(why) => {
                notices.push(format!("{project}: {why}"));
                continue;
            }
        };
        if payload.get("installed").and_then(Value::as_bool) == Some(true) {
            installed = true;
        } else {
            notices.push(format!("{project}: no reporting extension installed"));
        }
        let counted = payload.get("total").and_then(Value::as_u64).unwrap_or_default() as usize;
        total += counted;
        let listed = payload.get("reports").and_then(Value::as_array).cloned().unwrap_or_default();
        if counted > listed.len() {
            notices.push(format!(
                "{project}: merged from the newest {} of {counted} matching reports",
                listed.len()
            ));
        }
        for mut row in listed {
            // The project each row came from: the table shows it, an id is only unique within
            // one, and a host does not know what this launcher calls it. Triage joins here for the
            // same reason — its key is (project, tenant, report), and this is the one place all
            // three are in hand.
            if let Some(object) = row.as_object_mut() {
                object.insert("project".to_string(), json!(project));
                decorate_with_triage(object, &project, triage);
            }
            rows.push(row);
        }
    }

    rows.sort_by(|left, right| filed_at(right).cmp(filed_at(left)));
    let limit = if query.limit == 0 {
        crate::reports::DEFAULT_LIMIT
    } else {
        query.limit.clamp(1, crate::reports::PAGE_MAX)
    };
    let page: Vec<Value> = rows.into_iter().skip(query.offset).take(limit).collect();
    json!({
        "reports": page,
        // The size of the filtered set across every project asked, not of the page.
        "total": total,
        "offset": query.offset,
        "limit": limit,
        "notices": notices,
        "installed": installed,
        "source": "host",
    })
}

/// Put the launcher's own record over the project's copy of one row.
///
/// Only a filed report: a rating has no lifecycle to carry (ADR 0016). A report the project stored
/// without a status still reads `new`, because the column is the extension's and a blank one would
/// put the row outside the lifecycle the console filters by rather than at the start of it.
fn decorate_with_triage(
    row: &mut serde_json::Map<String, Value>,
    project: &str,
    triage: &crate::admin_report_triage::TriageIndex,
) {
    if row.get("source").and_then(Value::as_str) != Some("report") {
        return;
    }
    if row.get("status").and_then(Value::as_str).unwrap_or("").is_empty() {
        row.insert("status".to_string(), json!(crate::admin_report_triage::NEW));
    }
    // Owned before the insert below: a borrow of the map cannot outlive a write to it.
    let tenant = row.get("tenant_id").and_then(Value::as_str).unwrap_or("").to_string();
    let id = row.get("id").and_then(Value::as_str).unwrap_or("").to_string();
    let named = crate::admin_report_triage::ReportRef { project, tenant: &tenant, id: &id };
    if let Some(moved) = triage.get(&named.key()) {
        row.insert("status".to_string(), json!(moved.status));
        if let Ok(value) = serde_json::to_value(moved) {
            row.insert("triage".to_string(), value);
        }
    }
}

fn filed_at(row: &Value) -> &str {
    row.get("created_at").and_then(Value::as_str).unwrap_or("")
}

#[cfg(test)]
mod tests {
    use std::sync::{Arc, Mutex};

    use axum::extract::{Request, State as AxumState};
    use axum::http::HeaderMap;

    use super::*;

    const PROJECT: &str = "shop";
    const TENANT: &str = "acme.example";

    /// What the stub host was asked, and with which credential. The console's *authorization* is
    /// "which scope did this read mint", and a test that only checked the path would pass for a
    /// call that opened every surface with one token.
    #[derive(Clone, Debug)]
    struct Seen {
        path: String,
        query: String,
        scope: String,
        audience: String,
    }

    #[derive(Clone)]
    struct Stub {
        seen: Arc<Mutex<Vec<Seen>>>,
        answer: Arc<dyn Fn(&str) -> Response + Send + Sync>,
    }

    /// A host that answers `/api/host/*` however the test says, on a loopback port.
    ///
    /// The console arms are dialled through [`HostConsole::at`] rather than through
    /// [`HostConsole::open`], because `open` is the *provider's* question — which instance of this
    /// project is answering — and the execution provider is not what these tests are about. What
    /// `open` itself decides is covered separately below.
    async fn stub_host(
        answer: impl Fn(&str) -> Response + Send + Sync + 'static,
    ) -> (HostConsole, Arc<Mutex<Vec<Seen>>>) {
        let seen = Arc::new(Mutex::new(Vec::new()));
        let stub = Stub { seen: seen.clone(), answer: Arc::new(answer) };
        let app = axum::Router::new().fallback(serve).with_state(stub);
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
        let instance = crate::routing::Instance {
            id: PROJECT.to_string(),
            revision: crate::routing::IMPLICIT_REVISION.to_string(),
            replica: 0,
            upstream: crate::upstream::Upstream::Tcp(port),
        };
        (HostConsole::at(instance, Duration::from_secs(5)), seen)
    }

    async fn serve(AxumState(stub): AxumState<Stub>, request: Request) -> Response {
        let (scope, audience) = claims(request.headers());
        let path = request.uri().path().to_string();
        stub.seen.lock().unwrap().push(Seen {
            path: path.clone(),
            query: request.uri().query().unwrap_or_default().to_string(),
            scope,
            audience,
        });
        (stub.answer)(&path)
    }

    /// The scope and audience of the launcher's token, read without verifying it: whether the
    /// signature holds is the host's question (and T12's tests), while this one is which
    /// credential the console asked with.
    fn claims(headers: &HeaderMap) -> (String, String) {
        let token = headers
            .get(crate::brand::LAUNCHER_TOKEN_HEADER)
            .and_then(|value| value.to_str().ok())
            .unwrap_or_default();
        let Some(payload) = token.split('.').nth(1) else {
            return (String::new(), String::new());
        };
        let bytes =
            base64::Engine::decode(&base64::engine::general_purpose::URL_SAFE_NO_PAD, payload)
                .unwrap_or_default();
        let claims: Value = serde_json::from_slice(&bytes).unwrap_or(Value::Null);
        (
            claims["scope"].as_str().unwrap_or_default().to_string(),
            claims["aud"].as_str().unwrap_or_default().to_string(),
        )
    }

    fn ok(body: Value) -> Response {
        (StatusCode::OK, Json(body)).into_response()
    }

    fn refused(status: u16, detail: &str) -> Response {
        (StatusCode::from_u16(status).unwrap(), Json(json!({"detail": detail}))).into_response()
    }

    async fn body_of(response: Response) -> Value {
        let bytes = axum::body::to_bytes(response.into_body(), usize::MAX).await.unwrap();
        serde_json::from_slice(&bytes).unwrap()
    }

    async fn text_of(response: Response) -> String {
        let bytes = axum::body::to_bytes(response.into_body(), usize::MAX).await.unwrap();
        String::from_utf8_lossy(&bytes).to_string()
    }

    fn state() -> AppState {
        crate::admin_auth::test_state()
    }

    // --- authorization ------------------------------------------------------------------------

    #[tokio::test]
    async fn every_console_read_asks_with_the_scope_of_its_own_surface() {
        let (host, seen) = stub_host(|path| {
            if path.ends_with("/blobs/deadbeef") {
                return (StatusCode::OK, [("content-type", "image/png")], vec![1u8, 2, 3])
                    .into_response();
            }
            ok(json!({"rows": [], "next": null, "reports": [], "conversations": []}))
        })
        .await;
        let state = state();

        host.analytics_facts(&state, PROJECT, 10).await;
        host.analytics_pulse(&state, PROJECT).await;
        host.analytics_users(&state, PROJECT).await;
        host.browse_table(&state, PROJECT, "turns", None, 100).await;
        host.conversations(&state, PROJECT, &crate::conversation::ListQuery::default()).await;
        host.conversation(&state, PROJECT, TENANT, "c1", false).await;
        host.conversation_blob(&state, PROJECT, TENANT, "c1", "deadbeef").await;
        host.reports_page(&state, PROJECT, &crate::reports::ReportQuery::default()).await.unwrap();

        let seen = seen.lock().unwrap().clone();
        let scopes: Vec<(&str, &str)> =
            seen.iter().map(|call| (call.path.as_str(), call.scope.as_str())).collect();
        assert_eq!(
            scopes,
            [
                ("/api/host/analytics/facts", "host-analytics"),
                ("/api/host/analytics/pulse", "host-analytics"),
                ("/api/host/analytics/users", "host-analytics"),
                ("/api/host/inspect/tables/turns", "host-inspect"),
                ("/api/host/conversations", "host-conversations"),
                ("/api/host/conversations/acme.example/c1", "host-conversations"),
                ("/api/host/conversations/acme.example/c1/blobs/deadbeef", "host-conversations"),
                ("/api/host/reports", "host-reports"),
            ]
        );
        // A token for the counts is not a credential for a sibling instance either: every one of
        // them names this instance as its audience.
        assert!(seen.iter().all(|call| call.audience == PROJECT), "{seen:?}");
    }

    // --- pagination -----------------------------------------------------------------------------

    #[tokio::test]
    async fn the_index_asks_the_host_for_the_page_the_operator_is_on() {
        let (host, seen) = stub_host(|_| ok(json!({"conversations": [], "total": 0}))).await;
        let query = crate::conversation::ListQuery {
            search: "alice".into(),
            from: "2026-04-01".into(),
            offset: 100,
            limit: 25,
            ..Default::default()
        };

        host.conversations(&state(), PROJECT, &query).await;

        let query = seen.lock().unwrap()[0].query.clone();
        assert!(query.contains("search=alice"), "{query}");
        assert!(query.contains("from_day=2026-04-01"), "{query}");
        assert!(query.contains("offset=100"), "{query}");
        assert!(query.contains("limit=25"), "{query}");
        // The window's empty ends are absent rather than empty: "unbounded" is the absence of a
        // bound, and an empty `to_day` would be a day the host has to interpret.
        assert!(!query.contains("to_day="), "{query}");
    }

    #[tokio::test]
    async fn a_table_page_carries_the_cursor_back_and_says_where_it_came_from() {
        let (host, seen) = stub_host(|_| {
            ok(json!({
                "source": "host",
                "table": "turns",
                "rows": [{"key": ["acme.example", "c1", 0], "value": {"model": "gpt"}}],
                "next": ["acme.example", "c1", 0],
            }))
        })
        .await;

        let after = [json!("acme.example"), json!("c0"), json!(3)];
        let response = host.browse_table(&state(), PROJECT, "turns", Some(&after), 50).await;

        assert_eq!(response.status(), StatusCode::OK);
        let body = body_of(response).await;
        assert_eq!(body["source"], json!("host"));
        assert_eq!(body["next"], json!(["acme.example", "c1", 0]));
        let query = seen.lock().unwrap()[0].query.clone();
        assert!(query.contains("limit=50"), "{query}");
        assert!(query.contains("after="), "{query}");
    }

    // --- what the launcher stamps on the host's answer ------------------------------------------

    #[tokio::test]
    async fn a_transcript_is_stamped_with_what_the_host_cannot_know() {
        let (host, _) =
            stub_host(|_| ok(json!({"tenant_id": TENANT, "conversation_id": "c1", "turns": []})))
                .await;

        let body = body_of(host.conversation(&state(), PROJECT, TENANT, "c1", false).await).await;

        assert_eq!(body["agent"], json!(PROJECT));
        assert_eq!(
            body["asset_base"],
            json!(crate::conversation::asset_base(PROJECT, TENANT, "c1"))
        );
    }

    #[tokio::test]
    async fn a_blob_keeps_its_media_type_and_is_never_sniffed_into_something_else() {
        let (host, seen) = stub_host(|_| {
            (StatusCode::OK, [("content-type", "image/png")], vec![137u8, 80, 78, 71])
                .into_response()
        })
        .await;

        let response =
            host.conversation_blob(&state(), PROJECT, TENANT, "c1", "a".repeat(64).as_str()).await;

        assert_eq!(response.status(), StatusCode::OK);
        assert_eq!(response.headers()["content-type"], "image/png");
        assert_eq!(response.headers()["x-content-type-options"], "nosniff");
        assert_eq!(seen.lock().unwrap().len(), 1);
    }

    #[tokio::test]
    async fn a_blob_this_conversation_does_not_link_is_a_plain_404() {
        // The link rule is the host's: a digest that is merely mentioned and a digest that was
        // never held answer alike, and the launcher asks nothing further about either.
        let (host, seen) = stub_host(|_| refused(404, "unknown blob")).await;

        let response =
            host.conversation_blob(&state(), PROJECT, TENANT, "c1", "b".repeat(64).as_str()).await;

        assert_eq!(response.status(), StatusCode::NOT_FOUND);
        assert_eq!(seen.lock().unwrap().len(), 1, "a missing blob is not worth a second question");
    }

    // --- unavailable is never empty ---------------------------------------------------------------

    #[tokio::test]
    async fn a_conversation_the_record_never_held_is_missing_and_says_only_that() {
        let (host, _) = stub_host(|path| {
            if path.ends_with("/capabilities") {
                ok(json!({"contract": 1, "operations": []}))
            } else {
                refused(404, "unknown conversation")
            }
        })
        .await;

        let response = host.conversation(&state(), PROJECT, TENANT, "gone", false).await;

        assert_eq!(response.status(), StatusCode::NOT_FOUND);
        assert_eq!(text_of(response).await, "no such conversation\n");
    }

    #[tokio::test]
    async fn an_image_without_the_surface_is_unavailable_rather_than_empty() {
        // An image that predates the surface 404s the transcript route *and* the probe. Rendering
        // that as "no such conversation" would tell an operator their data is gone because their
        // deployment is old.
        let (host, _) = stub_host(|_| refused(404, "Not Found")).await;

        let response = host.conversation(&state(), PROJECT, TENANT, "c1", false).await;

        assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
        assert!(text_of(response).await.contains("does not serve the host console read surface"));
    }

    #[tokio::test]
    async fn a_record_the_host_cannot_decode_is_unavailable_not_an_empty_project() {
        let (host, _) = stub_host(|_| refused(503, "the record store could not be decoded")).await;
        let state = state();

        for response in [
            host.conversations(&state, PROJECT, &crate::conversation::ListQuery::default()).await,
            host.analytics_facts(&state, PROJECT, 10).await,
            host.analytics_pulse(&state, PROJECT).await,
        ] {
            assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
            let text = text_of(response).await;
            assert!(text.contains("could not be decoded"), "{text}");
        }
    }

    #[tokio::test]
    async fn a_refused_token_reaches_the_operator_as_a_deployment_fault() {
        let (host, _) = stub_host(|_| refused(401, "no")).await;

        let response = host.analytics_facts(&state(), PROJECT, 10).await;

        assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
        assert!(text_of(response).await.contains("refused this launcher's token"));
    }

    #[tokio::test]
    async fn an_invalid_page_is_the_operators_own_parameter_and_not_an_outage() {
        let (host, _) = stub_host(|_| refused(422, "limit must be between 1 and 200")).await;

        let response = host.browse_table(&state(), PROJECT, "turns", None, 10_000).await;

        assert_eq!(response.status(), StatusCode::UNPROCESSABLE_ENTITY);
        assert!(text_of(response).await.contains("limit must be between 1 and 200"));
    }

    #[tokio::test]
    async fn usage_that_could_not_be_read_says_so_instead_of_reading_as_no_spend() {
        let (host, _) = stub_host(|_| refused(503, "the record store is not open")).await;

        let usage = host.analytics_users(&state(), PROJECT).await;

        assert!(usage.payload.is_none());
        assert!(usage.reason.unwrap().contains("the record store is not open"));
    }

    #[tokio::test]
    async fn a_host_that_is_not_answering_is_a_different_answer_from_an_unknown_project() {
        let state = state();
        state.config.write().await.projects.insert(PROJECT.to_string(), record());

        // Registered, but nothing is running: the record exists and is temporarily unreadable.
        let Err(down) = HostConsole::open(&state, PROJECT, Duration::from_secs(1)).await else {
            panic!("nothing is running, so nothing can have answered");
        };
        let down = *down;
        assert_eq!(down.status(), StatusCode::SERVICE_UNAVAILABLE);
        assert!(text_of(down).await.contains("host is not answering"));

        let Err(unknown) = HostConsole::open(&state, "nothing", Duration::from_secs(1)).await
        else {
            panic!("an unregistered project is not this launcher's to read");
        };
        let unknown = *unknown;
        assert_eq!(unknown.status(), StatusCode::NOT_FOUND);
    }

    fn record() -> crate::config::ProjectRecord {
        crate::config::ProjectRecord {
            config: Value::Null,
            path: std::path::PathBuf::from("/tmp/x"),
            framework: "pydantic_ai".into(),
            command: vec!["true".into()],
            port: 8199,
            socket: None,
            autostart: false,
            env_file: None,
            env: Default::default(),
            revisions: Vec::new(),
            withhold_conversations: false,
        }
    }

    // --- the merged reports listing ---------------------------------------------------------------

    fn filed(id: &str, at: &str) -> Value {
        json!({"source": "report", "id": id, "kind": "bug", "created_at": at})
    }

    fn answered(reports: Vec<Value>, total: usize, installed: bool) -> Result<Value, String> {
        Ok(json!({"reports": reports, "total": total, "installed": installed}))
    }

    /// The launcher's own record over the project's copy — the whole point of triage living here
    /// (ADR 0146). The key is all three parts, so another project's row of the same id decorates
    /// nothing: report ids are allocated per tenant and unique only within one project.
    #[tokio::test]
    async fn triage_decorates_the_report_it_names_and_no_other() {
        let moved = |project: &str, tenant: &str, id: &str, status: &str| {
            (
                crate::admin_report_triage::ReportRef { project, tenant, id }.key(),
                crate::admin_report_triage::Triage {
                    status: status.to_string(),
                    note: "on it".to_string(),
                    updated_at: "2026-09-01T09:00:00Z".to_string(),
                    updated_by: "ada@corp".to_string(),
                },
            )
        };
        let triage = crate::admin_report_triage::TriageIndex::from([
            moved("shop", TENANT, "1", "accepted"),
            moved("billing", TENANT, "2", "done"),
        ]);

        // Rows as a host serves them: a report names its tenant, and the key needs all three parts.
        let of_tenant = |id: &str, at: &str| {
            let mut row = filed(id, at);
            row.as_object_mut().unwrap().insert("tenant_id".to_string(), json!(TENANT));
            row
        };
        let merged = merge_reports(
            vec![(
                "shop".to_string(),
                answered(
                    vec![
                        of_tenant("1", "2026-01-02T00:00:00Z"),
                        of_tenant("2", "2026-01-01T00:00:00Z"),
                    ],
                    2,
                    true,
                ),
            )],
            &triage,
            &crate::reports::ReportQuery::default(),
        );

        let rows = merged["reports"].as_array().unwrap();
        assert_eq!(rows[0]["status"], json!("accepted"));
        // Who moved it travels with it: a decision nobody is named for is one nobody can ask about.
        assert_eq!(rows[0]["triage"]["updated_by"], json!("ada@corp"));
        // Same report id, another project: not this row's.
        assert_eq!(rows[1]["status"], json!("new"));
        assert_eq!(rows[1]["triage"], Value::Null);
    }

    #[tokio::test]
    async fn reports_merge_newest_first_across_every_project_asked() {
        let merged = merge_reports(
            vec![
                ("shop".to_string(), answered(vec![filed("1", "2026-01-01T00:00:00Z")], 1, true)),
                (
                    "billing".to_string(),
                    answered(vec![filed("2", "2026-05-01T00:00:00Z")], 1, true),
                ),
            ],
            &Default::default(),
            &crate::reports::ReportQuery::default(),
        );

        let rows = merged["reports"].as_array().unwrap();
        assert_eq!(rows[0]["id"], json!("2"));
        // A report id is only unique within one project, so the row carries the project the host
        // could not know it was registered under.
        assert_eq!(rows[0]["project"], json!("billing"));
        assert_eq!(rows[1]["project"], json!("shop"));
        assert_eq!(merged["total"], json!(2));
        assert_eq!(merged["installed"], json!(true));
        assert_eq!(merged["notices"], json!([]));
        assert_eq!(merged["source"], json!("host"));
    }

    #[tokio::test]
    async fn the_merged_listing_pages_over_the_union_rather_than_over_each_project() {
        let page =
            |offset: usize| crate::reports::ReportQuery { offset, limit: 1, ..Default::default() };
        let answers = || {
            vec![
                ("shop".to_string(), answered(vec![filed("1", "2026-01-01T00:00:00Z")], 1, true)),
                (
                    "billing".to_string(),
                    answered(vec![filed("2", "2026-05-01T00:00:00Z")], 1, true),
                ),
            ]
        };

        let first = merge_reports(answers(), &Default::default(), &page(0));
        let second = merge_reports(answers(), &Default::default(), &page(1));

        assert_eq!(first["reports"].as_array().unwrap().len(), 1);
        assert_eq!(first["reports"][0]["id"], json!("2"));
        assert_eq!(second["reports"][0]["id"], json!("1"));
        // `total` is the filtered set across every project, which is what tells an operator their
        // filter found nothing rather than their page did.
        assert_eq!(first["total"], json!(2));
        assert_eq!(second["total"], json!(2));
    }

    #[tokio::test]
    async fn a_project_that_could_not_answer_is_a_notice_and_never_a_missing_project() {
        let merged = merge_reports(
            vec![
                ("shop".to_string(), answered(vec![filed("1", "2026-01-01T00:00:00Z")], 1, true)),
                ("billing".to_string(), Err("the project's host is not answering".into())),
                ("support".to_string(), answered(Vec::new(), 0, false)),
            ],
            &Default::default(),
            &crate::reports::ReportQuery::default(),
        );

        let notices: Vec<&str> =
            merged["notices"].as_array().unwrap().iter().map(|n| n.as_str().unwrap()).collect();
        assert_eq!(
            notices,
            [
                "billing: the project's host is not answering",
                "support: no reporting extension installed",
            ]
        );
        // The rows that did arrive still arrive: one unreadable project does not empty the tab.
        assert_eq!(merged["reports"].as_array().unwrap().len(), 1);
        assert_eq!(merged["installed"], json!(true));
    }

    #[tokio::test]
    async fn a_project_with_more_matches_than_one_page_says_where_the_merge_stopped() {
        let merged = merge_reports(
            vec![(
                "shop".to_string(),
                answered(vec![filed("1", "2026-01-01T00:00:00Z")], 900, true),
            )],
            &Default::default(),
            &crate::reports::ReportQuery::default(),
        );

        assert_eq!(merged["total"], json!(900));
        assert_eq!(
            merged["notices"],
            json!(["shop: merged from the newest 1 of 900 matching reports"])
        );
    }

    // --- the project list ---------------------------------------------------------------------

    #[tokio::test]
    async fn the_project_list_under_the_host_authority_is_what_the_launcher_still_registers() {
        let body = body_of(projects(vec!["shop".into(), "billing".into()])).await;

        assert_eq!(
            body,
            json!({
                "projects": [
                    {"name": "shop", "registered": true},
                    {"name": "billing", "registered": true},
                ],
                "source": "host",
            })
        );
    }

    // --- the console's own routes, with no aggregate anywhere -----------------------------------

    /// The deployment the parity scenarios run on: one host-owned store, one registered project,
    /// and no agent runtime anywhere.
    async fn console_state() -> AppState {
        let state = state();
        {
            let mut config = state.config.write().await;
            config.storage = crate::config::StorageConfig {
                backend: Some(crate::config::StorageBackend::Sqlite),
                ..Default::default()
            };
            config.projects.insert(PROJECT.to_string(), record());
        }
        state
    }

    fn operator() -> axum::extract::Extension<crate::admin_auth::AdminPrincipal> {
        axum::extract::Extension(crate::admin_auth::AdminPrincipal {
            subject: "op".into(),
            display_name: "op".into(),
            role: "admin".into(),
            permissions: crate::admin_roles::Permissions::all(),
        })
    }

    /// Every console route that once read the launcher's own copy asks the host — and says so when
    /// the host cannot answer.
    ///
    /// The old deployment answered all of these with "no aggregate: this launcher keeps no copy",
    /// which would now be both true and useless: there is no copy by design. What an operator needs
    /// to hear is that the record is the host's and the host is not up.
    #[tokio::test]
    async fn the_console_routes_read_the_host_and_say_so_when_it_is_down() {
        use axum::extract::{Path, Query, RawQuery, State};

        let state = console_state().await;
        let responses = vec![
            crate::admin::agent_analytics_facts(
                State(state.clone()),
                Path(PROJECT.into()),
                RawQuery(None),
            )
            .await,
            crate::admin::agent_analytics_pulse(State(state.clone()), Path(PROJECT.into())).await,
            crate::admin::agent_conversations(
                State(state.clone()),
                operator(),
                Path(PROJECT.into()),
                Query(Default::default()),
            )
            .await,
            crate::admin::agent_conversation(
                State(state.clone()),
                operator(),
                Path(PROJECT.into()),
                Query(
                    serde_json::from_value(json!({
                        "tenant_id": TENANT, "conversation_id": "c1"
                    }))
                    .unwrap(),
                ),
            )
            .await,
            crate::admin::agent_conversation_blob(
                State(state.clone()),
                Path((PROJECT.into(), base64_scope(TENANT), base64_scope("c1"), "a".repeat(64))),
            )
            .await,
            crate::admin::agent_analytics_table(
                State(state.clone()),
                Path((PROJECT.into(), "turns".into())),
                Query(serde_json::from_value(json!({})).unwrap()),
            )
            .await,
        ];

        for response in responses {
            assert_eq!(response.status(), StatusCode::SERVICE_UNAVAILABLE);
            let text = text_of(response).await;
            assert!(text.contains("host is not answering"), "{text}");
            assert!(!text.contains("no aggregate"), "{text}");
        }
    }

    fn base64_scope(value: &str) -> String {
        use base64::Engine;
        base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(value)
    }

    /// The Reports tab still renders with a host down: the rows that could be read are there, and
    /// the project that could not be read is a notice beside them rather than an absence.
    #[tokio::test]
    async fn the_reports_tab_degrades_to_a_notice_rather_than_an_empty_page() {
        use axum::extract::{Query, State};

        let state = console_state().await;

        let response =
            crate::admin::console_reports(State(state), operator(), Query(Default::default()))
                .await;

        assert_eq!(response.status(), StatusCode::OK);
        let body = body_of(response).await;
        assert_eq!(body["reports"], json!([]));
        assert_eq!(body["installed"], json!(false));
        assert_eq!(body["notices"], json!(["shop: the project's host is not answering"]));
    }

    /// The project list an operator picks a conversation from is the registry, and only the
    /// projects their permissions cover.
    #[tokio::test]
    async fn the_project_list_is_the_registry_filtered_by_what_the_operator_may_read() {
        use axum::extract::State;

        let state = console_state().await;

        let body = body_of(crate::admin::console_projects(State(state), operator()).await).await;

        assert_eq!(body["source"], json!("host"));
        assert_eq!(body["projects"], json!([{"name": PROJECT, "registered": true}]));
    }

    // --- the operator's own limit ----------------------------------------------------------------

    #[test]
    fn a_limit_outside_the_shared_calculation_bounds_is_the_operators_own_mistake() {
        assert_eq!(parse_limit(None).unwrap(), DEFAULT_LIMIT);
        assert_eq!(parse_limit(Some("other=x&limit=7")).unwrap(), 7);
        for query in ["limit=0", "limit=-1", "limit=100001", "limit=invalid"] {
            assert!(parse_limit(Some(query)).is_err(), "{query}");
        }
    }
}
