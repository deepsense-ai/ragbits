//! Persisted analytics dashboard layouts: one per operator, plus one shared fallback.
//!
//! Layouts live here, in the launcher, rather than in the project whose numbers they arrange.
//! Three facts force that:
//!
//! - The dashboard is a launcher-served operator surface, not a chat plugin (ADR 0022). Its layout
//!   is console state, not project data — wiping a project's history should not cost an operator
//!   the arrangement they built.
//! - Only the launcher knows *who* is asking. `rb2-analytics` is deliberately identity-blind and
//!   gated on locality alone (ADR 0022), so a "personal" layout stored there would mean
//!   forwarding an identity into a route built to ignore it — a new trust edge for a preference.
//! - The identity itself is the launcher's (ADR 0024): [`AdminPrincipal::subject`] is either
//!   the edge's authenticated subject or `local-admin` for a loopback caller.
//!
//! One row per owner in the launcher's store (`console/analytics_layouts`, ADR 0239), with
//! [`MAIN_OWNER`] as the owner key of the shared layout. The shared row also carries provenance —
//! who last saved it and when — so the console can tell an operator whose work they are about to
//! overwrite or forget. A launcher fronts one project, so nothing is keyed by project; the JSON
//! file earlier launchers kept (`state/analytics-layouts.json`, keyed project → owner) is imported
//! once at boot.

use std::collections::BTreeMap;
use std::path::Path;
use std::sync::Arc;

use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::registry::Registry;
use crate::store::{ReadableTable, TableDefinition};

const LAYOUTS: TableDefinition<&str, &str> = TableDefinition::new("console/analytics_layouts");

/// The owner key holding the shared layout.
///
/// It cannot collide with a real owner: [`AdminPrincipal::subject`] is either an identity from the
/// authenticating edge or the literal `local-admin`, and neither is bracketed by underscores.
pub const MAIN_OWNER: &str = "__main__";

/// What one operator can be shown, before the browser's own legacy copy and the dashboard's coded
/// default are considered.
#[derive(Debug, Default, PartialEq, Serialize)]
pub struct Layouts {
    pub personal: Option<Value>,
    pub main: Option<Value>,
    /// The subject that last saved `main`; `None` when there is no shared layout or it was saved
    /// before provenance was recorded.
    pub main_updated_by: Option<String>,
    /// When `main` was last saved, RFC 3339 in UTC; `None` under the same conditions.
    pub main_updated_at: Option<String>,
}

/// One stored row: the layout exactly as the console sent it, and for the shared one who saved it
/// and when.
#[derive(Debug, Clone, Serialize, Deserialize)]
struct Row {
    layout: Value,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    updated_by: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    updated_at: Option<String>,
}

pub struct Store {
    registry: Arc<Registry>,
}

impl Store {
    pub fn new(registry: Arc<Registry>) -> Self {
        Self { registry }
    }

    /// One operator's layout and the shared one. Nothing saved yet is not an error — the
    /// dashboard's first load is expected to find nothing.
    pub async fn get(&self, owner: &str) -> Result<Layouts> {
        let registry = self.registry.clone();
        let owner = owner.to_owned();
        blocking(move || {
            let txn = registry.database().begin_read()?;
            let table = match txn.open_table(LAYOUTS) {
                Ok(table) => table,
                Err(crate::store::TableError::TableDoesNotExist(_)) => {
                    return Ok(Layouts::default())
                }
                Err(err) => return Err(err.into()),
            };
            let row = |key: &str| -> Result<Option<Row>> {
                table.get(key)?.map(|json| Ok(serde_json::from_str(json.value())?)).transpose()
            };
            let main = row(MAIN_OWNER)?;
            Ok(Layouts {
                personal: row(&owner)?.map(|row| row.layout),
                main_updated_by: main.as_ref().and_then(|row| row.updated_by.clone()),
                main_updated_at: main.as_ref().and_then(|row| row.updated_at.clone()),
                main: main.map(|row| row.layout),
            })
        })
        .await
    }

    /// Store `layout` under `owner` — [`MAIN_OWNER`] for the shared one, in which case `saved_by`
    /// (the saving principal's subject) and the current time are recorded as its provenance. A
    /// personal layout records nothing: `saved_by` is its owner by construction.
    pub async fn put(&self, owner: &str, layout: Value, saved_by: &str) -> Result<()> {
        let row = if owner == MAIN_OWNER {
            Row { layout, updated_by: Some(saved_by.to_owned()), updated_at: Some(now_rfc3339()) }
        } else {
            Row { layout, updated_by: None, updated_at: None }
        };
        let raw = serde_json::to_string(&row)?;
        let registry = self.registry.clone();
        let owner = owner.to_owned();
        blocking(move || {
            let txn = registry.database().begin_write()?;
            txn.open_table(LAYOUTS)?.insert(&owner, &raw)?;
            txn.commit()
        })
        .await
    }

    /// Forget one layout. Returns whether one was there — a caller that reports its own outcome
    /// can say which it was.
    pub async fn delete(&self, owner: &str) -> Result<bool> {
        let registry = self.registry.clone();
        let owner = owner.to_owned();
        blocking(move || {
            let txn = registry.database().begin_write()?;
            let removed = txn.open_table(LAYOUTS)?.remove(&owner)?.is_some();
            txn.commit()?;
            Ok(removed)
        })
        .await
    }
}

/// Copy `project`'s layouts out of the JSON file earlier launchers kept, into a store that holds
/// none yet, then rename the file `.imported`. Entries for any other project name are dropped: a
/// launcher runs one project (ADR 0240). An unreadable file is left where it is and said so — it
/// is a cache of preferences, not a record, and must not stop a boot.
pub fn import_file(registry: &Registry, file: &Path, project: &str) -> Result<()> {
    #[derive(Deserialize)]
    struct Document {
        #[serde(default)]
        projects: BTreeMap<String, BTreeMap<String, Value>>,
        #[serde(default)]
        provenance: BTreeMap<String, Provenance>,
    }
    #[derive(Deserialize)]
    struct Provenance {
        updated_by: String,
        updated_at: String,
    }

    let raw = match std::fs::read(file) {
        Ok(raw) => raw,
        Err(err) if err.kind() == std::io::ErrorKind::NotFound => return Ok(()),
        Err(err) => return Err(err).with_context(|| format!("reading {}", file.display())),
    };
    let mut document: Document = match serde_json::from_slice(&raw) {
        Ok(document) => document,
        Err(err) => {
            tracing::warn!(path = %file.display(), "saved analytics layouts are unreadable; not imported: {err}");
            return Ok(());
        }
    };
    let txn = registry.database().begin_write()?;
    {
        let mut table = txn.open_table(LAYOUTS)?;
        if table.iter()?.next().is_some() {
            return Ok(());
        }
        let owners = document.projects.remove(project).unwrap_or_default();
        let provenance = document.provenance.remove(project);
        for (owner, layout) in owners {
            let shared = (owner == MAIN_OWNER).then_some(provenance.as_ref()).flatten();
            let row = Row {
                layout,
                updated_by: shared.map(|p| p.updated_by.clone()),
                updated_at: shared.map(|p| p.updated_at.clone()),
            };
            table.insert(&owner, &serde_json::to_string(&row)?)?;
        }
    }
    txn.commit()?;
    let mut aside = file.as_os_str().to_owned();
    aside.push(".imported");
    std::fs::rename(file, &aside)
        .with_context(|| format!("moving the imported {} aside", file.display()))?;
    tracing::info!(from = %file.display(), "imported saved analytics layouts into the launcher store");
    Ok(())
}

/// Run a store call off the async runtime: redb parks its thread on a write, and the PostgreSQL
/// engine blocks on the network.
async fn blocking<T: Send + 'static>(f: impl FnOnce() -> Result<T> + Send + 'static) -> Result<T> {
    tokio::task::spawn_blocking(f).await.context("the layout store task failed")?
}

fn now_rfc3339() -> String {
    chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn store() -> (Store, Arc<Registry>) {
        let registry = Arc::new(
            Registry::open_at(tempfile::tempdir().unwrap().keep().join("registry.redb")).unwrap(),
        );
        (Store::new(registry.clone()), registry)
    }

    fn layout(panels: u8) -> Value {
        serde_json::json!({"version": 2, "panels": panels})
    }

    #[tokio::test]
    async fn nothing_saved_reads_as_nothing_saved() {
        let (store, _) = store();

        assert_eq!(store.get("ada@example.com").await.unwrap(), Layouts::default());
    }

    #[tokio::test]
    async fn one_operators_layout_is_invisible_to_another() {
        let (store, _) = store();
        store.put("ada@example.com", layout(1), "ada@example.com").await.unwrap();

        let ada = store.get("ada@example.com").await.unwrap();
        let grace = store.get("grace@example.com").await.unwrap();

        assert_eq!(ada.personal, Some(layout(1)));
        assert_eq!(grace.personal, None);
        assert_eq!(grace.main, None);
    }

    #[tokio::test]
    async fn the_shared_layout_reaches_every_operator_without_replacing_a_personal_one() {
        let (store, _) = store();
        store.put("ada@example.com", layout(1), "ada@example.com").await.unwrap();
        store.put(MAIN_OWNER, layout(9), "grace@example.com").await.unwrap();

        let ada = store.get("ada@example.com").await.unwrap();
        let grace = store.get("grace@example.com").await.unwrap();

        assert_eq!(ada.personal, Some(layout(1)));
        assert_eq!(ada.main, Some(layout(9)));
        assert_eq!(grace.personal, None);
        assert_eq!(grace.main, Some(layout(9)));
    }

    #[tokio::test]
    async fn deleting_a_personal_layout_reveals_the_shared_one() {
        let (store, _) = store();
        store.put("ada@example.com", layout(1), "ada@example.com").await.unwrap();
        store.put(MAIN_OWNER, layout(9), "grace@example.com").await.unwrap();

        assert!(store.delete("ada@example.com").await.unwrap());
        let ada = store.get("ada@example.com").await.unwrap();

        assert_eq!(ada.personal, None);
        assert_eq!(ada.main, Some(layout(9)));
        assert_eq!(ada.main_updated_by.as_deref(), Some("grace@example.com"));
    }

    #[tokio::test]
    async fn deleting_what_was_never_saved_reports_it_rather_than_claiming_success() {
        let (store, _) = store();

        assert!(!store.delete("ada@example.com").await.unwrap());
    }

    #[tokio::test]
    async fn saving_the_shared_layout_records_who_and_when() {
        let (store, _) = store();
        let before = now_rfc3339();
        store.put(MAIN_OWNER, layout(9), "grace@example.com").await.unwrap();

        let ada = store.get("ada@example.com").await.unwrap();
        assert_eq!(ada.main_updated_by.as_deref(), Some("grace@example.com"));
        let at = ada.main_updated_at.clone().expect("a saved shared layout carries its time");
        let parsed = chrono::DateTime::parse_from_rfc3339(&at).expect("RFC 3339");
        assert_eq!(at, parsed.to_rfc3339_opts(chrono::SecondsFormat::Secs, true), "UTC, `Z`");
        assert!(before <= at && at <= now_rfc3339(), "{at} is not now");

        let wire = serde_json::to_value(&ada).unwrap();
        assert_eq!(wire["main_updated_by"], "grace@example.com");
        assert_eq!(wire["main_updated_at"], at);
    }

    #[tokio::test]
    async fn saving_a_personal_layout_records_no_provenance() {
        let (store, _) = store();
        store.put("ada@example.com", layout(1), "ada@example.com").await.unwrap();

        let ada = store.get("ada@example.com").await.unwrap();
        assert_eq!(ada.personal, Some(layout(1)));
        let wire = serde_json::to_value(&ada).unwrap();
        assert_eq!(wire["main_updated_by"], Value::Null);
        assert_eq!(wire["main_updated_at"], Value::Null);
    }

    #[tokio::test]
    async fn deleting_the_shared_layout_takes_its_provenance_with_it() {
        let (store, _) = store();
        store.put("ada@example.com", layout(1), "ada@example.com").await.unwrap();
        store.put(MAIN_OWNER, layout(9), "grace@example.com").await.unwrap();

        assert!(store.delete(MAIN_OWNER).await.unwrap());

        let ada = store.get("ada@example.com").await.unwrap();
        assert_eq!(ada.personal, Some(layout(1)));
        assert_eq!((ada.main, ada.main_updated_by, ada.main_updated_at), (None, None, None));
    }

    #[tokio::test]
    async fn an_earlier_launchers_file_is_imported_once_for_this_project() {
        let (store, registry) = store();
        let file = tempfile::tempdir().unwrap().keep().join("analytics-layouts.json");
        std::fs::write(
            &file,
            serde_json::to_vec(&serde_json::json!({
                "projects": {
                    "travel": { "__main__": layout(9), "ada@example.com": layout(1) },
                    "desk": { "ada@example.com": layout(5) },
                },
                "provenance": { "travel": { "updated_by": "grace@example.com", "updated_at": "2026-01-01T00:00:00Z" } }
            }))
            .unwrap(),
        )
        .unwrap();

        import_file(&registry, &file, "travel").unwrap();

        let ada = store.get("ada@example.com").await.unwrap();
        assert_eq!(ada.personal, Some(layout(1)));
        assert_eq!(ada.main, Some(layout(9)));
        assert_eq!(ada.main_updated_by.as_deref(), Some("grace@example.com"));
        assert!(!file.exists(), "the imported file is moved aside");
    }
}
