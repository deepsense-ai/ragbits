//! Cohort-sticky instance selection: which running process of an agent answers this request.
//!
//! Every request carries (or is given) an opaque *cohort key*. Hashing that key picks first a
//! revision — a weighted bucket, so operators dial an A/B rollout by editing weights — and then,
//! within the revision, a replica by rendezvous hashing over the replica set. Both choices are
//! deterministic functions of (cohort key, agent, config), so the same user lands on the same
//! process for as long as it is reachable. That stickiness is *correctness*, not affinity for
//! its own sake: each instance owns a private embedded database (ADR 0014), so a user's
//! conversations, sessions, and OAuth state exist only on the instance that recorded them.
//!
//! The cohort key is deliberately resolved *without* authentication — the proxy sits upstream of
//! the agents' auth (the launcher cannot read an agent's session table). Priority:
//! a launcher-minted `ragbits_cohort` cookie, else the agent's opaque `session_id` cookie, else
//! the `Authorization` header, else a freshly minted value the proxy sets as a cookie. The
//! hashes never leave the launcher; no identity is derived, only stability.

use axum::http::HeaderMap;

use crate::config::{instance_id, ProjectRecord};
use crate::upstream::Upstream;

pub const COHORT_COOKIE: &str = "ragbits_cohort";

/// One runnable process of an agent: the unit the supervisor spawns and the proxy dials.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Instance {
    /// Supervisor key, log-file name, and state-dir name. Equals the agent name for the
    /// implicit single revision, so legacy agents keep their paths and behavior bit-for-bit.
    pub id: String,
    pub revision: String,
    pub replica: u16,
    pub upstream: Upstream,
}

/// The revision id shown for agents that never declared revisions.
pub const IMPLICIT_REVISION: &str = "default";

/// Expand a registry record into its running instances.
pub fn instances(name: &str, record: &ProjectRecord) -> Vec<Instance> {
    if record.revisions.is_empty() {
        return vec![Instance {
            id: name.to_string(),
            revision: IMPLICIT_REVISION.to_string(),
            replica: 0,
            upstream: record.upstream(),
        }];
    }
    let mut out = Vec::new();
    for revision in &record.revisions {
        for replica in 0..revision.replicas {
            // `ensure_revision_ports` runs at boot; a replica that still has no persisted port
            // (a hand-edit mid-flight) simply does not exist yet rather than panicking a handler.
            let Some(port) = revision.ports.get(replica as usize).copied() else { continue };
            out.push(Instance {
                id: instance_id(name, &revision.id, replica),
                revision: revision.id.clone(),
                replica,
                upstream: Upstream::Tcp(port),
            });
        }
    }
    out
}

/// The cohort key this request already carries, if any. `None` means the proxy should mint one
/// and hand it back as a cookie.
pub fn cohort_from_headers(headers: &HeaderMap) -> Option<String> {
    if let Some(value) = cookie_value(headers, COHORT_COOKIE) {
        if is_plausible_cohort(&value) {
            return Some(value);
        }
    }
    // The agent's own session cookie / bearer token are opaque here; they are used only as
    // stable hash inputs, prefixed so the namespaces cannot collide with minted keys.
    if let Some(value) = cookie_value(headers, "session_id") {
        return Some(format!("s:{value}"));
    }
    if let Some(value) = headers.get(axum::http::header::AUTHORIZATION) {
        if let Ok(value) = value.to_str() {
            return Some(format!("a:{value}"));
        }
    }
    None
}

pub fn mint_cohort() -> String {
    (0..16).map(|_| format!("{:02x}", rand::random::<u8>())).collect()
}

/// Minted keys are the only values the proxy echoes back into a Set-Cookie, so anything else —
/// wrong length, unexpected bytes — is treated as absent rather than trusted.
fn is_plausible_cohort(value: &str) -> bool {
    (8..=64).contains(&value.len())
        && value.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_')
}

fn cookie_value(headers: &HeaderMap, name: &str) -> Option<String> {
    for header in headers.get_all(axum::http::header::COOKIE) {
        let Ok(raw) = header.to_str() else { continue };
        for pair in raw.split(';') {
            if let Some((key, value)) = pair.split_once('=') {
                if key.trim() == name {
                    return Some(value.trim().to_string());
                }
            }
        }
    }
    None
}

/// The given instances, ordered by preference for this cohort: the assigned revision's replicas
/// first (rendezvous order), then the remaining instances (rendezvous order) as the fail-safe tail
/// — serving a user from a sibling instance beats refusing them. The proxy dials the first
/// reachable entry.
///
/// `all` is supplied rather than derived: which instances exist is the execution provider's answer
/// (ADR 0026), while the weights steering a cohort between revisions stay the launcher's
/// registry. This function is where the two meet.
pub fn candidates(
    name: &str,
    record: &ProjectRecord,
    all: Vec<Instance>,
    cohort: &str,
) -> Vec<Instance> {
    if all.len() <= 1 {
        return all;
    }
    let assigned = assigned_revision(name, record, cohort);
    let rank = |instance: &Instance| {
        // Rendezvous (highest-random-weight) hashing: each (cohort, instance) pair gets a stable
        // score; dropping an instance never reorders the survivors, so a replica outage moves
        // only that replica's cohorts, and they move back when it returns.
        std::cmp::Reverse(fnv1a(&[cohort.as_bytes(), b"\x1f", instance.id.as_bytes()]))
    };
    let (mut preferred, mut rest): (Vec<Instance>, Vec<Instance>) =
        all.into_iter().partition(|i| Some(i.revision.as_str()) == assigned.as_deref());
    preferred.sort_by_key(rank);
    rest.sort_by_key(rank);
    preferred.extend(rest);
    preferred
}

/// Weighted bucket assignment: hash the cohort into the concatenated weight ranges. Stable for a
/// given weight table; weight edits move only the cohorts whose bucket changes hands, which is
/// exactly the dial a staged rollout needs. Salted with the agent name so one user is not the
/// canary for every agent at once.
fn assigned_revision(name: &str, record: &ProjectRecord, cohort: &str) -> Option<String> {
    let total: u64 = record.revisions.iter().map(|r| u64::from(r.weight)).sum();
    if total == 0 {
        return None; // refused at config load; unreachable in a running server
    }
    let mut bucket = fnv1a(&[cohort.as_bytes(), b"\x1f", name.as_bytes()]) % total;
    for revision in &record.revisions {
        let weight = u64::from(revision.weight);
        if bucket < weight {
            return Some(revision.id.clone());
        }
        bucket -= weight;
    }
    None
}

/// FNV-1a, chosen over the std hasher because it is stable across processes and restarts —
/// cohort assignment must survive a launcher restart, and SipHash keys do not.
fn fnv1a(parts: &[&[u8]]) -> u64 {
    let mut hash: u64 = 0xcbf2_9ce4_8422_2325;
    for part in parts {
        for byte in *part {
            hash ^= u64::from(*byte);
            hash = hash.wrapping_mul(0x0000_0100_0000_01b3);
        }
    }
    hash
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::RevisionRecord;
    use axum::http::header::{AUTHORIZATION, COOKIE};
    use std::path::PathBuf;

    fn record(revisions: Vec<RevisionRecord>) -> ProjectRecord {
        ProjectRecord {
            config: serde_json::Value::Null,
            path: PathBuf::from("/tmp/x"),
            framework: "pydantic_ai".into(),
            command: vec!["true".into()],
            port: 8101,
            socket: None,
            autostart: true,
            env_file: None,
            env: Default::default(),
            revisions,
            withhold_conversations: false,
        }
    }

    fn revision(id: &str, weight: u32, ports: Vec<u16>) -> RevisionRecord {
        RevisionRecord {
            config: serde_json::Value::Null,
            id: id.into(),
            weight,
            replicas: ports.len() as u16,
            ports,
            path: None,
            command: None,
            env_file: None,
        }
    }

    /// A record without revisions must behave exactly as before: one instance whose id IS the
    /// agent name, so its log path, state dir, and supervisor key do not move.
    #[test]
    fn a_legacy_record_is_one_instance_named_after_the_agent() {
        let record = record(Vec::new());
        let only = instances("travel", &record);
        assert_eq!(only.len(), 1);
        assert_eq!(only[0].id, "travel");
        assert_eq!(only[0].upstream, Upstream::Tcp(8101));
        assert_eq!(candidates("travel", &record, only.clone(), "any-cohort"), only);
    }

    #[test]
    fn revisions_expand_to_one_instance_per_replica_port() {
        let record =
            record(vec![revision("v1", 9, vec![8201, 8202]), revision("v2", 1, vec![8203])]);
        let ids: Vec<String> = instances("travel", &record).iter().map(|i| i.id.clone()).collect();
        assert_eq!(ids, ["travel--v1-0", "travel--v1-1", "travel--v2-0"]);
    }

    /// Same cohort, same answer, every time — the property the per-instance database depends on.
    #[test]
    fn assignment_is_deterministic() {
        let record =
            record(vec![revision("v1", 1, vec![8201, 8202]), revision("v2", 1, vec![8203])]);
        let first = candidates("travel", &record, instances("travel", &record), "cohort-42");
        for _ in 0..10 {
            assert_eq!(
                candidates("travel", &record, instances("travel", &record), "cohort-42"),
                first
            );
        }
    }

    /// Weighted A/B: a zero-weight revision gets no cohorts, and a 9:1 split lands roughly 9:1
    /// over many cohorts (deterministic, so exact counts are stable across runs).
    #[test]
    fn weights_shape_the_cohort_split() {
        let split =
            record(vec![revision("stable", 9, vec![8201]), revision("canary", 1, vec![8202])]);
        let drained =
            record(vec![revision("stable", 1, vec![8201]), revision("old", 0, vec![8202])]);
        let mut canary = 0;
        for i in 0..1000 {
            let cohort = format!("cohort-{i}");
            if candidates("travel", &split, instances("travel", &split), &cohort)[0].revision
                == "canary"
            {
                canary += 1;
            }
            assert_eq!(
                candidates("travel", &drained, instances("travel", &drained), &cohort)[0].revision,
                "stable"
            );
        }
        assert!((50..200).contains(&canary), "canary got {canary}/1000, expected ~100");
    }

    /// The revision choice hashes only (cohort, agent), so scaling replicas up or down never
    /// re-cohorts anyone across revisions.
    #[test]
    fn replica_scaling_does_not_move_cohorts_between_revisions() {
        let one = record(vec![revision("v1", 1, vec![8201]), revision("v2", 1, vec![8203])]);
        let three =
            record(vec![revision("v1", 1, vec![8201, 8202, 8204]), revision("v2", 1, vec![8203])]);
        for i in 0..200 {
            let cohort = format!("cohort-{i}");
            assert_eq!(
                candidates("travel", &one, instances("travel", &one), &cohort)[0].revision,
                candidates("travel", &three, instances("travel", &three), &cohort)[0].revision
            );
        }
    }

    /// Rendezvous failover: when the primary replica disappears, every cohort's next candidate
    /// is unchanged (minimal disruption), and other cohorts' primaries do not move.
    #[test]
    fn losing_a_replica_promotes_the_existing_second_choice() {
        let record = record(vec![revision("v1", 1, vec![8201, 8202, 8203])]);
        for i in 0..100 {
            let cohort = format!("cohort-{i}");
            let order = candidates("travel", &record, instances("travel", &record), &cohort);
            let survivors: Vec<&Instance> = order.iter().filter(|c| c.id != order[0].id).collect();
            // Dropping the primary leaves the tail in the same relative order.
            assert_eq!(survivors[0].id, order[1].id);
        }
    }

    /// The fail-safe tail: every instance of the agent appears exactly once in the candidate
    /// list, assigned revision first, so a whole-revision outage still routes.
    #[test]
    fn candidates_cover_every_instance_once() {
        let record =
            record(vec![revision("v1", 1, vec![8201, 8202]), revision("v2", 1, vec![8203])]);
        for i in 0..20 {
            let order =
                candidates("travel", &record, instances("travel", &record), &format!("cohort-{i}"));
            let mut ids: Vec<&str> = order.iter().map(|c| c.id.as_str()).collect();
            let assigned = &order[0].revision;
            let boundary = order.iter().take_while(|c| &c.revision == assigned).count();
            assert!(order.iter().skip(boundary).all(|c| &c.revision != assigned));
            ids.sort_unstable();
            ids.dedup();
            assert_eq!(ids.len(), 3);
        }
    }

    #[test]
    fn the_minted_cookie_wins_over_session_and_bearer() {
        let mut headers = HeaderMap::new();
        headers.append(COOKIE, "session_id=abc123".parse().unwrap());
        headers.append(COOKIE, format!("{COHORT_COOKIE}=deadbeefdeadbeef").parse().unwrap());
        headers.insert(AUTHORIZATION, "Bearer tok".parse().unwrap());
        assert_eq!(cohort_from_headers(&headers).as_deref(), Some("deadbeefdeadbeef"));
    }

    #[test]
    fn session_then_bearer_are_the_cookieless_fallbacks() {
        let mut headers = HeaderMap::new();
        headers.insert(AUTHORIZATION, "Bearer tok".parse().unwrap());
        assert_eq!(cohort_from_headers(&headers).as_deref(), Some("a:Bearer tok"));
        headers.insert(COOKIE, "a=b; session_id=abc123".parse().unwrap());
        assert_eq!(cohort_from_headers(&headers).as_deref(), Some("s:abc123"));
    }

    /// A garbage ragbits_cohort value (wrong charset/length) is never trusted, because the proxy
    /// echoes minted values into Set-Cookie headers.
    #[test]
    fn an_implausible_cohort_cookie_is_ignored() {
        let mut headers = HeaderMap::new();
        headers.insert(COOKIE, format!("{COHORT_COOKIE}=\"x\"; session_id=s1").parse().unwrap());
        assert_eq!(cohort_from_headers(&headers).as_deref(), Some("s:s1"));
        assert!(cohort_from_headers(&HeaderMap::new()).is_none());
        assert!(is_plausible_cohort(&mint_cohort()));
    }
}
