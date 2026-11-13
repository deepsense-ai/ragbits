//! What users said about the answers they got — the shape of the console's reports query.
//!
//! Two extensions record it. `rb2-bugreports` writes one row per filed report; `rb2-feedback`
//! writes one row per rated message — a thumb, optionally a reason and a note — and its ratings are
//! owner-private on replay (ADR 0016), so nobody operating a deployment could answer "which
//! conversations got a thumbs down this week". The project's host reads both tables back and merges
//! them into one listing (`rb2.host.console_reads`), because they answer one question: what did
//! users say about this project, and which conversation were they saying it about.
//!
//! A host answers for its own project. The launcher asks each registered project's host and merges
//! the answers into the operator's page — see `crate::console_source::merge_reports`, which is also
//! where a project that could not be read becomes a notice beside the rows that did arrive rather
//! than an empty page. What lives here is only what the operator asked for.
//!
//! **`include_conversation` is a hint, not a gate.** It records that the filer wanted the team to
//! read the conversation, which is why the console shows a link only where it is set. It is not what
//! authorizes the read: the operator's own role is (ADR 0231), and that decision does not belong to
//! a checkbox on somebody's bug report.
//!
//! A filer may share only some messages (ADR 0180). The host's row then carries
//! `selected_message_count`, and the console shows "N messages selected" where it would have linked
//! the conversation, so a partial share is never presented as a whole one. The launcher passes a
//! row through as JSON and reads none of these fields, so nothing here changes with them.

/// How many reports one page carries when the caller names no limit, and the most it will carry
/// however large a limit it names. A report holds free text up to 10k characters, so a page is a
/// payload bound as much as a row bound.
pub const DEFAULT_LIMIT: usize = 50;
pub const PAGE_MAX: usize = 500;

/// The filters and the page an operator asked for. The window is the shared one the conversation
/// index uses, so the two listings cannot disagree about what a day between two hours means.
#[derive(Default, Clone)]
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
