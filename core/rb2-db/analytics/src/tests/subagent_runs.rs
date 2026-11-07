//! A declared sub-agent's run is sub-agent activity (ADR 0246): `subagent_run_label` and the
//! `ragbits.subagent` arm of `turn_facts`. Its own module, so the turn-facts tests beside it can
//! grow without the two colliding.

use crate::*;
use serde_json::json;

/// One `ragbits.subagent` envelope carrying `event`, as the Python projection hands it over.
fn envelope(event: Value, start: Value) -> Value {
    let mut value = json!({"runId": "run-1", "name": "researcher", "event": event});
    if let (Some(value), Some(start)) = (value.as_object_mut(), start.as_object()) {
        value.extend(start.clone());
    }
    value
}

fn run_started(name: &str, label: Option<&str>) -> Value {
    envelope(json!({"type": "RUN_STARTED"}), json!({"name": name, "label": label}))
}

/// `inner` (an envelope's value) as it rides inside an outer run's stream.
fn nested(inner: Value) -> Value {
    envelope(json!({"type": "CUSTOM", "name": "ragbits.subagent", "value": inner}), json!({}))
}

fn event_row(turn_index: i64, event_type: &str, event: Value) -> RowRead {
    RowRead {
        key: vec![json!("t"), json!("c"), json!(0)],
        value: json!({
            "turn_index": turn_index,
            "event_type": event_type,
            "event": event,
            "created_at": "2026-08-01T12:00:00+00:00",
        }),
    }
}

fn custom(turn_index: i64, value: Value) -> RowRead {
    event_row(turn_index, "CUSTOM", json!({"name": "ragbits.subagent", "value": value}))
}

fn turn_row(turn_index: i64) -> RowRead {
    RowRead {
        key: vec![json!("t"), json!("c"), json!(turn_index), json!(0)],
        value: json!({"created_at": "2026-08-01T12:00:00+00:00"}),
    }
}

/// The subagent facts of turns 0 and 1, as `(turn_index, label)`.
fn subagents_of(events: Vec<RowRead>) -> Vec<(i64, String)> {
    let (_facts, subagents, _spend) =
        turn_facts(&[turn_row(0), turn_row(1)], &[], &events, &mut || Ok(false)).unwrap();
    subagents.into_iter().map(|s| (s.turn_index, s.label)).collect()
}

#[test]
fn a_run_start_is_labelled_by_its_label_else_its_name() {
    assert_eq!(
        subagent_run_label(&run_started("researcher", Some("Researcher"))),
        Some("Researcher")
    );
    assert_eq!(subagent_run_label(&run_started("researcher", None)), Some("researcher"));
    assert_eq!(subagent_run_label(&run_started("researcher", Some(""))), Some("researcher"));
    assert_eq!(subagent_run_label(&run_started("", None)), None);
}

#[test]
fn only_a_start_names_a_run() {
    for kind in ["TEXT_MESSAGE_CONTENT", "TOOL_CALL_START", "RUN_FINISHED", "RUN_ERROR"] {
        let other = envelope(json!({"type": kind}), json!({"label": "Researcher"}));
        assert_eq!(subagent_run_label(&other), None, "{kind}");
    }
    let foreign =
        envelope(json!({"type": "CUSTOM", "name": "probe.other", "value": {}}), json!({}));
    assert_eq!(subagent_run_label(&foreign), None);
}

#[test]
fn a_nested_start_is_followed_down_at_any_depth() {
    let child = nested(run_started("fact_checker", Some("Fact checker")));
    assert_eq!(subagent_run_label(&child), Some("Fact checker"));
    let grandchild = nested(nested(run_started("quoter", None)));
    assert_eq!(subagent_run_label(&grandchild), Some("quoter"));
    let nested_text = nested(envelope(json!({"type": "TEXT_MESSAGE_CONTENT"}), json!({})));
    assert_eq!(subagent_run_label(&nested_text), None);
}

#[test]
fn a_malformed_envelope_names_nothing() {
    for malformed in [
        json!(null),
        json!("text"),
        json!({}),
        json!({"event": "RUN_STARTED", "name": "researcher"}),
        json!({"event": {"name": "researcher"}}),
        json!({"event": {"type": "CUSTOM", "name": "ragbits.subagent"}}),
        json!({"event": {"type": "CUSTOM", "name": "ragbits.subagent", "value": "nope"}}),
    ] {
        assert_eq!(subagent_run_label(&malformed), None, "{malformed}");
    }
}

#[test]
fn each_run_counts_once_per_turn_and_runs_of_one_label_are_one_row() {
    let events = vec![
        custom(0, run_started("researcher", Some("Researcher"))),
        custom(0, envelope(json!({"type": "TEXT_MESSAGE_CONTENT", "delta": "hi"}), json!({}))),
        custom(0, envelope(json!({"type": "RUN_ERROR", "message": "down"}), json!({}))),
        custom(0, run_started("researcher", Some("Researcher"))),
        custom(1, run_started("writer", None)),
    ];

    assert_eq!(
        subagents_of(events),
        vec![(0, "Researcher".to_string()), (1, "writer".to_string())]
    );
}

#[test]
fn a_nested_run_is_a_use_of_its_own() {
    let events = vec![
        custom(0, run_started("researcher", Some("Researcher"))),
        custom(0, nested(run_started("fact_checker", Some("Fact checker")))),
    ];

    assert_eq!(
        subagents_of(events),
        vec![(0, "Fact checker".to_string()), (0, "Researcher".to_string())]
    );
}

#[test]
fn a_run_a_card_row_and_a_nested_tool_display_of_one_label_are_one_row() {
    let card =
        json!({"activityType": "SUBAGENTS", "content": {"subagents": [{"label": "Researcher"}]}});
    let display = json!({
        "name": "ragbits.tool_display",
        "value": {"label": "Researcher", "parentToolCallId": "call-1"},
    });
    let events = vec![
        custom(0, run_started("researcher", Some("Researcher"))),
        event_row(0, "ACTIVITY_SNAPSHOT", card),
        event_row(0, "CUSTOM", display),
    ];

    assert_eq!(subagents_of(events), vec![(0, "Researcher".to_string())]);
}

#[test]
fn envelopes_that_start_no_run_count_nothing() {
    let events = vec![
        custom(0, envelope(json!({"type": "RUN_FINISHED"}), json!({"label": "Researcher"}))),
        custom(0, json!({"event": {"type": "RUN_STARTED"}})),
        custom(0, json!("malformed")),
    ];

    assert_eq!(subagents_of(events), Vec::<(i64, String)>::new());
}
