//! What users said about the answers they got — the console's reports tab.
//!
//! Two extensions record that, and neither could be read back. `rb2-bugreports` writes one row
//! per filed report and offers a `POST` route, a `status` column with a triage lifecycle nothing
//! drives, and a note that the shipped slice left triage out. `rb2-feedback` writes one row per
//! rated message — a thumb, optionally a reason and a note — and offers no `GET` at all; its
//! ratings are owner-private on replay (ADR 0016), so nobody operating a deployment could answer
//! "which conversations got a thumbs down this week".
//!
//! Both tables replicate like every other primary table (ADR 0031), so the launcher already has
//! them. This merges the two into one listing, newest first, across every tenant of one project —
//! the same cross-tenant read the analytics model is granted (ADR 0022), over the same copy.
//! They are one listing rather than two tabs because they answer one question: what did users say
//! about this project, and which conversation were they saying it about.
//!
//! **`include_conversation` is a hint here, not a gate.** It records that the filer wanted the team
//! to read the conversation, which is why the console shows a link only where it is set. It is not
//! what authorizes the read: the operator's own role is (ADR 0062), and that decision does not
//! belong to a checkbox on somebody's bug report.

use anyhow::Result;
use serde_json::{json, Value};

use crate::aggregate::{AggregateStore, ReadRefused};

/// Reports are paged at the size the analytics scan uses.
const PAGE_SIZE: usize = 1024;

/// A thumbs-up on one message, and its thumbs-down twin. Named here because the console filters
/// on them beside `bug` and `feedback`, which are the reporting extension's own two kinds.
pub const KIND_THUMBS_UP: &str = "thumbs-up";
pub const KIND_THUMBS_DOWN: &str = "thumbs-down";
/// A stored rating that is neither — the column is validated at the API boundary, not in the
/// database, so a row could carry something else. Reported rather than dropped.
pub const KIND_RATING: &str = "rating";

/// How many reports one page carries when the caller names no limit, and the most it will carry
/// however large a limit it names. A report holds free text up to 10k characters, so a page is a
/// payload bound as much as a row bound.
pub const DEFAULT_LIMIT: usize = 50;
const PAGE_MAX: usize = 500;

/// The filters and the page an operator asked for. The window is the shared one the conversation
/// index uses, so the two listings cannot disagree about what a day between two hours means.
#[derive(Default)]
pub struct ReportQuery {
    /// Which kinds to keep. `None` is no kind filter at all — which is not the same as naming all
    /// four, because the record can hold a kind this console has no chip for. An empty list is a
    /// filter that matches nothing, because that is what "no kind selected" says.
    pub kinds: Option<Vec<String>>,
    pub from: String,
    pub to: String,
    pub from_hour: String,
    pub to_hour: String,
    pub tz_offset_minutes: i64,
    pub offset: usize,
    pub limit: usize,
}

/// Every project's reports as one listing, newest first, filtered and paged here.
///
/// Merging on this side is what makes a page a page: an operator reads all their projects at once,
/// so a page of each project's reports is not a page of the listing, and a filter applied after
/// the answers arrive could only narrow rows that were already sent. The launcher is the only side
/// that can see the whole record, so it is the side that answers "of how many".
///
/// A project that cannot be read, or that holds neither table, becomes a notice beside the rows
/// that did arrive rather than an empty page or a missing project. "Nobody has filed anything" and
/// "nothing here could receive a report" are different answers to the operator's question.
pub fn list_all(store: &dyn AggregateStore, projects: &[String], query: &ReportQuery) -> Value {
    let mut rows: Vec<Value> = Vec::new();
    let mut notices: Vec<String> = Vec::new();
    let mut installed = false;

    for project in projects {
        match project_rows(store, project) {
            Ok(Some(project_rows)) => {
                installed = true;
                rows.extend(project_rows.into_iter().filter(|row| matches(row, query)));
            }
            Ok(None) => notices.push(format!("{project}: no reporting extension installed")),
            Err(err) => {
                tracing::error!(project, "reading a project's reports failed: {err:#}");
                notices.push(format!("{project}: reports read failed"))
            }
        }
    }

    // Keys sort by tenant first, so neither a project's own order nor the order the projects were
    // read in is chronological. Newest first is the order reports are actually read in.
    rows.sort_by(|left, right| filed_at(right).cmp(filed_at(left)));

    let total = rows.len();
    let limit = if query.limit == 0 { DEFAULT_LIMIT } else { query.limit.clamp(1, PAGE_MAX) };
    let page: Vec<Value> = rows.into_iter().skip(query.offset).take(limit).collect();
    json!({
        "reports": page,
        // The size of the *filtered* set, not of the record: it is what the operator is paging
        // through, and what tells them their filter found nothing rather than their page did.
        "total": total,
        "offset": query.offset,
        "limit": limit,
        "notices": notices,
        "installed": installed,
    })
}

fn filed_at(row: &Value) -> &str {
    row.get("created_at").and_then(Value::as_str).unwrap_or("")
}

/// Whether one row passes every filter the caller named.
fn matches(row: &Value, query: &ReportQuery) -> bool {
    if let Some(kinds) = &query.kinds {
        let kind = row.get("kind").and_then(Value::as_str).unwrap_or("");
        if !kinds.iter().any(|wanted| wanted == kind) {
            return false;
        }
    }
    crate::window::Window {
        from: &query.from,
        to: &query.to,
        from_hour: &query.from_hour,
        to_hour: &query.to_hour,
        tz_offset_minutes: query.tz_offset_minutes,
    }
    .contains(filed_at(row))
}

/// One project's reports and ratings as rows, or `None` when it has neither table — the extensions
/// are not installed, or nothing has replicated yet. One of the two missing is ordinary: an app may
/// install the reporting extension and not the rating one, and what it does hold is still the
/// answer.
fn project_rows(store: &dyn AggregateStore, project: &str) -> Result<Option<Vec<Value>>> {
    let filed = scan(store, project, "bugreports", "bug_reports", report)?;
    let rated = scan(store, project, "feedback", "message_feedback", rating)?;
    if filed.is_none() && rated.is_none() {
        return Ok(None);
    }
    let mut rows = filed.unwrap_or_default();
    rows.extend(rated.unwrap_or_default());
    // The project each row came from: the table shows it, and an id is only unique within one.
    for row in &mut rows {
        if let Some(object) = row.as_object_mut() {
            object.insert("project".to_string(), json!(project));
        }
    }
    Ok(Some(rows))
}

/// Every row of one table, mapped — or `None` when this project has no such table registered.
fn scan(
    store: &dyn AggregateStore,
    project: &str,
    module: &str,
    table: &str,
    row_of: fn(&str, &[Value], &Value) -> Value,
) -> Result<Option<Vec<Value>>> {
    let mut rows: Vec<Value> = Vec::new();
    let mut after: Option<Vec<Value>> = None;
    loop {
        let page = match store.read_range(project, module, table, &[], after.as_deref(), PAGE_SIZE)
        {
            Ok(page) => page,
            Err(err) if err.downcast_ref::<ReadRefused>().is_some() => return Ok(None),
            Err(err) => return Err(err),
        };
        for row in page.rows {
            let tenant = row.key.first().and_then(Value::as_str).unwrap_or("").to_string();
            rows.push(row_of(&tenant, &row.key, &row.value));
        }
        match page.next {
            Some(next) => after = Some(next),
            None => break,
        }
    }
    Ok(Some(rows))
}

/// A rated message: a thumb, and whatever reason and note the person left with it.
///
/// `include_conversation` is `null` rather than `false`: nobody was *asked* whether the team may
/// read this conversation, because rating a message is not filing anything for review. The console
/// distinguishes the two — a report whose filer declined shows no link, a rating shows one.
fn rating(tenant: &str, key: &[Value], value: &Value) -> Value {
    let field = |name: &str| value.get(name).cloned().unwrap_or(Value::Null);
    let conversation_id = key.get(1).and_then(Value::as_str).unwrap_or("");
    let message_id = key.get(2).and_then(Value::as_str).unwrap_or("");
    let kind = match value.get("rating").and_then(Value::as_str) {
        Some("up") => KIND_THUMBS_UP,
        Some("down") => KIND_THUMBS_DOWN,
        _ => KIND_RATING,
    };
    json!({
        "source": "rating",
        "id": format!("{conversation_id}/{message_id}"),
        "tenant_id": tenant,
        "kind": kind,
        // A rating has no triage lifecycle, and an empty status column is the honest way to say so.
        "status": Value::Null,
        "description": field("comment"),
        "category": field("category"),
        "user_id": field("user_id"),
        "conversation_id": conversation_id,
        "message_id": message_id,
        "include_conversation": Value::Null,
        "diagnostics": Value::Null,
        "created_at": field("created_at"),
        "updated_at": field("updated_at"),
    })
}

/// One filed report as the console reads it. The filer's own words are the point of the row, so
/// they ride whole; `diagnostics` is the allowlisted shape the extension already keeps.
fn report(tenant: &str, key: &[Value], value: &Value) -> Value {
    let report_id = key.get(1).and_then(Value::as_i64).unwrap_or(0);
    let field = |name: &str| value.get(name).cloned().unwrap_or(Value::Null);
    json!({
        "source": "report",
        "id": report_id.to_string(),
        "tenant_id": tenant,
        "kind": field("kind"),
        "category": field("category"),
        "message_id": field("message_id"),
        "status": field("status"),
        "description": field("description"),
        "user_id": field("user_id"),
        "conversation_id": field("conversation_id"),
        // The filer's consent for a human reviewer to read that conversation. An erasure forces it
        // false and nulls the id with it, so a scrubbed report can never link anywhere.
        "include_conversation": field("include_conversation"),
        "diagnostics": field("diagnostics"),
        "created_at": field("created_at"),
        "updated_at": field("updated_at"),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    use crate::aggregate::sqlite::SqliteStore;
    use crate::aggregate::{
        EnvelopeKind, KeyColumn, KeyKind, RowWrite, TableSchema, TurnEnvelope, PRE_LEASE_GENERATION,
    };

    const PROJECT: &str = "billing";

    fn seeded(rows: Vec<RowWrite>, register: bool) -> (tempfile::TempDir, SqliteStore) {
        let dir = tempfile::tempdir().expect("tempdir");
        let store = SqliteStore::open(&dir.path().join("aggregate.sqlite3")).expect("open");
        if register {
            store
                .ensure_tables(
                    PROJECT,
                    &[
                        TableSchema {
                            module: "bugreports".to_string(),
                            table: "bug_reports".to_string(),
                            key: vec![
                                KeyColumn { name: "tenant_id".to_string(), kind: KeyKind::Str },
                                KeyColumn { name: "report_id".to_string(), kind: KeyKind::Int },
                            ],
                        },
                        TableSchema {
                            module: "feedback".to_string(),
                            table: "message_feedback".to_string(),
                            key: vec![
                                KeyColumn { name: "tenant_id".to_string(), kind: KeyKind::Str },
                                KeyColumn {
                                    name: "conversation_id".to_string(),
                                    kind: KeyKind::Str,
                                },
                                KeyColumn { name: "message_id".to_string(), kind: KeyKind::Str },
                            ],
                        },
                    ],
                )
                .expect("ensure_tables");
        }
        if !rows.is_empty() {
            store
                .apply_turn(
                    PROJECT,
                    &TurnEnvelope {
                        turn_id: "t1".to_string(),
                        kind: EnvelopeKind::Change,
                        tenant: "acme.example".to_string(),
                        conversation_id: None,
                        instance_id: "i1".to_string(),
                        lease_generation: PRE_LEASE_GENERATION,
                        seq: Some(1),
                        rows,
                        blob_refs: Vec::new(),
                    },
                )
                .expect("apply_turn");
        }
        (dir, store)
    }

    fn row(tenant: &str, id: i64, kind: &str, at: &str, conversation: Option<&str>) -> RowWrite {
        RowWrite {
            table: "bugreports/bug_reports".to_string(),
            key: vec![json!(tenant), json!(id)],
            value: Some(json!({
                "kind": kind,
                "status": "new",
                "description": "the answer cited a policy that does not exist",
                "user_id": "ada",
                "conversation_id": conversation,
                "include_conversation": conversation.is_some(),
                "diagnostics": {"url": "https://example.test/chat"},
                "created_at": at,
                "updated_at": at,
            })),
        }
    }

    fn thumb(tenant: &str, conversation: &str, message: &str, verdict: &str, at: &str) -> RowWrite {
        RowWrite {
            table: "feedback/message_feedback".to_string(),
            key: vec![json!(tenant), json!(conversation), json!(message)],
            value: Some(json!({
                "user_id": "ada",
                "rating": verdict,
                "category": "incorrect",
                "comment": "it invented the policy number",
                "created_at": at,
                "updated_at": at,
            })),
        }
    }

    /// The listing as the console asks for it: every project the record holds — here, one.
    fn listing(store: &SqliteStore, query: &ReportQuery) -> Value {
        crate::reports::list_all(store, &[PROJECT.to_string()], query)
    }

    /// A thumbs-down carries the reason somebody typed and reached nobody: the extension has no
    /// read route, and its ratings are owner-private on replay. Beside the filed reports is where
    /// an operator is actually looking for it.
    #[test]
    fn a_rated_message_is_listed_beside_the_filed_reports() {
        let (_dir, store) = seeded(
            vec![
                row("acme.example", 1, "bug", "2026-08-20T09:00:00+00:00", Some("c1")),
                thumb("acme.example", "c1", "m1", "down", "2026-08-25T09:00:00+00:00"),
                thumb("acme.example", "c1", "m2", "up", "2026-08-21T09:00:00+00:00"),
            ],
            true,
        );

        let payload = listing(&store, &ReportQuery::default());
        let reports = payload["reports"].as_array().unwrap();
        let kinds: Vec<&str> = reports.iter().map(|r| r["kind"].as_str().unwrap()).collect();
        assert_eq!(kinds, vec![KIND_THUMBS_DOWN, KIND_THUMBS_UP, "bug"]);

        let down = &reports[0];
        assert_eq!(down["description"], json!("it invented the policy number"));
        assert_eq!(down["conversation_id"], json!("c1"));
        assert_eq!(down["message_id"], json!("m1"));
        // Nobody was asked whether the team may read it, so the answer is absent, not "no".
        assert_eq!(down["include_conversation"], Value::Null);
        // And a rating has no triage lifecycle to report.
        assert_eq!(down["status"], Value::Null);
    }

    /// A project whose agents never installed the extension has no such table. Answering `[]` would
    /// tell an operator nobody has reported anything, which is a claim about users rather than
    /// about the deployment.
    #[test]
    fn a_project_without_the_extension_is_not_a_project_with_no_reports() {
        let (_dir, store) = seeded(Vec::new(), false);

        let payload = listing(&store, &ReportQuery::default());

        assert_eq!(payload["installed"], json!(false));
        assert_eq!(payload["reports"].as_array().unwrap().len(), 0);
        assert_eq!(
            payload["notices"],
            json!([format!("{PROJECT}: no reporting extension installed")])
        );
    }

    /// Report ids are per tenant, so the record's own key order groups by tenant. Read as-is, a
    /// two-tenant deployment would show one tenant's whole backlog above the other's newest report.
    #[test]
    fn reports_are_listed_newest_first_across_every_tenant() {
        let (_dir, store) = seeded(
            vec![
                row("acme.example", 1, "bug", "2026-08-20T09:00:00+00:00", Some("c1")),
                row("acme.example", 2, "feedback", "2026-08-24T09:00:00+00:00", None),
                row("zeta.example", 1, "bug", "2026-08-22T09:00:00+00:00", Some("c9")),
            ],
            true,
        );

        let payload = listing(&store, &ReportQuery::default());
        let reports = payload["reports"].as_array().unwrap();
        let order: Vec<&str> = reports.iter().map(|r| r["created_at"].as_str().unwrap()).collect();
        assert_eq!(
            order,
            vec![
                "2026-08-24T09:00:00+00:00",
                "2026-08-22T09:00:00+00:00",
                "2026-08-20T09:00:00+00:00"
            ]
        );
        // Both halves of the address travel, so a report about a conversation can open it.
        assert_eq!(reports[1]["tenant_id"], json!("zeta.example"));
        assert_eq!(reports[1]["conversation_id"], json!("c9"));
    }

    /// A page is a window on the filtered set, and `total` describes the set — otherwise an
    /// operator on the second page cannot tell whether there is a third, and a listing that
    /// quietly stopped at a cap would read as the whole backlog.
    #[test]
    fn a_page_says_how_many_reports_it_is_a_page_of() {
        let (_dir, store) = seeded(
            vec![
                row("acme.example", 1, "bug", "2026-08-20T09:00:00+00:00", None),
                row("acme.example", 2, "bug", "2026-08-21T09:00:00+00:00", None),
                row("acme.example", 3, "bug", "2026-08-22T09:00:00+00:00", None),
            ],
            true,
        );

        let first = listing(&store, &ReportQuery { limit: 2, ..Default::default() });
        assert_eq!(first["total"], json!(3));
        let filed: Vec<&str> = first["reports"]
            .as_array()
            .unwrap()
            .iter()
            .map(|r| r["created_at"].as_str().unwrap())
            .collect();
        assert_eq!(filed, vec!["2026-08-22T09:00:00+00:00", "2026-08-21T09:00:00+00:00"]);

        let second = listing(&store, &ReportQuery { offset: 2, limit: 2, ..Default::default() });
        assert_eq!(second["total"], json!(3), "the total describes the set, not the page");
        assert_eq!(second["reports"].as_array().unwrap().len(), 1);
    }

    /// The kinds are a selection made on this side, over the whole record: narrowing the answer
    /// after it arrived could only hide rows that were already sent, and would make the total lie.
    #[test]
    fn the_kind_filter_narrows_the_set_the_total_counts() {
        let (_dir, store) = seeded(
            vec![
                row("acme.example", 1, "bug", "2026-08-20T09:00:00+00:00", Some("c1")),
                row("acme.example", 2, "feedback", "2026-08-21T09:00:00+00:00", None),
                thumb("acme.example", "c1", "m1", "up", "2026-08-22T09:00:00+00:00"),
            ],
            true,
        );

        let kinds = |wanted: &[&str]| ReportQuery {
            kinds: Some(wanted.iter().map(|k| (*k).to_string()).collect()),
            ..Default::default()
        };

        assert_eq!(listing(&store, &kinds(&["bug"]))["total"], json!(1));
        assert_eq!(listing(&store, &kinds(&["bug", KIND_THUMBS_UP]))["total"], json!(2));
        // No kind selected is a filter that matches nothing, not one that matches everything.
        assert_eq!(listing(&store, &kinds(&[]))["total"], json!(0));
        // And no kind filter at all keeps every row, including a kind with no chip for it.
        assert_eq!(listing(&store, &ReportQuery::default())["total"], json!(3));
    }

    /// The window is the conversation index's own, so the two listings answer the same question the
    /// same way: the dates bound the days, the hours bound the time of day within them.
    #[test]
    fn the_window_filters_by_the_day_a_report_was_filed() {
        let (_dir, store) = seeded(
            vec![
                row("acme.example", 1, "bug", "2026-08-20T09:00:00+00:00", None),
                row("acme.example", 2, "bug", "2026-08-24T09:00:00+00:00", None),
            ],
            true,
        );

        let window = ReportQuery {
            from: "2026-08-22".to_string(),
            to: "2026-08-26".to_string(),
            ..Default::default()
        };

        assert_eq!(listing(&store, &window)["total"], json!(1));
    }

    /// One project that cannot be read must not take the page down, or hide the projects that
    /// answered: the operator gets the rows that arrived and a line naming what did not.
    #[test]
    fn a_project_that_cannot_be_read_becomes_a_notice_beside_the_rows() {
        let (_dir, store) =
            seeded(vec![row("acme.example", 1, "bug", "2026-08-20T09:00:00+00:00", None)], true);

        let payload = crate::reports::list_all(
            &store,
            &[PROJECT.to_string(), "never-replicated".to_string()],
            &ReportQuery::default(),
        );

        assert_eq!(payload["reports"].as_array().unwrap().len(), 1);
        assert_eq!(
            payload["notices"],
            json!(["never-replicated: no reporting extension installed"])
        );
    }
}
