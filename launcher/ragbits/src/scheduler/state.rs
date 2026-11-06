//! The durable half of runtime scheduling: which scope this deployment effectively owns, and at
//! which generation.
//!
//! Runtime ownership has to outlive the process that decided it. A scheduler that forgot a
//! dedicated scope across a restart would ensure it again from generation 1, and the provider —
//! which remembers — would answer `stale_generation`; worse, two launchers (a rolling restart, a
//! second replica) that each kept ownership only in memory would each believe they own the scope
//! and race to replace the other's runtime. ADR 0127 §5 asks for the opposite property: *ensuring
//! a scope is idempotent and coalesced across hosts, so two hosts or a restart never produce two
//! live dedicated runtimes for one scope*. The record below is what makes that true — it is
//! written **before** the `ensure_runtime` that acts on it, so a crash between the two leaves a
//! generation that was claimed and never used rather than one that was used and then re-claimed.
//!
//! It lives in the launcher's own redb file beside the registry ([`crate::registry`], ADR 0014's
//! module-prefixed tables), not in the host's record schema: this is the launcher's view of the
//! provider's inventory, no host reads it, and a deployment may point many hosts at one record
//! store while each launcher coordinates its own provider.
//!
//! **This is not a conversation claim.** A claim (ADR 0081) admits one producer to one
//! conversation in the record store and is the host's, held for the length of a turn. Ownership
//! says which runtime serves a scope and is the launcher's, held for the length of a generation.
//! Neither implies the other, and nothing here ever reads or writes a record database.

#[cfg(test)]
use std::collections::BTreeMap;
#[cfg(test)]
use std::sync::Mutex;

use crate::store::{ReadableTable, TableDefinition};
use anyhow::{Context, Result};
use serde::{Deserialize, Serialize};

use crate::config::ExecutionMode;
use crate::registry::Registry;

/// The scheduler's table in the launcher's redb file. Module-prefixed and JSON-valued, like every
/// other table a sibling module keeps there.
const SCOPES: TableDefinition<&str, &str> = TableDefinition::new("scheduler/scopes");

/// Where a scope is in its lifetime, as *this* launcher last knew it.
///
/// `Gone` is kept rather than deleted: the contract requires the next `ensure_runtime` for a
/// drained scope to carry a **higher** generation, so the number has to survive the scope it
/// belonged to.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum ScopeState {
    /// A generation was claimed and the `ensure_runtime` acting on it has not answered yet.
    Placing,
    /// The provider answered; the scope is this launcher's to dispatch to.
    Live,
    /// Drained or terminated by us. The generation stays so the next ensure exceeds it.
    Gone,
}

/// One scope's effective ownership: the answer to "who runs this scope, and as which generation".
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct ScopeOwnership {
    pub scope_id: String,
    pub project: String,
    pub revision_id: String,
    pub mode: ExecutionMode,
    /// The opaque, host-derived scope key. Never a conversation id, a user id or an e-mail.
    pub key: String,
    /// The fence. Starts at 1, only ever increases for a given `scope_id`.
    pub generation: u64,
    /// Which launcher claimed this generation (`crate::deployment::id`). Recorded so an operator
    /// reading the table after a split-brain can see which deployment last won, and so a
    /// scheduler can tell *its own* forgotten scope from another's.
    pub owner: String,
    /// The host origin this generation was pointed at. A host that moves is a new generation, not
    /// a mutation: the runtime learns its host once, at start.
    pub host_endpoint: String,
    pub state: ScopeState,
    /// Unix seconds of the last write, so a restarted scheduler has a floor for its idle clock.
    pub updated_at: u64,
}

/// The durable record of effective ownership. A trait so the scheduler's tests can drive the same
/// transitions without a redb file, and so a future deployment that coordinates several launchers
/// through a shared store has one place to implement.
///
/// [`Self::update`] is the only mutation the scheduler uses for a decision, because a read
/// followed by a write loses the race this record exists to settle: two coalesced ensures must not
/// both read generation 3 and both write 4.
pub trait OwnershipStore: Send + Sync {
    fn load(&self, scope_id: &str) -> Result<Option<ScopeOwnership>>;

    /// Read, transform, write — atomically. `None` from the transform leaves the row untouched.
    fn update(
        &self,
        scope_id: &str,
        transform: &mut dyn FnMut(Option<ScopeOwnership>) -> Option<ScopeOwnership>,
    ) -> Result<Option<ScopeOwnership>>;

    /// Every scope recorded for a project, `Gone` ones included.
    fn list(&self, project: &str) -> Result<Vec<ScopeOwnership>>;

    fn remove(&self, scope_id: &str) -> Result<()>;
}

/// Ownership in the launcher's redb file, next to the registry it belongs with.
pub struct RegistryOwnership {
    registry: std::sync::Arc<Registry>,
}

impl RegistryOwnership {
    pub fn new(registry: std::sync::Arc<Registry>) -> Self {
        Self { registry }
    }
}

impl OwnershipStore for RegistryOwnership {
    fn load(&self, scope_id: &str) -> Result<Option<ScopeOwnership>> {
        let db = self.registry.database();
        let txn = db.begin_read()?;
        let table = match txn.open_table(SCOPES) {
            Ok(table) => table,
            // No scope has ever been placed on this launcher.
            Err(crate::store::TableError::TableDoesNotExist(_)) => return Ok(None),
            Err(err) => return Err(err.into()),
        };
        match table.get(scope_id)? {
            Some(value) => Ok(Some(
                serde_json::from_str(value.value())
                    .with_context(|| format!("reading owned scope {scope_id:?}"))?,
            )),
            None => Ok(None),
        }
    }

    fn update(
        &self,
        scope_id: &str,
        transform: &mut dyn FnMut(Option<ScopeOwnership>) -> Option<ScopeOwnership>,
    ) -> Result<Option<ScopeOwnership>> {
        let db = self.registry.database();
        let txn = db.begin_write()?;
        let written = {
            let mut table = txn.open_table(SCOPES)?;
            // Owned first: redb's access guard borrows the table, and the write needs it mutably.
            let current = match table.get(scope_id)? {
                Some(value) => Some(
                    serde_json::from_str::<ScopeOwnership>(value.value())
                        .with_context(|| format!("reading owned scope {scope_id:?}"))?,
                ),
                None => None,
            };
            match transform(current) {
                Some(next) => {
                    table.insert(scope_id, serde_json::to_string(&next)?.as_str())?;
                    Some(next)
                }
                None => None,
            }
        };
        txn.commit()?;
        Ok(written)
    }

    fn list(&self, project: &str) -> Result<Vec<ScopeOwnership>> {
        let db = self.registry.database();
        let txn = db.begin_read()?;
        let table = match txn.open_table(SCOPES) {
            Ok(table) => table,
            Err(crate::store::TableError::TableDoesNotExist(_)) => return Ok(Vec::new()),
            Err(err) => return Err(err.into()),
        };
        let mut out = Vec::new();
        for row in table.iter()? {
            let (key, value) = row?;
            let owned: ScopeOwnership = serde_json::from_str(value.value())
                .with_context(|| format!("reading owned scope {:?}", key.value()))?;
            if owned.project == project {
                out.push(owned);
            }
        }
        Ok(out)
    }

    fn remove(&self, scope_id: &str) -> Result<()> {
        let db = self.registry.database();
        let txn = db.begin_write()?;
        txn.open_table(SCOPES)?.remove(scope_id)?;
        txn.commit()?;
        Ok(())
    }
}

/// Ownership in memory: what the scheduler's tests drive. A running launcher always has the
/// registry, so this is deliberately not a production fallback — a scheduler that forgot its
/// generations on every restart is the failure mode this module exists to prevent.
#[cfg(test)]
#[derive(Default)]
pub struct MemoryOwnership {
    rows: Mutex<BTreeMap<String, ScopeOwnership>>,
}

#[cfg(test)]
impl OwnershipStore for MemoryOwnership {
    fn load(&self, scope_id: &str) -> Result<Option<ScopeOwnership>> {
        Ok(self.rows.lock().expect("ownership mutex").get(scope_id).cloned())
    }

    fn update(
        &self,
        scope_id: &str,
        transform: &mut dyn FnMut(Option<ScopeOwnership>) -> Option<ScopeOwnership>,
    ) -> Result<Option<ScopeOwnership>> {
        let mut rows = self.rows.lock().expect("ownership mutex");
        let next = transform(rows.get(scope_id).cloned());
        if let Some(next) = &next {
            rows.insert(scope_id.to_string(), next.clone());
        }
        Ok(next)
    }

    fn list(&self, project: &str) -> Result<Vec<ScopeOwnership>> {
        Ok(self
            .rows
            .lock()
            .expect("ownership mutex")
            .values()
            .filter(|owned| owned.project == project)
            .cloned()
            .collect())
    }

    fn remove(&self, scope_id: &str) -> Result<()> {
        self.rows.lock().expect("ownership mutex").remove(scope_id);
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn owned(generation: u64, state: ScopeState) -> ScopeOwnership {
        ScopeOwnership {
            scope_id: "travel--stable--user--3b7a9d0e".into(),
            project: "travel".into(),
            revision_id: "stable".into(),
            mode: ExecutionMode::User,
            key: "3b7a9d0e".into(),
            generation,
            owner: "deployment-a".into(),
            host_endpoint: "http://host:8000".into(),
            state,
            updated_at: 1_700_000_000,
        }
    }

    /// The property the whole file exists for: an update reads and writes in one transaction, so
    /// two claimants of the next generation cannot both claim the same number.
    #[test]
    fn an_update_sees_what_the_previous_update_wrote() {
        let store = MemoryOwnership::default();
        let mut bump = |current: Option<ScopeOwnership>| {
            Some(match current {
                Some(mut owned) => {
                    owned.generation += 1;
                    owned
                }
                None => owned(1, ScopeState::Placing),
            })
        };
        let first = store.update("travel--stable--user--3b7a9d0e", &mut bump).unwrap().unwrap();
        let second = store.update("travel--stable--user--3b7a9d0e", &mut bump).unwrap().unwrap();
        assert_eq!((first.generation, second.generation), (1, 2));
        assert_eq!(store.load(&first.scope_id).unwrap().unwrap().generation, 2);
    }

    /// A transform that declines writes nothing, which is how a reconcile leaves another owner's
    /// newer generation alone.
    #[test]
    fn declining_to_write_leaves_the_row() {
        let store = MemoryOwnership::default();
        store.update("s", &mut |_| Some(owned(3, ScopeState::Live))).unwrap();
        assert_eq!(store.update("s", &mut |_| None).unwrap(), None);
        assert_eq!(store.load("s").unwrap().unwrap().generation, 3);
    }

    #[test]
    fn listing_is_per_project_and_keeps_gone_rows() {
        let store = MemoryOwnership::default();
        store.update("a", &mut |_| Some(owned(1, ScopeState::Gone))).unwrap();
        store
            .update("b", &mut |_| {
                let mut other = owned(1, ScopeState::Live);
                other.project = "other".into();
                Some(other)
            })
            .unwrap();
        let listed = store.list("travel").unwrap();
        assert_eq!(listed.len(), 1);
        assert_eq!(listed[0].state, ScopeState::Gone);
        store.remove("a").unwrap();
        assert!(store.list("travel").unwrap().is_empty());
    }
}
