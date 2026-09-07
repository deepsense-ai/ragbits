//! Console accounts: the launcher's own administrators (proposed ADR 0067).
//!
//! Until this module the launcher held no identity of its own — a loopback peer was an
//! administrator by connection (ADR 0024) and a remote one by edge-injected headers. This is the
//! store behind the third way in: accounts with argon2id credentials and opaque sessions, kept in
//! the same `registry.redb` the project map lives in, under `admin/*` tables (ADR 0014).
//!
//! Three rules carried over from the project side's `rb2-auth`, for the same reasons:
//!
//! - **The credential is its own table, never a column on the account row** — the account row is
//!   what the console lists and serialises outward, and a hash living there is one `**row` from
//!   the wire (ADR 0047).
//! - **Hashing runs off the async runtime.** A memory-hard hash on the runtime stalls the proxy
//!   for every agent this launcher fronts. Callers use [`hash_password_blocking`] /
//!   [`verify_password_blocking`] through `spawn_blocking`.
//! - **The login throttle is checked before any hashing**, per subject and per source address, so
//!   the limit also bounds the argon2 work an unauthenticated caller can demand — and an absent
//!   subject is charged the same work a present one is ([`spend_absent_work`]).
//!
//! `SCHEMA_VERSION` stays `"1"`: these tables are additive, and `check_schema` refuses *any*
//! mismatch, so a bump would strand every existing registry. The recorded cost is that an older
//! launcher binary ignores these tables and restores unconditional loopback admin — a downgrade
//! is a privilege escalation, accepted because the binary is the trusted artifact.

use std::collections::HashMap;
use std::net::IpAddr;
use std::sync::{LazyLock, Mutex};
use std::time::{Duration, Instant};

use anyhow::{bail, Context, Result};
use argon2::password_hash::{PasswordHash, PasswordHasher, PasswordVerifier, SaltString};
use argon2::Argon2;
use base64::Engine;
use redb::{ReadableTable, TableDefinition};

use crate::registry::Registry;

/// Table names carry their module, as every ragbits redb table does (ADR 0014). Values are JSON.
const ACCOUNTS: TableDefinition<&str, &str> = TableDefinition::new("admin/accounts");
const CREDENTIALS: TableDefinition<&str, &str> = TableDefinition::new("admin/credentials");
const SESSIONS: TableDefinition<&str, &str> = TableDefinition::new("admin/sessions");
/// Key `{provider}\0{subject}` -> `{user_id, linked_at}` — one row per way a person can prove they
/// are `user_id` (ADR 0069). NUL-joined: neither half can contain it, so no pair can straddle.
const IDENTITIES: TableDefinition<&str, &str> = TableDefinition::new("admin/identities");
/// Key `{address}` -> `{subject, superseded_at?}` — every address that has ever named a console
/// account (ADR 0071). The console's account key is the operator-chosen subject, so unlike the
/// agent plane nothing is re-keyed here; this table is what lets an administrator whose address
/// changed at the issuer still link a *second* provider, which by address alone they could not.
///
/// A superseded row keeps pointing at its account: the address is not free for whoever the issuer
/// recycles it to, and it does not resolve by address either.
const ADDRESSES: TableDefinition<&str, &str> = TableDefinition::new("admin/addresses");
/// Key `{expires_at_ms:020}\t{session_id}` so the sweeper's range scan is ordered by expiry.
const SESSIONS_BY_EXPIRY: TableDefinition<&str, &str> =
    TableDefinition::new("admin/sessions_by_expiry");

/// The console session cookie, scoped `Path=/ragbits` — the console and its API both live there,
/// and every agent lives beside them on the same origin, so a root-scoped cookie rode along on
/// every agent request. The proxy strips it in both directions as well (`crate::proxy`): an agent
/// can neither read the operator's session nor set one (ADR 0070).
pub const SESSION_COOKIE: &str = "ragbits_admin_session";

/// The one-flow cookie that mirrors an OIDC `state` into the browser that began the sign-in
/// (ADR 0068). Short-lived and scoped to the callback path, but it is a security token: it is the
/// *whole* proof that the browser completing a flow is the one that started it, so the proxy
/// strips it in both directions exactly as it strips the session. An agent that could read it
/// would see a live state, and one that could set it could hand the operator a session belonging
/// to someone else (login CSRF).
pub const OIDC_STATE_COOKIE: &str = "ragbits_oidc_state";

/// Every cookie name that belongs to the console rather than to an agent.
///
/// `crate::proxy` filters both directions against this list rather than against one name each, so
/// a console cookie added later is defended by construction instead of by remembering to edit two
/// filters — which is exactly how `OIDC_STATE_COOKIE` came to be forwarded.
pub const CONSOLE_COOKIES: &[&str] = &[SESSION_COOKIE, OIDC_STATE_COOKIE];

/// Same lifetime as a project session (`rb2-auth`'s 24 hours): familiar to the operator, and no
/// launcher session outlives the day it was minted on.
const SESSION_TTL: Duration = Duration::from_secs(60 * 60 * 24);

/// The same lifetime the cookie's `Max-Age` carries — one constant, so the row and the browser
/// cannot disagree about when a session ends.
pub const SESSION_TTL_SECS: i64 = 60 * 60 * 24;

/// The seeded bootstrap credential. Bounded, not permanent: seeded only into an empty table, only
/// on a loopback bind, marked `must_change_password`, and a boot error off a non-loopback bind
/// while it stands (`crate::server`).
pub const BOOTSTRAP_SUBJECT: &str = "admin";
pub const BOOTSTRAP_PASSWORD: &str = "admin";

/// Password bounds, matching the project side (`ragbits_auth.credentials`): length-only on purpose —
/// composition rules push people to predictable substitutions. The seeded default is exempt by
/// construction (it is written as a hash, not through validation).
pub const MIN_PASSWORD_LENGTH: usize = 12;
pub const MAX_PASSWORD_LENGTH: usize = 1024;

// --- roles -------------------------------------------------------------------------------------

/// A console role: launcher-wide, closed set, compared exhaustively at the route gate
/// (`crate::admin_auth`).
///
/// The first role ragbits itself compares. A *project* role stays agent vocabulary that nothing in
/// ragbits compares (ADR 0024) — the two never cross: this one opens console routes, that one rides
/// to the agent as `UserContext.groups`.
///
/// Declaration order is privilege order (`Viewer < Manager < Admin`), and the derived `Ord` is the
/// gate's comparison.
#[derive(
    Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, serde::Serialize, serde::Deserialize,
)]
#[serde(rename_all = "lowercase")]
pub enum Role {
    /// Read the console: overview, analytics, project users, logs.
    Viewer,
    /// Also operate: start/stop agents, manage project users, save layouts.
    Manager,
    /// Also govern: register/delete agents, manage console accounts.
    Admin,
}

// --- rows --------------------------------------------------------------------------------------

/// A console account as stored and as listed. Never carries the credential.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct Account {
    /// Lower-cased; the launcher's only key for this person, denied by the same list as an edge
    /// subject (ADR 0036). Travels in request bodies, never a path segment — it is often an
    /// address.
    pub subject: String,
    pub display_name: String,
    pub role: Role,
    /// The redirect providers linked to this account so far (ADR 0069) — informational, for the
    /// console to display. The authoritative map is `admin/identities`; this list is refreshed
    /// beside it so a listing needs no join.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub identities: Vec<String>,
    #[serde(default)]
    pub disabled: bool,
    pub created_at: String,
    pub updated_at: String,
}

#[derive(Debug, serde::Serialize, serde::Deserialize)]
struct Credential {
    password_hash: String,
    must_change_password: bool,
    /// Still the launcher-written default. Cleared by any password set, and what the non-loopback
    /// boot guard asks about — a flag rather than a hash comparison, so boot never hashes.
    #[serde(default)]
    seeded: bool,
    created_at: String,
    password_changed_at: Option<String>,
}

/// Which door minted a session — the fact the forced password change is held against.
///
/// The forced change asks "has this person replaced the password an operator set for them?", and
/// only someone who signed in *with* that password is in a position to answer. An account may hold
/// a credential and still be reached by a redirect provider (ADR 0069: one person, one account,
/// several ways in), and reading `must_change_password` off the credential row alone held such a
/// sign-in at a form demanding a current password they were never given, with every other route
/// 409ing — a lockout with no way out. The project plane already gates the identical read on
/// `session.provider` (`ragbits_auth.router`); this is that gate.
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SessionOrigin {
    /// `POST /ragbits/api/login`, or the password change that replaces that session. The only origin
    /// the forced change is held against.
    ///
    /// The default on purpose: a row written before this field existed carries no origin, and the
    /// conservative read of one is "the password door" — which keeps the hold in place rather than
    /// dropping it for every session live across the upgrade.
    #[default]
    Password,
    /// A console redirect sign-in (`crate::console_oidc`). The issuer verified the address; there
    /// is no launcher password in the story, so there is none to force a replacement of.
    Redirect,
}

#[derive(Debug, serde::Serialize, serde::Deserialize)]
struct SessionRow {
    subject: String,
    created_at: String,
    expires_at_ms: u64,
    #[serde(default)]
    origin: SessionOrigin,
}

fn now_rfc3339() -> String {
    chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true)
}

fn now_ms() -> u64 {
    u64::try_from(chrono::Utc::now().timestamp_millis()).unwrap_or(0)
}

fn expiry_key(expires_at_ms: u64, session_id: &str) -> String {
    format!("{expires_at_ms:020}\t{session_id}")
}

// --- subjects and passwords --------------------------------------------------------------------

/// The canonical form of an address: surrounding space dropped, lower-cased.
///
/// The single spelling, matching `ragbits_auth.credentials.normalize_email` on the project side.
/// Under ADR 0069 the address *is* the account key for every provider, so a second copy of this
/// rule inlined at a call site is a way for two paths to disagree about which row an address
/// names — a claim keyed on `Ada@Example.com` finding no account the console can see.
pub fn normalize_address(raw: &str) -> String {
    raw.trim().to_lowercase()
}

/// Whether a *normalized* string is shaped like an email address.
///
/// The launcher's copy of `ragbits_auth.credentials.EMAIL_PATTERN`, character class for character
/// class, and it has to stay one: both planes decide by address which account a verified claim
/// reaches, so a shape one accepts and the other refuses is two answers to that question.
///
/// What it defends is narrower and sharper than "tidy input". A redirect issuer's `email` claim is
/// the entire basis on which [`account_for_claim`] hands out an account, and the launcher's most
/// privileged account is keyed `admin` — a bare word, not an address (`BOOTSTRAP_SUBJECT`). An
/// issuer asserting `{"email": "admin", "email_verified": true}` would otherwise link straight
/// onto it. Requiring the claim to be shaped like something an issuer could actually own puts
/// every non-address subject out of a redirect sign-in's reach.
pub fn address_shaped(address: &str) -> bool {
    if address.is_empty() || address.len() > 320 {
        return false;
    }
    let Some((local, domain)) = address.split_once('@') else {
        return false;
    };
    if local.is_empty()
        || local.len() > 64
        || !local
            .chars()
            .all(|ch| ch.is_ascii_alphanumeric() || matches!(ch, '.' | '_' | '+' | '-'))
    {
        return false;
    }
    // At least one dot, and every label non-empty and alphanumeric-or-hyphen: a domain with no dot
    // is a host name, not a name an issuer can be said to own.
    let mut labels = domain.split('.');
    let first = labels.next().unwrap_or_default();
    let mut seen_dot = false;
    let label_ok = |label: &str| {
        !label.is_empty() && label.chars().all(|ch| ch.is_ascii_alphanumeric() || ch == '-')
    };
    if !label_ok(first) {
        return false;
    }
    for label in labels {
        seen_dot = true;
        if !label_ok(label) {
            return false;
        }
    }
    seen_dot
}

/// The subject a caller named, canonicalised, or an error saying why not. Lower-cased so
/// `Test@Example.com` and `test@example.com` are one account, not two rows one of which wins.
pub fn valid_subject(subject: &str) -> Result<String> {
    let subject = normalize_address(subject);
    if subject.is_empty() {
        bail!("a subject is required");
    }
    if subject.len() > 320 {
        bail!("a subject is at most 320 characters");
    }
    if subject.chars().any(|ch| ch.is_whitespace() || ch.is_control()) {
        bail!("a subject cannot contain whitespace");
    }
    // Not a privilege — the string grants nothing (ADR 0036) — but an account by this name would
    // be indistinguishable in every log from the loopback bootstrap principal.
    if subject == crate::admin_auth::LOCAL_ADMIN {
        bail!("{subject:?} is the loopback bootstrap principal, not an account name");
    }
    Ok(subject)
}

pub fn validate_password(password: &str) -> Result<()> {
    if password.len() < MIN_PASSWORD_LENGTH {
        bail!("a password is at least {MIN_PASSWORD_LENGTH} characters");
    }
    if password.len() > MAX_PASSWORD_LENGTH {
        bail!("a password is at most {MAX_PASSWORD_LENGTH} characters");
    }
    Ok(())
}

/// argon2id with the crate's defaults, unpinned on purpose: the stored hash carries the parameters
/// it was made with, so raising them later re-hashes on next successful login with no migration.
///
/// Blocking by design — callers on the runtime go through `tokio::task::spawn_blocking`.
pub fn hash_password_blocking(password: &str) -> Result<String> {
    // A salt from the process CSPRNG (rand's ThreadRng is ChaCha-based); `password-hash`'s own
    // OsRng re-export is feature-gated away in this dependency slice.
    let salt = SaltString::encode_b64(&rand::random::<[u8; 16]>())
        .map_err(|err| anyhow::anyhow!("encoding a salt: {err}"))?;
    Ok(Argon2::default()
        .hash_password(password.as_bytes(), &salt)
        .map_err(|err| anyhow::anyhow!("hashing a password: {err}"))?
        .to_string())
}

/// Whether `password` matches `password_hash`. A malformed stored hash reads as a mismatch rather
/// than an error: the caller is an unauthenticated login and learns nothing either way.
pub fn verify_password_blocking(password_hash: &str, password: &str) -> bool {
    PasswordHash::new(password_hash)
        .map(|parsed| Argon2::default().verify_password(password.as_bytes(), &parsed).is_ok())
        .unwrap_or(false)
}

/// Burn the same argon2 work an absent subject would have skipped, so present and absent subjects
/// answer in the same time as well as with the same body.
pub fn spend_absent_work(password: &str) {
    static ABSENT: LazyLock<String> = LazyLock::new(|| {
        hash_password_blocking("absent-subject-timing-equalizer")
            .expect("hashing the timing-equalizer secret")
    });
    let _ = verify_password_blocking(&ABSENT, password);
}

// --- the login throttle ------------------------------------------------------------------------

/// Two fixed windows, ported from `ragbits_auth.throttle` with its limits: per subject (guessing one
/// account from anywhere) and per source address (spraying one password across accounts), because
/// neither can see the other's attack. In-memory and lost on restart — the launcher is one
/// process, so unlike the project side (ADR 0047) there is no fragmentation across instances.
pub struct Throttles {
    inner: Mutex<ThrottleState>,
}

const SUBJECT_LIMIT: u32 = 10;
const ADDRESS_LIMIT: u32 = 50;
const WINDOW: Duration = Duration::from_secs(300);

#[derive(Default)]
struct ThrottleState {
    by_subject: HashMap<String, (Instant, u32)>,
    by_address: HashMap<IpAddr, (Instant, u32)>,
}

fn window_count(entry: Option<&(Instant, u32)>) -> u32 {
    match entry {
        Some((started, count)) if started.elapsed() < WINDOW => *count,
        _ => 0,
    }
}

fn bump(entry: &mut (Instant, u32)) {
    if entry.0.elapsed() >= WINDOW {
        *entry = (Instant::now(), 0);
    }
    entry.1 += 1;
}

impl Default for Throttles {
    fn default() -> Self {
        Self { inner: Mutex::new(ThrottleState::default()) }
    }
}

impl Throttles {
    /// Whether a login attempt may proceed. Checked *before* any hashing.
    pub fn allowed(&self, subject: &str, address: IpAddr) -> bool {
        let state = self.inner.lock().expect("throttle lock");
        window_count(state.by_subject.get(subject)) < SUBJECT_LIMIT
            && window_count(state.by_address.get(&address)) < ADDRESS_LIMIT
    }

    pub fn record_failure(&self, subject: &str, address: IpAddr) {
        let mut state = self.inner.lock().expect("throttle lock");
        // Expired windows are dropped as failures arrive — the Python throttle this ports has
        // the same sweep, and without it an unauthenticated flood of distinct subjects grows
        // both maps without bound in the process that is also every agent's reverse proxy.
        state.by_subject.retain(|_, entry| entry.0.elapsed() < WINDOW);
        state.by_address.retain(|_, entry| entry.0.elapsed() < WINDOW);
        bump(state.by_subject.entry(subject.to_owned()).or_insert((Instant::now(), 0)));
        bump(state.by_address.entry(address).or_insert((Instant::now(), 0)));
    }

    /// A success clears the subject window but not the address window: the subject has proven
    /// itself, the address has not.
    pub fn clear_subject(&self, subject: &str) {
        self.inner.lock().expect("throttle lock").by_subject.remove(subject);
    }
}

// --- store: accounts and credentials -----------------------------------------------------------

/// Read a table that may never have been created, inside a read transaction.
macro_rules! read_table {
    ($txn:expr, $def:expr, $absent:expr) => {
        match $txn.open_table($def) {
            Ok(table) => table,
            Err(redb::TableError::TableDoesNotExist(_)) => return Ok($absent),
            Err(err) => return Err(err.into()),
        }
    };
}

pub fn list_accounts(registry: &Registry) -> Result<Vec<Account>> {
    let txn = registry.database().begin_read()?;
    let table = read_table!(txn, ACCOUNTS, Vec::new());
    let mut accounts = Vec::new();
    for row in table.iter()? {
        let (subject, json) = row?;
        let account: Account = serde_json::from_str(json.value())
            .with_context(|| format!("reading console account {:?}", subject.value()))?;
        accounts.push(account);
    }
    Ok(accounts)
}

pub fn get_account(registry: &Registry, subject: &str) -> Result<Option<Account>> {
    let txn = registry.database().begin_read()?;
    account_in(&txn, subject)
}

/// The account row inside a caller's transaction. Split out so a path needing several rows at
/// once — [`resolve_cookie`], on every single request — reads them from one snapshot instead of
/// opening a transaction per lookup.
fn account_in(txn: &redb::ReadTransaction, subject: &str) -> Result<Option<Account>> {
    let table = read_table!(txn, ACCOUNTS, None);
    table
        .get(subject)?
        .map(|json| {
            serde_json::from_str(json.value())
                .with_context(|| format!("reading console account {subject:?}"))
        })
        .transpose()
}

fn get_credential(registry: &Registry, subject: &str) -> Result<Option<Credential>> {
    let txn = registry.database().begin_read()?;
    credential_in(&txn, subject)
}

fn credential_in(txn: &redb::ReadTransaction, subject: &str) -> Result<Option<Credential>> {
    let table = read_table!(txn, CREDENTIALS, None);
    table
        .get(subject)?
        .map(|json| {
            serde_json::from_str(json.value())
                .with_context(|| format!("reading console credential for {subject:?}"))
        })
        .transpose()
}

/// Whether any console account exists — seeded or not. What the console's sign-in gate renders on.
pub fn accounts_exist(registry: &Registry) -> Result<bool> {
    let txn = registry.database().begin_read()?;
    let table = read_table!(txn, ACCOUNTS, false);
    let exists = table.iter()?.next().is_some();
    Ok(exists)
}

/// Whether the launcher-seeded default credential is still in place — the non-loopback boot
/// guard's question (`crate::server`). A flag on the credential, so boot never hashes.
pub fn seeded_default_stands(registry: &Registry) -> Result<bool> {
    let txn = registry.database().begin_read()?;
    let credentials = read_table!(txn, CREDENTIALS, false);
    let accounts = read_table!(txn, ACCOUNTS, false);
    for row in credentials.iter()? {
        let (subject, json) = row?;
        let credential: Credential = serde_json::from_str(json.value())?;
        if !credential.seeded {
            continue;
        }
        // A seeded credential on a *disabled* account is not a standing door: disabling the
        // seeded admin is the natural, reversible cleanup, and refusing to boot over it wedged
        // exactly the operator who had done the right thing.
        let enabled = accounts
            .get(subject.value())?
            .and_then(|json| serde_json::from_str::<Account>(json.value()).ok())
            .is_some_and(|account| !account.disabled);
        if enabled {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Seed `admin`/`admin` into an *empty* account table, `must_change_password` set.
///
/// A connection is never a credential (ADR 0067), so a fresh install would otherwise have no way
/// in at all. The seed is the way in, and it is bounded on three sides: only into an empty table,
/// held to a forced change before any other route answers, and a boot error on a non-loopback
/// bind while it still stands (`crate::server`). Returns whether it seeded.
pub fn seed_if_empty(registry: &Registry) -> Result<bool> {
    // A populated launcher pays nothing: the emptiness is checked with a read before any hashing
    // — ~100ms of argon2 on every boot bought nothing — and re-checked inside the write
    // transaction, which is what keeps the insert correct against a concurrent writer.
    if accounts_exist(registry)? {
        return Ok(false);
    }
    let hash = hash_password_blocking(BOOTSTRAP_PASSWORD)?;
    let now = now_rfc3339();
    let txn = registry.database().begin_write()?;
    let seeded = {
        let mut accounts = txn.open_table(ACCOUNTS)?;
        if accounts.iter()?.next().is_some() {
            false
        } else {
            let account = Account {
                subject: BOOTSTRAP_SUBJECT.into(),
                display_name: "Administrator".into(),
                role: Role::Admin,
                identities: Vec::new(),
                disabled: false,
                created_at: now.clone(),
                updated_at: now.clone(),
            };
            accounts.insert(BOOTSTRAP_SUBJECT, serde_json::to_string(&account)?.as_str())?;
            let credential = Credential {
                password_hash: hash,
                must_change_password: true,
                seeded: true,
                created_at: now,
                password_changed_at: None,
            };
            txn.open_table(CREDENTIALS)?
                .insert(BOOTSTRAP_SUBJECT, serde_json::to_string(&credential)?.as_str())?;
            true
        }
    };
    txn.commit()?;
    Ok(seeded)
}

/// Create an account, optionally with a credential, in one transaction. `Ok(false)` when the
/// subject already exists — refused rather than reset, for the reason the project side refuses:
/// "add an account" quietly resetting someone's password is the worst surprise on this surface.
pub fn create_account(
    registry: &Registry,
    account: &Account,
    password_hash: Option<(&str, bool)>,
) -> Result<bool> {
    let txn = registry.database().begin_write()?;
    let created = {
        let mut accounts = txn.open_table(ACCOUNTS)?;
        if accounts.get(account.subject.as_str())?.is_some() {
            false
        } else {
            accounts.insert(account.subject.as_str(), serde_json::to_string(account)?.as_str())?;
            // The subject an operator names is the account's first address whenever it is one —
            // which is how a redirect sign-in finds this account at all. `admin` and other
            // non-address subjects simply have none, and are reachable by password only.
            if account.subject.contains('@') {
                txn.open_table(ADDRESSES)?.insert(
                    account.subject.as_str(),
                    serde_json::to_string(&serde_json::json!({ "subject": account.subject }))?
                        .as_str(),
                )?;
            }
            if let Some((hash, must_change)) = password_hash {
                let credential = Credential {
                    password_hash: hash.to_owned(),
                    must_change_password: must_change,
                    seeded: false,
                    created_at: now_rfc3339(),
                    password_changed_at: None,
                };
                txn.open_table(CREDENTIALS)?.insert(
                    account.subject.as_str(),
                    serde_json::to_string(&credential)?.as_str(),
                )?;
            }
            true
        }
    };
    txn.commit()?;
    Ok(created)
}

/// A guarded write's answer, so the API can map "no such account" to 404 and "that would remove
/// the last enabled admin" to 409 without parsing an error message.
#[derive(Debug)]
pub enum WriteOutcome<T> {
    Missing,
    /// Refused: the change would leave the launcher without one enabled admin.
    LastAdmin,
    Done(T),
}

/// What a PATCH may change. `None` means "leave it".
#[derive(Debug, Default, serde::Deserialize)]
pub struct AccountUpdate {
    pub role: Option<Role>,
    pub disabled: Option<bool>,
    pub display_name: Option<String>,
}

/// Apply an update, refusing any change that would leave the launcher without one enabled admin —
/// checked inside the write transaction, so two concurrent demotions cannot each see the other
/// admin still standing.
pub fn update_account(
    registry: &Registry,
    subject: &str,
    update: AccountUpdate,
) -> Result<WriteOutcome<Account>> {
    let txn = registry.database().begin_write()?;
    let outcome = {
        let mut accounts = txn.open_table(ACCOUNTS)?;
        let existing = {
            let guard = accounts.get(subject)?;
            guard.map(|json| serde_json::from_str::<Account>(json.value())).transpose()?
        };
        match existing {
            None => WriteOutcome::Missing,
            Some(mut account) => {
                let was_enabled_admin = account.role == Role::Admin && !account.disabled;
                if let Some(role) = update.role {
                    account.role = role;
                }
                if let Some(disabled) = update.disabled {
                    account.disabled = disabled;
                }
                if let Some(display_name) = update.display_name {
                    account.display_name = display_name;
                }
                let still_enabled_admin = account.role == Role::Admin && !account.disabled;
                if was_enabled_admin
                    && !still_enabled_admin
                    && !another_enabled_admin(&accounts, subject)?
                {
                    WriteOutcome::LastAdmin
                } else {
                    account.updated_at = now_rfc3339();
                    accounts.insert(subject, serde_json::to_string(&account)?.as_str())?;
                    WriteOutcome::Done(account)
                }
            }
        }
    };
    // Committed on every arm: the refused arms wrote nothing, and an abort has nothing to undo.
    txn.commit()?;
    Ok(outcome)
}

/// Delete an account, its credential and every live session for it — a deleted account is refused
/// on its next request, not at its cookie's expiry. Refuses the last enabled admin.
pub fn delete_account(registry: &Registry, subject: &str) -> Result<WriteOutcome<()>> {
    let txn = registry.database().begin_write()?;
    let outcome = {
        let mut accounts = txn.open_table(ACCOUNTS)?;
        let existing = {
            let guard = accounts.get(subject)?;
            guard.map(|json| serde_json::from_str::<Account>(json.value())).transpose()?
        };
        match existing {
            None => WriteOutcome::Missing,
            Some(account) => {
                if account.role == Role::Admin
                    && !account.disabled
                    && !another_enabled_admin(&accounts, subject)?
                {
                    WriteOutcome::LastAdmin
                } else {
                    accounts.remove(subject)?;
                    txn.open_table(CREDENTIALS)?.remove(subject)?;
                    delete_sessions_for_in(&txn, subject)?;
                    // And every identity pointing at this account, in the same transaction: a
                    // dangling link is a loaded gun — if the address is ever re-created for a
                    // different person, the OLD holder's issuer identity would resolve straight
                    // onto the NEW account, unverified (the reproduced takeover of P0-2).
                    let mut identities = txn.open_table(IDENTITIES)?;
                    let dangling: Vec<String> = identities
                        .iter()?
                        .filter_map(|row| row.ok())
                        .filter_map(|(key, json)| {
                            serde_json::from_str::<serde_json::Value>(json.value())
                                .ok()
                                .filter(|row| row["user_id"].as_str() == Some(subject))
                                .map(|_| key.value().to_string())
                        })
                        .collect();
                    for key in dangling {
                        identities.remove(key.as_str())?;
                    }
                    // Addresses go the same way and for the same reason: an address row left
                    // pointing at a deleted account is one that neither resolves nor frees, so
                    // nobody could ever be given it again.
                    let mut addresses = txn.open_table(ADDRESSES)?;
                    let orphaned: Vec<String> = addresses
                        .iter()?
                        .filter_map(|row| row.ok())
                        .filter_map(|(key, json)| {
                            serde_json::from_str::<serde_json::Value>(json.value())
                                .ok()
                                .filter(|row| row["subject"].as_str() == Some(subject))
                                .map(|_| key.value().to_string())
                        })
                        .collect();
                    for key in orphaned {
                        addresses.remove(key.as_str())?;
                    }
                    WriteOutcome::Done(())
                }
            }
        }
    };
    txn.commit()?;
    Ok(outcome)
}

/// Delete every live session belonging to `subject`, inside the caller's transaction.
///
/// Shared by account deletion and password reset: "her session leaked — reset her password" is
/// the canonical incident response, and a reset that leaves the intruder's cookie live for the
/// rest of its 24-hour TTL is a remediation that does not remediate.
fn delete_sessions_for_in(txn: &redb::WriteTransaction, subject: &str) -> Result<()> {
    let mut sessions = txn.open_table(SESSIONS)?;
    let mut by_expiry = txn.open_table(SESSIONS_BY_EXPIRY)?;
    let stale: Vec<(String, u64)> = sessions
        .iter()?
        .filter_map(|row| row.ok())
        .filter_map(|(id, json)| {
            serde_json::from_str::<SessionRow>(json.value())
                .ok()
                .filter(|row| row.subject == subject)
                .map(|row| (id.value().to_string(), row.expires_at_ms))
        })
        .collect();
    for (id, expires_at_ms) in stale {
        sessions.remove(id.as_str())?;
        by_expiry.remove(expiry_key(expires_at_ms, &id).as_str())?;
    }
    Ok(())
}

fn another_enabled_admin(
    accounts: &impl ReadableTable<&'static str, &'static str>,
    besides: &str,
) -> Result<bool> {
    for row in accounts.iter()? {
        let (subject, json) = row?;
        if subject.value() == besides {
            continue;
        }
        let account: Account = serde_json::from_str(json.value())?;
        if account.role == Role::Admin && !account.disabled {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Set (or first set) a password for an existing account. Clears `seeded` always — any
/// deliberately set password retires the default — and stamps `must_change_password` as asked: an
/// administrator's reset sets it (a password an administrator chose is one they know, ADR 0047),
/// the holder's own change clears it.
pub fn set_password(
    registry: &Registry,
    subject: &str,
    password_hash: &str,
    must_change_password: bool,
) -> Result<bool> {
    let now = now_rfc3339();
    let txn = registry.database().begin_write()?;
    let set = {
        if txn.open_table(ACCOUNTS)?.get(subject)?.is_none() {
            false
        } else {
            let mut credentials = txn.open_table(CREDENTIALS)?;
            let created_at = credentials
                .get(subject)?
                .and_then(|json| serde_json::from_str::<Credential>(json.value()).ok())
                .map(|existing| existing.created_at)
                .unwrap_or_else(|| now.clone());
            let credential = Credential {
                password_hash: password_hash.to_owned(),
                must_change_password,
                seeded: false,
                created_at,
                password_changed_at: Some(now.clone()),
            };
            credentials.insert(subject, serde_json::to_string(&credential)?.as_str())?;
            drop(credentials);
            // The reset invalidates every live session for the subject: the holder signs back in
            // with the new secret, and anyone else holding a leaked cookie does not.
            delete_sessions_for_in(&txn, subject)?;
            true
        }
    };
    txn.commit()?;
    Ok(set)
}

/// Whether each of `subjects` holds a password credential — for the console listing, which must
/// not imply a password sign-in an account does not have (the audit question is "who can still
/// get in if the IdP dies", and a wrong answer there is a wrong incident plan).
pub fn have_passwords(registry: &Registry, subjects: &[String]) -> Result<Vec<bool>> {
    let txn = registry.database().begin_read()?;
    let table = match txn.open_table(CREDENTIALS) {
        Ok(table) => table,
        Err(redb::TableError::TableDoesNotExist(_)) => return Ok(vec![false; subjects.len()]),
        Err(err) => return Err(err.into()),
    };
    subjects.iter().map(|subject| Ok(table.get(subject.as_str())?.is_some())).collect()
}

/// The stored hash and `must_change_password` for a login attempt, or `None` for an absent
/// credential.
pub fn credential_for_login(registry: &Registry, subject: &str) -> Result<Option<(String, bool)>> {
    Ok(get_credential(registry, subject)?
        .map(|credential| (credential.password_hash, credential.must_change_password)))
}

/// Why a redirect sign-in was refused. Each is a different fact, and the console says which.
#[derive(Debug, PartialEq, Eq)]
pub enum ClaimRefusal {
    /// The issuer would not say the address is verified. Linking is by address (ADR 0069), so the
    /// issuer's assertion that this signer owns it is the entire basis of the match.
    Unverified,
    /// No console account holds this address. **Sign-in never creates one**: otherwise turning on
    /// Google would make every Google account an administrator of this launcher.
    NoAccount,
    Disabled,
    /// The identity is linked to one account and the asserted address belongs to another. Both
    /// cannot be acted on, and guessing either way hands somebody an account that is not theirs
    /// (ADR 0071), so an administrator decides.
    Ambiguous,
}

/// Resolve a redirect sign-in to the one console account it may open, linking on first sight
/// (ADR 0069): a known `(provider, subject)` wins outright — it survives the address changing at
/// the issuer — else a verified address joins the account that holds it, whichever provider the
/// operator expected. The refusals that used to hang on a per-account `provider` binding are gone
/// with the binding; verification is what protects the account now.
pub fn account_for_claim(
    registry: &Registry,
    provider: &str,
    subject: &str,
    email: &str,
    email_verified: bool,
) -> Result<std::result::Result<Account, ClaimRefusal>> {
    // Control characters are refused outright: the identity key is NUL-joined, and the comment on
    // [`IDENTITIES`] promising the halves cannot straddle is only true if nothing smuggles a NUL
    // in. Issuer subjects arrive verbatim, so the promise is enforced here, not assumed.
    if subject.is_empty() || subject.chars().any(char::is_control) {
        return Ok(Err(ClaimRefusal::NoAccount));
    }
    let identity_key = format!("{provider}\0{subject}");

    // The returning signer's path costs no write. Every sign-in after the first one has nothing
    // to link — the identity row exists and the account already lists the provider — yet still
    // opened a write transaction, whose commit fsyncs and serializes against redb's single
    // writer. So: read first, and fall through to the write only when there is something to
    // write. The check below is deliberately strict (linked *and* already listed), because a
    // fast path that skipped a needed write would leave the two views permanently disagreeing.
    //
    // What this trades is one request's worth of staleness: an account disabled between this
    // read and the redirect back is admitted once. That window is the same one every gated
    // request already runs on (`resolve_cookie` reads a snapshot too), and the very next request
    // sees the disable — whereas the write path's atomicity still matters, because *there* a
    // stale read would be written back over a concurrent delete or disable.
    {
        let txn = registry.database().begin_read()?;
        if let Some(account) = linked_account_in(&txn, &identity_key)? {
            if account.disabled {
                return Ok(Err(ClaimRefusal::Disabled));
            }
            // Settled *and* nothing to say about the address. The address half matters even on
            // the returning-signer path: an issuer that renamed this person has an address to
            // record, and one asserting an address another account holds has to be refused. Only
            // a sign-in with neither of those may skip the write.
            if account.identities.iter().any(|name| name == provider)
                && address_is_settled_in(&txn, email, email_verified, &account.subject)?
            {
                return Ok(Ok(account));
            }
        }
    }

    // ONE write transaction for the whole resolve-check-link sequence. The first cut resolved in
    // a read transaction and linked in a second write, which let a concurrent delete or disable
    // land in the gap — the write-back then resurrected the deleted account, or un-disabled the
    // disabled one, from a stale copy (P0-2 of the linking review). redb's single writer makes
    // this shape race-free: everything below sees, and writes, one consistent state.
    let txn = registry.database().begin_write()?;
    let outcome = {
        let mut identities = txn.open_table(IDENTITIES)?;
        let linked: Option<String> = {
            let guard = identities.get(identity_key.as_str())?;
            guard
                .and_then(|json| serde_json::from_str::<serde_json::Value>(json.value()).ok())
                .and_then(|row| row["user_id"].as_str().map(str::to_owned))
        };
        // Both lookups, always — the interesting case is the one where they disagree (ADR 0071).
        // Only a *verified* address may name an account: it is the whole basis of the match, so an
        // issuer that will not vouch for it may not use it. And a superseded address names
        // nothing: its holder moved away, and letting a recycled address reach their account is
        // the takeover the address rows exist to stop.
        let asserted = normalize_address(email);
        let mut addresses = txn.open_table(ADDRESSES)?;
        let by_address: Option<String> = if email_verified && !asserted.is_empty() {
            addresses
                .get(asserted.as_str())?
                .and_then(|json| serde_json::from_str::<serde_json::Value>(json.value()).ok())
                .filter(|row| row["superseded_at"].is_null())
                .and_then(|row| row["subject"].as_str().map(str::to_owned))
        } else {
            None
        };
        // Both hit, and they name different accounts. Nothing is written and nothing is guessed.
        let ambiguous = matches!((&linked, &by_address), (Some(a), Some(b)) if a != b);
        if ambiguous {
            Err(ClaimRefusal::Ambiguous)
        }
        // A new identity reaches its account by address alone, so the address must be verified.
        // An identity already linked is exempt: the link is the proof, and an issuer that later
        // stops asserting verification must not lock someone out.
        else if linked.is_none() && by_address.is_none() && !email_verified {
            Err(ClaimRefusal::Unverified)
        } else {
            // Resolution is identity, then address row. The bare-subject fallback below exists
            // only for accounts written before `admin/addresses` did — a console subject is
            // usually an address, and `create_account` records it as one now, so a *new* account
            // is always reachable through the table. Scoping the fallback to accounts that hold
            // no address row is what keeps it from reopening the hole the table closes: once Ada
            // has address rows, `ada@corp` reaches her only while that row is current.
            //
            // The fallback is also held to an address *shape*, which `ConsoleProvider::complete`
            // already refuses at the door: the accounts it can reach are the ones no address row
            // names, and `admin` — the seeded bootstrap administrator — is exactly such an
            // account. One check at the door is enough today; this is the one that keeps a future
            // claim source from reopening the door around it.
            let subject_key = match linked.as_ref().or(by_address.as_ref()) {
                Some(user_id) => user_id.clone(),
                None => {
                    let legacy = normalize_address(email);
                    if !address_shaped(&legacy) || account_holds_any_address(&addresses, &legacy)? {
                        String::new()
                    } else {
                        legacy
                    }
                }
            };
            let mut accounts = txn.open_table(ACCOUNTS)?;
            let account: Option<Account> = {
                let guard = accounts.get(subject_key.as_str())?;
                guard.map(|json| serde_json::from_str(json.value())).transpose()?
            };
            match account {
                None => Err(ClaimRefusal::NoAccount),
                Some(account) if account.disabled => Err(ClaimRefusal::Disabled),
                Some(mut account) => {
                    // An issuer that renamed this person lands here with a linked identity and an
                    // address nothing holds: record it against their account and retire the one it
                    // replaces, so their *next* provider can find them by it. Without this the
                    // address they moved to is written down nowhere, which is exactly how the
                    // agent plane forked people in two.
                    if email_verified && !asserted.is_empty() {
                        let held = addresses
                            .get(asserted.as_str())?
                            .and_then(|json| {
                                serde_json::from_str::<serde_json::Value>(json.value()).ok()
                            })
                            .and_then(|row| row["subject"].as_str().map(str::to_owned));
                        if held.is_none() {
                            let stale: Vec<String> = addresses
                                .iter()?
                                .filter_map(|row| row.ok())
                                .filter_map(|(key, json)| {
                                    serde_json::from_str::<serde_json::Value>(json.value())
                                        .ok()
                                        .filter(|row| {
                                            row["subject"].as_str() == Some(&account.subject)
                                                && row["superseded_at"].is_null()
                                        })
                                        .map(|_| key.value().to_string())
                                })
                                .collect();
                            for key in stale {
                                addresses.insert(
                                    key.as_str(),
                                    serde_json::to_string(&serde_json::json!({
                                        "subject": account.subject,
                                        "superseded_at": now_rfc3339(),
                                    }))?
                                    .as_str(),
                                )?;
                            }
                            addresses.insert(
                                asserted.as_str(),
                                serde_json::to_string(&serde_json::json!({
                                    "subject": account.subject,
                                }))?
                                .as_str(),
                            )?;
                        }
                    }
                    if linked.is_none() {
                        identities.insert(
                            identity_key.as_str(),
                            serde_json::to_string(&serde_json::json!({
                                "user_id": account.subject,
                                "linked_at": now_rfc3339(),
                            }))?
                            .as_str(),
                        )?;
                        if !account.identities.iter().any(|name| name == provider) {
                            account.identities.push(provider.to_owned());
                            account.identities.sort();
                            account.updated_at = now_rfc3339();
                            accounts.insert(
                                account.subject.as_str(),
                                serde_json::to_string(&account)?.as_str(),
                            )?;
                        }
                    }
                    Ok(account)
                }
            }
        }
    };
    txn.commit()?;
    Ok(outcome)
}

// --- sessions ----------------------------------------------------------------------------------

/// Whether `subject` already has at least one row in `admin/addresses`.
///
/// The test that retires the bare-subject fallback for one account: an account the address table
/// knows about is resolved *only* through it, so an address its holder has left cannot reach it
/// by happening to look like its key.
fn account_holds_any_address(addresses: &redb::Table<&str, &str>, subject: &str) -> Result<bool> {
    for row in addresses.iter()? {
        let (_, json) = row?;
        if serde_json::from_str::<serde_json::Value>(json.value())
            .ok()
            .and_then(|row| row["subject"].as_str().map(str::to_owned))
            .as_deref()
            == Some(subject)
        {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Whether this sign-in's asserted address needs no write: it is absent, unverified, or already
/// recorded as `subject`'s current address. Anything else — an address nobody holds (a rename to
/// record) or one somebody else holds (a disagreement to refuse) — sends the caller to the write
/// path, which is the only place either is handled.
fn address_is_settled_in(
    txn: &redb::ReadTransaction,
    email: &str,
    email_verified: bool,
    subject: &str,
) -> Result<bool> {
    let asserted = normalize_address(email);
    if !email_verified || asserted.is_empty() {
        return Ok(true);
    }
    let addresses = read_table!(txn, ADDRESSES, false);
    let Some(row) = addresses
        .get(asserted.as_str())?
        .and_then(|json| serde_json::from_str::<serde_json::Value>(json.value()).ok())
    else {
        return Ok(false);
    };
    Ok(row["subject"].as_str() == Some(subject) && row["superseded_at"].is_null())
}

/// The account an identity key is already linked to, read from a caller's snapshot. `None` when
/// the identity is unknown, or known but pointing at a row that no longer exists — both of which
/// send the caller down the full write path rather than answering from half a state.
fn linked_account_in(txn: &redb::ReadTransaction, identity_key: &str) -> Result<Option<Account>> {
    let identities = read_table!(txn, IDENTITIES, None);
    let Some(user_id) = identities
        .get(identity_key)?
        .and_then(|json| serde_json::from_str::<serde_json::Value>(json.value()).ok())
        .and_then(|row| row["user_id"].as_str().map(str::to_owned))
    else {
        return Ok(None);
    };
    account_in(txn, &user_id)
}

/// Mint a session: 32 random bytes, urlsafe, opaque — validity is the row's existence plus
/// `expires_at`, exactly the project side's shape. Returns the id to set as the cookie.
pub fn new_session(registry: &Registry, subject: &str, origin: SessionOrigin) -> Result<String> {
    let raw: [u8; 32] = rand::random();
    let id = base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(raw);
    let expires_at_ms = now_ms() + u64::try_from(SESSION_TTL.as_millis()).unwrap_or(0);
    let row = SessionRow {
        subject: subject.to_owned(),
        created_at: now_rfc3339(),
        expires_at_ms,
        origin,
    };
    let txn = registry.database().begin_write()?;
    txn.open_table(SESSIONS)?.insert(id.as_str(), serde_json::to_string(&row)?.as_str())?;
    txn.open_table(SESSIONS_BY_EXPIRY)?.insert(expiry_key(expires_at_ms, &id).as_str(), "")?;
    txn.commit()?;
    Ok(id)
}

pub fn delete_session(registry: &Registry, session_id: &str) -> Result<()> {
    let txn = registry.database().begin_write()?;
    {
        let mut sessions = txn.open_table(SESSIONS)?;
        // Owned before the index write: the removal's access guard borrows the table.
        let removed: Option<SessionRow> = {
            let guard = sessions.remove(session_id)?;
            guard.map(|json| serde_json::from_str(json.value())).transpose()?
        };
        if let Some(row) = removed {
            txn.open_table(SESSIONS_BY_EXPIRY)?
                .remove(expiry_key(row.expires_at_ms, session_id).as_str())?;
        }
    }
    txn.commit()?;
    Ok(())
}

/// What a presented session cookie resolves to.
#[derive(Debug)]
pub enum SessionOutcome {
    /// No cookie, an unknown id, an expired row, or a row whose account has since been deleted —
    /// all one answer, because a login screen is the response to each of them.
    Absent,
    /// More than one session cookie on the request — the forcing shape; a 400, never a pick.
    Forced,
    /// A live session for a disabled account: refused, not ignored — falling through to another
    /// way in would let a switch-off be out-waited.
    Disabled,
    Resolved {
        account: Account,
        must_change_password: bool,
    },
}

/// Resolve the session cookie in `headers`, reading the account row *fresh* — a role change or a
/// disable lands on the holder's next request, not at their cookie's expiry (the same shape as
/// `rb2-auth`'s per-request access read).
pub fn resolve_cookie(
    registry: &Registry,
    headers: &axum::http::HeaderMap,
) -> Result<SessionOutcome> {
    let session_id = match cookie_value(headers, SESSION_COOKIE) {
        CookieLookup::One(value) => value,
        CookieLookup::Absent => return Ok(SessionOutcome::Absent),
        // Two cookies of one name is forcing, not confusion — refused outright by the gate.
        CookieLookup::Duplicate => return Ok(SessionOutcome::Forced),
    };
    // One snapshot for all three rows. This runs on *every* request the gate sees, and reading
    // the session, then the account, then the credential from three separate transactions both
    // paid the open cost three times and let the account change underneath its own session —
    // a disable landing between lookups was read as "still enabled".
    let txn = registry.database().begin_read()?;
    let row = {
        let sessions = read_table!(txn, SESSIONS, SessionOutcome::Absent);
        sessions
            .get(session_id.as_str())?
            .map(|json| serde_json::from_str::<SessionRow>(json.value()))
            .transpose()?
    };
    let Some(row) = row else {
        return Ok(SessionOutcome::Absent);
    };
    if row.expires_at_ms <= now_ms() {
        return Ok(SessionOutcome::Absent);
    }
    let Some(account) = account_in(&txn, &row.subject)? else {
        return Ok(SessionOutcome::Absent);
    };
    if account.disabled {
        return Ok(SessionOutcome::Disabled);
    }
    // Only against a password session. An account can hold a credential *and* be reached by a
    // redirect provider, and holding that sign-in at "type your current password" asks for a
    // secret the person was never told — every other route 409ing behind it.
    let must_change_password = row.origin == SessionOrigin::Password
        && credential_in(&txn, &row.subject)?
            .is_some_and(|credential| credential.must_change_password);
    Ok(SessionOutcome::Resolved { account, must_change_password })
}

/// Delete every expired session. Driven hourly from `crate::server`, first pass at boot — the
/// same cadence the project side sweeps on.
pub fn sweep_expired_sessions(registry: &Registry) -> Result<usize> {
    let cutoff = expiry_key(now_ms(), "");
    let txn = registry.database().begin_write()?;
    let swept = {
        // A write transaction creates a missing table, so there is no does-not-exist arm here.
        let mut by_expiry = txn.open_table(SESSIONS_BY_EXPIRY)?;
        let expired: Vec<String> = by_expiry
            .range(..cutoff.as_str())?
            .filter_map(|row| row.ok())
            .map(|(key, _)| key.value().to_string())
            .collect();
        let mut sessions = txn.open_table(SESSIONS)?;
        for key in &expired {
            by_expiry.remove(key.as_str())?;
            if let Some((_, session_id)) = key.split_once('\t') {
                sessions.remove(session_id)?;
            }
        }
        expired.len()
    };
    txn.commit()?;
    Ok(swept)
}

/// What the request's `Cookie` headers hold for `name`.
#[derive(Debug, PartialEq, Eq)]
pub enum CookieLookup {
    Absent,
    One(String),
    /// More than one cookie of this name — path-scope games (an agent forcing a second
    /// `ragbits_admin_session` at a longer path) produce exactly this shape, and taking the first
    /// match hands the attacker the pick. Refused by the caller, never resolved.
    Duplicate,
}

/// Every non-empty value of `name` across the request's `Cookie` headers — for logout, which
/// must reach the real session row even when a legacy duplicate rode alongside it.
pub fn cookie_values(headers: &axum::http::HeaderMap, name: &str) -> Vec<String> {
    let mut out = Vec::new();
    for header in headers.get_all(axum::http::header::COOKIE) {
        let Ok(text) = header.to_str() else { continue };
        for pair in text.split(';') {
            if let Some((key, value)) = pair.trim().split_once('=') {
                if key == name && !value.is_empty() {
                    out.push(value.to_owned());
                }
            }
        }
    }
    out
}

/// The value of `name` in the request's `Cookie` headers.
pub fn cookie_value(headers: &axum::http::HeaderMap, name: &str) -> CookieLookup {
    let mut found: Option<String> = None;
    for header in headers.get_all(axum::http::header::COOKIE) {
        let Ok(text) = header.to_str() else { continue };
        for pair in text.split(';') {
            let Some((key, value)) = pair.trim().split_once('=') else { continue };
            if key == name {
                if found.is_some() {
                    return CookieLookup::Duplicate;
                }
                found = Some(value.to_owned());
            }
        }
    }
    match found {
        Some(value) => CookieLookup::One(value),
        None => CookieLookup::Absent,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn registry() -> (tempfile::TempDir, Registry) {
        let dir = tempfile::tempdir().unwrap();
        let registry = Registry::open_at(dir.path().join("registry.redb")).unwrap();
        (dir, registry)
    }

    fn account(subject: &str, role: Role) -> Account {
        Account {
            subject: subject.into(),
            display_name: subject.into(),
            role,
            identities: Vec::new(),
            disabled: false,
            created_at: now_rfc3339(),
            updated_at: now_rfc3339(),
        }
    }

    fn cookie_headers(session: &str) -> axum::http::HeaderMap {
        let mut headers = axum::http::HeaderMap::new();
        headers.insert(
            axum::http::header::COOKIE,
            format!("{SESSION_COOKIE}={session}").parse().unwrap(),
        );
        headers
    }

    /// The seed happens once: a second boot against a populated table writes nothing, so a
    /// deleted-and-recreated `admin` account cannot be resurrected with the default password.
    #[test]
    fn the_bootstrap_account_is_seeded_only_while_the_table_is_empty() {
        let (_dir, registry) = registry();
        assert!(seed_if_empty(&registry).unwrap());
        assert!(!seed_if_empty(&registry).unwrap());

        let accounts = list_accounts(&registry).unwrap();
        assert_eq!(accounts.len(), 1);
        assert_eq!(accounts[0].subject, BOOTSTRAP_SUBJECT);
        assert_eq!(accounts[0].role, Role::Admin);
        // Seeded means bounded: the flag the boot guard reads, and the forced change.
        assert!(seeded_default_stands(&registry).unwrap());
        let (_, must_change) = credential_for_login(&registry, BOOTSTRAP_SUBJECT).unwrap().unwrap();
        assert!(must_change);
    }

    /// Any deliberately set password retires the seeded default — which is what lifts the
    /// non-loopback boot refusal — whether or not it still carries `must_change_password`.
    #[test]
    fn setting_a_password_retires_the_seeded_default() {
        let (_dir, registry) = registry();
        seed_if_empty(&registry).unwrap();
        let hash = hash_password_blocking("a fine password").unwrap();
        assert!(seeded_default_stands(&registry).unwrap());

        // An administrator's reset: the flag stays on, but the launcher-chosen secret is gone.
        set_password(&registry, BOOTSTRAP_SUBJECT, &hash, true).unwrap();
        assert!(!seeded_default_stands(&registry).unwrap());
        let (_, must_change) = credential_for_login(&registry, BOOTSTRAP_SUBJECT).unwrap().unwrap();
        assert!(must_change);

        set_password(&registry, BOOTSTRAP_SUBJECT, &hash, false).unwrap();
        let (_, must_change) = credential_for_login(&registry, BOOTSTRAP_SUBJECT).unwrap().unwrap();
        assert!(!must_change);
    }

    #[test]
    fn creating_an_existing_subject_is_refused_rather_than_reset() {
        let (_dir, registry) = registry();
        let hash = hash_password_blocking("a fine password").unwrap();
        assert!(create_account(&registry, &account("ada@corp", Role::Admin), Some((&hash, false)))
            .unwrap());
        assert!(!create_account(&registry, &account("ada@corp", Role::Viewer), None).unwrap());

        // The refusal left the original untouched.
        let stored = get_account(&registry, "ada@corp").unwrap().unwrap();
        assert_eq!(stored.role, Role::Admin);
    }

    /// The property the whole role model hangs off: the launcher can never be left with nobody
    /// able to administer it — not by demotion, not by disable, not by delete.
    #[test]
    fn the_last_enabled_admin_can_be_neither_demoted_disabled_nor_deleted() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("ada@corp", Role::Admin), None).unwrap();
        create_account(&registry, &account("val@corp", Role::Manager), None).unwrap();

        let demote = AccountUpdate { role: Some(Role::Manager), ..Default::default() };
        assert!(matches!(
            update_account(&registry, "ada@corp", demote).unwrap(),
            WriteOutcome::LastAdmin
        ));
        let disable = AccountUpdate { disabled: Some(true), ..Default::default() };
        assert!(matches!(
            update_account(&registry, "ada@corp", disable).unwrap(),
            WriteOutcome::LastAdmin
        ));
        assert!(matches!(delete_account(&registry, "ada@corp").unwrap(), WriteOutcome::LastAdmin));

        // With a second enabled admin standing, the same change goes through — and then that
        // second admin is the last one, refused in turn.
        create_account(&registry, &account("bo@corp", Role::Admin), None).unwrap();
        let demote = AccountUpdate { role: Some(Role::Manager), ..Default::default() };
        assert!(matches!(
            update_account(&registry, "ada@corp", demote).unwrap(),
            WriteOutcome::Done(_)
        ));
        assert!(matches!(delete_account(&registry, "bo@corp").unwrap(), WriteOutcome::LastAdmin));
    }

    /// Deleting an account kills its live sessions in the same transaction — a deleted account is
    /// refused on its next request, not at its cookie's expiry.
    #[test]
    fn deleting_an_account_deletes_its_sessions_with_it() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("ada@corp", Role::Admin), None).unwrap();
        create_account(&registry, &account("val@corp", Role::Viewer), None).unwrap();
        let session = new_session(&registry, "val@corp", SessionOrigin::Password).unwrap();

        assert!(matches!(delete_account(&registry, "val@corp").unwrap(), WriteOutcome::Done(())));

        let headers = cookie_headers(&session);
        assert!(matches!(resolve_cookie(&registry, &headers).unwrap(), SessionOutcome::Absent));
    }

    /// The account row is read fresh on every resolution, so a disable lands on the holder's next
    /// request with their still-valid cookie — refused, not treated as signed out.
    #[test]
    fn a_disabled_account_is_refused_on_a_session_that_was_valid() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("ada@corp", Role::Admin), None).unwrap();
        create_account(&registry, &account("val@corp", Role::Viewer), None).unwrap();
        let session = new_session(&registry, "val@corp", SessionOrigin::Password).unwrap();
        let headers = cookie_headers(&session);
        assert!(matches!(
            resolve_cookie(&registry, &headers).unwrap(),
            SessionOutcome::Resolved { .. }
        ));

        let disable = AccountUpdate { disabled: Some(true), ..Default::default() };
        update_account(&registry, "val@corp", disable).unwrap();

        assert!(matches!(resolve_cookie(&registry, &headers).unwrap(), SessionOutcome::Disabled));
    }

    #[test]
    fn the_sweeper_removes_only_expired_sessions() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("ada@corp", Role::Admin), None).unwrap();
        let live = new_session(&registry, "ada@corp", SessionOrigin::Password).unwrap();
        // An already-expired row, written directly: `new_session` never mints one.
        let expired_row = SessionRow {
            subject: "ada@corp".into(),
            created_at: now_rfc3339(),
            expires_at_ms: 1,
            origin: SessionOrigin::Password,
        };
        let txn = registry.database().begin_write().unwrap();
        txn.open_table(SESSIONS)
            .unwrap()
            .insert("stale", serde_json::to_string(&expired_row).unwrap().as_str())
            .unwrap();
        txn.open_table(SESSIONS_BY_EXPIRY)
            .unwrap()
            .insert(expiry_key(1, "stale").as_str(), "")
            .unwrap();
        txn.commit().unwrap();

        assert_eq!(sweep_expired_sessions(&registry).unwrap(), 1);

        let headers = cookie_headers(&live);
        assert!(matches!(
            resolve_cookie(&registry, &headers).unwrap(),
            SessionOutcome::Resolved { .. }
        ));
    }

    /// The whole security of redirect sign-in: an issuer authenticates an address, it never
    /// creates an administrator. Turning on Google must not enrol every Google account.
    #[test]
    fn a_redirect_sign_in_with_no_console_account_is_refused() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("ada@corp", Role::Admin), None).unwrap();

        assert_eq!(
            account_for_claim(&registry, "google", "sub-x", "stranger@corp", true)
                .unwrap()
                .unwrap_err(),
            ClaimRefusal::NoAccount
        );
    }

    /// The requirement ADR 0069 exists for: one account, several ways to prove it. Any provider
    /// that verifies the address links to the account holding it — the operator no longer
    /// predicts which one the person will use.
    #[test]
    fn any_provider_that_verifies_the_address_links_to_the_one_account() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("val@corp", Role::Manager), None).unwrap();

        let via_cognito =
            account_for_claim(&registry, "cognito", "c-1", "val@corp", true).unwrap().unwrap();
        let via_google =
            account_for_claim(&registry, "google", "g-1", "VAL@Corp", true).unwrap().unwrap();

        assert_eq!(via_cognito.subject, "val@corp");
        assert_eq!(via_google.subject, "val@corp");
        // The listing shows what has linked so far.
        let listed = get_account(&registry, "val@corp").unwrap().unwrap();
        assert_eq!(listed.identities, vec!["cognito".to_string(), "google".to_string()]);
    }

    /// An unverified address proves nothing about who is signing in, so it reaches nothing —
    /// checked before the directory is even consulted.
    #[test]
    fn an_unverified_address_claims_nothing() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("val@corp", Role::Manager), None).unwrap();

        assert_eq!(
            account_for_claim(&registry, "cognito", "c-1", "val@corp", false).unwrap().unwrap_err(),
            ClaimRefusal::Unverified
        );
    }

    /// The launcher's copy of `ragbits_auth.credentials.EMAIL_PATTERN`. Kept as a test rather than a
    /// comment because the two planes drifting apart is the failure this exists to prevent.
    #[test]
    fn an_address_shape_is_the_project_sides_shape() {
        for good in ["ada@example.com", "ada.b+tag_1-x@sub.example.co.uk", "a@b.c"] {
            assert!(address_shaped(good), "{good} should be an address");
        }
        for bad in [
            "",
            "admin",             // the seeded bootstrap subject
            "ragbits-local-admin", // and the loopback principal
            "ada@corp",          // no dot: a host name, not a domain an issuer owns
            "ada@@corp.com",
            "ada@corp..com",
            "ada@.corp.com",
            "@corp.com",
            "ada corp@corp.com",
            "ada@corp.com ", // normalize_address trims; anything reaching here already did
        ] {
            assert!(!address_shaped(bad), "{bad:?} should not be an address");
        }
        assert!(!address_shaped(&format!("{}@corp.com", "a".repeat(65))));
        assert!(!address_shaped(&format!("ada@{}.com", "a".repeat(320))));
    }

    /// The seeded administrator is keyed `admin` — a bare word with no address row — so the
    /// legacy bare-subject fallback would hand it to any issuer willing to assert
    /// `{"email": "admin", "email_verified": true}`. It is not an address, so it reaches nothing.
    /// (`ConsoleProvider::complete` refuses the same claim at the door; this is the second gate.)
    #[test]
    fn a_non_address_claim_never_reaches_the_bootstrap_account() {
        let (_dir, registry) = registry();
        seed_if_empty(&registry).unwrap();

        assert_eq!(
            account_for_claim(&registry, "cognito", "c-1", BOOTSTRAP_SUBJECT, true)
                .unwrap()
                .unwrap_err(),
            ClaimRefusal::NoAccount
        );
        assert_eq!(
            account_for_claim(&registry, "cognito", "c-1", "not-an-address", true)
                .unwrap()
                .unwrap_err(),
            ClaimRefusal::NoAccount
        );
        // Nothing was linked on the way past: the account is untouched.
        let seeded = get_account(&registry, BOOTSTRAP_SUBJECT).unwrap().unwrap();
        assert!(seeded.identities.is_empty());
    }

    /// Once linked, the identity is the proof: the person keeps their account even if their
    /// address changes at the issuer, or the issuer stops asserting verification.
    #[test]
    fn a_linked_identity_survives_the_address_changing_and_verification_lapsing() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("val@corp", Role::Manager), None).unwrap();
        account_for_claim(&registry, "cognito", "c-1", "val@corp", true).unwrap().unwrap();

        // Same subject, new address, no verification — still the same account.
        let back =
            account_for_claim(&registry, "cognito", "c-1", "renamed@corp", false).unwrap().unwrap();

        assert_eq!(back.subject, "val@corp");
    }

    /// P0-2's reproduced takeover, closed: deleting an account unlinks its identities in the
    /// same transaction, so when the address is later re-created for a different person, the OLD
    /// holder's issuer identity proves nothing — it must re-link, which demands verification.
    #[test]
    fn deleting_an_account_unlinks_its_identities() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("root@corp", Role::Admin), None).unwrap();
        create_account(&registry, &account("val@corp", Role::Viewer), None).unwrap();
        account_for_claim(&registry, "google", "val-sub", "val@corp", true).unwrap().unwrap();

        assert!(matches!(delete_account(&registry, "val@corp").unwrap(), WriteOutcome::Done(())));
        // The address is re-created for a NEW person, with a higher role.
        create_account(&registry, &account("val@corp", Role::Admin), None).unwrap();

        // The old holder's identity, unverified: refused — the dangling link is gone.
        assert_eq!(
            account_for_claim(&registry, "google", "val-sub", "anything@else", false)
                .unwrap()
                .unwrap_err(),
            ClaimRefusal::Unverified
        );
        // Even verified, the old subject only reaches the new account by proving the ADDRESS —
        // the same bar as any stranger, never a leftover link.
        let relinked =
            account_for_claim(&registry, "google", "val-sub", "val@corp", true).unwrap().unwrap();
        assert_eq!(relinked.role, Role::Admin);
        assert_eq!(relinked.identities, vec!["google".to_string()]);
    }

    /// The NUL-join promise on the identities key is enforced, not assumed: an issuer subject
    /// carrying a control character is refused before any key is built.
    #[test]
    fn a_subject_with_control_characters_is_refused() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("val@corp", Role::Admin), None).unwrap();

        assert_eq!(
            account_for_claim(&registry, "google", "x\0y", "val@corp", true).unwrap().unwrap_err(),
            ClaimRefusal::NoAccount
        );
        assert_eq!(
            account_for_claim(&registry, "google", "", "val@corp", true).unwrap().unwrap_err(),
            ClaimRefusal::NoAccount
        );
    }

    /// An administrator whose address changed at the issuer can still add a second provider.
    ///
    /// By address alone they could not: the account is keyed by the subject an operator chose, so
    /// the address they moved to named nothing and the second provider answered `NoAccount` with
    /// no explanation. Recording the new address against the account is what closes it — the same
    /// fix as the agent plane's fork, where the consequence was worse (ADR 0071).
    #[test]
    fn a_renamed_administrator_can_still_link_a_second_provider() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("ada@corp", Role::Admin), None).unwrap();
        account_for_claim(&registry, "google", "ada-1", "ada@corp", true).unwrap().unwrap();

        // The issuer renames her; the linked identity keeps her account.
        let moved =
            account_for_claim(&registry, "google", "ada-1", "ada@new", true).unwrap().unwrap();
        assert_eq!(moved.subject, "ada@corp");

        // A second provider, asserting the address she uses now, lands on the same account.
        let okta = account_for_claim(&registry, "okta", "ada-2", "ada@new", true).unwrap().unwrap();
        assert_eq!(okta.subject, "ada@corp", "one person, one console account");
        assert_eq!(okta.identities, vec!["google".to_string(), "okta".to_string()]);
    }

    /// The address she left is not free: a recycled address must not reach her account.
    #[test]
    fn an_abandoned_address_reaches_nobody() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("ada@corp", Role::Admin), None).unwrap();
        account_for_claim(&registry, "google", "ada-1", "ada@corp", true).unwrap().unwrap();
        account_for_claim(&registry, "google", "ada-1", "ada@new", true).unwrap().unwrap();

        assert_eq!(
            account_for_claim(&registry, "okta", "hire-1", "ada@corp", true).unwrap().unwrap_err(),
            ClaimRefusal::NoAccount,
            "the new holder of a recycled address gets nothing, not Ada's account"
        );
    }

    /// Linked to one account, asserting an address held by another: refuse, write nothing.
    #[test]
    fn an_identity_and_an_address_naming_two_accounts_is_refused() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("ada@corp", Role::Admin), None).unwrap();
        create_account(&registry, &account("bo@corp", Role::Viewer), None).unwrap();
        account_for_claim(&registry, "google", "ada-1", "ada@corp", true).unwrap().unwrap();

        assert_eq!(
            account_for_claim(&registry, "google", "ada-1", "bo@corp", true).unwrap().unwrap_err(),
            ClaimRefusal::Ambiguous
        );
        // Neither account moved.
        let bo = account_for_claim(&registry, "okta", "bo-1", "bo@corp", true).unwrap().unwrap();
        assert_eq!(bo.subject, "bo@corp");
        assert_eq!(bo.role, Role::Viewer);
    }

    /// A disabled account is refused on this path too — the switch-off reaches every way in.
    #[test]
    fn a_disabled_account_cannot_be_claimed() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("root@corp", Role::Admin), None).unwrap();
        create_account(&registry, &account("val@corp", Role::Manager), None).unwrap();
        account_for_claim(&registry, "cognito", "c-1", "val@corp", true).unwrap().unwrap();
        update_account(
            &registry,
            "val@corp",
            AccountUpdate { disabled: Some(true), ..Default::default() },
        )
        .unwrap();

        // Both the linked fast path and a fresh provider are refused.
        assert_eq!(
            account_for_claim(&registry, "cognito", "c-1", "val@corp", true).unwrap().unwrap_err(),
            ClaimRefusal::Disabled
        );
        assert_eq!(
            account_for_claim(&registry, "google", "g-1", "val@corp", true).unwrap().unwrap_err(),
            ClaimRefusal::Disabled
        );
    }

    /// `local-admin` is the *loopback display principal* (`admin_auth::LOCAL_ADMIN`), not the
    /// seeded bootstrap administrator — that one is `BOOTSTRAP_SUBJECT`, `admin`, and is not
    /// reserved here at all: it is an ordinary account row, and `create_account` refuses a second
    /// one by collision rather than by name. What keeps an issuer off it is `address_shaped`, not
    /// this check (see `a_non_address_claim_never_reaches_the_bootstrap_account`).
    #[test]
    fn a_subject_is_canonicalised_and_the_loopback_principal_name_is_refused() {
        assert_eq!(valid_subject("  Test@Example.COM ").unwrap(), "test@example.com");
        assert!(valid_subject("").is_err());
        assert!(valid_subject("two words").is_err());
        assert!(valid_subject("local-admin").is_err());
    }

    #[test]
    fn throttling_is_per_subject_and_per_address() {
        let throttles = Throttles::default();
        let address: IpAddr = "203.0.113.9".parse().unwrap();
        for _ in 0..SUBJECT_LIMIT {
            assert!(throttles.allowed("ada@corp", address));
            throttles.record_failure("ada@corp", address);
        }
        assert!(!throttles.allowed("ada@corp", address));
        // A different subject from the same address is still admitted (the address limit is
        // higher)…
        assert!(throttles.allowed("bo@corp", address));
        // …and a success clears the subject window but not the address tally.
        throttles.clear_subject("ada@corp");
        assert!(throttles.allowed("ada@corp", address));
    }

    #[test]
    fn a_password_round_trips_and_a_wrong_one_is_refused() {
        let hash = hash_password_blocking("a fine password").unwrap();
        assert!(verify_password_blocking(&hash, "a fine password"));
        assert!(!verify_password_blocking(&hash, "a wrong password"));
        assert!(!verify_password_blocking("not a hash", "a fine password"));
    }
}
