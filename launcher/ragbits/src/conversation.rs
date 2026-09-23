//! How the console names a conversation of a project, and where its assets resolve.
//!
//! The record itself is the project host's (ADR 0127): the index, the transcript and the blobs are
//! read through `crate::console_source`, which asks the host and folds its answer. What stays on
//! the launcher is what only the launcher can know — the shape of the operator's query, and the
//! launcher-relative URL a rendered transcript resolves its attachments against.
//!
//! **A conversation is `(project, tenant, conversation_id)`.** A host serves one project and its
//! reads are cross-tenant (ADR 0022), and a conversation id is whatever the client sent (#236), so
//! the id alone names nothing; every entry point carries all three.

use base64::engine::general_purpose::URL_SAFE_NO_PAD as B64;
use base64::Engine;

/// Conversations returned by one page of the index when the caller names no size.
pub const PAGE_DEFAULT: usize = 50;
/// The most one page may ask for. A page is drawn on a screen; past this it is a data export,
/// which is a different route with different costs.
pub const PAGE_MAX: usize = 500;

/// How a blob reference is spelled in a stored event: `blob:<64 hex>` (`rb2.history.blobs`).
pub const REF_SCHEME: &str = "blob:";

/// What the caller wants out of the index: which conversations, and which slice of them.
///
/// Every filter is applied over the **whole** record before anything is cut into a page — on the
/// host, now, rather than here. The alternative — page first, filter in the browser — answers "no
/// conversations in April" with a straight face when April is simply older than the rows that
/// happened to be sent, and an operator has no way to tell that apart from the truth.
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
    /// Whether to ask the host to name each row's owner from the project's directory.
    ///
    /// The launcher's question to answer, not the host's: a signed token proves a call came from
    /// the launcher, never which operator is behind it, so "may this person be told who these
    /// people are" is decided where that person's permissions are known (ADR 0145). It is
    /// `project_users.read` — reading transcripts and reading the directory are two authorities,
    /// and whoever holds only the first still gets the page, with the ids it always carried.
    pub owners: bool,
}

/// The path the console hands the timeline as its asset base, so a stored `/blobs/<sha>` reference
/// in an event resolves to this launcher's operator route instead of the console's own origin. The
/// renderer joins the two by concatenation (`resolveAssetUrl`), which is why the scope rides in the
/// path and not in a query string.
///
/// Tenant and conversation are base64url here because they are path segments: a tenant is whatever
/// the sign-in provider says it is and a conversation id is whatever the client sent (#236), and
/// either may contain a slash. The encoding is for path safety only — it carries no authority. The
/// route behind it is gated by `require_admin`, and the link rule behind each blob is the host's.
pub fn asset_base(project: &str, tenant: &str, conversation_id: &str) -> String {
    format!("/api/agents/{project}/assets/{}/{}", B64.encode(tenant), B64.encode(conversation_id))
}

/// Read back one segment of what [`asset_base`] encoded.
pub fn decode_scope(segment: &str) -> Option<String> {
    B64.decode(segment).ok().and_then(|bytes| String::from_utf8(bytes).ok())
}

/// The digest an asset path segment names, with or without the `blob:` scheme — `None` for
/// anything that is not a 64-character lowercase sha256. Checked before the host is asked, so a
/// path that could never name a blob costs no round trip.
pub fn digest_of(reference: &str) -> Option<String> {
    let hex = reference.strip_prefix(REF_SCHEME).unwrap_or(reference);
    let ok =
        hex.len() == 64 && hex.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b));
    ok.then(|| hex.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn an_asset_scope_survives_a_slash_in_either_segment() {
        let base = asset_base("shop", "acme/eu", "thread/7");
        assert!(base.starts_with("/api/agents/shop/assets/"));
        let segments: Vec<&str> = base.rsplit('/').take(2).collect();
        assert_eq!(decode_scope(segments[1]).unwrap(), "acme/eu");
        assert_eq!(decode_scope(segments[0]).unwrap(), "thread/7");
    }

    #[test]
    fn a_malformed_scope_segment_decodes_to_nothing() {
        assert_eq!(decode_scope("not base64!"), None);
    }

    #[test]
    fn only_a_sha256_names_a_blob() {
        let hex = "a".repeat(64);
        assert_eq!(digest_of(&hex).as_deref(), Some(hex.as_str()));
        assert_eq!(digest_of(&format!("{REF_SCHEME}{hex}")).as_deref(), Some(hex.as_str()));
        assert_eq!(digest_of(&"A".repeat(64)), None);
        assert_eq!(digest_of(&"a".repeat(63)), None);
        assert_eq!(digest_of("../../etc/passwd"), None);
    }
}
