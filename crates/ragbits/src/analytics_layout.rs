//! Persisted analytics dashboard layouts: one per operator, plus one shared fallback.
//!
//! Layouts live here, in the launcher, rather than in the project whose numbers they arrange.
//! Three facts force that:
//!
//! - The dashboard is a launcher-served operator surface, not a chat plugin (@nb/adr/0026,
//!   @nb/adr/0027). Its layout is console state, not project data — wiping a project's history
//!   should not cost an operator the arrangement they built.
//! - Only the launcher knows *who* is asking. `rb2-analytics` is deliberately identity-blind and
//!   gated on locality alone (@nb/adr/0027), so a "personal" layout stored there would mean
//!   forwarding an identity into a route built to ignore it — a new trust edge for a preference.
//! - The identity itself is the launcher's (@nb/adr/0029): [`AdminPrincipal::subject`] is either
//!   the edge's authenticated subject or `local-admin` for a loopback caller.
//!
//! One JSON file under the home's `state/`, keyed project → owner → layout, with
//! [`MAIN_OWNER`] as the owner key of the shared layout. Writes are last-write-wins, serialized by
//! a mutex within this process and published by rename so a concurrent reader never sees a
//! half-written file.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use tokio::sync::Mutex;

/// The owner key holding a project's shared layout.
///
/// It cannot collide with a real owner: [`AdminPrincipal::subject`] is either an identity from the
/// authenticating edge or the literal `local-admin`, and neither is bracketed by underscores.
pub const MAIN_OWNER: &str = "__main__";

/// What one operator can be shown for one project, before the browser's own legacy copy and the
/// dashboard's coded default are considered.
#[derive(Debug, Default, PartialEq, Serialize)]
pub struct Layouts {
    pub personal: Option<Value>,
    pub main: Option<Value>,
}

/// The whole file: project → owner → layout.
///
/// `BTreeMap` rather than `HashMap` so the file's key order is stable across writes and a diff of
/// it stays readable.
#[derive(Debug, Default, Serialize, Deserialize)]
struct Document {
    #[serde(default)]
    projects: BTreeMap<String, BTreeMap<String, Value>>,
}

pub struct Store {
    path: PathBuf,
    /// Held across the read-modify-write of a save or delete, so two operators saving at once
    /// cannot lose one of the two layouts. Cross-process races are out of scope: one launcher owns
    /// its home.
    write: Mutex<()>,
}

impl Store {
    pub fn new(path: PathBuf) -> Self {
        Self { path, write: Mutex::new(()) }
    }

    /// One operator's layout and the shared one. A missing file is "nothing saved yet", not an
    /// error — the dashboard's first load is expected to find nothing.
    pub async fn get(&self, project: &str, owner: &str) -> Result<Layouts> {
        let document = self.read().await?;
        let Some(owners) = document.projects.get(project) else {
            return Ok(Layouts::default());
        };
        Ok(Layouts { personal: owners.get(owner).cloned(), main: owners.get(MAIN_OWNER).cloned() })
    }

    /// Store `layout` under `owner` — [`MAIN_OWNER`] for the shared one.
    pub async fn put(&self, project: &str, owner: &str, layout: Value) -> Result<()> {
        let _guard = self.write.lock().await;
        let mut document = self.read().await?;
        document.projects.entry(project.to_owned()).or_default().insert(owner.to_owned(), layout);
        self.write_all(&document).await
    }

    /// Forget one layout. Returns whether a write happened — there is nothing to rewrite when the
    /// layout was already absent, and a caller that reports its own outcome can say which it was.
    pub async fn delete(&self, project: &str, owner: &str) -> Result<bool> {
        let _guard = self.write.lock().await;
        let mut document = self.read().await?;
        let Some(owners) = document.projects.get_mut(project) else {
            return Ok(false);
        };
        let removed = owners.remove(owner).is_some();
        // Do not leave an empty map behind: an unregistered project should stop appearing in the
        // file at all once its last layout goes.
        if owners.is_empty() {
            document.projects.remove(project);
        }
        if removed {
            self.write_all(&document).await?;
        }
        Ok(removed)
    }

    async fn read(&self) -> Result<Document> {
        let raw = match tokio::fs::read(&self.path).await {
            Ok(raw) => raw,
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => {
                return Ok(Document::default())
            }
            Err(err) => {
                return Err(err).with_context(|| format!("reading {}", self.path.display()))
            }
        };
        // A corrupt file is not worth failing every save from here on: hand-edited or written by a
        // build that shaped it differently, it is a cache of preferences, not a record. Start over
        // rather than wedge the dashboard's layout controls — but say so, because the next save
        // rewrites the file and takes every operator's layout with it.
        Ok(serde_json::from_slice(&raw).unwrap_or_else(|err| {
            tracing::warn!(
                path = %self.path.display(),
                "saved analytics layouts are unreadable, starting over: {err}"
            );
            Document::default()
        }))
    }

    /// Written beside the target and renamed over it: a reader either sees the previous file or the
    /// new one, never a truncated one.
    async fn write_all(&self, document: &Document) -> Result<()> {
        if let Some(parent) = self.path.parent() {
            tokio::fs::create_dir_all(parent)
                .await
                .with_context(|| format!("creating {}", parent.display()))?;
        }
        let raw = serde_json::to_vec_pretty(document)?;
        let temporary = temporary_path(&self.path);
        tokio::fs::write(&temporary, &raw)
            .await
            .with_context(|| format!("writing {}", temporary.display()))?;
        tokio::fs::rename(&temporary, &self.path)
            .await
            .with_context(|| format!("publishing {}", self.path.display()))
    }
}

fn temporary_path(path: &Path) -> PathBuf {
    let mut name = path.file_name().unwrap_or_default().to_os_string();
    name.push(".tmp");
    path.with_file_name(name)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn store(label: &str) -> (Store, PathBuf) {
        let dir = std::env::temp_dir().join(format!("ragbits-layout-{label}-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("analytics-layouts.json");
        let _ = std::fs::remove_file(&path);
        (Store::new(path.clone()), path)
    }

    fn layout(panels: u8) -> Value {
        serde_json::json!({"version": 2, "panels": panels})
    }

    #[tokio::test]
    async fn a_missing_file_reads_as_nothing_saved() {
        let (store, _) = store("missing");

        assert_eq!(store.get("travel", "ada@example.com").await.unwrap(), Layouts::default());
    }

    #[tokio::test]
    async fn one_operators_layout_is_invisible_to_another() {
        let (store, _) = store("personal");
        store.put("travel", "ada@example.com", layout(1)).await.unwrap();

        let ada = store.get("travel", "ada@example.com").await.unwrap();
        let grace = store.get("travel", "grace@example.com").await.unwrap();

        assert_eq!(ada.personal, Some(layout(1)));
        assert_eq!(grace.personal, None);
        assert_eq!(grace.main, None);
    }

    #[tokio::test]
    async fn the_shared_layout_reaches_every_operator_without_replacing_a_personal_one() {
        let (store, _) = store("main");
        store.put("travel", "ada@example.com", layout(1)).await.unwrap();
        store.put("travel", MAIN_OWNER, layout(9)).await.unwrap();

        let ada = store.get("travel", "ada@example.com").await.unwrap();
        let grace = store.get("travel", "grace@example.com").await.unwrap();

        assert_eq!(ada.personal, Some(layout(1)));
        assert_eq!(ada.main, Some(layout(9)));
        assert_eq!(grace.personal, None);
        assert_eq!(grace.main, Some(layout(9)));
    }

    #[tokio::test]
    async fn layouts_are_scoped_to_one_project() {
        let (store, _) = store("projects");
        store.put("travel", "ada@example.com", layout(1)).await.unwrap();

        assert_eq!(store.get("concierge", "ada@example.com").await.unwrap(), Layouts::default());
    }

    #[tokio::test]
    async fn deleting_a_personal_layout_reveals_the_shared_one() {
        let (store, _) = store("delete");
        store.put("travel", "ada@example.com", layout(1)).await.unwrap();
        store.put("travel", MAIN_OWNER, layout(9)).await.unwrap();

        assert!(store.delete("travel", "ada@example.com").await.unwrap());
        let ada = store.get("travel", "ada@example.com").await.unwrap();

        assert_eq!(ada.personal, None);
        assert_eq!(ada.main, Some(layout(9)));
    }

    #[tokio::test]
    async fn deleting_what_was_never_saved_reports_it_rather_than_claiming_success() {
        let (store, _) = store("delete-missing");

        assert!(!store.delete("travel", "ada@example.com").await.unwrap());
    }

    #[tokio::test]
    async fn a_projects_last_layout_takes_its_entry_with_it() {
        let (store, path) = store("prune");
        store.put("travel", "ada@example.com", layout(1)).await.unwrap();
        store.delete("travel", "ada@example.com").await.unwrap();

        let raw = std::fs::read_to_string(&path).unwrap();
        assert!(!raw.contains("travel"), "the emptied project stayed in the file: {raw}");
    }

    #[tokio::test]
    async fn a_corrupt_file_is_started_over_rather_than_wedging_every_later_save() {
        let (store, path) = store("corrupt");
        std::fs::write(&path, b"{not json").unwrap();

        assert_eq!(store.get("travel", "ada@example.com").await.unwrap(), Layouts::default());
        store.put("travel", "ada@example.com", layout(1)).await.unwrap();
        assert_eq!(store.get("travel", "ada@example.com").await.unwrap().personal, Some(layout(1)));
    }

    #[tokio::test]
    async fn a_save_leaves_no_temporary_file_behind() {
        let (store, path) = store("atomic");
        store.put("travel", "ada@example.com", layout(1)).await.unwrap();

        assert!(!temporary_path(&path).exists());
    }
}
