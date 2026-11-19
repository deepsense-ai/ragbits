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

use crate::store::{ReadableTable, TableDefinition};
use anyhow::{bail, Context, Result};
use argon2::password_hash::{PasswordHash, PasswordHasher, PasswordVerifier, SaltString};
use argon2::Argon2;
use base64::Engine;

use crate::admin_permissions;
use crate::registry::Registry;

/// Table names carry their module, as every ragbits redb table does (ADR 0014). Values are JSON.
const ACCOUNTS: TableDefinition<&str, &str> = TableDefinition::new("admin/accounts");
const CREDENTIALS: TableDefinition<&str, &str> = TableDefinition::new("admin/credentials");
/// Keyed by [`session_key`], the digest of the cookie's id — never the id itself.
const SESSIONS: TableDefinition<&str, &str> = TableDefinition::new("admin/sessions");
/// Key `{provider}\0{subject}` -> `{user_id, linked_at}` — one row per way a person can prove they
/// are `user_id` (retired record 0069; current contract: ADR 0233). NUL-joined: neither half can contain it, so no pair can straddle.
const IDENTITIES: TableDefinition<&str, &str> = TableDefinition::new("admin/identities");
/// Key `{address}` -> `{subject, superseded_at?}` — every address that has ever named a console
/// account (ADR 0071). The console's account key is the operator-chosen subject, so unlike the
/// agent plane nothing is re-keyed here; this table is what lets an administrator whose address
/// changed at the issuer still link a *second* provider, which by address alone they could not.
///
/// A superseded row keeps pointing at its account: the address is not free for whoever the issuer
/// recycles it to, and it does not resolve by address either.
const ADDRESSES: TableDefinition<&str, &str> = TableDefinition::new("admin/addresses");
/// Key `{account_id}` -> `{subject, linked_at}` — which launcher account the project's account is
/// (ADR 0222): the account id the application's own principals carry, recorded at sign-in, where
/// the launcher saw both halves of one person. A launcher runs one project (ADR 0240); keys an
/// earlier launcher wrote as `{project}\0{account_id}` are rewritten by
/// [`retire_project_account_keys`] at boot.
const PROJECT_ACCOUNTS: TableDefinition<&str, &str> =
    TableDefinition::new("admin/project_accounts");
/// Key: a one-time migration's name. A row means it ran.
const MIGRATIONS: TableDefinition<&str, &str> = TableDefinition::new("admin/migrations");
/// Key `{expires_at_ms:020}\t{session_key}` so the sweeper's range scan is ordered by expiry.
const SESSIONS_BY_EXPIRY: TableDefinition<&str, &str> =
    TableDefinition::new("admin/sessions_by_expiry");

/// The key a session is stored under: a SHA-256 digest of the id the cookie carries, never the id.
///
/// A session id is a bearer credential, and the store is copied wherever its database is — dumps,
/// backups, a replica. Keyed by digest, a copy of `admin/sessions`, `admin/sessions_by_expiry` or
/// `auth/application_sessions` signs nobody in; the cookie is the only place the id exists. The id
/// is 32 random bytes, so an unsalted digest is enough: there is nothing to guess.
pub(crate) fn session_key(session_id: &str) -> String {
    use sha2::{Digest, Sha256};
    base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(Sha256::digest(session_id.as_bytes()))
}

/// The console session cookie, root-scoped because the console's API (`/api`) and the routes it
/// still calls under `/ragbits` share no narrower path (ADR 0148). Every agent lives beside them on the same origin, so the
/// browser attaches it to agent requests too; the proxy strips it in both directions
/// (`crate::proxy`): an agent can neither read the operator's session nor set one (ADR 0070).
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
pub const CONSOLE_COOKIES: &[&str] =
    &[SESSION_COOKIE, OIDC_STATE_COOKIE, SETUP_COOKIE, crate::shared_auth::COOKIE];

/// A session lifetime as a cookie's `Max-Age`. Callers pass the same [`Duration`] they minted the
/// session with (`ServerConfig::session_ttl`), so the row and the browser cannot disagree about when
/// a session ends.
pub fn max_age_secs(ttl: Duration) -> i64 {
    i64::try_from(ttl.as_secs()).unwrap_or(i64::MAX)
}

/// The seeded bootstrap credential. Bounded, not permanent: seeded only into an empty table, only
/// on a loopback bind, marked `must_change_password`, and a boot error off a non-loopback bind
/// while it stands (`crate::server`).
#[cfg(test)]
pub const BOOTSTRAP_SUBJECT: &str = "admin";
#[cfg(test)]
pub const BOOTSTRAP_PASSWORD: &str = "admin";

/// Password bounds, matching the project side (`ragbits_auth.credentials`): length-only on purpose —
/// composition rules push people to predictable substitutions. The seeded default is exempt by
/// construction (it is written as a hash, not through validation).
pub const MIN_PASSWORD_LENGTH: usize = 12;
pub const MAX_PASSWORD_LENGTH: usize = 1024;

// --- roles -------------------------------------------------------------------------------------

/// The role every account is seeded with when the launcher creates the first one, and the id the
/// bootstrap account holds.
///
/// A console role is no longer an ordered enum this module owns: it is a row in `admin/roles`
/// naming a set of permissions, built by an operator in the console (`crate::admin_roles`,
/// ADR 0067). What survives here is the *string* — `Account.role` is a role id, and the three ids
/// the launcher seeds (`viewer`, `manager`, `admin`) are exactly the lower-cased serialization the
/// retired enum used, so every account row written before this change keeps working with no
/// migration and no `SCHEMA_VERSION` bump.
pub const BOOTSTRAP_ROLE: &str = "admin";

// --- rows --------------------------------------------------------------------------------------

/// Who decided an account's console role (ADR 0222). Absent means nobody has: only then may an
/// application's login hook provision one, once.
#[derive(Clone, Copy, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RoleSource {
    /// An operator, in the console or the CLI.
    Operator,
    /// The application's login hook, the one time it was asked.
    Application,
    /// An account from before this was recorded. Its role stands as it was and nothing changes it
    /// but an operator: which of the other two wrote it is not known and is not guessed.
    Migrated,
}

/// A console account as stored and as listed. Never carries the credential.
#[derive(Clone, Debug, serde::Serialize, serde::Deserialize)]
pub struct Account {
    /// Lower-cased; the launcher's only key for this person, denied by the same list as an edge
    /// subject (ADR 0036). Travels in request bodies, never a path segment — it is often an
    /// address.
    pub subject: String,
    pub display_name: String,
    /// A role id — the key of a row in `admin/roles`. A stored `"viewer"` / `"manager"` /
    /// `"admin"` is the retired enum's serialization and resolves against the seeded role of that
    /// id, which is what makes this change free of a migration.
    pub role: String,
    /// Who decided `role`, once anybody has (ADR 0222).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub role_source: Option<RoleSource>,
    /// Permissions granted to, or taken from, this person on top of their role — each optionally
    /// narrowed to projects and optionally expiring (`crate::admin_roles::Override`).
    ///
    /// On the row rather than in a table of their own: `resolve_cookie` already reads this row on
    /// every request, so a second table would buy a second read on the hot path for a handful of
    /// entries. `#[serde(default)]` is what keeps the field additive.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub overrides: Vec<crate::admin_roles::Override>,
    /// The redirect providers linked to this account so far (retired record 0069; current contract: ADR 0233) — informational, for the
    /// console to display. The authoritative map is `admin/identities`; this list is refreshed
    /// beside it so a listing needs no join.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub identities: Vec<String>,
    /// When an identity first signed in to, or was linked to, this account. An address claims an
    /// account once (ADR 0233), and this is what remembers the claim after an operator unlinks the
    /// last identity: without it the next sign-in asserting the address would re-link the identity
    /// the operator just removed (ADR 0237). Deleting and recreating the account clears it.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub claimed_at: Option<String>,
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
/// a credential and still be reached by a redirect provider (retired record 0069; current contract: ADR 0233: one person, one account,
/// several ways in), and reading `must_change_password` off the credential row alone held such a
/// sign-in at a form demanding a current password they were never given, with every other route
/// 409ing — a lockout with no way out. The project plane already gates the identical read on
/// `session.provider` (`ragbits_auth.router`); this is that gate.
#[derive(Debug, Default, Clone, Copy, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SessionOrigin {
    /// `POST /api/login`, or the password change that replaces that session. The only origin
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

pub(crate) fn now_rfc3339() -> String {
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
/// Under retired record 0069; current contract: ADR 0233 the address *is* the account key for every provider, so a second copy of this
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
            Err(crate::store::TableError::TableDoesNotExist(_)) => return Ok($absent),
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
fn account_in(txn: &crate::store::ReadTransaction, subject: &str) -> Result<Option<Account>> {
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

fn credential_in(txn: &crate::store::ReadTransaction, subject: &str) -> Result<Option<Credential>> {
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
#[cfg(test)]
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
                role: BOOTSTRAP_ROLE.into(),
                role_source: None,
                identities: Vec::new(),
                claimed_at: None,
                overrides: Vec::new(),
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

/// A guarded write's answer, so the API can map "no such account" to 404 and "that would strand
/// the launcher" to 409 without parsing an error message.
#[derive(Debug)]
pub enum WriteOutcome<T> {
    Missing,
    /// Refused: the change would leave the launcher with nobody able to govern it. Named
    /// `LastAdmin` still, because that is what it means to an operator — see
    /// [`someone_can_still_govern`] for what the launcher actually asks.
    LastAdmin,
    /// Refused: the account names a role this launcher does not hold.
    NoSuchRole(String),
    Done(T),
}

/// What a PATCH may change. `None` means "leave it".
#[derive(Debug, Default, serde::Deserialize)]
pub struct AccountUpdate {
    pub role: Option<String>,
    /// Who is deciding `role`; an operator unless the caller says otherwise. Empty `role` is a
    /// decision too: this person holds no console role.
    #[serde(skip)]
    pub role_source: Option<RoleSource>,
    pub disabled: Option<bool>,
    pub display_name: Option<String>,
    /// Replaced wholesale rather than patched entry by entry, so two operators editing one
    /// person's overrides at once cannot interleave into a set neither of them chose.
    pub overrides: Option<Vec<crate::admin_roles::Override>>,
}

/// Apply an update, refusing any change that would leave the launcher with nobody able to govern
/// it — checked inside the write transaction, so two concurrent demotions cannot each see the
/// other administrator still standing.
///
/// The update is applied to the row first and the question asked afterwards, against the tables
/// this transaction *would* commit. That is the only order that answers the real question: with
/// roles configurable, whether a change strands the launcher depends on what the account's new
/// role grants, and a check written before the write would be asking about the launcher as it is
/// rather than as it would be.
pub fn update_account(
    registry: &Registry,
    subject: &str,
    update: AccountUpdate,
) -> Result<WriteOutcome<Account>> {
    let txn = registry.database().begin_write()?;
    let outcome = {
        let mut accounts = txn.open_table(ACCOUNTS)?;
        let roles = crate::admin_roles::open_roles(&txn)?;
        let governable_before = someone_can_still_govern(&accounts, &roles, None)?;
        let existing = {
            let guard = accounts.get(subject)?;
            guard.map(|json| serde_json::from_str::<Account>(json.value())).transpose()?
        };
        match existing {
            None => WriteOutcome::Missing,
            Some(mut account) => {
                let mut unknown_role = None;
                if let Some(role) = update.role {
                    // An account pointing at a role that does not exist grants nothing at all
                    // (`admin_roles::resolve`), so this would silently lock the person out under
                    // the appearance of having been given a role.
                    if !role.is_empty() && crate::admin_roles::role_from(&roles, &role)?.is_none() {
                        unknown_role = Some(role);
                    } else {
                        account.role = role;
                        account.role_source =
                            Some(update.role_source.unwrap_or(RoleSource::Operator));
                    }
                }
                if let Some(role) = unknown_role {
                    WriteOutcome::NoSuchRole(role)
                } else {
                    if let Some(disabled) = update.disabled {
                        account.disabled = disabled;
                    }
                    if let Some(display_name) = update.display_name {
                        account.display_name = display_name;
                    }
                    if let Some(overrides) = update.overrides {
                        account.overrides = overrides;
                    }
                    account.updated_at = now_rfc3339();
                    accounts.insert(subject, serde_json::to_string(&account)?.as_str())?;
                    if guarded(
                        governable_before,
                        someone_can_still_govern(&accounts, &roles, None)?,
                    ) {
                        WriteOutcome::Done(account)
                    } else {
                        WriteOutcome::LastAdmin
                    }
                }
            }
        }
    };
    // The refusals reached after the insert are undone by dropping the transaction; the ones
    // reached before it wrote nothing, and an abort has nothing to undo either way.
    match outcome {
        WriteOutcome::Done(_) | WriteOutcome::Missing | WriteOutcome::NoSuchRole(_) => {
            // `Missing` and `NoSuchRole` wrote nothing, so committing is a no-op that keeps the
            // happy path a single exit.
            txn.commit()?;
        }
        WriteOutcome::LastAdmin => drop(txn),
    }
    Ok(outcome)
}

/// Delete an account, its credential and every live session for it — a deleted account is refused
/// on its next request, not at its cookie's expiry. Refuses the last enabled admin.
pub fn delete_account(registry: &Registry, subject: &str) -> Result<WriteOutcome<()>> {
    let txn = registry.database().begin_write()?;
    let outcome = {
        let mut accounts = txn.open_table(ACCOUNTS)?;
        let roles = crate::admin_roles::open_roles(&txn)?;
        let governable_before = someone_can_still_govern(&accounts, &roles, None)?;
        let existing = {
            let guard = accounts.get(subject)?;
            guard.map(|json| serde_json::from_str::<Account>(json.value())).transpose()?
        };
        match existing {
            None => WriteOutcome::Missing,
            Some(_) => {
                // Asked against the accounts as this delete would leave them — `besides` standing
                // in for the row, still present here, that the commit would not carry.
                if !guarded(
                    governable_before,
                    someone_can_still_govern(&accounts, &roles, Some(subject))?,
                ) {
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
                    // A link is the same gun: the next account of this address would inherit it.
                    forget_links_in(&txn, subject)?;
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

fn forget_links_in(txn: &crate::store::WriteTransaction, subject: &str) -> Result<()> {
    let mut links = txn.open_table(PROJECT_ACCOUNTS)?;
    let stale: Vec<String> = links
        .iter()?
        .filter_map(|row| row.ok())
        .filter(|(_, json)| {
            serde_json::from_str::<serde_json::Value>(json.value())
                .is_ok_and(|row| row["subject"].as_str() == Some(subject))
        })
        .map(|(key, _)| key.value().to_owned())
        .collect();
    for key in stale {
        links.remove(key.as_str())?;
    }
    Ok(())
}

/// Record that the project's `account_id` is the person the session stored under `session_key`
/// belongs to, inside a caller's transaction. A session that is gone records nothing. The newest sign-in wins: the session proves
/// this subject holds this account now.
pub(crate) fn link_session_in(
    txn: &crate::store::WriteTransaction,
    session_key: &str,
    account_id: &str,
) -> Result<()> {
    let subject = {
        let sessions = txn.open_table(SESSIONS)?;
        let row = sessions
            .get(session_key)?
            .map(|json| serde_json::from_str::<SessionRow>(json.value()))
            .transpose()?;
        row.map(|row| row.subject)
    };
    let Some(subject) = subject else {
        return Ok(());
    };
    if account_id.is_empty() || account_id.contains('\0') {
        return Ok(());
    }
    txn.open_table(PROJECT_ACCOUNTS)?.insert(
        account_id,
        serde_json::json!({"subject": subject, "linked_at": now_rfc3339()}).to_string().as_str(),
    )?;
    Ok(())
}

/// Every `account id -> subject` link of the project.
pub fn project_links(registry: &Registry) -> Result<HashMap<String, String>> {
    let txn = registry.database().begin_read()?;
    let table = read_table!(txn, PROJECT_ACCOUNTS, HashMap::new());
    let mut links = HashMap::new();
    for row in table.iter()? {
        let (key, json) = row?;
        let value: serde_json::Value = serde_json::from_str(json.value())?;
        if let Some(subject) = value["subject"].as_str() {
            links.insert(key.value().to_owned(), subject.to_owned());
        }
    }
    Ok(links)
}

/// Rewrite the links an earlier launcher keyed `{project}\0{account_id}` to the bare account id
/// (ADR 0240), in one write transaction: `project`'s rows keep their link under the new key, any
/// other project's rows are dropped — they named accounts of a project this launcher does not run.
/// A key without the separator is already rewritten, so a second boot changes nothing. Returns how
/// many rows were rewritten or dropped.
pub fn retire_project_account_keys(registry: &Registry, project: &str) -> Result<usize> {
    let txn = registry.database().begin_write()?;
    let changed = {
        let mut links = txn.open_table(PROJECT_ACCOUNTS)?;
        let old: Vec<(String, String)> = links
            .iter()?
            .map(|row| row.map(|(key, value)| (key.value().to_owned(), value.value().to_owned())))
            .filter(|row| row.as_ref().map_or(true, |(key, _)| key.contains('\0')))
            .collect::<Result<_>>()?;
        for (key, value) in &old {
            links.remove(key)?;
            if let Some((owner, account_id)) = key.split_once('\0') {
                if owner == project && !account_id.is_empty() && !account_id.contains('\0') {
                    links.insert(account_id, value)?;
                }
            }
        }
        old.len()
    };
    txn.commit()?;
    Ok(changed)
}

/// Rewrite every session row an earlier launcher keyed by its raw id to [`session_key`], once, in
/// one write transaction: `admin/sessions`, `admin/sessions_by_expiry` and
/// `auth/application_sessions`. A digest looks like an id (both are 43 base64url characters), so
/// only the `hashed_session_keys` marker says whether a row was rewritten; a store created by this
/// launcher is marked on its first boot with nothing to rewrite. Live sessions survive: the cookie
/// still carries the id, and the id now hashes to the row. Returns how many sessions were rewritten.
pub fn hash_session_keys(registry: &Registry) -> Result<usize> {
    const MARK: &str = "hashed_session_keys";
    let txn = registry.database().begin_write()?;
    let rewritten = {
        let mut marks = txn.open_table(MIGRATIONS)?;
        if marks.get(MARK)?.is_some() {
            return Ok(0);
        }
        let mut sessions = txn.open_table(SESSIONS)?;
        let rows: Vec<(String, String)> = sessions
            .iter()?
            .map(|row| row.map(|(key, value)| (key.value().to_owned(), value.value().to_owned())))
            .collect::<Result<_>>()?;
        for (id, value) in &rows {
            sessions.remove(id.as_str())?;
            sessions.insert(session_key(id).as_str(), value.as_str())?;
        }
        let mut by_expiry = txn.open_table(SESSIONS_BY_EXPIRY)?;
        let index: Vec<String> = by_expiry
            .iter()?
            .map(|row| row.map(|(key, _)| key.value().to_owned()))
            .collect::<Result<_>>()?;
        for key in &index {
            by_expiry.remove(key.as_str())?;
            if let Some((expiry, id)) = key.split_once('\t') {
                by_expiry.insert(format!("{expiry}\t{}", session_key(id)).as_str(), "")?;
            }
        }
        crate::shared_auth::rekey_in(&txn, session_key)?;
        marks.insert(MARK, now_rfc3339().as_str())?;
        rows.len()
    };
    txn.commit()?;
    Ok(rewritten)
}

/// Every current address and the account holding it. A superseded address names nobody (ADR 0071).
pub fn current_addresses(registry: &Registry) -> Result<HashMap<String, String>> {
    let txn = registry.database().begin_read()?;
    let table = read_table!(txn, ADDRESSES, HashMap::new());
    let mut addresses = HashMap::new();
    for row in table.iter()? {
        let (address, json) = row?;
        let value: serde_json::Value = serde_json::from_str(json.value())?;
        if let (Some(subject), true) = (value["subject"].as_str(), value["superseded_at"].is_null())
        {
            addresses.insert(address.value().to_owned(), subject.to_owned());
        }
    }
    Ok(addresses)
}

/// The upgrade to one account (ADR 0222), once: stamp every existing account `migrated`, leaving its
/// role exactly as it is, and link the project accounts live sessions already prove.
///
/// **Once** is the point of the marker: an account created afterwards with no decision must stay
/// undecided for its application's first answer, and a later boot must not read it as an old one.
/// Nobody's role is touched, an empty one included: stamping it is what stops a hook promoting a
/// person after the upgrade. Returns how many accounts were stamped.
pub fn migrate_to_one_account(registry: &Registry) -> Result<usize> {
    let txn = registry.database().begin_write()?;
    let stamped = {
        let mut marks = txn.open_table(MIGRATIONS)?;
        if marks.get("one_account")?.is_some() {
            return Ok(0);
        }
        let mut accounts = txn.open_table(ACCOUNTS)?;
        let rows: Vec<Account> = accounts
            .iter()?
            .map(|row| Ok(serde_json::from_str(row?.1.value())?))
            .collect::<Result<_>>()?;
        let mut stamped = 0;
        for mut account in rows {
            if account.role_source.is_none() {
                account.role_source = Some(RoleSource::Migrated);
                accounts
                    .insert(account.subject.as_str(), serde_json::to_string(&account)?.as_str())?;
                stamped += 1;
            }
        }
        drop(accounts);
        for (session, account_id) in crate::shared_auth::application_accounts_in(&txn)? {
            link_session_in(&txn, &session, &account_id)?;
        }
        marks.insert("one_account", now_rfc3339().as_str())?;
        stamped
    };
    txn.commit()?;
    Ok(stamped)
}

/// Delete every live session belonging to `subject`, inside the caller's transaction.
///
/// Shared by account deletion and password reset: "her session leaked — reset her password" is
/// the canonical incident response, and a reset that leaves the intruder's cookie live for the
/// rest of its TTL is a remediation that does not remediate.
fn delete_sessions_for_in(txn: &crate::store::WriteTransaction, subject: &str) -> Result<()> {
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
        crate::shared_auth::forget_in(txn, id.as_str())?;
        by_expiry.remove(expiry_key(expires_at_ms, &id).as_str())?;
    }
    Ok(())
}

/// Whether some enabled console user can govern this launcher — hold, launcher-wide, every
/// permission in `admin_permissions::GOVERNING`.
///
/// The successor to "at least one enabled account holds `Role::Admin`", and the reason it had to
/// change: with roles configurable, governance is not a property of the account row any more. It
/// is a property of the account *and* the role it points at *and* the overrides on it, so the
/// question can only be answered by resolving all three — which is exactly what makes it
/// answerable about an edit to a **role**, the new way to lock every operator out at once.
///
/// **Guarded writes compare this before and after**, refusing only a change that takes governance
/// away (see [`guarded`]). Asking only about the "after" would wedge two legitimate launchers that
/// never had it: a fresh registry with no console users, and an edge-authenticated deployment
/// (ADR 0024) where the operators sign in through the edge and any console users are extras. Both
/// would find every role edit refused for protecting an entrance they do not use.
///
/// Takes both tables rather than a transaction because each caller already holds one of them open
/// and redb will not open the same table twice: an account write opens `admin/accounts` mutably
/// and reads `admin/roles`, a role write does the reverse.
///
/// `besides` excludes a subject about to be deleted — a row still present in the table this
/// transaction is examining, but not in the one it would commit.
pub fn someone_can_still_govern(
    accounts: &impl ReadableTable,
    roles: &impl ReadableTable,
    besides: Option<&str>,
) -> Result<bool> {
    let now = chrono::Utc::now();
    // One role is held by many accounts; resolving it once per account would re-read and re-parse
    // the same row for every operator on a launcher with a hundred of them.
    let mut resolved: HashMap<String, bool> = HashMap::new();
    for row in accounts.iter()? {
        let (subject, json) = row?;
        if besides == Some(subject.value()) {
            continue;
        }
        let account: Account = serde_json::from_str(json.value())?;
        if account.disabled {
            continue;
        }
        // An override can carry governance on its own, and can take it away — so an account with
        // any override is resolved in full rather than answered from the per-role cache.
        if account.overrides.is_empty() {
            if let Some(governs) = resolved.get(&account.role) {
                if *governs {
                    return Ok(true);
                }
                continue;
            }
        }
        let role = crate::admin_roles::role_from(roles, &account.role)?;
        // Temporary allows cannot be the last recovery path: they can expire without a write.
        // Keep denies in the calculation, including temporary ones, so we require authority now
        // as well as after all temporary grants have lapsed.
        let durable: Vec<_> = account
            .overrides
            .iter()
            .filter(|entry| {
                entry.effect == crate::admin_roles::Effect::Deny || entry.expires_at.is_none()
            })
            .cloned()
            .collect();
        let permissions = crate::admin_roles::resolve(role.as_ref(), &durable, now);
        let governs =
            admin_permissions::GOVERNING.iter().all(|permission| permissions.allows(permission));
        if account.overrides.is_empty() {
            resolved.insert(account.role.clone(), governs);
        }
        if governs {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Whether a guarded write may stand: refuse it only when it *takes away* the launcher's ability
/// to govern itself.
///
/// `before` is [`someone_can_still_govern`] read before the write was applied, `after` the same
/// question against the tables the transaction would commit. A launcher that could not govern
/// itself beforehand is not made worse by this write, and refusing there is how an edge-only
/// deployment ends up unable to edit a role it is perfectly entitled to edit.
pub fn guarded(before: bool, after: bool) -> bool {
    after || !before
}

/// The subjects of every console user holding `role`, in table order — what a role delete is
/// refused with, so the console can name who to move first.
pub fn subjects_holding(accounts: &impl ReadableTable, role: &str) -> Result<Vec<String>> {
    let mut holders = Vec::new();
    for row in accounts.iter()? {
        let (subject, json) = row?;
        let account: Account = serde_json::from_str(json.value())?;
        if account.role == role {
            holders.push(subject.value().to_owned());
        }
    }
    Ok(holders)
}

/// Open the accounts table inside a write transaction, for a sibling module whose write has to ask
/// a question about the accounts (`crate::admin_roles`).
pub(crate) fn open_accounts(
    txn: &crate::store::WriteTransaction,
) -> Result<crate::store::Table<'_>> {
    Ok(txn.open_table(ACCOUNTS)?)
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
        Err(crate::store::TableError::TableDoesNotExist(_)) => {
            return Ok(vec![false; subjects.len()])
        }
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
    /// The issuer would not say the address is verified. Linking is by address (retired record 0069; current contract: ADR 0233), so the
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
    /// A new identity asserts the address of an account another identity already signs in to. An
    /// address claims an account once, the first time anyone signs in to it; after that a second
    /// way in is an administrator's decision, never an address match (ADR 0233).
    LinkRequired,
}

/// Resolve a redirect sign-in to the one console account it may open: a known `(provider,
/// subject)` wins outright — it survives the address changing at the issuer — else a verified
/// address *claims* the account an operator created for it, whichever provider the operator
/// expected, but only while no identity signs in to that account yet. An account somebody already
/// signs in to is never reached by a second identity's address: that is
/// [`ClaimRefusal::LinkRequired`] (ADR 0233, replacing retired record 0069; current contract: ADR 0233's join on the console plane).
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
                Some(account)
                    if linked.is_none()
                        && (account.claimed_at.is_some()
                            || account_has_identity(&identities, &account.subject)?) =>
                {
                    Err(ClaimRefusal::LinkRequired)
                }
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
                        let listed = account.identities.iter().any(|name| name == provider);
                        if !listed || account.claimed_at.is_none() {
                            if !listed {
                                account.identities.push(provider.to_owned());
                                account.identities.sort();
                            }
                            account.claimed_at.get_or_insert_with(now_rfc3339);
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

/// Move an identity recorded under the token's `sub` to the id the provider's `subject_claim` names
/// now, before [`account_for_claim`] looks it up. Both ids come from one verified token, so they are
/// the same person at the same issuer; without this, configuring `subject_claim` on a provider
/// people already sign in with would turn every one of them into a stranger to their own account
/// (`link_required`). Nothing moves when the new id is already recorded, and the read-only check
/// keeps the returning signer's path free of a write.
pub fn rekey_identity(registry: &Registry, provider: &str, from: &str, to: &str) -> Result<()> {
    if from == to || [from, to].iter().any(|id| id.is_empty() || id.chars().any(char::is_control)) {
        return Ok(());
    }
    let (old_key, new_key) = (format!("{provider}\0{from}"), format!("{provider}\0{to}"));
    {
        let txn = registry.database().begin_read()?;
        let identities = txn.open_table(IDENTITIES)?;
        if identities.get(old_key.as_str())?.is_none()
            || identities.get(new_key.as_str())?.is_some()
        {
            return Ok(());
        }
    }
    let txn = registry.database().begin_write()?;
    {
        let mut identities = txn.open_table(IDENTITIES)?;
        let moved = identities.get(old_key.as_str())?.map(|row| row.value().to_owned());
        if let Some(row) = moved {
            if identities.get(new_key.as_str())?.is_none() {
                identities.insert(new_key.as_str(), row.as_str())?;
                identities.remove(old_key.as_str())?;
            }
        }
    }
    txn.commit()?;
    Ok(())
}

/// Read the owner of one exact identity without claiming or modifying an account.
pub fn identity_owner(
    registry: &Registry,
    provider: &str,
    subject: &str,
) -> Result<Option<String>> {
    let txn = registry.database().begin_read()?;
    Ok(linked_account_in(&txn, &format!("{provider}\0{subject}"))?.map(|account| account.subject))
}

/// The exact identities an operator may manage; provider labels alone cannot identify an unlink.
pub fn account_identities(registry: &Registry, account: &str) -> Result<Vec<serde_json::Value>> {
    let txn = registry.database().begin_read()?;
    let table = read_table!(txn, IDENTITIES, Vec::new());
    let mut rows = Vec::new();
    for row in table.iter()? {
        let (key, value) = row?;
        let value: serde_json::Value = serde_json::from_str(value.value())?;
        if value["user_id"].as_str() == Some(account) {
            if let Some((provider, subject)) = key.value().split_once('\0') {
                rows.push(serde_json::json!({"provider": provider, "subject": subject,
                    "linked_at": value["linked_at"], "linked_by": value["linked_by"]}));
            }
        }
    }
    Ok(rows)
}

/// Explicit links never move an identity. An optional session fences a self-service completion.
pub fn link_identity(
    registry: &Registry,
    account: &str,
    provider: &str,
    subject: &str,
    linked_by: &str,
    session: Option<&str>,
) -> Result<()> {
    anyhow::ensure!(
        !provider.is_empty()
            && !subject.is_empty()
            && !provider.chars().any(char::is_control)
            && !subject.chars().any(char::is_control),
        "invalid identity"
    );
    let txn = registry.database().begin_write()?;
    {
        let mut accounts = txn.open_table(ACCOUNTS)?;
        let mut record: Account = accounts
            .get(account)?
            .map(|row| serde_json::from_str(row.value()))
            .transpose()?
            .ok_or_else(|| anyhow::anyhow!("unknown account"))?;
        anyhow::ensure!(!record.disabled, "account disabled");
        if let Some(session) = session {
            let sessions = txn.open_table(SESSIONS)?;
            let held: SessionRow = sessions
                .get(session_key(session).as_str())?
                .map(|row| serde_json::from_str(row.value()))
                .transpose()?
                .ok_or_else(|| anyhow::anyhow!("session ended"))?;
            anyhow::ensure!(
                held.subject == account && held.expires_at_ms > now_ms(),
                "session ended"
            );
        }
        let key = format!("{provider}\0{subject}");
        let mut identities = txn.open_table(IDENTITIES)?;
        let existing: Option<serde_json::Value> = identities
            .get(key.as_str())?
            .map(|row| serde_json::from_str(row.value()))
            .transpose()?;
        if let Some(existing) = existing {
            anyhow::ensure!(
                existing["user_id"].as_str() == Some(account),
                "identity belongs to another account"
            );
        } else {
            identities.insert(
                key.as_str(),
                serde_json::json!({"user_id": account,
                "linked_at": now_rfc3339(), "linked_by": linked_by})
                .to_string()
                .as_str(),
            )?;
        }
        let listed = record.identities.iter().any(|name| name == provider);
        if !listed || record.claimed_at.is_none() {
            if !listed {
                record.identities.push(provider.to_owned());
                record.identities.sort();
            }
            record.claimed_at.get_or_insert_with(now_rfc3339);
            record.updated_at = now_rfc3339();
            accounts.insert(account, serde_json::to_string(&record)?.as_str())?;
        }
    }
    txn.commit()?;
    Ok(())
}

/// Unlinking ends all launcher sessions: older sessions did not record the identity that opened them.
pub fn unlink_identity(
    registry: &Registry,
    account: &str,
    provider: &str,
    subject: &str,
) -> Result<()> {
    let txn = registry.database().begin_write()?;
    {
        let mut accounts = txn.open_table(ACCOUNTS)?;
        let mut record: Account = accounts
            .get(account)?
            .map(|row| serde_json::from_str(row.value()))
            .transpose()?
            .ok_or_else(|| anyhow::anyhow!("unknown account"))?;
        let mut identities = txn.open_table(IDENTITIES)?;
        let key = format!("{provider}\0{subject}");
        let existing: serde_json::Value = identities
            .get(key.as_str())?
            .map(|row| serde_json::from_str(row.value()))
            .transpose()?
            .ok_or_else(|| anyhow::anyhow!("unknown identity"))?;
        anyhow::ensure!(
            existing["user_id"].as_str() == Some(account),
            "identity belongs to another account"
        );
        let mut remaining = std::collections::BTreeSet::new();
        for row in identities.iter()? {
            let (other, value) = row?;
            let value: serde_json::Value = serde_json::from_str(value.value())?;
            if other.value() != key && value["user_id"].as_str() == Some(account) {
                if let Some((name, _)) = other.value().split_once('\0') {
                    remaining.insert(name.to_owned());
                }
            }
        }
        // Keep a way back in, including for the last governing operator.
        anyhow::ensure!(
            !remaining.is_empty() || txn.open_table(CREDENTIALS)?.get(account)?.is_some(),
            "link another identity or set a password before removing the last sign-in"
        );
        identities.remove(key.as_str())?;
        record.identities = remaining.into_iter().collect();
        // The account was claimed — this identity proves it — so an address never claims it again,
        // even with no identity left: the unlinked one gets `link_required` like a stranger.
        record.claimed_at.get_or_insert_with(now_rfc3339);
        record.updated_at = now_rfc3339();
        accounts.insert(account, serde_json::to_string(&record)?.as_str())?;
        delete_sessions_for_in(&txn, account)?;
    }
    txn.commit()?;
    Ok(())
}

// --- sessions ----------------------------------------------------------------------------------

/// Whether any identity already signs in to `subject` — what ends an address's claim on it.
fn account_has_identity(identities: &crate::store::Table<'_>, subject: &str) -> Result<bool> {
    for row in identities.iter()? {
        let (_, json) = row?;
        if serde_json::from_str::<serde_json::Value>(json.value())
            .ok()
            .and_then(|row| row["user_id"].as_str().map(str::to_owned))
            .as_deref()
            == Some(subject)
        {
            return Ok(true);
        }
    }
    Ok(false)
}

/// Whether `subject` already has at least one row in `admin/addresses`.
///
/// The test that retires the bare-subject fallback for one account: an account the address table
/// knows about is resolved *only* through it, so an address its holder has left cannot reach it
/// by happening to look like its key.
fn account_holds_any_address(addresses: &crate::store::Table<'_>, subject: &str) -> Result<bool> {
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
    txn: &crate::store::ReadTransaction,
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
fn linked_account_in(
    txn: &crate::store::ReadTransaction,
    identity_key: &str,
) -> Result<Option<Account>> {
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
/// `expires_at`, exactly the project side's shape. `ttl` is the configured lifetime
/// (`ServerConfig::session_ttl`); the cookie set with the id carries the same one. Returns the id
/// to set as the cookie.
pub fn new_session(
    registry: &Registry,
    subject: &str,
    origin: SessionOrigin,
    ttl: Duration,
) -> Result<String> {
    let raw: [u8; 32] = rand::random();
    let id = base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(raw);
    let expires_at_ms = now_ms().saturating_add(u64::try_from(ttl.as_millis()).unwrap_or(u64::MAX));
    let row = SessionRow {
        subject: subject.to_owned(),
        created_at: now_rfc3339(),
        expires_at_ms,
        origin,
    };
    let key = session_key(&id);
    let txn = registry.database().begin_write()?;
    txn.open_table(SESSIONS)?.insert(key.as_str(), serde_json::to_string(&row)?.as_str())?;
    txn.open_table(SESSIONS_BY_EXPIRY)?.insert(expiry_key(expires_at_ms, &key).as_str(), "")?;
    txn.commit()?;
    Ok(id)
}

pub fn delete_session(registry: &Registry, session_id: &str) -> Result<()> {
    let key = session_key(session_id);
    let txn = registry.database().begin_write()?;
    crate::shared_auth::forget_in(&txn, &key)?;
    {
        let mut sessions = txn.open_table(SESSIONS)?;
        // Owned before the index write: the removal's access guard borrows the table.
        let removed: Option<SessionRow> = {
            let guard = sessions.remove(key.as_str())?;
            guard.map(|json| serde_json::from_str(json.value())).transpose()?
        };
        if let Some(row) = removed {
            txn.open_table(SESSIONS_BY_EXPIRY)?
                .remove(expiry_key(row.expires_at_ms, &key).as_str())?;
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
    /// Boxed: the other three variants carry nothing, and this one grew an account row, a
    /// credential flag and a resolved permission set — an enum that size is moved on every
    /// request the gate sees, authenticated or not.
    Resolved(Box<ResolvedSession>),
}

/// Everything one live session resolves to, off a single snapshot.
#[derive(Debug)]
pub struct ResolvedSession {
    pub account: Account,
    pub must_change_password: bool,
    /// Resolved from the same snapshot as the account row, so a request is never judged against
    /// an account read at one instant and a role read at another.
    pub permissions: crate::admin_roles::Permissions,
}

/// Resolve the session cookie in `headers`, reading the account row *fresh* — a role change, an
/// edit to that role, an expired override or a disable lands on the holder's next request, not at
/// their cookie's expiry (the same shape as `rb2-auth`'s per-request access read).
pub fn resolve_cookie(
    registry: &Registry,
    headers: &axum::http::HeaderMap,
) -> Result<SessionOutcome> {
    let console = cookie_value(headers, SESSION_COOKIE);
    let shared = cookie_value(headers, crate::shared_auth::COOKIE);
    let selected = match (console, shared) {
        (CookieLookup::Duplicate, _) | (_, CookieLookup::Duplicate) => CookieLookup::Duplicate,
        (CookieLookup::One(a), CookieLookup::One(b)) if a != b => CookieLookup::Duplicate,
        (_, CookieLookup::One(value)) | (CookieLookup::One(value), _) => CookieLookup::One(value),
        _ => CookieLookup::Absent,
    };
    let session_id = match selected {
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
            .get(session_key(&session_id).as_str())?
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
    // The fourth row off the same snapshot. A role the launcher no longer holds resolves to
    // nothing rather than erroring: the gate then refuses every route, which is the direction to
    // fail in, and the console shows the account as holding a role that is gone.
    let role = crate::admin_roles::role_in(&txn, &account.role)?;
    let permissions =
        crate::admin_roles::resolve(role.as_ref(), &account.overrides, chrono::Utc::now());
    Ok(SessionOutcome::Resolved(Box::new(ResolvedSession {
        account,
        must_change_password,
        permissions,
    })))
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
                crate::shared_auth::forget_in(&txn, session_id)?;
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

/// Create the launcher's first account from the console role the application's login hook asserted
/// (ADR 0151) — the opt-in alternative to the owner setup link. Only while the account table is
/// empty, and only for a role that governs: the first account must be able to administer the
/// console, or the launcher would hold accounts with nobody able to run it. Marks setup as
/// initialised, so a setup link can never claim ownership afterwards. Returns whether it created.
pub fn create_first_account_from_hook(
    registry: &Registry,
    subject: &str,
    role: &str,
) -> Result<bool> {
    let subject = valid_subject(subject)?;
    if !address_shaped(&subject) {
        bail!("the owner requires an email address");
    }
    let txn = registry.database().begin_write()?;
    let created = {
        let mut accounts = txn.open_table(ACCOUNTS)?;
        let roles = crate::admin_roles::open_roles(&txn)?;
        let governs = {
            let row = crate::admin_roles::role_from(&roles, role)?;
            let permissions = crate::admin_roles::resolve(row.as_ref(), &[], chrono::Utc::now());
            crate::admin_permissions::GOVERNING
                .iter()
                .all(|permission| permissions.allows(permission))
        };
        if !governs || accounts.iter()?.next().is_some() {
            false
        } else {
            let now = now_rfc3339();
            let account = Account {
                subject: subject.clone(),
                display_name: subject.clone(),
                role: role.into(),
                role_source: Some(RoleSource::Application),
                identities: Vec::new(),
                claimed_at: None,
                overrides: Vec::new(),
                disabled: false,
                created_at: now.clone(),
                updated_at: now,
            };
            accounts.insert(subject.as_str(), serde_json::to_string(&account)?.as_str())?;
            txn.open_table(ADDRESSES)?.insert(
                subject.as_str(),
                serde_json::json!({"subject": subject}).to_string().as_str(),
            )?;
            let mut setup = txn.open_table(OWNER_SETUP)?;
            setup.insert("owner", subject.as_str())?;
            setup.insert("initialized", "true")?;
            setup.remove("pending")?;
            true
        }
    };
    txn.commit()?;
    Ok(created)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::DEFAULT_SESSION_TTL;

    /// Seeded with the three built-in roles, as `crate::server` seeds a real one at boot: every
    /// guarded write here resolves an account's role to answer whether anyone can still govern,
    /// and against an empty roles table the honest answer is nobody.
    fn registry() -> (tempfile::TempDir, Registry) {
        let dir = tempfile::tempdir().unwrap();
        let registry = Registry::open_at(dir.path().join("registry.redb")).unwrap();
        crate::admin_roles::seed_roles_if_empty(&registry).unwrap();
        (dir, registry)
    }

    fn account(subject: &str, role: &str) -> Account {
        Account {
            subject: subject.into(),
            display_name: subject.into(),
            role: role.into(),
            role_source: None,
            identities: Vec::new(),
            claimed_at: None,
            overrides: Vec::new(),
            disabled: false,
            created_at: now_rfc3339(),
            updated_at: now_rfc3339(),
        }
    }

    #[test]
    fn a_changed_subject_claim_preserves_the_console_account() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("ada@corp", "manager"), None).unwrap();
        account_for_claim(&registry, "microsoft", "pairwise", "ada@corp", true).unwrap().unwrap();
        for _ in 0..2 {
            rekey_identity(&registry, "microsoft", "pairwise", "object").unwrap();
            let resolved = account_for_claim(&registry, "microsoft", "object", "ada@corp", true)
                .unwrap()
                .unwrap();
            assert_eq!(resolved.subject, "ada@corp");
            assert_eq!(resolved.role, "manager");
        }
        assert!(identity_owner(&registry, "microsoft", "pairwise").unwrap().is_none());
        assert_eq!(account_identities(&registry, "ada@corp").unwrap().len(), 1);
    }

    fn cookie_headers(session: &str) -> axum::http::HeaderMap {
        let mut headers = axum::http::HeaderMap::new();
        headers.insert(
            axum::http::header::COOKIE,
            format!("{SESSION_COOKIE}={session}").parse().unwrap(),
        );
        headers
    }

    /// ADR 0151: with roles from the hook there is no setup link, so the first sign-in whose
    /// asserted role governs becomes the owner — and only such a one, or the launcher would hold
    /// accounts with nobody able to administer them. Once it exists, setup is over for good.
    #[test]
    fn the_hook_creates_the_first_account_only_for_a_governing_role() {
        let (_dir, registry) = registry();
        assert!(!create_first_account_from_hook(&registry, "viewer@example.com", "viewer").unwrap());
        assert!(!create_first_account_from_hook(&registry, "nobody@example.com", "").unwrap());
        assert!(!accounts_exist(&registry).unwrap());

        assert!(
            create_first_account_from_hook(&registry, "owner@example.com", BOOTSTRAP_ROLE).unwrap()
        );
        let owner = account_for_claim(&registry, "google", "123", "owner@example.com", true)
            .unwrap()
            .unwrap();
        assert_eq!(owner.role, BOOTSTRAP_ROLE);
        assert!(owner_setup_token(&registry).unwrap().is_none(), "setup is initialised");
        assert!(!create_first_account_from_hook(&registry, "second@example.com", BOOTSTRAP_ROLE)
            .unwrap());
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
        assert_eq!(accounts[0].role, "admin");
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
        assert!(
            create_account(&registry, &account("ada@corp", "admin"), Some((&hash, false))).unwrap()
        );
        assert!(!create_account(&registry, &account("ada@corp", "viewer"), None).unwrap());

        // The refusal left the original untouched.
        let stored = get_account(&registry, "ada@corp").unwrap().unwrap();
        assert_eq!(stored.role, "admin");
    }

    /// **The no-migration property.** Account rows written before configurable roles existed carry
    /// `"role":"manager"` — the retired enum's lower-cased serialization — and no `overrides` key
    /// at all. They have to keep loading, and keep resolving to exactly the tier they named, or
    /// this change would silently re-permission every existing operator on the upgrade that
    /// introduced it. This is why `SCHEMA_VERSION` does not move.
    #[test]
    fn an_account_row_written_before_configurable_roles_still_loads_and_resolves() {
        let (_dir, registry) = registry();
        // Written as the old binary wrote it: the exact JSON, straight into the table.
        let legacy = r#"{"subject":"val@corp","display_name":"Val","role":"manager",
                         "created_at":"2026-09-01T10:00:00Z","updated_at":"2026-09-01T10:00:00Z"}"#;
        let txn = registry.database().begin_write().unwrap();
        txn.open_table(ACCOUNTS).unwrap().insert("val@corp", legacy).unwrap();
        txn.commit().unwrap();

        let account = get_account(&registry, "val@corp").unwrap().unwrap();
        assert_eq!(account.role, "manager");
        assert!(account.overrides.is_empty());
        assert!(!account.disabled);

        let role = crate::admin_roles::get_role(&registry, &account.role).unwrap();
        let permissions =
            crate::admin_roles::resolve(role.as_ref(), &account.overrides, chrono::Utc::now());
        // The manager tier, exactly as it was: operates, does not govern.
        assert!(permissions.allows(crate::admin_permissions::PROJECTS_OPERATE));
        assert!(permissions.allows(crate::admin_permissions::PROJECT_USERS_MANAGE));
        assert!(!permissions.allows(crate::admin_permissions::CONSOLE_USERS_MANAGE));
        assert!(!permissions.allows(crate::admin_permissions::CONSOLE_ROLES_MANAGE));
    }

    /// The property the whole role model hangs off: the launcher can never be left with nobody
    /// able to administer it — not by demotion, not by disable, not by delete.
    #[test]
    fn the_last_enabled_admin_can_be_neither_demoted_disabled_nor_deleted() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("ada@corp", "admin"), None).unwrap();
        create_account(&registry, &account("val@corp", "manager"), None).unwrap();

        let demote = AccountUpdate { role: Some("manager".into()), ..Default::default() };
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
        create_account(&registry, &account("bo@corp", "admin"), None).unwrap();
        let demote = AccountUpdate { role: Some("manager".into()), ..Default::default() };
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
        create_account(&registry, &account("ada@corp", "admin"), None).unwrap();
        create_account(&registry, &account("val@corp", "viewer"), None).unwrap();
        let session =
            new_session(&registry, "val@corp", SessionOrigin::Password, DEFAULT_SESSION_TTL)
                .unwrap();

        assert!(matches!(delete_account(&registry, "val@corp").unwrap(), WriteOutcome::Done(())));

        let headers = cookie_headers(&session);
        assert!(matches!(resolve_cookie(&registry, &headers).unwrap(), SessionOutcome::Absent));
    }

    /// The account row is read fresh on every resolution, so a disable lands on the holder's next
    /// request with their still-valid cookie — refused, not treated as signed out.
    #[test]
    fn a_disabled_account_is_refused_on_a_session_that_was_valid() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("ada@corp", "admin"), None).unwrap();
        create_account(&registry, &account("val@corp", "viewer"), None).unwrap();
        let session =
            new_session(&registry, "val@corp", SessionOrigin::Password, DEFAULT_SESSION_TTL)
                .unwrap();
        let headers = cookie_headers(&session);
        assert!(matches!(
            resolve_cookie(&registry, &headers).unwrap(),
            SessionOutcome::Resolved { .. }
        ));

        let disable = AccountUpdate { disabled: Some(true), ..Default::default() };
        update_account(&registry, "val@corp", disable).unwrap();

        assert!(matches!(resolve_cookie(&registry, &headers).unwrap(), SessionOutcome::Disabled));
    }

    /// The row expires at the lifetime it was minted with — the same one the cookie carries.
    #[test]
    fn a_session_row_expires_after_the_ttl_it_was_minted_with() {
        let (_dir, registry) = registry();
        let ttl = Duration::from_secs(720 * 60 * 60);
        let before = now_ms();
        let session = new_session(&registry, "ada@corp", SessionOrigin::Password, ttl).unwrap();
        let after = now_ms();
        let txn = registry.database().begin_read().unwrap();
        let row: SessionRow = serde_json::from_str(
            txn.open_table(SESSIONS)
                .unwrap()
                .get(session_key(&session).as_str())
                .unwrap()
                .unwrap()
                .value(),
        )
        .unwrap();
        let ttl_ms = u64::try_from(ttl.as_millis()).unwrap();
        assert!((before + ttl_ms..=after + ttl_ms).contains(&row.expires_at_ms));
        assert_eq!(max_age_secs(ttl), 720 * 60 * 60);
    }

    /// A copy of the store signs nobody in: the cookie's id is stored nowhere, only its digest.
    #[test]
    fn a_session_is_stored_under_its_digest_and_still_resolves() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("ada@corp", "admin"), None).unwrap();
        let session =
            new_session(&registry, "ada@corp", SessionOrigin::Password, DEFAULT_SESSION_TTL)
                .unwrap();
        let txn = registry.database().begin_read().unwrap();
        let sessions = txn.open_table(SESSIONS).unwrap();
        assert!(sessions.get(session.as_str()).unwrap().is_none());
        assert!(sessions.get(session_key(&session).as_str()).unwrap().is_some());
        let index: Vec<String> = txn
            .open_table(SESSIONS_BY_EXPIRY)
            .unwrap()
            .iter()
            .unwrap()
            .map(|row| row.unwrap().0.value().to_owned())
            .collect();
        assert!(index.iter().all(|key| !key.contains(&session)));
        drop(sessions);
        drop(txn);
        let headers = cookie_headers(&session);
        assert!(matches!(
            resolve_cookie(&registry, &headers).unwrap(),
            SessionOutcome::Resolved(_)
        ));
        delete_session(&registry, &session).unwrap();
        assert!(matches!(resolve_cookie(&registry, &headers).unwrap(), SessionOutcome::Absent));
    }

    /// An upgrade keeps everyone signed in: rows keyed by the raw id are rekeyed once, and the
    /// marker stops a second boot hashing a digest again.
    #[test]
    fn sessions_an_earlier_launcher_keyed_by_id_are_rekeyed_once() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("ada@corp", "admin"), None).unwrap();
        let id = "an-id-an-earlier-launcher-stored-as-the-key";
        let row = SessionRow {
            subject: "ada@corp".into(),
            created_at: now_rfc3339(),
            expires_at_ms: now_ms() + 60_000,
            origin: SessionOrigin::Password,
        };
        let txn = registry.database().begin_write().unwrap();
        txn.open_table(SESSIONS)
            .unwrap()
            .insert(id, serde_json::to_string(&row).unwrap().as_str())
            .unwrap();
        txn.open_table(SESSIONS_BY_EXPIRY)
            .unwrap()
            .insert(expiry_key(row.expires_at_ms, id).as_str(), "")
            .unwrap();
        txn.commit().unwrap();
        let headers = cookie_headers(id);
        assert!(matches!(resolve_cookie(&registry, &headers).unwrap(), SessionOutcome::Absent));
        assert_eq!(hash_session_keys(&registry).unwrap(), 1);
        assert!(matches!(
            resolve_cookie(&registry, &headers).unwrap(),
            SessionOutcome::Resolved(_)
        ));
        assert_eq!(hash_session_keys(&registry).unwrap(), 0);
        assert!(matches!(
            resolve_cookie(&registry, &headers).unwrap(),
            SessionOutcome::Resolved(_)
        ));
        delete_session(&registry, id).unwrap();
        let txn = registry.database().begin_read().unwrap();
        assert!(txn.open_table(SESSIONS_BY_EXPIRY).unwrap().iter().unwrap().next().is_none());
    }

    #[test]
    fn the_sweeper_removes_only_expired_sessions() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("ada@corp", "admin"), None).unwrap();
        let live = new_session(&registry, "ada@corp", SessionOrigin::Password, DEFAULT_SESSION_TTL)
            .unwrap();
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
        create_account(&registry, &account("ada@corp", "admin"), None).unwrap();

        assert_eq!(
            account_for_claim(&registry, "google", "sub-x", "stranger@corp", true)
                .unwrap()
                .unwrap_err(),
            ClaimRefusal::NoAccount
        );
    }

    /// An operator creates the account by address and does not predict the provider: whichever
    /// one verifies the address first claims it. A second identity asserting the same address is
    /// not joined to an account somebody already signs in to (ADR 0233).
    #[test]
    fn the_first_provider_that_verifies_the_address_claims_the_account_and_a_second_is_refused() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("val@corp", "manager"), None).unwrap();

        let via_cognito =
            account_for_claim(&registry, "cognito", "c-1", "val@corp", true).unwrap().unwrap();
        assert_eq!(via_cognito.subject, "val@corp");
        assert_eq!(
            account_for_claim(&registry, "google", "g-1", "VAL@Corp", true).unwrap().unwrap_err(),
            ClaimRefusal::LinkRequired
        );
        // The claiming identity still signs in, and the refused one linked nothing.
        let again =
            account_for_claim(&registry, "cognito", "c-1", "val@corp", true).unwrap().unwrap();
        assert_eq!(again.subject, "val@corp");
        let listed = get_account(&registry, "val@corp").unwrap().unwrap();
        assert_eq!(listed.identities, vec!["cognito".to_string()]);

        // Recreating the account is how an operator moves a person to another provider.
        delete_account(&registry, "val@corp").unwrap();
        create_account(&registry, &account("val@corp", "manager"), None).unwrap();
        let moved =
            account_for_claim(&registry, "google", "g-1", "val@corp", true).unwrap().unwrap();
        assert_eq!(moved.subject, "val@corp");
    }

    /// An unverified address proves nothing about who is signing in, so it reaches nothing —
    /// checked before the directory is even consulted.
    #[test]
    fn an_unverified_address_claims_nothing() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("val@corp", "manager"), None).unwrap();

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
            "admin",               // the seeded bootstrap subject
            "ragbits-local-admin", // and the loopback principal
            "ada@corp",            // no dot: a host name, not a domain an issuer owns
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
        create_account(&registry, &account("val@corp", "manager"), None).unwrap();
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
        create_account(&registry, &account("root@corp", "admin"), None).unwrap();
        create_account(&registry, &account("val@corp", "viewer"), None).unwrap();
        account_for_claim(&registry, "google", "val-sub", "val@corp", true).unwrap().unwrap();

        assert!(matches!(delete_account(&registry, "val@corp").unwrap(), WriteOutcome::Done(())));
        // The address is re-created for a NEW person, with a higher role.
        create_account(&registry, &account("val@corp", "admin"), None).unwrap();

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
        assert_eq!(relinked.role, "admin");
        assert_eq!(relinked.identities, vec!["google".to_string()]);
    }

    /// The NUL-join promise on the identities key is enforced, not assumed: an issuer subject
    /// carrying a control character is refused before any key is built.
    #[test]
    fn a_subject_with_control_characters_is_refused() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("val@corp", "admin"), None).unwrap();

        assert_eq!(
            account_for_claim(&registry, "google", "x\0y", "val@corp", true).unwrap().unwrap_err(),
            ClaimRefusal::NoAccount
        );
        assert_eq!(
            account_for_claim(&registry, "google", "", "val@corp", true).unwrap().unwrap_err(),
            ClaimRefusal::NoAccount
        );
    }

    /// An administrator whose address changed at the issuer keeps her account, and the address she
    /// moved to is recorded against it — so a second provider asserting it is told an account
    /// already uses it, rather than `NoAccount`, and is not joined to it (ADR 0233).
    #[test]
    fn a_renamed_administrators_new_address_is_hers_and_joins_no_second_provider() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("ada@corp", "admin"), None).unwrap();
        account_for_claim(&registry, "google", "ada-1", "ada@corp", true).unwrap().unwrap();

        // The issuer renames her; the linked identity keeps her account.
        let moved =
            account_for_claim(&registry, "google", "ada-1", "ada@new", true).unwrap().unwrap();
        assert_eq!(moved.subject, "ada@corp");

        // A second provider asserting the address she uses now is refused, and links nothing.
        assert_eq!(
            account_for_claim(&registry, "okta", "ada-2", "ada@new", true).unwrap().unwrap_err(),
            ClaimRefusal::LinkRequired
        );
        let listed = get_account(&registry, "ada@corp").unwrap().unwrap();
        assert_eq!(listed.identities, vec!["google".to_string()]);
    }

    /// The address she left is not free: a recycled address must not reach her account.
    #[test]
    fn an_abandoned_address_reaches_nobody() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("ada@corp", "admin"), None).unwrap();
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
        create_account(&registry, &account("ada@corp", "admin"), None).unwrap();
        create_account(&registry, &account("bo@corp", "viewer"), None).unwrap();
        account_for_claim(&registry, "google", "ada-1", "ada@corp", true).unwrap().unwrap();

        assert_eq!(
            account_for_claim(&registry, "google", "ada-1", "bo@corp", true).unwrap().unwrap_err(),
            ClaimRefusal::Ambiguous
        );
        // Neither account moved.
        let bo = account_for_claim(&registry, "okta", "bo-1", "bo@corp", true).unwrap().unwrap();
        assert_eq!(bo.subject, "bo@corp");
        assert_eq!(bo.role, "viewer");
    }

    /// A disabled account is refused on this path too — the switch-off reaches every way in.
    #[test]
    fn a_disabled_account_cannot_be_claimed() {
        let (_dir, registry) = registry();
        create_account(&registry, &account("root@corp", "admin"), None).unwrap();
        create_account(&registry, &account("val@corp", "manager"), None).unwrap();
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

// First installation ownership is claimed with a short-lived capability, never a default password.
const OWNER_SETUP: TableDefinition<&str, &str> = TableDefinition::new("admin/owner_setup");
/// Scoped `Path=/api`, where every route that reads it lives (ADR 0148).
pub const SETUP_COOKIE: &str = "ragbits_owner_setup";
const SETUP_TTL_MS: u64 = 30 * 60 * 1000;

fn setup_digest(token: &str) -> String {
    use sha2::{Digest, Sha256};
    base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(Sha256::digest(token.as_bytes()))
}

/// Generate a new setup capability at startup, invalidating any previous unclaimed link.
/// A durable completion marker prevents account deletion from reopening installation setup.
pub fn owner_setup_token(registry: &Registry) -> Result<Option<String>> {
    let txn = registry.database().begin_write()?;
    let token = {
        let accounts = txn.open_table(ACCOUNTS)?;
        let mut setup = txn.open_table(OWNER_SETUP)?;
        if accounts.iter()?.next().is_some() {
            setup.insert("initialized", "true")?;
            None
        } else if setup.get("initialized")?.is_some() || setup.get("owner")?.is_some() {
            None
        } else {
            let token =
                base64::engine::general_purpose::URL_SAFE_NO_PAD.encode(rand::random::<[u8; 32]>());
            let value = serde_json::json!({
                "digest": setup_digest(&token), "expires_at_ms": now_ms() + SETUP_TTL_MS,
            })
            .to_string();
            setup.insert("pending", value.as_str())?;
            Some(token)
        }
    };
    txn.commit()?;
    Ok(token)
}

fn valid_setup_record(record: &str, token: &str) -> bool {
    if token.len() != 43 {
        return false;
    }
    let Ok(record) = serde_json::from_str::<serde_json::Value>(record) else {
        return false;
    };
    record["expires_at_ms"].as_u64().is_some_and(|expiry| expiry > now_ms())
        && record["digest"].as_str() == Some(setup_digest(token).as_str())
}

pub fn owner_setup_valid(registry: &Registry, token: &str) -> Result<bool> {
    let txn = registry.database().begin_read()?;
    let setup = read_table!(txn, OWNER_SETUP, false);
    if setup.get("initialized")?.is_some() || setup.get("owner")?.is_some() {
        return Ok(false);
    }
    let valid = setup.get("pending")?.is_some_and(|row| valid_setup_record(row.value(), token));
    Ok(valid)
}

/// Consume setup and create the owner in the same transaction. Concurrent completions have
/// exactly one winner. An OIDC caller must have verified the provider identity before this call.
pub fn claim_owner(
    registry: &Registry,
    token: &str,
    subject: &str,
    password_hash: Option<&str>,
) -> Result<bool> {
    let subject = valid_subject(subject)?;
    if !address_shaped(&subject) {
        bail!("the owner requires an email address");
    }
    let txn = registry.database().begin_write()?;
    {
        let mut setup = txn.open_table(OWNER_SETUP)?;
        let valid = setup.get("pending")?.is_some_and(|row| valid_setup_record(row.value(), token));
        let mut accounts = txn.open_table(ACCOUNTS)?;
        if !valid
            || setup.get("initialized")?.is_some()
            || setup.get("owner")?.is_some()
            || accounts.iter()?.next().is_some()
        {
            return Ok(false);
        }
        let now = now_rfc3339();
        let account = Account {
            subject: subject.clone(),
            display_name: subject.clone(),
            role: BOOTSTRAP_ROLE.into(),
            role_source: Some(RoleSource::Operator),
            identities: Vec::new(),
            claimed_at: None,
            overrides: Vec::new(),
            disabled: false,
            created_at: now.clone(),
            updated_at: now.clone(),
        };
        accounts.insert(subject.as_str(), serde_json::to_string(&account)?.as_str())?;
        txn.open_table(ADDRESSES)?.insert(
            subject.as_str(),
            serde_json::json!({"subject": subject}).to_string().as_str(),
        )?;
        if let Some(hash) = password_hash {
            let credential = Credential {
                password_hash: hash.into(),
                must_change_password: false,
                seeded: false,
                created_at: now,
                password_changed_at: None,
            };
            txn.open_table(CREDENTIALS)?
                .insert(subject.as_str(), serde_json::to_string(&credential)?.as_str())?;
        }
        setup.insert("owner", subject.as_str())?;
        setup.insert("initialized", "true")?;
        setup.remove("pending")?;
    }
    txn.commit()?;
    Ok(true)
}

#[cfg(test)]
mod owner_setup_tests {
    use super::*;

    #[test]
    fn setup_is_rotated_and_consumed_once() {
        let dir = tempfile::tempdir().unwrap();
        let registry = Registry::open_at(dir.path().join("registry.redb")).unwrap();
        let old = owner_setup_token(&registry).unwrap().unwrap();
        let token = owner_setup_token(&registry).unwrap().unwrap();
        assert!(!owner_setup_valid(&registry, &old).unwrap());
        assert!(!claim_owner(&registry, &old, "owner@example.com", None).unwrap());
        assert!(claim_owner(&registry, &token, "owner@example.com", None).unwrap());
        assert!(!claim_owner(&registry, &token, "other@example.com", None).unwrap());
        assert!(owner_setup_token(&registry).unwrap().is_none());
        assert_eq!(
            get_account(&registry, "owner@example.com").unwrap().unwrap().role,
            BOOTSTRAP_ROLE
        );
    }

    #[test]
    fn expired_setup_cannot_create_an_owner() {
        let dir = tempfile::tempdir().unwrap();
        let registry = Registry::open_at(dir.path().join("registry.redb")).unwrap();
        let token = owner_setup_token(&registry).unwrap().unwrap();
        let txn = registry.database().begin_write().unwrap();
        txn.open_table(OWNER_SETUP)
            .unwrap()
            .insert(
                "pending",
                serde_json::json!({"digest": setup_digest(&token), "expires_at_ms": 0})
                    .to_string()
                    .as_str(),
            )
            .unwrap();
        txn.commit().unwrap();
        assert!(!claim_owner(&registry, &token, "owner@example.com", None).unwrap());
        assert!(!accounts_exist(&registry).unwrap());
    }
}

#[cfg(test)]
mod owner_security_tests {
    use super::*;
    use std::sync::{Arc, Barrier};

    #[test]
    fn concurrent_owner_claims_have_one_winner_and_cannot_reopen_setup() {
        let dir = tempfile::tempdir().unwrap();
        let registry = Arc::new(Registry::open_at(dir.path().join("registry.redb")).unwrap());
        let token = owner_setup_token(&registry).unwrap().unwrap();
        let gate = Arc::new(Barrier::new(2));
        let attempts: Vec<_> = ["first@example.com", "second@example.com"]
            .into_iter()
            .map(|subject| {
                let (registry, token, gate) = (registry.clone(), token.clone(), gate.clone());
                std::thread::spawn(move || {
                    gate.wait();
                    claim_owner(&registry, &token, subject, None).unwrap()
                })
            })
            .collect();
        let winners =
            attempts.into_iter().map(|attempt| usize::from(attempt.join().unwrap())).sum::<usize>();
        assert_eq!(winners, 1);
        let account = list_accounts(&registry).unwrap().pop().unwrap();
        let txn = registry.database().begin_write().unwrap();
        txn.open_table(ACCOUNTS).unwrap().remove(account.subject.as_str()).unwrap();
        txn.commit().unwrap();
        assert!(owner_setup_token(&registry).unwrap().is_none());
        assert!(!owner_setup_valid(&registry, &token).unwrap());
    }

    #[test]
    fn setup_stores_a_digest_instead_of_the_capability() {
        let dir = tempfile::tempdir().unwrap();
        let registry = Registry::open_at(dir.path().join("registry.redb")).unwrap();
        let token = owner_setup_token(&registry).unwrap().unwrap();
        let txn = registry.database().begin_read().unwrap();
        let table = txn.open_table(OWNER_SETUP).unwrap();
        let row = table.get("pending").unwrap().unwrap();
        assert!(!row.value().contains(&token));
        assert!(valid_setup_record(row.value(), &token));
    }
}
