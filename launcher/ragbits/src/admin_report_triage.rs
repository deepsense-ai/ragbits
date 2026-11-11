//! Where a filed report stands with the team, as the launcher holds it.
//!
//! `rb2-bugreports` writes every report with `status: "new"` and nothing has ever moved it: the
//! extension's own note calls triage the slice it left out, and the console's Reports page has said
//! in its header that it reads and does not write. This is that slice.
//!
//! **It lives on the launcher, not in the project.** A report is the project's record, read through
//! its host (ADR 0127); where that report *got to* is the operator's, and the operator's surface is
//! the console. Writing it into the project instead would put one team's decision inside one
//! project's database — unreachable while that project is stopped, which is the report that most
//! often needs answering, and unreachable at all for a project the launcher can no longer start.
//!
//! **The report is the project's, the triage is the operator's.** Nothing here can edit what
//! somebody filed; a row is only ever "where this got to", keyed by the report it is about. That
//! also makes the record safe to lose: delete this table and every report is still there, back at
//! `new`.
//!
//! Ratings have no row here and cannot get one. A thumb is a signal about an answer, not a piece of
//! work anyone accepts or declines (ADR 0016), and a lifecycle nobody can advance is chrome.
//!
//! The table is additive, so `SCHEMA_VERSION` stays where it is for the reason
//! `crate::admin_accounts` records: `check_schema` refuses *any* mismatch, and a bump would strand
//! every existing registry.

use std::collections::HashMap;

use crate::store::{ReadableTable, TableDefinition};
use anyhow::{bail, Result};

use crate::registry::Registry;

/// Table names carry their module, as every ragbits redb table does (ADR 0014). Values are JSON,
/// keyed by [`key`] — the project, tenant and report id that name one report.
const TRIAGE: TableDefinition<&str, &str> = TableDefinition::new("admin/report_triage");

/// The same tolerance `crate::admin_annotations` keeps, and for the same reason: a registry written
/// before this table existed has never opened it, and reading a table that was never created
/// errors. Reading it as empty is what makes the table additive.
macro_rules! read_table {
    ($txn:expr, $def:expr, $absent:expr) => {
        match $txn.open_table($def) {
            Ok(table) => table,
            Err(crate::store::TableError::TableDoesNotExist(_)) => return Ok($absent),
            Err(err) => return Err(err.into()),
        }
    };
}

/// A triage note is a sentence for the next operator, not a place to re-file the report.
const MAX_NOTE_LENGTH: usize = 500;

/// The status a report carries until somebody moves it — and what the extension already writes into
/// its own column, so an untriaged report reads the same either way.
pub const NEW: &str = "new";

/// The lifecycle, in the order it is worked and rendered: three open states, then the two ways a
/// report leaves the queue.
///
/// A closed set rather than free text, because this is a filter and a column header before it is a
/// label — "in progress", "in-progress" and "wip" as three different statuses would make the queue
/// unreadable exactly when it is long enough to matter. `declined` is spelled out rather than being
/// `done` with a note: "we are not doing this" is the answer a filer is owed, and a report closed
/// for the two different reasons is two different rows to an operator counting them.
pub const STATUSES: [&str; 5] = [NEW, "accepted", "in-progress", "done", "declined"];

/// Where one report got to, as stored and as served beside it.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct Triage {
    /// One of [`STATUSES`].
    pub status: String,
    /// Why it is where it is — optional, and the operator's own words.
    #[serde(default)]
    pub note: String,
    pub updated_at: String,
    /// The console subject that last moved it. Shown in the row: triage is a decision somebody
    /// made, and an unattributed decision is one nobody can ask about.
    pub updated_by: String,
}

/// What a write did, or why it did nothing. A refusal is an outcome rather than an error, the way
/// `admin_annotations::PutOutcome` treats its own: each is a sentence the console shows.
#[derive(Debug)]
pub enum SetOutcome {
    Saved(Triage),
    /// The status or the note is not one this launcher accepts. Operator-facing copy.
    Invalid(String),
}

/// The three parts that name one report. Together, because no two of them do: report ids are
/// allocated per tenant, and the project is part of the key a report was filed under.
#[derive(Clone, Copy, Debug)]
pub struct ReportRef<'a> {
    pub project: &'a str,
    pub tenant: &'a str,
    pub id: &'a str,
}

impl ReportRef<'_> {
    /// The stored key.
    ///
    /// Unit separators rather than a delimiter that could appear in the parts. A tenant id is a
    /// hostname-shaped string an agent chose and a project name is a DNS label, so a slash or a
    /// colon would be a guess about what they cannot contain; `\x1f` is the byte that exists to say
    /// "these are separate fields", and neither part can carry it.
    pub fn key(&self) -> String {
        format!("{}\u{1f}{}\u{1f}{}", self.project, self.tenant, self.id)
    }
}

/// Check a status against the lifecycle. Returned trimmed and lower-cased, so the console and a
/// `curl` reach the same row.
fn valid_status(status: &str) -> Result<String> {
    let status = status.trim().to_lowercase();
    if !STATUSES.contains(&status.as_str()) {
        bail!("status {status:?} is not one of: {}", STATUSES.join(", "));
    }
    Ok(status)
}

fn valid_note(note: &str) -> Result<String> {
    let note = note.trim();
    if note.chars().count() > MAX_NOTE_LENGTH {
        bail!("a triage note is at most {MAX_NOTE_LENGTH} characters");
    }
    Ok(note.to_string())
}

/// Every triage row this launcher holds, keyed by [`ReportRef::key`]. Named so the listing that
/// decorates itself with one can say what it is carrying.
pub type TriageIndex = HashMap<String, Triage>;

/// Every triage row this launcher holds, keyed by [`ReportRef::key`].
///
/// The whole table in one read, because the listing it decorates is itself a merge of every
/// project: a lookup per row would be one transaction per report, and the set is bounded by how
/// many reports an operator has actually touched rather than by how many exist.
pub fn all(registry: &Registry) -> Result<TriageIndex> {
    let txn = registry.database().begin_read()?;
    let table = read_table!(txn, TRIAGE, HashMap::new());
    let mut rows = TriageIndex::new();
    for entry in table.iter()? {
        let (key, value) = entry?;
        // A row this build cannot parse is skipped, not fatal: the listing beside it is still the
        // answer to the operator's question, and a triage record is never the only copy of anything.
        match serde_json::from_str::<Triage>(value.value()) {
            Ok(triage) => {
                rows.insert(key.value().to_string(), triage);
            }
            Err(err) => tracing::warn!(key = key.value(), "unreadable triage row: {err}"),
        }
    }
    Ok(rows)
}

/// Move one report, or refuse the status.
///
/// Last write wins, deliberately: two operators triaging the same report are agreeing about one
/// short word, and an optimistic-concurrency handle on a five-value enum would cost a reload to
/// resolve a conflict that a second click resolves. The document `admin_annotations` guards is the
/// other case — there, a lost write loses somebody's prompt.
pub fn set(
    registry: &Registry,
    report: ReportRef<'_>,
    status: &str,
    note: &str,
    subject: &str,
    now: &str,
) -> Result<SetOutcome> {
    let (status, note) = match (valid_status(status), valid_note(note)) {
        (Err(err), _) | (_, Err(err)) => return Ok(SetOutcome::Invalid(format!("{err:#}"))),
        (Ok(status), Ok(note)) => (status, note),
    };
    let triage =
        Triage { status, note, updated_at: now.to_string(), updated_by: subject.to_string() };
    let txn = registry.database().begin_write()?;
    {
        let mut table = txn.open_table(TRIAGE)?;
        table.insert(report.key().as_str(), serde_json::to_string(&triage)?.as_str())?;
    }
    txn.commit()?;
    Ok(SetOutcome::Saved(triage))
}

#[cfg(test)]
mod tests {
    use super::*;

    /// One report of the project every test here uses.
    fn billing(id: &str) -> ReportRef<'_> {
        ReportRef { project: "billing", tenant: "acme.example", id }
    }

    fn store() -> (tempfile::TempDir, Registry) {
        let dir = tempfile::tempdir().expect("tempdir");
        let registry = Registry::open_at(dir.path().join("registry.redb")).expect("registry");
        (dir, registry)
    }

    #[test]
    fn a_registry_that_was_never_written_to_reads_as_no_triage() {
        let (_dir, registry) = store();
        assert!(all(&registry).expect("read").is_empty());
    }

    #[test]
    fn a_saved_status_reads_back_under_its_report_key() {
        let (_dir, registry) = store();
        let outcome =
            set(&registry, billing("7"), "accepted", " on it ", "ada@corp", "2026-09-09T10:00:00Z")
                .expect("set");
        assert!(matches!(outcome, SetOutcome::Saved(_)));
        let rows = all(&registry).expect("read");
        let triage = rows.get(&billing("7").key()).expect("the row");
        assert_eq!(triage.status, "accepted");
        // Trimmed on the way in, so the column is not sorted or searched by somebody's whitespace.
        assert_eq!(triage.note, "on it");
        assert_eq!(triage.updated_by, "ada@corp");
    }

    #[test]
    fn a_second_write_replaces_the_first() {
        let (_dir, registry) = store();
        for status in ["accepted", "done"] {
            set(&registry, billing("7"), status, "", "ada@corp", "2026-09-09T10:00:00Z")
                .expect("set");
        }
        let rows = all(&registry).expect("read");
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[&billing("7").key()].status, "done");
    }

    #[test]
    fn a_status_outside_the_lifecycle_is_refused_and_stores_nothing() {
        let (_dir, registry) = store();
        let outcome =
            set(&registry, billing("7"), "wontfix", "", "ada@corp", "2026-09-09T10:00:00Z")
                .expect("set");
        match outcome {
            SetOutcome::Invalid(message) => assert!(message.contains("declined"), "{message}"),
            other => panic!("expected a refusal, got {other:?}"),
        }
        assert!(all(&registry).expect("read").is_empty());
    }

    #[test]
    fn a_status_is_matched_case_insensitively_and_stored_lower_case() {
        let (_dir, registry) = store();
        set(&registry, billing("7"), "In-Progress", "", "ada@corp", "2026-09-09T10:00:00Z")
            .expect("set");
        let rows = all(&registry).expect("read");
        assert_eq!(rows[&billing("7").key()].status, "in-progress");
    }

    #[test]
    fn an_oversized_note_is_refused() {
        let (_dir, registry) = store();
        let outcome = set(
            &registry,
            billing("7"),
            "accepted",
            &"x".repeat(MAX_NOTE_LENGTH + 1),
            "ada@corp",
            "2026-09-09T10:00:00Z",
        )
        .expect("set");
        assert!(matches!(outcome, SetOutcome::Invalid(_)));
        assert!(all(&registry).expect("read").is_empty());
    }

    #[test]
    fn a_tenant_holding_the_separators_neighbours_cannot_collide_with_another_key() {
        // The parts are joined by a byte neither can carry, so two different reports can never
        // produce one key — the property that makes a flat table safe here.
        let one = ReportRef { project: "a", tenant: "b\u{1e}c", id: "1" };
        let other = ReportRef { project: "a", tenant: "b", id: "\u{1e}c\u{1f}1" };
        assert_ne!(one.key(), other.key());
    }
}
