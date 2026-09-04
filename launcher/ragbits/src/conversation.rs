//! One conversation, read back from the launcher's own copy of the record.
//!
//! The console can count conversations and cannot open one: the analytics read model carries ids
//! and measures, never content (ADR 0022), so `conversation_id` reaches the operator as a string
//! naming something they have no way to see. The content, though, is already on this side of the
//! seam — `core/agui_events` replicates like every other primary table (ADR 0031) and reaches the
//! aggregate as JSON — so this module folds those rows into the same replay shape the agent serves
//! at `GET /api/conversations/replay`, and the console renders it with the web channel's own
//! timeline.
//!
//! **Why the aggregate and not a relay.** Reading the launcher's copy is what lets a conversation
//! open while its agent is stopped, which is the case an operator most often needs. The price is
//! that the answer is only ever as fresh as the last drain, and that a deployment without an
//! aggregate has nothing to show: the route says so rather than falling back to the instance,
//! which would need an access decision the launcher has not made (#173).
//!
//! **A conversation is `(project, tenant, conversation_id)`.** The aggregate is cross-tenant and a
//! conversation id is whatever the client sent (#236), so the id alone names nothing; every entry
//! point carries all three.

use std::collections::HashMap;

use anyhow::Result;
use base64::engine::general_purpose::URL_SAFE_NO_PAD as B64;
use base64::Engine;
use serde_json::{json, Value};

use crate::aggregate::blobs::REF_SCHEME;
use crate::aggregate::{AggregateStore, RowRead};
use crate::analytics::USER_MESSAGE_EVENT;

/// Events are paged at the size the analytics scan uses. A conversation is read whole, as the
/// agent's own route reads it, so this bounds the page rather than the answer.
const PAGE_SIZE: usize = 1024;

/// The conversation's content is here and complete.
pub const STATE_READABLE: &str = "readable";
/// Nothing to replay, and the record does not say a purge took it: a conversation nobody spoke in,
/// or one purged before the marker existed (ADR 0061 backfills nothing).
pub const STATE_NO_CONTENT: &str = "no-content";
/// A retention purge removed this conversation's replay and the row says so.
pub const STATE_PURGED: &str = "purged";
/// Purged, and then spoken in again: the turns after the purge replay, the ones before it are gone.
/// Rendered without saying so, the transcript would start mid-conversation and look complete.
pub const STATE_PARTIAL: &str = "partial";
/// A gravestone: the conversation was erased, on the instance and here (ADR 0041). The row stays
/// so the id cannot be reused; there is nothing behind it and never will be.
pub const STATE_ERASED: &str = "erased";
/// The listing's answer for a conversation whose row records no removal.
///
/// The list does not read events, so this is an inference — but not a guess: content leaves a
/// conversation in exactly two ways, and both are recorded on the row. A retention purge stamps
/// it, an erasure turns it into a gravestone, and either way the row stays and says so (ADR 0063
/// is what makes the gravestone reach this copy). A conversation with neither mark has its
/// transcript, and one nobody spoke in is empty because nobody spoke in it. The one row this
/// could mislead about is a conversation purged before the marker existed, which nothing
/// backfills (ADR 0061).
pub const STATE_LISTED_READABLE: &str = "readable";

/// One conversation as the console reads it, or `None` when the aggregate holds no such row.
///
/// `content.state` is an open set: the console maps the states it knows to a screen and treats
/// every other value as "content unavailable", so a state added later — an encrypted conversation,
/// some marker not yet written — is rendered safely without a console release.
pub fn read(
    store: &dyn AggregateStore,
    project: &str,
    tenant: &str,
    conversation_id: &str,
) -> Result<Option<Value>> {
    let key = [json!(tenant), json!(conversation_id)];
    let found = store.read_range(project, "core", "conversations", &key, None, 1)?;
    let Some(row) = found.rows.into_iter().next() else {
        return Ok(None);
    };
    let conversation = row.value;
    // A gravestone: the erase command carried it here after clearing the scope (ADR 0063), so
    // the conversation is still listed and still opens — with nothing behind it. Answering 404
    // would make a conversation somebody erased indistinguishable from one that never existed,
    // and replaying it as empty would be worse still.
    if conversation.get("status").and_then(Value::as_str) == Some("deleted") {
        let empty = Vec::new();
        return Ok(Some(payload(
            project,
            tenant,
            conversation_id,
            &conversation,
            empty,
            STATE_ERASED,
        )));
    }

    let mut rows: Vec<RowRead> = Vec::new();
    let mut after: Option<Vec<Value>> = None;
    loop {
        let page =
            store.read_range(project, "core", "agui_events", &key, after.as_deref(), PAGE_SIZE)?;
        rows.extend(page.rows);
        match page.next {
            Some(next) => after = Some(next),
            None => break,
        }
    }

    // What the row says about its own transcript decides the answer; the event count only says
    // whether anything survived. A purged conversation with later turns is neither empty nor whole,
    // and a reader shown those turns alone would take the conversation to start where it resumes.
    let purged = conversation.get("replay_removed_at").is_some_and(|at| !at.is_null());
    let state = match (purged, rows.is_empty()) {
        (true, true) => STATE_PURGED,
        (true, false) => STATE_PARTIAL,
        (false, true) => STATE_NO_CONTENT,
        (false, false) => STATE_READABLE,
    };
    let turns = fold_turns(rows);
    Ok(Some(payload(project, tenant, conversation_id, &conversation, turns, state)))
}

/// Conversations returned by one page of the index when the caller names no size.
pub const PAGE_DEFAULT: usize = 50;
/// The most one page may ask for. A page is drawn on a screen; past this it is a data export,
/// which is a different route with different costs.
pub const PAGE_MAX: usize = 500;

/// What the caller wants out of the index: which conversations, and which slice of them.
///
/// Every filter is applied **here**, over the whole record, before anything is cut into a page.
/// The alternative — page first, filter in the browser — answers "no conversations in April" with
/// a straight face when April is simply older than the rows that happened to be sent, and an
/// operator has no way to tell that apart from the truth.
#[derive(Debug, Default, Clone)]
pub struct ListQuery {
    /// Matched case-insensitively against the conversation id, its title and its owner.
    pub search: String,
    /// `YYYY-MM-DD`, inclusive, in the caller's own calendar. Empty is unbounded.
    pub from: String,
    pub to: String,
    /// `HH:MM`, inclusive, applied *within* each day of the range. Empty is the whole day.
    pub from_hour: String,
    pub to_hour: String,
    /// Minutes to add to UTC to reach the caller's local time, so "the 20th" means the day their
    /// screen showed them. A fixed offset, so a range spanning a daylight-saving change is off by
    /// an hour at one end — which no operator filtering a list will notice, and the alternative is
    /// carrying a timezone database to draw a table.
    pub tz_offset_minutes: i64,
    pub offset: usize,
    pub limit: usize,
}

/// Every conversation this project has in the record, newest activity first.
///
/// The launcher had no way to name a conversation except the one the pulse happened to mention or
/// the ones an analytics row listed; a project whose registration is gone had none at all. This is
/// the index: it reads only `core/conversations`, one row per conversation, so it costs a scan of
/// the registry rows rather than of the transcript.
///
/// **What `content` means here.** The row's own account of itself: `erased` for a gravestone,
/// `purged` where a retention purge stamped it, `readable` otherwise. An erased conversation is
/// listed rather than hidden — nothing an operator was looking at should vanish from the panel
/// without a word — and carries no content behind it (ADR 0063). Reading each conversation's
/// events to be certain of the rest is the read this list exists to avoid.
pub fn list(store: &dyn AggregateStore, project: &str, query: &ListQuery) -> Result<Value> {
    let mut rows: Vec<Value> = Vec::new();
    let mut after: Option<Vec<Value>> = None;
    loop {
        let page =
            store.read_range(project, "core", "conversations", &[], after.as_deref(), PAGE_SIZE)?;
        for row in page.rows {
            let tenant = row.key.first().and_then(Value::as_str).unwrap_or("").to_string();
            let conversation_id = row.key.get(1).and_then(Value::as_str).unwrap_or("").to_string();
            let summary = summary(&tenant, &conversation_id, &row.value);
            if matches(&summary, query) {
                rows.push(summary);
            }
        }
        match page.next {
            Some(next) => after = Some(next),
            None => break,
        }
    }

    // Keys sort by tenant, so the record's own order buries a busy tenant's oldest conversation
    // above a quiet tenant's newest. Last activity is the order an operator looks in.
    rows.sort_by(|left, right| updated_at(right).cmp(updated_at(left)));

    let total = rows.len();
    let limit = query.limit.clamp(1, PAGE_MAX);
    let page: Vec<Value> = rows.into_iter().skip(query.offset).take(limit).collect();
    Ok(json!({
        "conversations": page,
        // The size of the *filtered* set, not of the project: it is what the operator is paging
        // through, and what tells them their filter found nothing rather than their page did.
        "total": total,
        "offset": query.offset,
        "limit": limit,
    }))
}

fn updated_at(row: &Value) -> &str {
    row.get("updated_at").and_then(Value::as_str).unwrap_or("")
}

/// Whether one summary passes every filter the caller named.
fn matches(row: &Value, query: &ListQuery) -> bool {
    if !query.search.is_empty() {
        let needle = query.search.to_lowercase();
        let field = |name: &str| row.get(name).and_then(Value::as_str).unwrap_or("").to_lowercase();
        let found = field("conversation_id").contains(&needle)
            || field("title").contains(&needle)
            || field("user_id").contains(&needle);
        if !found {
            return false;
        }
    }
    within_window(updated_at(row), query)
}

/// Whether a timestamp falls inside the caller's window — the shared control, so this listing and
/// the Reports listing cannot disagree about what "a day between two hours" means.
fn within_window(at: &str, query: &ListQuery) -> bool {
    crate::window::Window {
        from: &query.from,
        to: &query.to,
        from_hour: &query.from_hour,
        to_hour: &query.to_hour,
        tz_offset_minutes: query.tz_offset_minutes,
    }
    .contains(at)
}

/// One row of the index. Deliberately not the transcript: a list that loaded every conversation's
/// events to show a preview would read the whole record to draw one screen.
fn summary(tenant: &str, conversation_id: &str, conversation: &Value) -> Value {
    let field = |name: &str| conversation.get(name).cloned().unwrap_or(Value::Null);
    let erased = conversation.get("status").and_then(Value::as_str) == Some("deleted");
    let purged = conversation.get("replay_removed_at").is_some_and(|at| !at.is_null());
    let content = if erased {
        STATE_ERASED
    } else if purged {
        STATE_PURGED
    } else {
        STATE_LISTED_READABLE
    };
    json!({
        "conversation_id": conversation_id,
        "tenant_id": tenant,
        "title": field("title"),
        "sdk": field("sdk"),
        "status": field("status"),
        "user_id": field("user_id"),
        "created_at": field("created_at"),
        "updated_at": field("updated_at"),
        "content": content,
    })
}

/// Group stored events into the agent's replay shape: one entry per `turn_index` in the order its
/// turns first appear, the log-only user-message event lifted into `user`, every other event left
/// exactly as it went over the wire.
///
/// This mirrors `AgentRuntime.read_conversation` deliberately. The console renders the result with
/// the channel's own fold, so a payload shaped differently here would buy nothing and cost a second
/// renderer — the same reason ADR 0044 makes the analytics port follow the Python module rather
/// than improve on it.
fn fold_turns(rows: Vec<RowRead>) -> Vec<Value> {
    let mut turns: Vec<Value> = Vec::new();
    let mut position_of: HashMap<i64, usize> = HashMap::new();
    for row in rows {
        let turn_index = row.value.get("turn_index").and_then(Value::as_i64).unwrap_or(0);
        let position = *position_of.entry(turn_index).or_insert_with(|| {
            turns.push(json!({"turn_index": turn_index, "user": Value::Null, "events": []}));
            turns.len() - 1
        });
        // A row whose event is not an object cannot be replayed by anything downstream; it is
        // dropped rather than passed on, as the analytics scan drops it.
        let Some(event) = row.value.get("event").filter(|event| event.is_object()) else {
            continue;
        };
        let user_message = row.value.get("event_type").and_then(Value::as_str) == Some("CUSTOM")
            && event.get("name").and_then(Value::as_str) == Some(USER_MESSAGE_EVENT);
        if user_message {
            turns[position]["user"] = event.get("value").cloned().unwrap_or(Value::Null);
        } else if let Some(events) = turns[position]["events"].as_array_mut() {
            events.push(event.clone());
        }
    }
    turns
}

/// The path the console hands the timeline as its asset base, so a stored `/blobs/<sha>` reference
/// in an event resolves to this launcher's operator route instead of the console's own origin. The
/// renderer joins the two by concatenation (`resolveAssetUrl`), which is why the scope rides in the
/// path and not in a query string.
///
/// Tenant and conversation are base64url here because they are path segments: a tenant is whatever
/// the sign-in provider says it is and a conversation id is whatever the client sent (#236), and
/// either may contain a slash. The encoding is for path safety only — it carries no authority. The
/// route behind it is gated by `require_admin` and, per blob, by [`blob_is_linked`].
pub fn asset_base(project: &str, tenant: &str, conversation_id: &str) -> String {
    format!(
        "/ragbits/api/agents/{project}/assets/{}/{}",
        B64.encode(tenant),
        B64.encode(conversation_id)
    )
}

/// Read back one segment of what [`asset_base`] encoded.
pub fn decode_scope(segment: &str) -> Option<String> {
    B64.decode(segment).ok().and_then(|bytes| String::from_utf8(bytes).ok())
}

/// Whether this conversation may hand out this blob.
///
/// The record must carry a **link** for it — the server materialized those bytes for this
/// conversation — and not merely a **mention**, which is a ref that appears somewhere in payload
/// text and grants nothing (it exists so erase-time GC can see the reference). The constitution's
/// rule holds on this side exactly as it does on the agent's: blob access follows server-written
/// links, never transcript text. A conversation whose prompt quoted someone else's digest must not
/// become a way to read it.
pub fn blob_is_linked(
    store: &dyn AggregateStore,
    project: &str,
    tenant: &str,
    conversation_id: &str,
    digest: &str,
) -> Result<bool> {
    let reference = format!("{REF_SCHEME}{digest}");
    let key = [json!(tenant), json!(conversation_id), json!(reference)];
    let found = store.read_range(project, "core", "conversation_blobs", &key, None, 1)?;
    Ok(found
        .rows
        .first()
        .and_then(|row| row.value.get("link"))
        .and_then(Value::as_bool)
        .unwrap_or(false))
}

/// The replay payload. `owned: false` with `permission: "read"` is what the channel's replay
/// contract calls a read-only render: the operator is not the owner and this route never writes,
/// so the timeline renders without the affordances ownership carries.
fn payload(
    project: &str,
    tenant: &str,
    conversation_id: &str,
    conversation: &Value,
    turns: Vec<Value>,
    state: &str,
) -> Value {
    let field = |name: &str| conversation.get(name).cloned().unwrap_or(Value::Null);
    json!({
        "conversation_id": conversation_id,
        "tenant_id": tenant,
        "agent": project,
        "title": field("title"),
        "sdk": field("sdk"),
        "status": field("status"),
        "user_id": field("user_id"),
        "created_at": field("created_at"),
        "updated_at": field("updated_at"),
        "owned": false,
        "permission": "read",
        "turns": turns,
        // When the row records a removal, it travels with the state: a reader told only *that* a
        // transcript is gone still has to ask an operator when and under what policy.
        "content": {
            "state": state,
            "removed_at": field("replay_removed_at"),
            "removal_reason": field("replay_removal_reason"),
        },
        "asset_base": asset_base(project, tenant, conversation_id),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    use crate::aggregate::sqlite::SqliteStore;
    use crate::aggregate::{
        ApplyOutcome, EnvelopeKind, KeyColumn, KeyKind, RowWrite, TableSchema, TurnEnvelope,
        PRE_LEASE_GENERATION,
    };

    const PROJECT: &str = "billing";
    const TENANT: &str = "acme.example";
    const CONVERSATION: &str = "c1";

    fn key(names: &[(&str, KeyKind)]) -> Vec<KeyColumn> {
        names
            .iter()
            .map(|(name, kind)| KeyColumn { name: (*name).to_string(), kind: *kind })
            .collect()
    }

    fn table(name: &str, columns: &[(&str, KeyKind)]) -> TableSchema {
        TableSchema { module: "core".to_string(), table: name.to_string(), key: key(columns) }
    }

    /// A store holding exactly `rows`, registered under the same table shapes an instance declares.
    fn seeded(rows: Vec<RowWrite>) -> (tempfile::TempDir, SqliteStore) {
        let dir = tempfile::tempdir().expect("tempdir");
        let store = SqliteStore::open(&dir.path().join("aggregate.sqlite3")).expect("open");
        store
            .ensure_tables(
                PROJECT,
                &[
                    table(
                        "conversations",
                        &[("tenant", KeyKind::Str), ("conversation_id", KeyKind::Str)],
                    ),
                    table(
                        "agui_events",
                        &[
                            ("tenant", KeyKind::Str),
                            ("conversation_id", KeyKind::Str),
                            ("seq", KeyKind::Int),
                        ],
                    ),
                    table(
                        "conversation_blobs",
                        &[
                            ("tenant", KeyKind::Str),
                            ("conversation_id", KeyKind::Str),
                            ("blob_ref", KeyKind::Str),
                        ],
                    ),
                ],
            )
            .expect("ensure_tables");
        store
            .apply_turn(
                PROJECT,
                &TurnEnvelope {
                    turn_id: "t1".to_string(),
                    kind: EnvelopeKind::Turn,
                    tenant: TENANT.to_string(),
                    conversation_id: Some(CONVERSATION.to_string()),
                    instance_id: "i1".to_string(),
                    lease_generation: PRE_LEASE_GENERATION,
                    seq: Some(1),
                    rows,
                    blob_refs: Vec::new(),
                },
            )
            .expect("apply_turn");
        (dir, store)
    }

    fn conversation_row(status: &str) -> RowWrite {
        RowWrite {
            table: "core/conversations".to_string(),
            key: vec![json!(TENANT), json!(CONVERSATION)],
            value: Some(json!({
                "sdk": "claude", "user_id": "ada", "agent_id": "billing",
                "status": status, "title": "spend last week",
                "created_at": "2026-08-20T12:00:00+00:00",
                "updated_at": "2026-08-20T12:05:00+00:00",
            })),
        }
    }

    fn stored_event(seq: i64, turn_index: i64, event: Value) -> RowWrite {
        let event_type = event.get("type").and_then(Value::as_str).unwrap_or("").to_string();
        RowWrite {
            table: "core/agui_events".to_string(),
            key: vec![json!(TENANT), json!(CONVERSATION), json!(seq)],
            value: Some(json!({
                "turn_index": turn_index,
                "run_id": "r1",
                "event_type": event_type,
                "event": event,
                "created_at": "2026-08-20T12:00:00+00:00",
            })),
        }
    }

    fn read_it(store: &SqliteStore) -> Option<Value> {
        read(store, PROJECT, TENANT, CONVERSATION).expect("read")
    }

    /// Conversation rows for the listing tests: one per `(id, last activity)`, owner `ada`.
    fn dated(rows: &[(&str, &str)]) -> Vec<RowWrite> {
        rows.iter()
            .map(|(id, updated)| RowWrite {
                table: "core/conversations".to_string(),
                key: vec![json!(TENANT), json!(*id)],
                value: Some(json!({
                    "sdk": "claude", "user_id": "ada", "status": "active", "title": *id,
                    "created_at": "2026-08-20T12:00:00+00:00", "updated_at": *updated,
                })),
            })
            .collect()
    }

    /// The conversation ids a listing answered with, in the order it answered.
    fn ids(payload: &Value) -> Vec<&str> {
        payload["conversations"]
            .as_array()
            .unwrap()
            .iter()
            .map(|row| row["conversation_id"].as_str().unwrap())
            .collect()
    }

    /// An id the aggregate has never seen is not an empty conversation. The route turns this into
    /// a 404; answering with a readable-but-blank transcript would tell an operator a conversation
    /// exists and is empty, which is a different fact.
    #[test]
    fn an_unknown_conversation_reads_as_nothing_at_all() {
        let (_dir, store) = seeded(vec![conversation_row("active")]);

        assert!(read(&store, PROJECT, TENANT, "no-such-id").expect("read").is_none());
        assert!(read(&store, PROJECT, "other.example", CONVERSATION).expect("read").is_none());
    }

    /// Erasure swept the content on both sides and left the row as a gravestone (ADR 0041). Saying
    /// so is the whole point: the events read empty either way, and only the row knows which.
    #[test]
    fn an_erased_conversation_says_so_rather_than_replaying_nothing() {
        let (_dir, store) = seeded(vec![conversation_row("deleted")]);

        let payload = read_it(&store).expect("a gravestone is still a row");
        assert_eq!(payload["content"]["state"], json!(STATE_ERASED));
        assert_eq!(payload["turns"].as_array().unwrap().len(), 0);
    }

    /// A conversation whose replay a retention purge deleted, and one nobody has spoken in, are the
    /// same row today: `status` stays `active` and no marker records the purge. Both report
    /// `no-content`, which is honest about what is here and silent about why — the gap the purge
    /// marker closes next.
    #[test]
    fn a_conversation_with_no_stored_events_reports_no_content() {
        let (_dir, store) = seeded(vec![conversation_row("active")]);

        let payload = read_it(&store).expect("row");
        assert_eq!(payload["content"]["state"], json!(STATE_NO_CONTENT));
        assert_eq!(payload["turns"].as_array().unwrap().len(), 0);
    }

    /// The marker is the difference between "nobody spoke here" and "a policy took what they
    /// said". Both leave an empty event range; only the row can tell them apart (ADR 0061).
    #[test]
    fn a_purged_conversation_names_the_purge_that_emptied_it() {
        let mut row = conversation_row("active");
        let value = row.value.as_mut().unwrap().as_object_mut().unwrap();
        value.insert("title".to_string(), Value::Null);
        value.insert("replay_removed_at".to_string(), json!("2026-08-25T03:00:00+00:00"));
        value.insert("replay_removal_reason".to_string(), json!("retention"));
        let (_dir, store) = seeded(vec![row]);

        let payload = read_it(&store).expect("row");
        assert_eq!(payload["content"]["state"], json!(STATE_PURGED));
        assert_eq!(payload["content"]["removal_reason"], json!("retention"));
        assert_eq!(payload["content"]["removed_at"], json!("2026-08-25T03:00:00+00:00"));
    }

    /// A purged conversation someone came back to. The surviving turns are real and are shown —
    /// but a transcript that begins at turn 20 with no word about the first nineteen reads as a
    /// whole conversation that started there, which is a claim the record does not make.
    #[test]
    fn a_conversation_purged_and_then_used_again_is_partial() {
        let mut row = conversation_row("active");
        let value = row.value.as_mut().unwrap().as_object_mut().unwrap();
        value.insert("replay_removed_at".to_string(), json!("2026-08-25T03:00:00+00:00"));
        value.insert("replay_removal_reason".to_string(), json!("retention"));
        let (_dir, store) = seeded(vec![row, stored_event(40, 20, user_message("still there?"))]);

        let payload = read_it(&store).expect("row");
        assert_eq!(payload["content"]["state"], json!(STATE_PARTIAL));
        assert_eq!(payload["turns"].as_array().unwrap().len(), 1);
    }

    /// The whole path, over a real record: rows keyed by an integer `seq` come back in numeric
    /// order, which is what makes the fold's turn ordering meaningful.
    #[test]
    fn a_stored_conversation_replays_in_the_order_its_events_were_written() {
        let (_dir, store) = seeded(vec![
            conversation_row("active"),
            stored_event(1, 0, user_message("first")),
            stored_event(2, 0, json!({"type": "TEXT_MESSAGE_START", "messageId": "m1"})),
            // Past the single digits, so a lexicographic key order would put this before `2`.
            stored_event(10, 1, user_message("second")),
        ]);

        let payload = read_it(&store).expect("row");
        assert_eq!(payload["content"]["state"], json!(STATE_READABLE));
        assert_eq!(payload["permission"], json!("read"));
        assert_eq!(payload["owned"], json!(false));
        let turns = payload["turns"].as_array().unwrap();
        assert_eq!(turns.len(), 2);
        assert_eq!(turns[0]["user"]["content"], json!("first"));
        assert_eq!(turns[0]["events"].as_array().unwrap().len(), 1);
        assert_eq!(turns[1]["user"]["content"], json!("second"));
    }

    /// The record names its own projects. Enumerating the launcher's registry instead would lose
    /// exactly the project whose registration was deleted — whose conversations are still here.
    #[test]
    fn the_record_can_name_the_projects_it_holds() {
        let (_dir, store) = seeded(vec![conversation_row("active")]);

        assert_eq!(store.projects().expect("projects"), vec![PROJECT.to_string()]);
    }

    /// Conversation keys sort by tenant, so the record's own order interleaves nothing: it hands
    /// back one tenant's whole history before the next tenant's newest. An operator opening the
    /// list wants the most recent thing anybody said, whoever they are.
    #[test]
    fn the_listing_is_ordered_by_last_activity_across_tenants() {
        let at = |tenant: &str, id: &str, updated: &str| RowWrite {
            table: "core/conversations".to_string(),
            key: vec![json!(tenant), json!(id)],
            value: Some(json!({
                "sdk": "claude", "user_id": "ada", "status": "active", "title": id,
                "created_at": "2026-08-20T12:00:00+00:00", "updated_at": updated,
            })),
        };
        let (_dir, store) = seeded(vec![
            at("acme.example", "old", "2026-08-20T09:00:00+00:00"),
            at("acme.example", "newest", "2026-08-26T09:00:00+00:00"),
            at("zeta.example", "middle", "2026-08-23T09:00:00+00:00"),
        ]);

        let payload =
            list(&store, PROJECT, &ListQuery { limit: 10, ..Default::default() }).expect("list");
        let ids: Vec<&str> = payload["conversations"]
            .as_array()
            .unwrap()
            .iter()
            .map(|row| row["conversation_id"].as_str().unwrap())
            .collect();
        assert_eq!(ids, vec!["newest", "middle", "old"]);
        assert_eq!(payload["total"], json!(3));
    }

    /// Content leaves a conversation only in ways the record keeps: a purge marks the row, an
    /// erasure removes it. So the list can name the first and call the rest readable — what it must
    /// never do is invent a third answer for a row that says nothing.
    #[test]
    fn the_listing_reports_only_the_removals_the_row_records() {
        let mut purged = conversation_row("active");
        purged.key = vec![json!(TENANT), json!("swept")];
        let value = purged.value.as_mut().unwrap().as_object_mut().unwrap();
        value.insert("replay_removed_at".to_string(), json!("2026-08-25T03:00:00+00:00"));
        let (_dir, store) = seeded(vec![conversation_row("active"), purged]);

        let payload =
            list(&store, PROJECT, &ListQuery { limit: 10, ..Default::default() }).expect("list");
        let state = |id: &str| -> String {
            payload["conversations"]
                .as_array()
                .unwrap()
                .iter()
                .find(|row| row["conversation_id"] == json!(id))
                .unwrap_or_else(|| panic!("no row for {id}"))["content"]
                .as_str()
                .unwrap()
                .to_string()
        };
        assert_eq!(state(CONVERSATION), STATE_LISTED_READABLE);
        assert_eq!(state("swept"), STATE_PURGED);
    }

    /// A conversation somebody erased stays on the list, marked, with nothing behind it. Dropping
    /// it would take a row out of an operator's panel without a word — the complaint that ADR 0063
    /// answers — and would make an erased conversation look like one that never existed.
    #[test]
    fn an_erased_conversation_is_listed_rather_than_hidden() {
        let mut gravestone = conversation_row("deleted");
        gravestone.key = vec![json!(TENANT), json!("gone")];
        let (_dir, store) = seeded(vec![conversation_row("active"), gravestone]);

        let payload =
            list(&store, PROJECT, &ListQuery { limit: 10, ..Default::default() }).expect("list");
        let state = |id: &str| -> String {
            payload["conversations"]
                .as_array()
                .unwrap()
                .iter()
                .find(|row| row["conversation_id"] == json!(id))
                .unwrap_or_else(|| panic!("no row for {id}"))["content"]
                .as_str()
                .unwrap()
                .to_string()
        };
        assert_eq!(state("gone"), STATE_ERASED);
        assert_eq!(state(CONVERSATION), STATE_LISTED_READABLE);
    }

    /// The other half of the same guarantee, one layer down: the `erase` command clears the scope
    /// here and then writes what the erase kept, so the row an operator still sees is the
    /// gravestone the instance is holding — and nothing of the transcript is behind it (ADR 0063).
    #[test]
    fn an_erase_keeps_the_rows_its_command_carries() {
        let (_dir, store) = seeded(vec![
            conversation_row("active"),
            stored_event(1, 0, json!({"type": "TEXT_MESSAGE_CONTENT", "delta": "hello"})),
        ]);
        let mut gravestone = conversation_row("deleted");
        gravestone.value = Some(json!({
            "sdk": null, "user_id": null, "agent_id": null, "status": "deleted",
            "title": null, "created_at": "2026-08-20T12:00:00+00:00",
            "updated_at": "2026-08-20T12:05:00+00:00",
        }));

        let outcome = store
            .apply_turn(
                PROJECT,
                &TurnEnvelope {
                    turn_id: "e1".to_string(),
                    kind: EnvelopeKind::Erase,
                    tenant: TENANT.to_string(),
                    conversation_id: Some(CONVERSATION.to_string()),
                    instance_id: "i1".to_string(),
                    lease_generation: PRE_LEASE_GENERATION,
                    seq: None,
                    rows: vec![gravestone],
                    blob_refs: Vec::new(),
                },
            )
            .expect("apply erase");
        assert!(matches!(outcome, ApplyOutcome::Applied { .. }), "{outcome:?}");

        let payload =
            list(&store, PROJECT, &ListQuery { limit: 10, ..Default::default() }).expect("list");
        let rows = payload["conversations"].as_array().unwrap();
        assert_eq!(rows.len(), 1, "the erased conversation is still on the list");
        assert_eq!(rows[0]["content"], json!(STATE_ERASED));
        assert_eq!(rows[0]["user_id"], json!(null), "the gravestone identifies nobody");

        let replay = read(&store, PROJECT, TENANT, CONVERSATION).expect("read").expect("a row");
        assert_eq!(replay["content"]["state"], json!(STATE_ERASED));
        assert!(
            replay["turns"].as_array().unwrap().is_empty(),
            "the transcript went with the erase"
        );
    }

    /// A page is a window on the filtered set, and `total` describes that set rather than the
    /// window — otherwise an operator on page three has no way to know whether there is a page
    /// four, and "1–50 of 50" would be all any listing could ever say.
    #[test]
    fn a_page_reports_the_size_of_the_whole_filtered_set() {
        let (_dir, store) = seeded(dated(&[
            ("a", "2026-08-20T09:00:00+00:00"),
            ("b", "2026-08-21T09:00:00+00:00"),
            ("c", "2026-08-22T09:00:00+00:00"),
        ]));

        let page = |offset: usize| {
            list(&store, PROJECT, &ListQuery { offset, limit: 2, ..Default::default() })
                .expect("list")
        };
        let first = page(0);
        assert_eq!(ids(&first), vec!["c", "b"]);
        assert_eq!(first["total"], json!(3));
        let second = page(2);
        assert_eq!(ids(&second), vec!["a"]);
        assert_eq!(second["total"], json!(3));
    }

    /// The filter runs over the record, not over the page. Filtered in the browser instead, a
    /// window older than the newest page would come back empty and read as "nothing happened
    /// then" — the one answer a listing must never give by accident.
    #[test]
    fn a_window_reaches_conversations_no_page_would_have_shown() {
        let (_dir, store) = seeded(dated(&[
            ("ancient", "2026-01-05T09:00:00+00:00"),
            ("recent-1", "2026-08-21T09:00:00+00:00"),
            ("recent-2", "2026-08-22T09:00:00+00:00"),
        ]));

        // A page of one would only ever carry `recent-2`; the window still finds January.
        let found = list(
            &store,
            PROJECT,
            &ListQuery {
                from: "2026-01-01".to_string(),
                to: "2026-01-31".to_string(),
                limit: 1,
                ..Default::default()
            },
        )
        .expect("list");
        assert_eq!(ids(&found), vec!["ancient"]);
        assert_eq!(found["total"], json!(1));
    }

    /// The hours bound the time of day within each day of the range, not one continuous stretch:
    /// "the 20th to the 22nd, 09:00–17:00" is three working days.
    #[test]
    fn the_hours_apply_within_every_day_of_the_range() {
        let (_dir, store) = seeded(dated(&[
            ("in-hours", "2026-08-21T10:00:00+00:00"),
            ("at-night", "2026-08-21T03:00:00+00:00"),
        ]));

        let shift = ListQuery {
            from: "2026-08-20".to_string(),
            to: "2026-08-22".to_string(),
            from_hour: "09:00".to_string(),
            to_hour: "17:00".to_string(),
            limit: 10,
            ..Default::default()
        };
        assert_eq!(ids(&list(&store, PROJECT, &shift).expect("list")), vec!["in-hours"]);
    }

    /// The caller's calendar, not UTC's: an evening conversation in a positive offset belongs to
    /// the next day for the person reading, and a filter that disagreed would hide it.
    #[test]
    fn the_window_is_read_in_the_callers_timezone() {
        let (_dir, store) = seeded(dated(&[("late", "2026-08-21T23:30:00+00:00")]));

        let on = |day: &str, tz: i64| {
            let found = list(
                &store,
                PROJECT,
                &ListQuery {
                    from: day.to_string(),
                    to: day.to_string(),
                    tz_offset_minutes: tz,
                    limit: 10,
                    ..Default::default()
                },
            )
            .expect("list");
            found["total"].as_i64().unwrap()
        };
        assert_eq!(on("2026-08-21", 0), 1);
        // Two hours east, the same instant is half past one on the 22nd.
        assert_eq!(on("2026-08-22", 120), 1);
        assert_eq!(on("2026-08-21", 120), 0);
    }

    /// Search is a filter like any other, so it runs over the record too.
    #[test]
    fn search_matches_the_id_the_title_or_the_owner() {
        let (_dir, store) = seeded(dated(&[("flights-to-tokyo", "2026-08-21T09:00:00+00:00")]));

        let hits = |term: &str| {
            list(
                &store,
                PROJECT,
                &ListQuery { search: term.to_string(), limit: 10, ..Default::default() },
            )
            .expect("list")["total"]
                .as_i64()
                .unwrap()
        };
        assert_eq!(hits("TOKYO"), 1); // the id, case-insensitively
        assert_eq!(hits("ada"), 1); // the owner
        assert_eq!(hits("nothing like it"), 0);
    }

    /// The rule blob access has always followed: a *link* is the server saying it materialized
    /// these bytes for this conversation; a *mention* is a ref that appeared in text. A prompt
    /// quoting someone else's digest must not become a way to read their file.
    #[test]
    fn a_mentioned_blob_is_not_served_where_a_linked_one_is() {
        let linked = "a".repeat(64);
        let mentioned = "b".repeat(64);
        let blob_row = |digest: &str, link: bool| RowWrite {
            table: "core/conversation_blobs".to_string(),
            key: vec![json!(TENANT), json!(CONVERSATION), json!(format!("{REF_SCHEME}{digest}"))],
            value: Some(
                json!({"link": link, "mention": !link, "created_at": "2026-08-20T12:00:00+00:00"}),
            ),
        };
        let (_dir, store) = seeded(vec![
            conversation_row("active"),
            blob_row(&linked, true),
            blob_row(&mentioned, false),
        ]);

        let linked_of = |digest: &str| {
            blob_is_linked(&store, PROJECT, TENANT, CONVERSATION, digest).expect("gate")
        };
        assert!(linked_of(&linked));
        assert!(!linked_of(&mentioned));
        // A digest this conversation never referenced at all is refused the same way.
        assert!(!linked_of(&"c".repeat(64)));
    }

    fn event_row(seq: i64, turn_index: i64, event: Value) -> RowRead {
        let event_type = event.get("type").and_then(Value::as_str).unwrap_or("").to_string();
        RowRead {
            key: vec![json!("t"), json!("c1"), json!(seq)],
            value: json!({
                "turn_index": turn_index,
                "run_id": "r1",
                "event_type": event_type,
                "event": event,
                "created_at": "2026-08-20T12:00:00+00:00",
            }),
            turn_id: format!("turn-{turn_index}"),
        }
    }

    fn user_message(text: &str) -> Value {
        json!({"type": "CUSTOM", "name": USER_MESSAGE_EVENT, "value": {"content": text}})
    }

    /// The user's input is stored as an event and replayed as a field. A turn that kept it in
    /// `events` would render the question twice — once as the channel's user bubble, once as a
    /// custom event card — and a turn that dropped it would render an answer to nothing.
    #[test]
    fn the_user_message_event_becomes_the_turns_user_field() {
        let turns = fold_turns(vec![
            event_row(1, 0, user_message("how much did we spend?")),
            event_row(2, 0, json!({"type": "TEXT_MESSAGE_START", "messageId": "m1"})),
        ]);

        assert_eq!(turns.len(), 1);
        assert_eq!(turns[0]["user"]["content"], json!("how much did we spend?"));
        assert_eq!(turns[0]["events"].as_array().unwrap().len(), 1);
        assert_eq!(turns[0]["events"][0]["type"], json!("TEXT_MESSAGE_START"));
    }

    /// Turns appear in the order their first event was written, not in `turn_index` order. The two
    /// agree today; ordering by the stored sequence is what keeps them agreeing if a turn is ever
    /// numbered out of band (a takeover renumbers from the lease's last replicated sequence).
    #[test]
    fn turns_keep_the_order_their_events_were_stored_in() {
        let turns = fold_turns(vec![
            event_row(1, 0, user_message("first")),
            event_row(2, 1, user_message("second")),
            event_row(3, 0, json!({"type": "TEXT_MESSAGE_END", "messageId": "m1"})),
        ]);

        assert_eq!(turns.len(), 2);
        assert_eq!(turns[0]["turn_index"], json!(0));
        assert_eq!(turns[1]["turn_index"], json!(1));
        // The late event still lands on the turn it belongs to, not on a duplicate.
        assert_eq!(turns[0]["events"].as_array().unwrap().len(), 1);
    }

    /// The asset scope survives a conversation id containing a slash — the shape #236 says a read
    /// route cannot carry in a path segment, and the whole reason the scope is encoded at all.
    #[test]
    fn the_asset_base_round_trips_an_id_containing_a_slash() {
        let base = asset_base("billing", "acme.example", "tenant/acme/session-7");

        let mut segments = base.rsplit('/');
        let conversation = decode_scope(segments.next().unwrap()).unwrap();
        let tenant = decode_scope(segments.next().unwrap()).unwrap();
        assert_eq!(conversation, "tenant/acme/session-7");
        assert_eq!(tenant, "acme.example");
        assert!(base.starts_with("/ragbits/api/agents/billing/assets/"));
    }

    /// A turn the user never spoke on — an epilogue, a tool-only turn — still replays. Skipping it
    /// would silently drop assistant output from the transcript an operator is reading.
    #[test]
    fn a_turn_without_a_user_message_still_replays_its_events() {
        let turns = fold_turns(vec![event_row(
            1,
            0,
            json!({"type": "TEXT_MESSAGE_START", "messageId": "m"}),
        )]);

        assert_eq!(turns.len(), 1);
        assert_eq!(turns[0]["user"], Value::Null);
        assert_eq!(turns[0]["events"].as_array().unwrap().len(), 1);
    }
}
