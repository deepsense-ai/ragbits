//! Locking an operator out of a launcher without waiting for the identity provider.
//!
//! `ragbits login` stores IdP tokens in `credentials.toml` (0600) in the ragbits home (@nb/adr/0034).
//! A token lifted off that disk is an Administrator session — able to register projects and
//! trigger image rebuilds, which is to say run code in the cluster (@nb/adr/0033) — and there was
//! nothing the launcher could do about it. Deprovisioning at the IdP is the real fix and is
//! someone else's console, on someone else's timescale; until then the launcher had no answer.
//!
//! ## Why this denies a subject rather than revoking a token
//!
//! The launcher never sees the token. The authenticating edge validates it and injects identity
//! headers, and `crate::admin_auth` trusts those headers from a configured proxy (@nb/adr/0029).
//! So there is no `jti` to blacklist and no `iat` to compare a `not_before` against — the only
//! thing the launcher is ever told is *who the edge says this is*.
//!
//! That turns out to be the more useful thing to key on anyway. Denying the subject covers every
//! token that subject holds, on every device, at once — which is the actual shape of "a laptop
//! was stolen", where nobody knows how many sessions are live. The cost is that it locks the
//! legitimate operator out too, until they are restored. For a break-glass control that is the
//! correct trade: the point is to stop the bleeding, not to be subtle.
//!
//! ## Why it is loopback-only
//!
//! Revocation is deliberately *not* reachable through the remote admin API, even for an
//! authenticated administrator. If it were, the stolen credential could use it — to un-revoke
//! itself the moment it was cut off, or to lock out every real operator. Requiring a caller on
//! the launcher's own host (the CLI, or `kubectl exec`) means breaking the glass needs strictly
//! more access than the thing being broken, which is the property that makes it worth having.
//!
//! **That restriction is proven from the connection, never from a name.** `AdminPrincipal.subject`
//! is whatever the edge put in `user_header`, and `trustedProxies` is a range where any host can
//! mint operator identities — so an edge-asserted `local-admin` would otherwise walk straight into
//! the routes this module exists to keep it out of, and, if this list special-cased that string,
//! could never be revoked either. `crate::admin_auth` stamps an unforgeable
//! [`crate::admin_auth::LoopbackPeer`] from the peer address instead, and nothing here treats any
//! subject as privileged: every edge-asserted identity is deniable, whatever it calls itself.

use std::collections::BTreeSet;

use anyhow::Result;

use crate::registry::Registry;

/// Registry meta key holding the denied subjects, as a JSON array.
///
/// One key rather than a table: this list is operators, not users — a handful of entries, read on
/// every administration request and written by hand at 3am. A JSON array in the same meta table
/// the signing key lives in keeps the whole feature to one read.
const KEY: &str = "revoked_admin_subjects";

/// Every currently denied subject.
pub fn denied(registry: &Registry) -> Result<BTreeSet<String>> {
    parse(&registry.meta(KEY)?.unwrap_or_default())
}

/// A meta value we cannot parse must not fail open. Denying nobody because the list is corrupt is
/// precisely the outcome this module exists to prevent, so it is an error the caller surfaces.
fn parse(raw: &str) -> Result<BTreeSet<String>> {
    if raw.trim().is_empty() {
        return Ok(BTreeSet::new());
    }
    Ok(serde_json::from_str(raw)?)
}

/// Whether this subject is denied.
///
/// No subject is exempt. The loopback administrator is not spared by being named here — it is
/// spared because `crate::admin_auth` never asks about a loopback request in the first place.
pub fn is_denied(registry: &Registry, subject: &str) -> Result<bool> {
    Ok(denied(registry)?.contains(subject))
}

/// The subject a caller named, or an error if it is not one. Validation, kept apart from storage
/// so the API can answer 400 for a bad subject and 500 for a broken list.
pub fn valid_subject(subject: &str) -> Result<&str> {
    let subject = subject.trim();
    if subject.is_empty() {
        anyhow::bail!("a subject is required");
    }
    Ok(subject)
}

/// Deny `subject`. Returns whether this changed anything, so the CLI can tell "revoked" from
/// "already revoked" instead of implying it just did something.
pub fn revoke(registry: &Registry, subject: &str) -> Result<bool> {
    let subject = valid_subject(subject)?.to_owned();
    edit(registry, move |subjects| subjects.insert(subject))
}

/// Allow `subject` back in, once the IdP side has been dealt with.
pub fn restore(registry: &Registry, subject: &str) -> Result<bool> {
    let subject = subject.trim().to_owned();
    edit(registry, move |subjects| subjects.remove(&subject))
}

/// Read, change, and write the list inside one transaction.
///
/// Not read-then-write: two revocations arriving together would both read the same list and the
/// second commit would drop the first — silently, with both callers told they succeeded. That is
/// the list failing open during exactly the incident it exists for.
fn edit(registry: &Registry, change: impl FnOnce(&mut BTreeSet<String>) -> bool) -> Result<bool> {
    registry.update_meta(KEY, |raw| {
        let mut subjects = parse(raw.as_deref().unwrap_or_default())?;
        if !change(&mut subjects) {
            return Ok(None);
        }
        Ok(Some(serde_json::to_string(&subjects)?))
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    fn registry() -> (tempfile::TempDir, Registry) {
        let dir = tempfile::tempdir().unwrap();
        let registry = Registry::open_at(dir.path().join("registry.redb")).unwrap();
        (dir, registry)
    }

    #[test]
    fn a_fresh_launcher_denies_nobody() {
        let (_dir, registry) = registry();
        assert!(denied(&registry).unwrap().is_empty());
        assert!(!is_denied(&registry, "alice@example.com").unwrap());
    }

    #[test]
    fn a_revoked_subject_is_denied_and_can_be_restored() {
        let (_dir, registry) = registry();
        assert!(revoke(&registry, "alice@example.com").unwrap());
        assert!(is_denied(&registry, "alice@example.com").unwrap());
        // Someone else's session is untouched — this denies a person, not the launcher.
        assert!(!is_denied(&registry, "bob@example.com").unwrap());

        assert!(restore(&registry, "alice@example.com").unwrap());
        assert!(!is_denied(&registry, "alice@example.com").unwrap());
    }

    #[test]
    fn revoking_twice_reports_that_nothing_changed() {
        let (_dir, registry) = registry();
        assert!(revoke(&registry, "alice@example.com").unwrap());
        assert!(!revoke(&registry, "alice@example.com").unwrap());
        assert!(!restore(&registry, "never-seen").unwrap());
    }

    /// The denial has to outlive the process that made it, or a launcher restart is a way to undo
    /// a revocation — and restarts are exactly what an attacker with cluster access can cause.
    #[test]
    fn a_denial_survives_reopening_the_registry() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("registry.redb");
        {
            let registry = Registry::open_at(path.clone()).unwrap();
            revoke(&registry, "alice@example.com").unwrap();
        }
        let reopened = Registry::open_at(path).unwrap();
        assert!(is_denied(&reopened, "alice@example.com").unwrap());
    }

    /// No subject is privileged here. `local-admin` is a display name the edge can assert from
    /// `user_header`, so exempting it by string would have made an edge-asserted `local-admin`
    /// permanently un-revocable. The real loopback administrator is spared structurally instead —
    /// `admin_auth` never asks about a loopback request (see its `revocation_gate` tests).
    #[test]
    fn an_edge_asserted_local_admin_is_revocable_like_any_other_subject() {
        let (_dir, registry) = registry();
        assert!(revoke(&registry, "local-admin").unwrap());
        assert!(is_denied(&registry, "local-admin").unwrap());
    }

    /// Two revocations arriving together must both survive. Read-then-write would let the second
    /// commit drop the first while telling both callers they succeeded.
    #[test]
    fn concurrent_revocations_do_not_lose_each_other() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("registry.redb");
        let registry = std::sync::Arc::new(Registry::open_at(path).unwrap());
        let handles: Vec<_> = ["alice", "bob", "carol", "dave"]
            .into_iter()
            .map(|subject| {
                let registry = registry.clone();
                std::thread::spawn(move || revoke(&registry, subject).unwrap())
            })
            .collect();
        for handle in handles {
            assert!(handle.join().unwrap());
        }
        assert_eq!(denied(&registry).unwrap().len(), 4);
    }

    /// Whitespace around a pasted subject must not create a second entry that denies nobody.
    #[test]
    fn a_pasted_subject_is_trimmed() {
        let (_dir, registry) = registry();
        assert!(revoke(&registry, "  alice@example.com \n").unwrap());
        assert!(is_denied(&registry, "alice@example.com").unwrap());
        assert!(!revoke(&registry, "alice@example.com").unwrap());
    }

    #[test]
    fn an_empty_subject_is_refused() {
        let (_dir, registry) = registry();
        assert!(revoke(&registry, "   ").is_err());
    }

    /// A corrupt list must not read as "nobody is revoked".
    #[test]
    fn an_unparseable_list_is_an_error_not_an_empty_one() {
        let (_dir, registry) = registry();
        registry.update_meta(KEY, |_| Ok(Some("not json".into()))).unwrap();
        assert!(denied(&registry).is_err());
        assert!(is_denied(&registry, "alice@example.com").is_err());
    }
}
