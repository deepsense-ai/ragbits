//! The launcher's read-only client for a host's console-read surface (ADR 0127, `/api/host`).
//!
//! The record is the host's, not the launcher's: there is no launcher-side copy to scan, so the
//! console's analytics, conversation index, transcript, linked blobs, reports and per-user usage are
//! *asked for* instead of read. This is the asking end. The answering end is
//! `rb2.serve.console_reads`, mounted over `rb2.host.console_reads`, and the payload shapes are
//! the ones the console already folds.
//!
//! **Read-only, and structurally so.** Every operation here is a `GET`. A launcher that could
//! write through this client would be a second writer of the record, which is the thing host
//! ownership exists to stop.
//!
//! **One scope per route family.** Each call mints its own short-lived token naming this instance
//! and the one surface it opens (`crate::identity::Scope`): a token for the counts is not a
//! credential for the content. The *operator's* authorization is decided before any of this — the
//! launcher checks the console permission and only then mints.
//!
//! **Who calls this.** `crate::console_source`, which is where every console read is mapped onto an
//! operation here, and where a failure becomes a status and a sentence. There is no second reader to
//! fall back to.

use std::time::Duration;

use bytes::Bytes;
use serde_json::Value;

use crate::identity::{LauncherIdentity, Scope};
use crate::proxy::HttpClient;
use crate::upstream::Upstream;

/// The surface's prefix — `rb2.serve.console_reads.PREFIX`. One string, so a probe, a proxy rule
/// and every call below agree on where it lives.
pub const PREFIX: &str = "/api/host";

/// What can come back instead of an answer.
///
/// The distinctions are the ones the console acts on. "This image does not serve the surface" is a
/// deployment fact the operator can be told; "the host refused our token" is a launcher bug; "no
/// such conversation" is an ordinary answer; and a read that failed for any other reason must not
/// be rendered as an empty page, which is what folding them all into `Option` would do.
#[derive(Debug)]
pub enum HostReadError {
    /// Nothing answered within the budget, or the transport failed.
    Unreachable(String),
    /// The host refused the token: wrong scope, wrong audience, expired, or no public key.
    Unauthorized,
    /// The host answered, but not this surface — an image that predates it, or one running under
    /// the instance authority where the routes are not mounted.
    Unsupported,
    /// The host has no such conversation, blob or history table.
    NotFound,
    /// The host refused the request or could not serve it: an invalid page, a record it cannot
    /// decode, a store it has not opened.
    Refused { status: u16, detail: String },
    /// The answer was not the JSON this surface promises.
    Malformed(String),
}

impl std::fmt::Display for HostReadError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Unreachable(why) => write!(f, "the host did not answer: {why}"),
            Self::Unauthorized => write!(f, "the host refused the launcher's token"),
            Self::Unsupported => write!(f, "this host does not serve the console read surface"),
            Self::NotFound => write!(f, "the host holds no such record"),
            Self::Refused { status, detail } => {
                write!(f, "the host refused the read ({status}): {detail}")
            }
            Self::Malformed(why) => write!(f, "the host's answer was not readable: {why}"),
        }
    }
}

impl std::error::Error for HostReadError {}

type Answer<T> = Result<T, HostReadError>;

/// One page of a history table, as the operator's browser reads it.
pub struct TablePage {
    pub table: String,
    pub rows: Vec<Value>,
    /// The last key of a full page, to be handed back as `after`. `None` is the end.
    pub next: Option<Vec<Value>>,
}

/// A blob's bytes and the media type the record stored with them.
pub struct Blob {
    pub data: Bytes,
    pub media_type: String,
}

/// A read-only client for one instance's console-read surface.
///
/// Borrowed rather than owned, and constructed per call site: the launcher already holds the
/// client, the signing identity and the reachable upstream, and an instance's address changes
/// under it whenever a provider moves one.
pub struct HostReads<'a> {
    client: &'a HttpClient,
    identity: &'a LauncherIdentity,
    upstream: &'a Upstream,
    /// The instance id every minted token names as its audience — why a project cannot relay a
    /// token it was handed.
    instance: &'a str,
    /// The active provider's budget: reaching a child process on loopback and reaching a pod
    /// across a cluster network are not the same one (`provider::Timeouts`).
    timeout: Duration,
}

impl<'a> HostReads<'a> {
    pub fn new(
        client: &'a HttpClient,
        identity: &'a LauncherIdentity,
        upstream: &'a Upstream,
        instance: &'a str,
        timeout: Duration,
    ) -> Self {
        Self { client, identity, upstream, instance, timeout }
    }

    /// What this host answers, and in what shape. [`HostReadError::Unsupported`] is the whole
    /// answer for an image that does not serve the surface.
    pub async fn capabilities(&self) -> Answer<Value> {
        self.json(Scope::HostAnalytics, &path(&["capabilities"], &[])).await
    }

    /// Every analytics grain for the project, as the dashboard's panels pivot it.
    pub async fn analytics_facts(&self, limit: usize, tenant: Option<&str>) -> Answer<Value> {
        let query = with_tenant(vec![("limit".into(), limit.to_string())], tenant);
        self.json(Scope::HostAnalytics, &path(&["analytics", "facts"], &query)).await
    }

    /// The console card's rollup, folded over the same scan.
    pub async fn analytics_pulse(&self, tenant: Option<&str>) -> Answer<Value> {
        let query = with_tenant(Vec::new(), tenant);
        self.json(Scope::HostAnalytics, &path(&["analytics", "pulse"], &query)).await
    }

    /// Per-user usage for the Access tab: what each user has spent, folded by the host.
    pub async fn analytics_users(&self, tenant: Option<&str>) -> Answer<Value> {
        let query = with_tenant(Vec::new(), tenant);
        self.json(Scope::HostAnalytics, &path(&["analytics", "users"], &query)).await
    }

    /// One page of a history table in key order (the operator's inspection route). A table this
    /// host does not know is [`HostReadError::NotFound`], not an empty page.
    pub async fn browse_table(
        &self,
        table: &str,
        after: Option<&[Value]>,
        limit: usize,
    ) -> Answer<TablePage> {
        let mut query = vec![("limit".to_string(), limit.to_string())];
        if let Some(after) = after {
            query.push((
                "after".to_string(),
                serde_json::to_string(after)
                    .map_err(|err| HostReadError::Malformed(err.to_string()))?,
            ));
        }
        let body =
            self.json(Scope::HostInspect, &path(&["inspect", "tables", table], &query)).await?;
        Ok(TablePage {
            table: body.get("table").and_then(Value::as_str).unwrap_or(table).to_string(),
            rows: body
                .get("rows")
                .and_then(Value::as_array)
                .cloned()
                .ok_or_else(|| HostReadError::Malformed("no rows in the table page".into()))?,
            next: body.get("next").and_then(Value::as_array).cloned(),
        })
    }

    /// The conversation index, filtered over the whole record and then cut to one page.
    pub async fn conversations(&self, query: &crate::conversation::ListQuery) -> Answer<Value> {
        self.json(Scope::HostConversations, &path(&["conversations"], &list_query(query))).await
    }

    /// One conversation's transcript, or [`HostReadError::NotFound`] for an id the record has
    /// never seen. An *erased* conversation answers with its gravestone: the two are different
    /// answers, and collapsing them would hide what an operator erased.
    pub async fn conversation(
        &self,
        tenant: &str,
        conversation_id: &str,
        owners: bool,
    ) -> Answer<Value> {
        let named: Vec<(String, String)> =
            if owners { vec![("owners".to_string(), "true".to_string())] } else { Vec::new() };
        let route = path(&["conversations", tenant, conversation_id], &named);
        self.json(Scope::HostConversations, &route).await
    }

    /// The bytes of a blob this conversation links. The host enforces the link — a digest quoted
    /// in transcript text grants nothing — and answers [`HostReadError::NotFound`] either way, so
    /// a reader learns nothing about a digest they were not shown.
    pub async fn conversation_blob(
        &self,
        tenant: &str,
        conversation_id: &str,
        digest: &str,
    ) -> Answer<Blob> {
        let route = path(&["conversations", tenant, conversation_id, "blobs", digest], &[]);
        let (status, headers, body) = self.get(Scope::HostConversations, &route).await?;
        refusal(status, &body)?;
        let media_type = headers
            .get(hyper::header::CONTENT_TYPE)
            .and_then(|value| value.to_str().ok())
            .unwrap_or("application/octet-stream")
            .to_string();
        Ok(Blob { data: body, media_type })
    }

    /// This project's reports and ratings as one listing. The launcher merges across projects and
    /// adds its own notices; the host answers for the one project it holds.
    pub async fn reports(&self, query: &crate::reports::ReportQuery) -> Answer<Value> {
        self.json(Scope::HostReports, &path(&["reports"], &report_query(query))).await
    }

    // -- transport -------------------------------------------------------------------------

    async fn json(&self, scope: Scope, route: &str) -> Answer<Value> {
        let (status, _, body) = self.get(scope, route).await?;
        refusal(status, &body)?;
        serde_json::from_slice(&body).map_err(|err| HostReadError::Malformed(err.to_string()))
    }

    async fn get(
        &self,
        scope: Scope,
        route: &str,
    ) -> Answer<(hyper::StatusCode, hyper::HeaderMap, Bytes)> {
        use http_body_util::BodyExt;

        let uri = self
            .upstream
            .uri(route)
            .map_err(|err| HostReadError::Unreachable(format!("invalid host URI: {err}")))?;
        let request = hyper::Request::builder()
            .method(hyper::Method::GET)
            .uri(uri)
            // Minted for this instance and this scope only, and valid for seconds: a project
            // handed one cannot present it to a sibling, and cannot keep it.
            .header(crate::brand::LAUNCHER_TOKEN_HEADER, self.identity.mint(self.instance, scope))
            .body(axum::body::Body::empty())
            .map_err(|err| HostReadError::Unreachable(err.to_string()))?;
        let response = match tokio::time::timeout(self.timeout, self.client.request(request)).await
        {
            Ok(Ok(response)) => response,
            Ok(Err(err)) => return Err(HostReadError::Unreachable(err.to_string())),
            Err(_) => return Err(HostReadError::Unreachable("timed out".into())),
        };
        let status = response.status();
        let headers = response.headers().clone();
        let body = response
            .into_body()
            .collect()
            .await
            .map_err(|err| HostReadError::Unreachable(err.to_string()))?
            .to_bytes();
        Ok((status, headers, body))
    }
}

/// Map a non-success status onto the error the console acts on. `404` is two different answers
/// depending on the route, and only the caller knows which — so both arrive as `NotFound` on a
/// record route and as `Unsupported` where the route itself is the question.
fn refusal(status: hyper::StatusCode, body: &Bytes) -> Answer<()> {
    if status.is_success() {
        return Ok(());
    }
    Err(match status.as_u16() {
        401 | 403 => HostReadError::Unauthorized,
        404 => HostReadError::NotFound,
        405 => HostReadError::Unsupported,
        status => HostReadError::Refused { status, detail: detail(body) },
    })
}

/// The host's own message for a refusal, trimmed to something that fits a log line. FastAPI sends
/// `{"detail": "..."}`; anything else is reported as the bytes it was.
fn detail(body: &Bytes) -> String {
    const MAX: usize = 200;
    let text = match serde_json::from_slice::<Value>(body) {
        Ok(value) => value
            .get("detail")
            .and_then(Value::as_str)
            .map(str::to_owned)
            .unwrap_or_else(|| value.to_string()),
        Err(_) => String::from_utf8_lossy(body).trim().to_string(),
    };
    match text.char_indices().nth(MAX) {
        Some((cut, _)) => format!("{}…", &text[..cut]),
        None => text,
    }
}

/// `PREFIX` plus percent-encoded path segments and query pairs.
///
/// Every segment is encoded because a tenant is whatever the sign-in provider says it is and a
/// conversation id is whatever the client sent (#236) — either may hold a slash, and a raw one
/// would address a different route.
fn path(segments: &[&str], query: &[(String, String)]) -> String {
    let mut url = reqwest::Url::parse("http://host/").expect("literal URL");
    {
        let mut path = url.path_segments_mut().expect("the literal URL has a path");
        // Segment by segment: `push` encodes what it is given, so the prefix's own slash has to
        // stay a path separator rather than become `%2F`.
        for segment in PREFIX.trim_matches('/').split('/') {
            path.push(segment);
        }
        for segment in segments {
            path.push(segment);
        }
    }
    if !query.is_empty() {
        let mut pairs = url.query_pairs_mut();
        for (name, value) in query {
            pairs.append_pair(name, value);
        }
    }
    match url.query() {
        Some(query) => format!("{}?{query}", url.path()),
        None => url.path().to_string(),
    }
}

fn with_tenant(mut query: Vec<(String, String)>, tenant: Option<&str>) -> Vec<(String, String)> {
    if let Some(tenant) = tenant {
        query.push(("tenant_id".to_string(), tenant.to_string()));
    }
    query
}

/// The window and page controls, named as the host's route names them. An empty end of the window
/// is left out rather than sent empty: "unbounded" is the absence of a bound.
fn window_query(
    query: &mut Vec<(String, String)>,
    from: &str,
    to: &str,
    from_hour: &str,
    to_hour: &str,
    tz_offset_minutes: i64,
) {
    for (name, value) in
        [("from_day", from), ("to_day", to), ("from_hour", from_hour), ("to_hour", to_hour)]
    {
        if !value.is_empty() {
            query.push((name.to_string(), value.to_string()));
        }
    }
    if tz_offset_minutes != 0 {
        query.push(("tz".to_string(), tz_offset_minutes.to_string()));
    }
}

fn list_query(query: &crate::conversation::ListQuery) -> Vec<(String, String)> {
    let mut pairs = Vec::new();
    if !query.search.is_empty() {
        pairs.push(("search".to_string(), query.search.clone()));
    }
    window_query(
        &mut pairs,
        &query.from,
        &query.to,
        &query.from_hour,
        &query.to_hour,
        query.tz_offset_minutes,
    );
    if query.owners {
        pairs.push(("owners".to_string(), "true".to_string()));
    }
    pairs.push(("offset".to_string(), query.offset.to_string()));
    // The host clamps, but sending a zero would ask for a page of nothing: the launcher's own
    // "unset" is 0 and its meaning is the default page, so it is spelled out here.
    let limit = if query.limit == 0 {
        crate::conversation::PAGE_DEFAULT
    } else {
        query.limit.min(crate::conversation::PAGE_MAX)
    };
    pairs.push(("limit".to_string(), limit.to_string()));
    pairs
}

fn report_query(query: &crate::reports::ReportQuery) -> Vec<(String, String)> {
    let mut pairs = Vec::new();
    // `None` is no kind filter; an empty list is a filter that matches nothing. Both must survive
    // the query string, so the absent filter omits the parameter and the empty one sends it empty.
    if let Some(kinds) = &query.kinds {
        pairs.push(("kinds".to_string(), kinds.join(",")));
    }
    window_query(
        &mut pairs,
        &query.from,
        &query.to,
        &query.from_hour,
        &query.to_hour,
        query.tz_offset_minutes,
    );
    pairs.push(("offset".to_string(), query.offset.to_string()));
    let limit = if query.limit == 0 {
        crate::reports::DEFAULT_LIMIT
    } else {
        query.limit.min(crate::reports::PAGE_MAX)
    };
    pairs.push(("limit".to_string(), limit.to_string()));
    pairs
}

/// What the host cannot know: the project name it is registered under, and therefore the operator
/// route its stored `/blobs/<sha>` references resolve against.
///
/// The host answers a transcript without `agent` or `asset_base` on purpose — it serves one
/// project and does not know what the launcher calls it — so the launcher stamps both.
pub fn stamp_project(project: &str, mut transcript: Value) -> Value {
    let (Some(tenant), Some(conversation_id)) = (
        transcript.get("tenant_id").and_then(Value::as_str).map(str::to_owned),
        transcript.get("conversation_id").and_then(Value::as_str).map(str::to_owned),
    ) else {
        return transcript;
    };
    if let Some(object) = transcript.as_object_mut() {
        object.insert("agent".to_string(), Value::String(project.to_string()));
        object.insert(
            "asset_base".to_string(),
            Value::String(crate::conversation::asset_base(project, &tenant, &conversation_id)),
        );
    }
    transcript
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    #[test]
    fn a_route_carries_its_segments_percent_encoded() {
        // A tenant and a conversation id are whatever the caller sent: a slash in either must
        // address the same conversation, not a different route.
        let route = path(&["conversations", "acme/eu", "c 1?x"], &[]);
        assert_eq!(route, "/api/host/conversations/acme%2Feu/c%201%3Fx");
        assert!(route.starts_with(PREFIX));
    }

    #[test]
    fn a_query_is_appended_after_the_path() {
        let route = path(
            &["analytics", "facts"],
            &[("limit".into(), "7".into()), ("tenant_id".into(), "a&b".into())],
        );
        assert_eq!(route, "/api/host/analytics/facts?limit=7&tenant_id=a%26b");
    }

    #[test]
    fn a_listing_sends_only_the_bounds_the_operator_named() {
        let query = crate::conversation::ListQuery {
            search: "alice".into(),
            from: "2026-04-01".into(),
            to: String::new(),
            from_hour: String::new(),
            to_hour: "17:00".into(),
            tz_offset_minutes: 120,
            offset: 50,
            limit: 0,
            owners: false,
        };
        let pairs = list_query(&query);
        let names: Vec<&str> = pairs.iter().map(|(name, _)| name.as_str()).collect();
        assert_eq!(names, ["search", "from_day", "to_hour", "tz", "offset", "limit"]);
        // An unset limit is the default page, never a page of nothing.
        assert_eq!(pairs.last().unwrap().1, crate::conversation::PAGE_DEFAULT.to_string());
    }

    /// The launcher asks for names only when it has decided the operator may have them, so the
    /// parameter is absent rather than false on the ordinary read (ADR 0145).
    #[test]
    fn a_listing_asks_for_owner_names_only_when_it_was_told_to() {
        let plain = list_query(&crate::conversation::ListQuery::default());
        assert!(!plain.iter().any(|(name, _)| name == "owners"));

        let named = list_query(&crate::conversation::ListQuery {
            owners: true,
            ..crate::conversation::ListQuery::default()
        });
        assert!(named.iter().any(|(name, value)| name == "owners" && value == "true"));
    }

    #[test]
    fn a_listing_never_asks_for_more_than_one_page() {
        let query = crate::conversation::ListQuery {
            limit: 100_000,
            ..crate::conversation::ListQuery::default()
        };
        let pairs = list_query(&query);
        let limit = pairs.iter().find(|(name, _)| name == "limit").unwrap();
        assert_eq!(limit.1, crate::conversation::PAGE_MAX.to_string());
    }

    #[test]
    fn no_kind_filter_and_an_empty_one_are_different_query_strings() {
        let none = crate::reports::ReportQuery::default();
        assert!(report_query(&none).iter().all(|(name, _)| name != "kinds"));

        let empty = crate::reports::ReportQuery {
            kinds: Some(Vec::new()),
            ..crate::reports::ReportQuery::default()
        };
        let pairs = report_query(&empty);
        assert_eq!(pairs.iter().find(|(name, _)| name == "kinds").unwrap().1, "");

        let chosen = crate::reports::ReportQuery {
            kinds: Some(vec!["bug".into(), "thumbs-down".into()]),
            ..crate::reports::ReportQuery::default()
        };
        let pairs = report_query(&chosen);
        assert_eq!(pairs.iter().find(|(name, _)| name == "kinds").unwrap().1, "bug,thumbs-down");
    }

    #[test]
    fn refusals_map_to_the_distinctions_the_console_acts_on() {
        let empty = Bytes::new();
        let cases = [
            (200, None),
            (401, Some("refused the launcher's token")),
            (403, Some("refused the launcher's token")),
            (404, Some("holds no such record")),
            (405, Some("does not serve the console read surface")),
        ];
        for (status, expected) in cases {
            let status = hyper::StatusCode::from_u16(status).unwrap();
            match (refusal(status, &empty), expected) {
                (Ok(()), None) => {}
                (Err(err), Some(fragment)) => assert!(
                    err.to_string().contains(fragment),
                    "{status} gave {err}, expected {fragment}"
                ),
                (outcome, expected) => panic!("{status}: {outcome:?} vs {expected:?}"),
            }
        }
        let body = Bytes::from(r#"{"detail":"the record store could not be decoded"}"#);
        let err = refusal(hyper::StatusCode::SERVICE_UNAVAILABLE, &body).unwrap_err();
        // A read that failed must never reach the console as an empty page.
        assert!(matches!(err, HostReadError::Refused { status: 503, .. }));
        assert!(err.to_string().contains("could not be decoded"));
    }

    #[test]
    fn a_long_refusal_is_trimmed_rather_than_logged_whole() {
        let body = Bytes::from(json!({"detail": "x".repeat(500)}).to_string());
        let detail = detail(&body);
        assert!(detail.ends_with('…'));
        assert_eq!(detail.chars().count(), 201);
    }

    #[test]
    fn the_launcher_stamps_what_the_host_cannot_know() {
        let transcript = json!({"tenant_id": "acme", "conversation_id": "c1", "turns": []});
        let stamped = stamp_project("billing", transcript);
        assert_eq!(stamped["agent"], json!("billing"));
        assert_eq!(
            stamped["asset_base"],
            json!(crate::conversation::asset_base("billing", "acme", "c1"))
        );
        // A payload that names no conversation is left exactly as it arrived.
        let bare = stamp_project("billing", json!({"turns": []}));
        assert_eq!(bare, json!({"turns": []}));
    }
}
