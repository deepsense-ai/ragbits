//! One agent's annotation dimensions, as the launcher holds them.
//!
//! A dimension is a closed label set an LLM picks from as a turn persists (ADR 0010). Declaring one
//! used to mean Python at app-assembly time; this table is the other way in — an operator edits the
//! set in the console, every instance of the agent reads the same document, and a restarted or
//! newly started instance reads it too. The launcher owns the record because an instance's own
//! database is per instance and is never written to from outside: two replicas would otherwise
//! disagree about what a label means.
//!
//! **The stored `version` is computed here, never accepted from the client.** A taxonomy version is
//! what makes a stored row re-interpretable long after it was written, and ADR 0010 is explicit that
//! a rewritten classifier prompt is a change of meaning just as much as an edited label set. Asking
//! an operator to remember that would make the guarantee a habit; deriving it from what actually
//! changed makes it a property. Renaming a dimension in a list or turning it off for a week are the
//! two edits that change nothing about how to read the rows already written, so they do not move it.
//!
//! **The bounds below are the third copy of one specification.** `ragbits_annotations.llm`
//! (`DimensionSpec`) is where they are written down and re-checked by the instance that builds the
//! classifiers; the console checks them to name the field for the operator; this is the one that
//! actually refuses a write. They are hand-written character checks rather than regexes because
//! this crate has no regex dependency and `admin_roles::valid_id` is the house shape — the messages
//! are operator-facing copy, since they travel back as the refusal's `detail`.
//!
//! The table is additive, so `SCHEMA_VERSION` stays `"1"` for the reason `crate::admin_accounts`
//! records: `check_schema` refuses *any* mismatch, and a bump would strand every existing registry.

use std::path::Path;

use anyhow::{bail, Context, Result};
use redb::{ReadableTable, TableDefinition};

use crate::registry::Registry;

/// Table names carry their module, as every ragbits redb table does (ADR 0014). Values are JSON,
/// keyed by agent name.
const ANNOTATIONS: TableDefinition<&str, &str> = TableDefinition::new("admin/annotations");

/// The same tolerance `crate::admin_roles` keeps, and for the same reason: a registry written
/// before this table existed has never opened it, and reading a table that was never created
/// errors. Reading it as the empty document is what makes the table additive. Deliberately a copy
/// — the macro is not exported, and each module owning its own is the established shape here.
macro_rules! read_table {
    ($txn:expr, $def:expr, $absent:expr) => {
        match $txn.open_table($def) {
            Ok(table) => table,
            Err(redb::TableError::TableDoesNotExist(_)) => return Ok($absent),
            Err(err) => return Err(err.into()),
        }
    };
}

const MAX_NAME_LENGTH: usize = 64;
const MAX_DISPLAY_NAME_LENGTH: usize = 120;
const MAX_LABEL_LENGTH: usize = 64;
const MAX_MODEL_LENGTH: usize = 200;
const MAX_PROMPT_CHARS: usize = 8000;
const MIN_LABELS: usize = 2;
const MAX_LABELS: usize = 64;
/// A bound on one agent's taxonomy: every dimension costs a model call on every turn, so a document
/// nobody could afford to run is a mistake worth refusing at the write.
const MAX_DIMENSIONS: usize = 64;

// --- rows ----------------------------------------------------------------------------------------

/// One configured dimension, as stored and as served.
#[derive(Clone, Debug, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct Dimension {
    /// The dimension's name, and its `ann_<name>` column in the analytics read model.
    pub name: String,
    #[serde(default)]
    pub display_name: String,
    pub labels: Vec<String>,
    pub prompt: String,
    /// Absent means "whatever the instance runs by default" — not resolved here, since the launcher
    /// does not know what an agent's image is configured with.
    #[serde(default)]
    pub model: Option<String>,
    pub phase: String,
    #[serde(default)]
    pub multi_label: bool,
    pub input: String,
    /// The taxonomy revision, computed by [`put`] from what changed. Never taken from a client.
    pub version: String,
    pub enabled: bool,
}

/// What a client may send: the same shape without `version`, which is this module's to decide. An
/// unknown field is ignored rather than refused, so a document read back from [`get`] can be handed
/// straight to [`put`] without stripping anything.
#[derive(Clone, Debug, serde::Deserialize)]
pub struct DimensionInput {
    pub name: String,
    #[serde(default)]
    pub display_name: String,
    pub labels: Vec<String>,
    pub prompt: String,
    #[serde(default)]
    pub model: Option<String>,
    #[serde(default = "default_phase")]
    pub phase: String,
    #[serde(default)]
    pub multi_label: bool,
    #[serde(default = "default_input")]
    pub input: String,
    #[serde(default = "default_enabled")]
    pub enabled: bool,
}

fn default_phase() -> String {
    "after".into()
}

fn default_input() -> String {
    "message".into()
}

fn default_enabled() -> bool {
    true
}

/// One agent's whole taxonomy at one revision.
///
/// Whole-document rather than per-dimension: the set is what a turn classifies with, so it is also
/// what is read, written and version-checked. `revision` counts writes and is the console's
/// optimistic-concurrency handle — unrelated to a dimension's taxonomy `version`.
#[derive(Clone, Debug, Default, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct AnnotationsDocument {
    pub revision: u64,
    #[serde(default)]
    pub updated_at: String,
    #[serde(default)]
    pub updated_by: String,
    #[serde(default)]
    pub dimensions: Vec<Dimension>,
}

/// What a write did, or why it did nothing. The refusals are outcomes rather than errors, the way
/// `admin_roles::RoleOutcome` treats its own: each is a sentence the console shows an operator.
#[derive(Debug)]
pub enum PutOutcome {
    Saved(AnnotationsDocument),
    /// The document moved on since the client read it; carries the current one so the console can
    /// show what it now says instead of making the operator fetch again and guess.
    Conflict(AnnotationsDocument),
    /// The document is malformed. The string is operator-facing copy.
    Invalid(String),
}

// --- validation ----------------------------------------------------------------------------------

fn valid_name(name: &str) -> Result<String> {
    let name = name.trim().to_lowercase();
    if name.is_empty() {
        bail!("a dimension name is required");
    }
    if name.len() > MAX_NAME_LENGTH {
        bail!("a dimension name is at most {MAX_NAME_LENGTH} characters");
    }
    if !name.starts_with(|ch: char| ch.is_ascii_lowercase()) {
        bail!("a dimension name starts with a letter");
    }
    if !name.chars().all(|ch| ch.is_ascii_lowercase() || ch.is_ascii_digit() || ch == '_') {
        bail!("a dimension name holds lower-case letters, digits and underscores only");
    }
    Ok(name)
}

fn valid_labels(labels: &[String]) -> Result<Vec<String>> {
    // Two is the floor, not one: a dimension whose classifier has no choice to make is a constant,
    // and a constant is cheaper to store than to ask a model for.
    if labels.len() < MIN_LABELS || labels.len() > MAX_LABELS {
        bail!(
            "a dimension needs between {MIN_LABELS} and {MAX_LABELS} labels, got {}",
            labels.len()
        );
    }
    let mut checked: Vec<String> = Vec::with_capacity(labels.len());
    for label in labels {
        let label = label.trim().to_lowercase();
        if label.is_empty() {
            bail!("a label cannot be blank");
        }
        if label.len() > MAX_LABEL_LENGTH {
            bail!("label {label:?} is longer than {MAX_LABEL_LENGTH} characters");
        }
        if !label.starts_with(|ch: char| ch.is_ascii_lowercase() || ch.is_ascii_digit()) {
            bail!("label {label:?} starts with a letter or a digit");
        }
        if !label
            .chars()
            .all(|ch| ch.is_ascii_lowercase() || ch.is_ascii_digit() || ch == '_' || ch == '-')
        {
            bail!("label {label:?} holds lower-case letters, digits, underscores and hyphens only");
        }
        if checked.contains(&label) {
            bail!("label {label:?} is listed twice");
        }
        checked.push(label);
    }
    Ok(checked)
}

/// Check and canonicalize one incoming dimension. The returned `version` is a placeholder that
/// [`build`] replaces with the one the edit earns — a spec's version is never the client's to set.
fn valid_dimension(input: &DimensionInput) -> Result<Dimension> {
    let name = valid_name(&input.name)?;
    let labels = valid_labels(&input.labels)?;
    let prompt = input.prompt.trim().to_string();
    if prompt.is_empty() {
        bail!("dimension {name:?} needs a prompt telling the model how to choose");
    }
    // Characters, not bytes: a prompt written in Polish or Japanese must get the same budget as one
    // written in English.
    if prompt.chars().count() > MAX_PROMPT_CHARS {
        bail!("the prompt for {name:?} is longer than {MAX_PROMPT_CHARS} characters");
    }
    if input.display_name.chars().count() > MAX_DISPLAY_NAME_LENGTH {
        bail!("the display name for {name:?} is longer than {MAX_DISPLAY_NAME_LENGTH} characters");
    }
    let model = match input.model.as_deref().map(str::trim) {
        None | Some("") => None,
        Some(model) if model.len() > MAX_MODEL_LENGTH => {
            bail!("the model for {name:?} is longer than {MAX_MODEL_LENGTH} characters")
        }
        Some(model) => Some(model.to_string()),
    };
    let phase = input.phase.trim().to_lowercase();
    if phase != "before" && phase != "after" {
        bail!("dimension {name:?} runs either \"before\" the reply or \"after\" it, not {phase:?}");
    }
    let input_kind = input.input.trim().to_lowercase();
    if input_kind != "message" && input_kind != "conversation" {
        bail!("dimension {name:?} classifies either the \"message\" or the \"conversation\", not {input_kind:?}");
    }
    Ok(Dimension {
        name,
        display_name: input.display_name.trim().to_string(),
        labels,
        prompt,
        model,
        phase,
        multi_label: input.multi_label,
        input: input_kind,
        version: "1".into(),
        enabled: input.enabled,
    })
}

/// Whether an edit changed what a label *means*, and so must move the taxonomy version.
///
/// The six fields are exactly the ones a classification depends on. `display_name` and `enabled`
/// are the two an operator changes without changing anything about how to read what is already
/// stored, so they are deliberately absent. Mirrored in the console, which warns before a save that
/// will bump — the same six, or the warning lies.
fn meaning_changed(stored: &Dimension, next: &Dimension) -> bool {
    stored.labels != next.labels
        || stored.prompt != next.prompt
        || stored.model != next.model
        || stored.phase != next.phase
        || stored.multi_label != next.multi_label
        || stored.input != next.input
}

/// The version a dimension keeps or moves to. A version that is not a number — nothing this
/// launcher writes, but a hand-edited registry could hold one — restarts at 1 rather than failing
/// the write: the operator's edit is not the place to discover it.
fn next_version(stored: Option<&Dimension>, next: &Dimension) -> String {
    match stored {
        None => "1".to_string(),
        Some(stored) if !meaning_changed(stored, next) => stored.version.clone(),
        Some(stored) => match stored.version.parse::<u64>() {
            Ok(version) => (version + 1).to_string(),
            Err(_) => "1".to_string(),
        },
    }
}

// --- reads and writes -----------------------------------------------------------------------------

/// One agent's document, or the empty one when nothing has been configured.
pub fn get(registry: &Registry, agent: &str) -> Result<AnnotationsDocument> {
    let txn = registry.database().begin_read()?;
    let table = read_table!(txn, ANNOTATIONS, AnnotationsDocument::default());
    match table.get(agent)? {
        None => Ok(AnnotationsDocument::default()),
        Some(value) => Ok(serde_json::from_str(value.value())?),
    }
}

/// Forget an agent's document — the deletion path's half of owning a table. `Ok(false)` when
/// there was nothing to forget, including a registry that never held the table.
///
/// Without this a deleted project's taxonomy outlived it, and a project registered later under the
/// same name inherited a stranger's prompts and revision from its first turn.
///
/// No caller since project registration became configuration (ADR 0130): a launcher serves one
/// project and never deletes it. Kept, with its tests, as the table's forget path for whatever
/// next needs one.
#[cfg_attr(not(test), allow(dead_code))]
pub fn remove(registry: &Registry, agent: &str) -> Result<bool> {
    let txn = registry.database().begin_write()?;
    let removed = {
        let mut table = read_table!(txn, ANNOTATIONS, false);
        // Bound to a name rather than left as the block's tail: the guard `remove` returns borrows
        // the table, and a tail-expression temporary outlives the block it sits in.
        let existed = table.remove(agent)?.is_some();
        existed
    };
    txn.commit()?;
    Ok(removed)
}

/// Replace an agent's dimensions, if the client is writing against the revision it read.
///
/// Whole-document: a dimension the client left out is one the operator deleted, and a partial write
/// would make "delete" the one edit the console could not express.
pub fn put(
    registry: &Registry,
    agent: &str,
    expected_revision: u64,
    incoming: &[DimensionInput],
    subject: &str,
    now: &str,
) -> Result<PutOutcome> {
    let txn = registry.database().begin_write()?;
    let outcome = {
        let mut table = txn.open_table(ANNOTATIONS)?;
        let current: AnnotationsDocument = match table.get(agent)? {
            None => AnnotationsDocument::default(),
            Some(value) => serde_json::from_str(value.value())?,
        };
        // Both directions of mismatch are a conflict: a client writing against an older revision has
        // not seen someone else's edit, and one writing against a revision that does not exist yet
        // is confused about which document it is holding.
        if current.revision != expected_revision {
            PutOutcome::Conflict(current)
        } else {
            match build(&current, incoming) {
                Err(err) => PutOutcome::Invalid(format!("{err:#}")),
                Ok(dimensions) => {
                    let document = AnnotationsDocument {
                        revision: current.revision + 1,
                        updated_at: now.to_string(),
                        updated_by: subject.to_string(),
                        dimensions,
                    };
                    table.insert(agent, serde_json::to_string(&document)?.as_str())?;
                    PutOutcome::Saved(document)
                }
            }
        }
    };
    // A refusal is not committed. `Conflict` and `Invalid` both return before the insert, so this is
    // belt and braces — but the alternative is a reader having to prove that by inspection.
    match outcome {
        PutOutcome::Saved(_) => txn.commit()?,
        _ => drop(txn),
    }
    Ok(outcome)
}

/// The file a project may ship to propose its own starting taxonomy.
pub const SEED_FILE: &str = "annotations.json";

/// Adopt `<path>/annotations.json` into an agent's document, **once**, if the document is still
/// empty. `Ok(true)` when something was adopted.
///
/// Seeding rather than syncing, which is what keeps the record the operator's. A project ships a
/// taxonomy worth starting from — the alternative is an empty page and a blank form on every fresh
/// install — but the moment anyone saves in the console the file stops being read, so an operator's
/// edit is never reverted by a redeploy and a deleted dimension never comes back. Exactly
/// `admin_roles::seed_roles_if_empty`'s bargain, and the emptiness test is the same one: the write
/// goes in against expected revision 0, so a document that has been written answers `Conflict` and
/// is left alone. The check therefore happens inside `put`'s write transaction rather than in a
/// read before it, which is what makes it correct against a concurrent writer.
///
/// Every bound applies: this file is a client like any other, and one that is malformed, oversized
/// or names a bad label is refused with the same message the console would show. The caller logs
/// that and carries on — a project must still register and still boot when its suggestion is bad.
pub fn seed_from_file_if_empty(
    registry: &Registry,
    agent: &str,
    project_dir: &Path,
) -> Result<bool> {
    let file = project_dir.join(SEED_FILE);
    let text = match std::fs::read_to_string(&file) {
        Ok(text) => text,
        // Not shipping one is the common case, not a problem worth a word in the log.
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => return Ok(false),
        Err(err) => bail!("reading {}: {err}", file.display()),
    };
    let seed: Seed = serde_json::from_str(&text)
        .with_context(|| format!("{} is not a valid annotations document", file.display()))?;
    let now = crate::admin_accounts::now_rfc3339();
    match put(registry, agent, 0, &seed.dimensions, SEED_SUBJECT, &now)? {
        PutOutcome::Saved(document) => Ok(!document.dimensions.is_empty()),
        // Already configured — the operator owns it now, and this is the whole point of seeding.
        PutOutcome::Conflict(_) => Ok(false),
        PutOutcome::Invalid(detail) => bail!("{}: {detail}", file.display()),
    }
}

/// What `updated_by` says for a document nobody typed. Not an address, and deliberately not empty:
/// the console shows this field, and "who last wrote this" has an answer here.
const SEED_SUBJECT: &str = "the project's annotations.json";

/// The seed file's shape. The dimension list may be the whole body or sit under `dimensions`, since
/// the document the console reads back has the second shape and copying one is the obvious way to
/// write one.
#[derive(serde::Deserialize)]
#[serde(untagged)]
enum SeedBody {
    Wrapped { dimensions: Vec<DimensionInput> },
    Bare(Vec<DimensionInput>),
}

struct Seed {
    dimensions: Vec<DimensionInput>,
}

impl<'de> serde::Deserialize<'de> for Seed {
    fn deserialize<D: serde::Deserializer<'de>>(
        deserializer: D,
    ) -> std::result::Result<Self, D::Error> {
        Ok(Seed {
            dimensions: match SeedBody::deserialize(deserializer)? {
                SeedBody::Wrapped { dimensions } => dimensions,
                SeedBody::Bare(dimensions) => dimensions,
            },
        })
    }
}

/// Validate every incoming dimension and stamp each with the version it keeps or moves to.
fn build(current: &AnnotationsDocument, incoming: &[DimensionInput]) -> Result<Vec<Dimension>> {
    if incoming.len() > MAX_DIMENSIONS {
        bail!("an agent holds at most {MAX_DIMENSIONS} dimensions, got {}", incoming.len());
    }
    let mut built: Vec<Dimension> = Vec::with_capacity(incoming.len());
    for input in incoming {
        let mut dimension = valid_dimension(input)?;
        if built.iter().any(|existing| existing.name == dimension.name) {
            bail!("dimension {:?} is listed twice", dimension.name);
        }
        let stored = current.dimensions.iter().find(|existing| existing.name == dimension.name);
        dimension.version = next_version(stored, &dimension);
        built.push(dimension);
    }
    Ok(built)
}

#[cfg(test)]
mod tests {
    use super::*;

    /// One edit to a dimension, so the version cases read as a table.
    type Edit = fn(&mut DimensionInput);

    fn store() -> (tempfile::TempDir, Registry) {
        let dir = tempfile::tempdir().unwrap();
        let registry = Registry::open_at(dir.path().join("registry.redb")).unwrap();
        (dir, registry)
    }

    fn input(name: &str) -> DimensionInput {
        DimensionInput {
            name: name.into(),
            display_name: String::new(),
            labels: vec!["happy".into(), "upset".into()],
            prompt: "pick the mood".into(),
            model: None,
            phase: "after".into(),
            multi_label: false,
            input: "message".into(),
            enabled: true,
        }
    }

    fn save(
        registry: &Registry,
        revision: u64,
        incoming: &[DimensionInput],
    ) -> AnnotationsDocument {
        match put(registry, "agent", revision, incoming, "operator", "now").unwrap() {
            PutOutcome::Saved(document) => document,
            other => panic!("expected a save, got {other:?}"),
        }
    }

    /// The read has to survive a registry that has never held this table — the property that makes
    /// it additive, and the reason `SCHEMA_VERSION` does not move.
    #[test]
    fn a_registry_with_no_annotations_table_reads_as_the_empty_document() {
        let (_dir, registry) = store();
        assert_eq!(get(&registry, "agent").unwrap(), AnnotationsDocument::default());
    }

    #[test]
    fn a_first_write_starts_at_revision_one_with_every_dimension_at_version_one() {
        let (_dir, registry) = store();
        let document = save(&registry, 0, &[input("mood"), input("topic")]);

        assert_eq!(document.revision, 1);
        assert_eq!(document.updated_by, "operator");
        assert!(document.dimensions.iter().all(|dimension| dimension.version == "1"));
        assert_eq!(get(&registry, "agent").unwrap(), document);
    }

    /// The version names the taxonomy, so re-saving an unchanged dimension must not move it —
    /// otherwise every save would make older rows look like a different taxonomy.
    #[test]
    fn a_save_that_changes_nothing_leaves_the_version_alone() {
        let (_dir, registry) = store();
        save(&registry, 0, &[input("mood")]);
        let document = save(&registry, 1, &[input("mood")]);

        assert_eq!(document.revision, 2, "the document was written again");
        assert_eq!(document.dimensions[0].version, "1", "but the taxonomy did not change");
    }

    /// ADR 0010: a rewritten prompt is a change of meaning, label set untouched. This is the case
    /// an operator would never think to bump by hand.
    #[test]
    fn rewriting_only_the_prompt_moves_the_version() {
        let (_dir, registry) = store();
        save(&registry, 0, &[input("mood"), input("topic")]);
        let mut edited = input("mood");
        edited.prompt = "pick the mood, but think about sarcasm".into();
        let document = save(&registry, 1, &[edited, input("topic")]);

        assert_eq!(document.dimensions[0].version, "2");
        assert_eq!(document.dimensions[1].version, "1", "an untouched dimension keeps its version");
    }

    #[test]
    fn every_field_a_classification_depends_on_moves_the_version() {
        let edits: [(&str, Edit); 6] = [
            ("labels", |d| d.labels.push("neutral".into())),
            ("prompt", |d| d.prompt = "different".into()),
            ("model", |d| d.model = Some("anthropic:claude".into())),
            ("phase", |d| d.phase = "before".into()),
            ("multi_label", |d| d.multi_label = true),
            ("input", |d| d.input = "conversation".into()),
        ];
        for (field, edit) in edits {
            let (_dir, registry) = store();
            save(&registry, 0, &[input("mood")]);
            let mut edited = input("mood");
            edit(&mut edited);

            let document = save(&registry, 1, &[edited]);

            assert_eq!(document.dimensions[0].version, "2", "{field} changes what a label means");
        }
    }

    /// The two edits that change nothing about how to read what is already stored. Renaming a
    /// dimension in a list, or turning it off for a week, must not make older rows look like a
    /// different taxonomy.
    #[test]
    fn presentation_and_the_on_switch_leave_the_version_alone() {
        let edits: [(&str, Edit); 2] = [
            ("display_name", |d| d.display_name = "Mood".into()),
            ("enabled", |d| d.enabled = false),
        ];
        for (field, edit) in edits {
            let (_dir, registry) = store();
            save(&registry, 0, &[input("mood")]);
            let mut edited = input("mood");
            edit(&mut edited);

            let document = save(&registry, 1, &[edited]);

            assert_eq!(
                document.dimensions[0].version, "1",
                "{field} changes nothing about stored rows"
            );
        }
    }

    #[test]
    fn a_deleted_dimension_leaves_the_document() {
        let (_dir, registry) = store();
        save(&registry, 0, &[input("mood"), input("topic")]);
        let document = save(&registry, 1, &[input("topic")]);

        assert_eq!(document.dimensions.len(), 1);
        assert_eq!(document.dimensions[0].name, "topic");
    }

    /// A dimension that comes back after a delete is a new taxonomy: the rows written under the old
    /// one describe a label set nobody can see any more.
    #[test]
    fn a_dimension_added_back_after_a_delete_starts_over_at_version_one() {
        let (_dir, registry) = store();
        let mut edited = input("mood");
        edited.prompt = "one".into();
        save(&registry, 0, &[edited]);
        let mut second = input("mood");
        second.prompt = "two".into();
        assert_eq!(save(&registry, 1, &[second]).dimensions[0].version, "2");
        save(&registry, 2, &[]);
        assert_eq!(save(&registry, 3, &[input("mood")]).dimensions[0].version, "1");
    }

    #[test]
    fn a_write_against_a_stale_revision_is_refused_and_carries_the_current_document() {
        let (_dir, registry) = store();
        save(&registry, 0, &[input("mood")]);

        match put(&registry, "agent", 0, &[input("topic")], "other", "now").unwrap() {
            PutOutcome::Conflict(current) => {
                assert_eq!(current.revision, 1);
                assert_eq!(
                    current.dimensions[0].name, "mood",
                    "the conflict shows what is actually stored"
                );
            }
            other => panic!("expected a conflict, got {other:?}"),
        }
        assert_eq!(
            get(&registry, "agent").unwrap().dimensions[0].name,
            "mood",
            "nothing was written"
        );
    }

    #[test]
    fn a_write_against_a_revision_that_does_not_exist_yet_is_also_a_conflict() {
        let (_dir, registry) = store();
        assert!(matches!(
            put(&registry, "agent", 7, &[input("mood")], "operator", "now").unwrap(),
            PutOutcome::Conflict(_)
        ));
    }

    #[test]
    fn a_removed_agent_reads_as_the_empty_document_and_a_namesake_starts_over() {
        let (_dir, registry) = store();
        let mut edited = input("mood");
        edited.prompt = "one".into();
        save(&registry, 0, &[edited]);
        save(&registry, 1, &[input("mood")]); // revision 2, version 2

        assert!(remove(&registry, "agent").unwrap());
        assert_eq!(get(&registry, "agent").unwrap(), AnnotationsDocument::default());
        assert!(!remove(&registry, "agent").unwrap(), "nothing left to forget");

        let fresh = save(&registry, 0, &[input("mood")]);
        assert_eq!(
            fresh.revision, 1,
            "a namesake is a new project, not the old one's continuation"
        );
        assert_eq!(fresh.dimensions[0].version, "1");
    }

    #[test]
    fn removing_from_a_registry_that_never_held_the_table_is_not_an_error() {
        let (_dir, registry) = store();
        assert!(!remove(&registry, "agent").unwrap());
    }

    #[test]
    fn two_agents_keep_their_own_documents() {
        let (_dir, registry) = store();
        save(&registry, 0, &[input("mood")]);
        put(&registry, "other", 0, &[input("topic")], "operator", "now").unwrap();

        assert_eq!(get(&registry, "agent").unwrap().dimensions[0].name, "mood");
        assert_eq!(get(&registry, "other").unwrap().dimensions[0].name, "topic");
    }

    #[test]
    fn a_document_is_canonicalized_on_the_way_in() {
        let (_dir, registry) = store();
        let mut messy = input("Mood");
        messy.labels = vec![" Happy ".into(), "UPSET".into()];
        messy.prompt = "  pick one  ".into();
        messy.model = Some("  ".into());
        let document = save(&registry, 0, &[messy]);

        let dimension = &document.dimensions[0];
        assert_eq!(dimension.name, "mood");
        assert_eq!(dimension.labels, vec!["happy", "upset"]);
        assert_eq!(dimension.prompt, "pick one");
        assert_eq!(dimension.model, None, "a blank model is absent, not an empty model name");
    }

    #[test]
    fn a_malformed_dimension_is_refused_with_a_sentence() {
        let (_dir, registry) = store();
        let cases: Vec<(DimensionInput, &str)> = vec![
            (
                {
                    let mut d = input("mood");
                    d.name = "9mood".into();
                    d
                },
                "starts with a letter",
            ),
            (
                {
                    let mut d = input("mood");
                    d.name = "m".repeat(65);
                    d
                },
                "at most 64 characters",
            ),
            (
                {
                    let mut d = input("mood");
                    d.name = "mo-od".into();
                    d
                },
                "underscores only",
            ),
            (
                {
                    let mut d = input("mood");
                    d.labels = vec!["only".into()];
                    d
                },
                "between 2 and 64 labels",
            ),
            (
                {
                    let mut d = input("mood");
                    d.labels = vec!["a".into(), "a".into()];
                    d
                },
                "listed twice",
            ),
            (
                {
                    let mut d = input("mood");
                    d.labels = vec!["a".into(), "b c".into()];
                    d
                },
                "hyphens only",
            ),
            (
                {
                    let mut d = input("mood");
                    d.prompt = "  ".into();
                    d
                },
                "needs a prompt",
            ),
            (
                {
                    let mut d = input("mood");
                    d.prompt = "x".repeat(8001);
                    d
                },
                "longer than 8000",
            ),
            (
                {
                    let mut d = input("mood");
                    d.display_name = "d".repeat(121);
                    d
                },
                "longer than 120",
            ),
            (
                {
                    let mut d = input("mood");
                    d.model = Some("m".repeat(201));
                    d
                },
                "longer than 200",
            ),
            (
                {
                    let mut d = input("mood");
                    d.phase = "sometime".into();
                    d
                },
                "not \"sometime\"",
            ),
            (
                {
                    let mut d = input("mood");
                    d.input = "everything".into();
                    d
                },
                "not \"everything\"",
            ),
        ];
        for (bad, expected) in cases {
            match put(&registry, "agent", 0, &[bad], "operator", "now").unwrap() {
                PutOutcome::Invalid(message) => {
                    assert!(message.contains(expected), "{message:?} should mention {expected:?}")
                }
                other => panic!("expected a refusal, got {other:?}"),
            }
        }
        assert_eq!(get(&registry, "agent").unwrap().revision, 0, "no refusal wrote anything");
    }

    #[test]
    fn one_name_cannot_be_declared_twice_in_a_document() {
        let (_dir, registry) = store();
        match put(&registry, "agent", 0, &[input("mood"), input("mood")], "operator", "now")
            .unwrap()
        {
            PutOutcome::Invalid(message) => assert!(message.contains("listed twice")),
            other => panic!("expected a refusal, got {other:?}"),
        }
    }

    /// The document crosses two language boundaries — this launcher writes it, an instance reads it
    /// in Python and the console in TypeScript — and nothing but a shared example pins its bytes.
    /// This asserts the published example is exactly what this struct produces: a field added here
    /// without touching the example fails this test, and the Python side reads the same file
    /// (`tests/test_annotations_poller.py`). The first version of this feature shipped with two
    /// envelope fields the instance refused; this is what would have caught it.
    #[test]
    fn the_published_example_is_the_document_this_launcher_serves() {
        let raw =
            include_str!("../../../contract/agent-image/v1/annotations-document.example.json");
        let example: serde_json::Value = serde_json::from_str(raw).unwrap();

        let parsed: AnnotationsDocument = serde_json::from_value(example.clone()).unwrap();
        let reserialised = serde_json::to_value(&parsed).unwrap();

        assert_eq!(
            reserialised, example,
            "every field on the wire is one this struct knows, and vice versa"
        );
        assert_eq!(parsed.dimensions.len(), 2);
        assert_eq!(parsed.dimensions[1].model.as_deref(), Some("anthropic:claude-haiku-4-5"));
    }

    /// The preview body the console builds and this launcher relays, pinned from this side too.
    ///
    /// The launcher never parses it — `preview_agent_annotation` forwards the JSON object as it
    /// arrives, which is right (a spec's fields are the instance's business, and re-validating them
    /// here would be a fourth copy of one specification). But "never parses it" is exactly what
    /// makes a shared example the only thing standing between the console and the instance: assert
    /// the published request is one a *stored* dimension could have been, so a field the console
    /// learns to send is a field this launcher has a place for.
    #[test]
    fn the_published_preview_request_carries_a_dimension_this_launcher_would_store() {
        let raw = include_str!("../../../contract/agent-image/v1/annotation-preview.example.json");
        let example: serde_json::Value = serde_json::from_str(raw).unwrap();

        let input: DimensionInput =
            serde_json::from_value(example["request"]["dimension"].clone()).unwrap();
        let dimension = valid_dimension(&input).expect("the published draft is a storable one");

        assert_eq!(dimension.name, "mood");
        assert!(example["request"]["text"].is_string(), "a preview classifies a sample");
        // No version: it is the launcher's to compute on a save, and a preview is not a save.
        assert!(example["request"]["dimension"].get("version").is_none());
    }

    /// A GET's body must be a valid PUT body: the console round-trips the document it read, and
    /// making it strip a field the launcher itself wrote would be a trap.
    #[test]
    fn a_stored_dimension_deserializes_as_an_input_ignoring_the_version() {
        let (_dir, registry) = store();
        let stored = save(&registry, 0, &[input("mood")]);
        let json = serde_json::to_string(&stored.dimensions).unwrap();

        let round_tripped: Vec<DimensionInput> = serde_json::from_str(&json).unwrap();

        assert_eq!(round_tripped.len(), 1);
        assert_eq!(round_tripped[0].name, "mood");
    }
    // --- seeding from a project's own file ------------------------------------------------------

    /// A project directory holding `file` (or nothing, for `None`).
    fn project_dir(file: Option<&str>) -> tempfile::TempDir {
        let dir = tempfile::tempdir().unwrap();
        if let Some(body) = file {
            std::fs::write(dir.path().join(SEED_FILE), body).unwrap();
        }
        dir
    }

    const SEED: &str = r#"{"dimensions":[{"name":"intent","labels":["book","other"],
        "prompt":"what is asked for","multi_label":true}]}"#;

    #[test]
    fn a_project_file_seeds_an_empty_document_and_the_launcher_still_stamps_the_version() {
        let (_tmp, registry) = store();
        let dir = project_dir(Some(SEED));
        assert!(seed_from_file_if_empty(&registry, "travel", dir.path()).unwrap());
        let document = get(&registry, "travel").unwrap();
        assert_eq!(document.revision, 1);
        assert_eq!(document.dimensions.len(), 1);
        assert_eq!(document.dimensions[0].name, "intent");
        // Version is computed here like any other write — a seed file cannot assert its own.
        assert_eq!(document.dimensions[0].version, "1");
        assert_eq!(document.updated_by, SEED_SUBJECT);
    }

    /// The property that makes this a seed rather than a sync: once an operator has saved, the file
    /// is inert. Otherwise every restart would revert their edit and resurrect what they deleted.
    #[test]
    fn a_configured_document_is_never_reseeded() {
        let (_tmp, registry) = store();
        let dir = project_dir(Some(SEED));
        assert!(seed_from_file_if_empty(&registry, "travel", dir.path()).unwrap());
        // The operator deletes everything the file proposed.
        let saved = match put(&registry, "travel", 1, &[], "ada@corp", "now").unwrap() {
            PutOutcome::Saved(document) => document,
            other => panic!("expected a save, got {other:?}"),
        };
        assert!(saved.dimensions.is_empty());
        assert!(!seed_from_file_if_empty(&registry, "travel", dir.path()).unwrap());
        assert!(get(&registry, "travel").unwrap().dimensions.is_empty());
    }

    #[test]
    fn a_project_that_ships_no_file_is_not_an_error() {
        let (_tmp, registry) = store();
        let dir = project_dir(None);
        assert!(!seed_from_file_if_empty(&registry, "travel", dir.path()).unwrap());
        assert_eq!(get(&registry, "travel").unwrap().revision, 0);
    }

    /// The bare list is accepted beside the wrapped one: an operator writing a seed copies the
    /// document the console shows, and that has the `dimensions` key.
    #[test]
    fn the_dimension_list_may_be_bare_or_wrapped() {
        let (_tmp, registry) = store();
        let dir = project_dir(Some(
            r#"[{"name":"mood","labels":["happy","upset"],"prompt":"the mood"}]"#,
        ));
        assert!(seed_from_file_if_empty(&registry, "shop", dir.path()).unwrap());
        assert_eq!(get(&registry, "shop").unwrap().dimensions[0].name, "mood");
    }

    /// A bad file is refused with the message the console would have shown, and leaves no document —
    /// the caller logs it and registration carries on.
    #[test]
    fn a_refused_seed_names_the_field_and_writes_nothing() {
        let (_tmp, registry) = store();
        let dir = project_dir(Some(
            r#"{"dimensions":[{"name":"intent","labels":["book"],"prompt":"x"}]}"#,
        ));
        let err = seed_from_file_if_empty(&registry, "travel", dir.path()).unwrap_err();
        assert!(format!("{err:#}").contains("between 2 and 64 labels"), "{err:#}");
        assert_eq!(get(&registry, "travel").unwrap().revision, 0);
    }

    /// The same canonicalisation every write gets: a seed file is a client like any other, so its
    /// name is lower-cased rather than refused, and its labels are the stored ones.
    #[test]
    fn a_seed_is_canonicalised_the_way_a_console_write_is() {
        let (_tmp, registry) = store();
        let dir = project_dir(Some(
            r#"{"dimensions":[{"name":" Intent ","labels":["Book","OTHER"],"prompt":" x "}]}"#,
        ));
        assert!(seed_from_file_if_empty(&registry, "travel", dir.path()).unwrap());
        let stored = &get(&registry, "travel").unwrap().dimensions[0];
        assert_eq!(stored.name, "intent");
        assert_eq!(stored.labels, ["book", "other"]);
        assert_eq!(stored.prompt, "x");
    }

    #[test]
    fn a_file_that_is_not_json_is_refused_rather_than_panicking() {
        let (_tmp, registry) = store();
        let dir = project_dir(Some("not json at all"));
        assert!(seed_from_file_if_empty(&registry, "travel", dir.path()).is_err());
    }
}
