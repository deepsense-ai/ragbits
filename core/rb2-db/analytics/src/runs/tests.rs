//! The per-run grain (ADR 0251): outcome and duration of each declared sub-agent run.
use super::*;

const T0: i64 = 1_790_000_000_000;

/// One logged event row of turn `turn`, at the turn's (single) write time.
fn row(seq: i64, turn: i64, event_type: &str, event: Value) -> RowRead {
    RowRead {
        key: vec![json!("t"), json!("c"), json!(seq)],
        value: json!({"turn_index": turn, "event_type": event_type, "event": event,
            "created_at": "2026-11-07T10:00:00+00:00"}),
    }
}

/// A `ragbits.subagent` envelope row carrying `inner` for run `run_id`.
fn envelope(seq: i64, turn: i64, run_id: &str, extra: Value, inner: Value) -> RowRead {
    let mut value = json!({"runId": run_id, "name": "researcher", "event": inner});
    for (key, field) in extra.as_object().unwrap() {
        value[key] = field.clone();
    }
    row(seq, turn, "CUSTOM", json!({"type": "CUSTOM", "name": SUBAGENT_EVENT, "value": value}))
}

fn start(seq: i64, turn: i64, run_id: &str, at: Option<i64>) -> RowRead {
    let mut inner = json!({"type": "RUN_STARTED", "threadId": "c", "runId": run_id});
    if let Some(at) = at {
        inner["timestamp"] = json!(at);
    }
    envelope(seq, turn, run_id, json!({"label": "Researcher"}), inner)
}

fn end(seq: i64, turn: i64, run_id: &str, kind: &str, at: Option<i64>) -> RowRead {
    let mut inner = json!({"type": kind});
    if let Some(at) = at {
        inner["timestamp"] = json!(at);
    }
    envelope(seq, turn, run_id, json!({}), inner)
}

/// Wrap a run event `depth` levels deep inside parent runs' envelopes.
fn nested(seq: i64, turn: i64, run_id: &str, label: &str, inner: Value, depth: usize) -> RowRead {
    let mut value = json!({"runId": run_id, "name": label, "event": inner});
    for level in 0..depth {
        value = json!({"runId": format!("parent-{level}"), "name": "orchestrator",
            "event": {"type": "CUSTOM", "name": SUBAGENT_EVENT, "value": value}});
    }
    row(seq, turn, "CUSTOM", json!({"type": "CUSTOM", "name": SUBAGENT_EVENT, "value": value}))
}

fn turn(index: i64) -> TurnFact {
    serde_json::from_value(json!({
        "turn_index": index, "actor_user_id": null, "provider": null, "model": null,
        "status": "ok", "created_at": "2026-11-07T10:00:00+00:00", "duration_ms": null,
        "source_rows": 1, "failed": 0, "unharvested": 0, "user_messages": 1,
        "assistant_messages": 1, "tool_calls": 0, "input_tokens": 0, "output_tokens": 0,
        "cached_tokens": 0, "total_tokens": 0, "billed_calls": 0, "billed_input_tokens": 0,
        "billed_output_tokens": 0, "billed_cached_tokens": 0, "billed_cache_write_tokens": 0,
        "priced_calls": 0, "unpriced_calls": 0, "cost_usd": null, "latency_ms_total": 0,
        "latency_samples": 0,
    }))
    .unwrap()
}

fn rows_of(events: &[RowRead], turns: &[TurnFact]) -> Vec<Value> {
    subagent_runs(events, turns, &mut || Ok(false))
        .unwrap()
        .iter()
        .map(|run| run.row("t", "c", "orchestrator"))
        .collect()
}

#[test]
fn a_finished_run_is_completed_with_its_duration() {
    let rows = rows_of(
        &[start(0, 0, "r1", Some(T0)), end(1, 0, "r1", "RUN_FINISHED", Some(T0 + 1_250))],
        &[turn(0)],
    );
    assert_eq!(
        rows,
        vec![json!({"tenant_id": "t", "conversation_id": "c", "turn_index": 0,
            "agent": "orchestrator", "run_id": "r1", "subagent": "Researcher", "depth": 0,
            "outcome": "completed", "failed": 0, "cancelled": 0, "duration_ms": 1_250,
            "started_at": "2026-09-21T14:13:20+00:00", "at": "2026-11-07T10:00:00+00:00"})]
    );
}

#[test]
fn a_failed_run_is_failed_and_still_timed() {
    let rows = rows_of(
        &[start(0, 0, "r1", Some(T0)), end(1, 0, "r1", "RUN_ERROR", Some(T0 + 40))],
        &[turn(0)],
    );
    assert_eq!(rows[0]["outcome"], json!("failed"));
    assert_eq!(rows[0]["failed"], json!(1));
    assert_eq!(rows[0]["cancelled"], json!(0));
    assert_eq!(rows[0]["duration_ms"], json!(40));
}

#[test]
fn a_run_the_turn_ends_without_an_end_is_cancelled_and_untimed() {
    let rows = rows_of(&[start(0, 0, "r1", Some(T0))], &[turn(0)]);
    assert_eq!(rows[0]["outcome"], json!("cancelled"));
    assert_eq!(rows[0]["cancelled"], json!(1));
    assert_eq!(rows[0]["failed"], json!(0));
    assert_eq!(rows[0]["duration_ms"], Value::Null);
    assert_eq!(rows[0]["started_at"], json!("2026-09-21T14:13:20+00:00"));
}

#[test]
fn an_end_in_a_later_turn_does_not_close_a_run_of_an_earlier_one() {
    let rows = rows_of(
        &[start(0, 0, "r1", Some(T0)), end(1, 1, "r1", "RUN_FINISHED", Some(T0 + 5))],
        &[turn(0), turn(1)],
    );
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0]["outcome"], json!("cancelled"));
}

#[test]
fn an_undated_run_has_an_outcome_but_no_duration() {
    // A run recorded before core stamped lifecycle timestamps.
    let rows =
        rows_of(&[start(0, 0, "r1", None), end(1, 0, "r1", "RUN_FINISHED", None)], &[turn(0)]);
    assert_eq!(rows[0]["outcome"], json!("completed"));
    assert_eq!(rows[0]["duration_ms"], Value::Null);
    assert_eq!(rows[0]["started_at"], Value::Null);
}

#[test]
fn an_end_stamped_before_its_start_is_not_a_negative_duration() {
    let rows = rows_of(
        &[start(0, 0, "r1", Some(T0)), end(1, 0, "r1", "RUN_FINISHED", Some(T0 - 1))],
        &[turn(0)],
    );
    assert_eq!(rows[0]["outcome"], json!("completed"));
    assert_eq!(rows[0]["duration_ms"], Value::Null);
}

#[test]
fn two_runs_of_one_sub_agent_in_a_turn_are_two_rows_with_their_own_outcomes() {
    let rows = rows_of(
        &[
            start(0, 0, "r1", Some(T0)),
            start(1, 0, "r2", Some(T0 + 10)),
            end(2, 0, "r2", "RUN_ERROR", Some(T0 + 30)),
            end(3, 0, "r1", "RUN_FINISHED", Some(T0 + 100)),
        ],
        &[turn(0)],
    );
    let summary: Vec<_> = rows
        .iter()
        .map(|row| (row["run_id"].clone(), row["outcome"].clone(), row["duration_ms"].clone()))
        .collect();
    assert_eq!(
        summary,
        vec![
            (json!("r1"), json!("completed"), json!(100)),
            (json!("r2"), json!("failed"), json!(20)),
        ]
    );
}

#[test]
fn a_nested_run_is_its_own_row_at_its_depth() {
    let child_start = json!({"type": "RUN_STARTED", "timestamp": T0 + 10});
    let child_end = json!({"type": "RUN_FINISHED", "timestamp": T0 + 70});
    let grandchild_start = json!({"type": "RUN_STARTED", "timestamp": T0 + 20});
    let grandchild_error = json!({"type": "RUN_ERROR", "timestamp": T0 + 25});
    let rows = rows_of(
        &[
            start(0, 0, "parent-0", Some(T0)),
            nested(1, 0, "child", "critic", child_start, 1),
            nested(2, 0, "grandchild", "checker", grandchild_start, 2),
            nested(3, 0, "grandchild", "checker", grandchild_error, 2),
            nested(4, 0, "child", "critic", child_end, 1),
            end(5, 0, "parent-0", "RUN_FINISHED", Some(T0 + 90)),
        ],
        &[turn(0)],
    );
    let summary: Vec<_> = rows
        .iter()
        .map(|row| {
            (
                row["subagent"].clone(),
                row["depth"].clone(),
                row["outcome"].clone(),
                row["duration_ms"].clone(),
            )
        })
        .collect();
    assert_eq!(
        summary,
        vec![
            (json!("Researcher"), json!(0), json!("completed"), json!(90)),
            (json!("critic"), json!(1), json!("completed"), json!(60)),
            (json!("checker"), json!(2), json!("failed"), json!(5)),
        ]
    );
}

#[test]
fn a_run_counts_under_its_label_else_its_name_and_not_at_all_without_either() {
    let named = envelope(0, 0, "r1", json!({"label": ""}), json!({"type": "RUN_STARTED"}));
    let anonymous =
        envelope(1, 0, "r2", json!({"label": null, "name": ""}), json!({"type": "RUN_STARTED"}));
    let rows = rows_of(&[named, anonymous], &[turn(0)]);
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0]["subagent"], json!("researcher"));
}

#[test]
fn a_start_without_a_run_id_and_an_end_without_a_start_add_nothing() {
    let unpaired = envelope(0, 0, "", json!({}), json!({"type": "RUN_STARTED"}));
    let orphan = end(1, 0, "r9", "RUN_FINISHED", Some(T0));
    assert!(rows_of(&[unpaired, orphan], &[turn(0)]).is_empty());
}

#[test]
fn a_repeated_start_or_end_does_not_make_a_second_run_or_change_the_outcome() {
    let rows = rows_of(
        &[
            start(0, 0, "r1", Some(T0)),
            start(1, 0, "r1", Some(T0 + 5)),
            end(2, 0, "r1", "RUN_ERROR", Some(T0 + 10)),
            end(3, 0, "r1", "RUN_FINISHED", Some(T0 + 20)),
        ],
        &[turn(0)],
    );
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0]["outcome"], json!("failed"));
    assert_eq!(rows[0]["duration_ms"], json!(10));
}

#[test]
fn a_run_in_a_turn_without_a_turn_fact_is_dropped_with_it() {
    assert!(rows_of(&[start(0, 3, "r1", Some(T0))], &[turn(0)]).is_empty());
}

#[test]
fn other_events_and_a_run_s_inner_events_add_nothing() {
    let text = envelope(1, 0, "r1", json!({}), json!({"type": "TEXT_MESSAGE_START"}));
    let display = row(
        2,
        0,
        "CUSTOM",
        json!({"type": "CUSTOM", "name": "ragbits.tool_display", "value": {"label": "x"}}),
    );
    let message = row(3, 0, "TEXT_MESSAGE_START", json!({"type": "TEXT_MESSAGE_START"}));
    let rows = rows_of(&[start(0, 0, "r1", Some(T0)), text, display, message], &[turn(0)]);
    assert_eq!(rows.len(), 1);
    assert_eq!(rows[0]["outcome"], json!("cancelled"));
}

#[test]
fn the_scan_returns_run_rows_and_counts_them_toward_the_row_limit() {
    struct Rows(BTreeMap<&'static str, Vec<RowRead>>);
    impl Reader for Rows {
        fn read_page(&self, table: &str, after: Option<&[Value]>, _limit: usize) -> Result<Page> {
            let rows = self.0.get(table).cloned().unwrap_or_default();
            if after.is_some() {
                return Ok(Page { rows: Vec::new(), next: None });
            }
            Ok(Page { rows, next: None })
        }
    }
    let conversation = RowRead {
        key: vec![json!("t"), json!("c")],
        value: json!({"sdk": "orchestrator", "created_at": "2026-11-07T10:00:00+00:00"}),
    };
    let turn_row = RowRead {
        key: vec![json!("t"), json!("c"), json!(0), json!(0)],
        value: json!({"status": "ok", "created_at": "2026-11-07T10:00:00+00:00"}),
    };
    let reader = Rows(BTreeMap::from([
        ("conversations", vec![conversation]),
        ("turns", vec![turn_row]),
        (
            "agui_events",
            vec![
                start(0, 0, "r1", Some(T0)),
                end(1, 0, "r1", "RUN_FINISHED", Some(T0 + 7)),
                start(2, 0, "r2", Some(T0)),
            ],
        ),
    ]));
    let result = scan(&reader, ScanOptions::default()).unwrap();
    let payload = facts_payload(&result, DEFAULT_LIMIT);
    let runs = payload["subagent_runs"].as_array().unwrap();
    assert_eq!(runs.len(), 2);
    assert_eq!(runs[0]["outcome"], json!("completed"));
    assert_eq!(runs[1]["outcome"], json!("cancelled"));
    // The per-turn fact still says only that the sub-agent worked in the turn: one row.
    assert_eq!(payload["subagents"].as_array().unwrap().len(), 1);
    // conversation + turn + subagent fact + two run facts.
    assert_eq!(payload["stats"]["returned_rows"], json!(5));
}
