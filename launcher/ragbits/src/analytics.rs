//! Aggregate storage adapter for the shared analytics calculation module (ADR 0077).
use crate::aggregate::{AggregateStore, ReadRefused};
use anyhow::{anyhow, Result};
pub use ragbits_analytics_core::{
    facts_payload, pulse_payload, users_payload, ScanResult, DEFAULT_LIMIT, MAX_LIMIT,
    USER_MESSAGE_EVENT,
};
use ragbits_analytics_core::{Page, Reader, RowRead, ScanOptions};
use serde_json::Value;

struct AggregateReader<'a> {
    store: &'a dyn AggregateStore,
    project: &'a str,
}
impl Reader for AggregateReader<'_> {
    fn read_page(&self, table: &str, after: Option<&[Value]>, limit: usize) -> Result<Page> {
        let page = self.store.read_range(self.project, "core", table, &[], after, limit)?;
        Ok(Page {
            rows: page
                .rows
                .into_iter()
                .map(|row| RowRead { key: row.key, value: row.value })
                .collect(),
            next: page.next,
        })
    }
}

pub fn knows_project(store: &dyn AggregateStore, project: &str) -> bool {
    match store.read_range(project, "core", "conversations", &[], None, 1) {
        Ok(_) => true,
        Err(err) => err.downcast_ref::<ReadRefused>().is_none(),
    }
}

pub fn scan(store: &dyn AggregateStore, project: &str, limit: usize) -> Result<ScanResult> {
    ragbits_analytics_core::scan(
        &AggregateReader { store, project },
        &ragbits_analytics_core::seed_prices(),
        ScanOptions { limit, ..Default::default() },
    )
}

pub fn parse_limit(query: Option<&str>) -> Result<usize> {
    let Some(query) = query else { return Ok(DEFAULT_LIMIT) };
    for pair in query.split('&') {
        if let Some(raw) = pair.strip_prefix("limit=") {
            let limit: usize = raw.parse().map_err(|_| anyhow!("limit must be an integer"))?;
            if !(1..=MAX_LIMIT).contains(&limit) {
                return Err(anyhow!("limit must be between 1 and {MAX_LIMIT}"));
            }
            return Ok(limit);
        }
    }
    Ok(DEFAULT_LIMIT)
}
#[cfg(test)]
mod tests {
    use super::*;
    use crate::aggregate::{
        sqlite::SqliteStore, ApplyOutcome, KeyColumn, KeyKind, RowWrite, TableSchema, TurnEnvelope,
    };
    use chrono::DateTime;
    use serde_json::json;

    #[test]
    fn aggregate_adapter_matches_frozen_python_reference() {
        let fixture: Value = serde_json::from_str(include_str!(
            "../../../core/rb2-db/analytics/fixtures/scan.json"
        ))
        .unwrap();
        let directory = tempfile::tempdir().unwrap();
        let store = SqliteStore::open(&directory.path().join("analytics.sqlite")).unwrap();
        let tables: Vec<TableSchema> = fixture["rows"]
            .as_object()
            .unwrap()
            .iter()
            .map(|(table, rows)| {
                let key = rows[0]["key"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .enumerate()
                    .map(|(index, part)| KeyColumn {
                        name: ["tenant_id", "conversation_id", "turn_index", "sub"][index].into(),
                        kind: if part.is_string() { KeyKind::Str } else { KeyKind::Int },
                    })
                    .collect();
                TableSchema { module: "core".into(), table: table.clone(), key }
            })
            .collect();
        store.ensure_tables("project", &tables).unwrap();
        for (table, rows) in fixture["rows"].as_object().unwrap() {
            for (index, row) in rows.as_array().unwrap().iter().enumerate() {
                let envelope: TurnEnvelope = serde_json::from_value(json!({
                    "turn_id": format!("{table}-{index}"), "kind": "change", "tenant": row["key"][0],
                    "instance_id": "fixture", "lease_generation": 0,
                    "rows": [RowWrite { table: format!("core/{table}"), key: row["key"].as_array().unwrap().clone(), value: Some(row["value"].clone()) }]
                })).unwrap();
                assert!(matches!(
                    store.apply_turn("project", &envelope).unwrap(),
                    ApplyOutcome::Applied { .. }
                ));
            }
        }
        assert!(knows_project(&store, "project"));
        assert!(!knows_project(&store, "unknown"));
        for case in fixture["cases"].as_array().unwrap() {
            let limit = case["limit"].as_u64().unwrap() as usize;
            // One-row pages exercise the actual aggregate reader's cursor semantics.
            let result = ragbits_analytics_core::scan(
                &AggregateReader { store: &store, project: "project" },
                &ragbits_analytics_core::seed_prices(),
                ScanOptions { limit, page_size: 1, ..Default::default() },
            )
            .unwrap();
            let mut facts = facts_payload(&result, limit);
            facts["scope"].as_object_mut().unwrap().remove("source");
            for turn in facts["turns"].as_array_mut().unwrap() {
                assert_eq!(turn["actor_user_id"], json!("user-1"));
                turn.as_object_mut().unwrap().remove("actor_user_id");
            }
            assert_eq!(facts, case["facts"]);
            let mut pulse = pulse_payload(
                &result,
                DateTime::parse_from_rfc3339(fixture["now"].as_str().unwrap())
                    .unwrap()
                    .with_timezone(&chrono::Utc),
            );
            pulse.as_object_mut().unwrap().remove("source");
            for recent in pulse["recent"].as_array_mut().unwrap() {
                recent.as_object_mut().unwrap().remove("tenant_id");
            }
            assert_eq!(pulse, case["pulse"]);
        }
    }

    #[test]
    fn limits_keep_the_launcher_transport_contract() {
        assert_eq!(parse_limit(None).unwrap(), DEFAULT_LIMIT);
        assert_eq!(parse_limit(Some("other=x&limit=7")).unwrap(), 7);
        for query in ["limit=0", "limit=-1", "limit=100001", "limit=invalid"] {
            assert!(parse_limit(Some(query)).is_err());
        }
    }
}
