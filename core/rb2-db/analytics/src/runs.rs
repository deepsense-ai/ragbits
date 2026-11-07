//! Sub-agent run facts (ADR 0251): one row per declared sub-agent run, with how it ended and how
//! long it took. A grain of its own beside the subagent facts of ADR 0246, which stay one row per
//! distinct sub-agent per turn and carry no outcome.
use super::*;

/// The run ended with `RUN_FINISHED`.
pub(crate) const COMPLETED: &str = "completed";
/// The run ended with `RUN_ERROR`.
pub(crate) const FAILED: &str = "failed";
/// The turn's end found the run still running — the timeline fold's word for it (ADR 0244).
pub(crate) const CANCELLED: &str = "cancelled";

/// One declared sub-agent run in a turn.
pub(crate) struct SubagentRun {
    pub(crate) turn_index: i64,
    pub(crate) run_id: String,
    /// The label people see, else the declared name — the `subagents` table's spelling.
    pub(crate) label: String,
    /// 0 for a run the turn's own agent started; 1 for a run a sub-agent started; and so on.
    pub(crate) depth: i64,
    pub(crate) outcome: &'static str,
    /// The start event's own `timestamp`; `None` for a run recorded before core stamped one.
    pub(crate) started_at: Option<DateTime<FixedOffset>>,
    /// End minus start, from the lifecycle events' own timestamps; `None` when the run has no end
    /// or either event is undated.
    pub(crate) duration_ms: Option<i64>,
    /// The turn's time, as on every other per-turn table.
    pub(crate) at: DateTime<FixedOffset>,
}

impl SubagentRun {
    pub(crate) fn row(&self, tenant: &str, conversation_id: &str, agent: &str) -> Value {
        json!({"tenant_id": tenant, "conversation_id": conversation_id, "turn_index": self.turn_index,
            "agent": agent, "run_id": self.run_id, "subagent": self.label, "depth": self.depth,
            "outcome": self.outcome, "failed": i64::from(self.outcome == FAILED),
            "cancelled": i64::from(self.outcome == CANCELLED), "duration_ms": self.duration_ms,
            "started_at": iso_opt(self.started_at), "at": iso(self.at)})
    }
}

/// The run event a `ragbits.subagent` envelope carries, unwrapped through every nesting level: the
/// envelope that names the run, its event, and how many sub-agent runs it sits inside.
fn innermost(envelope: &Value) -> Option<(&Value, &Value, i64)> {
    let mut envelope = envelope;
    let mut depth = 0;
    loop {
        let event = envelope.get("event").filter(|event| event.is_object())?;
        if string(event, "type") == Some("CUSTOM") && string(event, "name") == Some(SUBAGENT_EVENT)
        {
            envelope = event.get("value")?;
            depth += 1;
            continue;
        }
        return Some((envelope, event, depth));
    }
}

/// An AG-UI event's own `timestamp`, epoch milliseconds.
fn stamp(event: &Value) -> Option<i64> {
    event.get("timestamp").and_then(Value::as_i64)
}

fn moment(millis: i64) -> Option<DateTime<FixedOffset>> {
    Utc.timestamp_millis_opt(millis).single().map(|at| at.fixed_offset())
}

struct Open {
    run: SubagentRun,
    started: Option<i64>,
    ended: bool,
}

/// Fold one conversation's event rows into run facts. A run is its `RUN_STARTED` envelope — the
/// same start, under the same label, that makes it a subagent fact — paired by `runId` with the
/// first `RUN_FINISHED` or `RUN_ERROR` of that run in the same turn. A start with no `runId` cannot
/// be paired and is not a run row; an end with no start adds nothing. Turns `turn_facts` dropped
/// (no datable row) drop their runs too, so the two tables cover the same turns.
pub(crate) fn subagent_runs(
    event_rows: &[RowRead],
    turns: &[TurnFact],
    stopped: &mut dyn FnMut() -> Result<bool>,
) -> Result<Vec<SubagentRun>> {
    let at: BTreeMap<i64, DateTime<FixedOffset>> =
        turns.iter().map(|turn| (turn.turn_index, turn.created_at)).collect();
    let mut by_turn: BTreeMap<i64, Vec<Open>> = BTreeMap::new();
    for row in event_rows {
        if stopped()? {
            return Ok(Vec::new());
        }
        let value = &row.value;
        let Some(turn_index) = opt_int(value, "turn_index") else { continue };
        let Some(&turn_at) = at.get(&turn_index) else { continue };
        if string(value, "event_type") != Some("CUSTOM") {
            continue;
        }
        let Some(event) = value.get("event").filter(|event| event.is_object()) else { continue };
        if string(event, "name") != Some(SUBAGENT_EVENT) {
            continue;
        }
        let Some((envelope, inner, depth)) = event.get("value").and_then(innermost) else {
            continue;
        };
        let Some(run_id) = string(envelope, "runId").filter(|id| !id.is_empty()) else { continue };
        let runs = by_turn.entry(turn_index).or_default();
        match string(inner, "type") {
            Some("RUN_STARTED") => {
                let label = string(envelope, "label")
                    .filter(|label| !label.is_empty())
                    .or_else(|| string(envelope, "name").filter(|name| !name.is_empty()));
                let Some(label) = label else { continue };
                if runs.iter().any(|open| open.run.run_id == run_id) {
                    continue;
                }
                let started = stamp(inner);
                runs.push(Open {
                    run: SubagentRun {
                        turn_index,
                        run_id: run_id.to_string(),
                        label: label.to_string(),
                        depth,
                        outcome: CANCELLED,
                        started_at: started.and_then(moment),
                        duration_ms: None,
                        at: turn_at,
                    },
                    started,
                    ended: false,
                });
            }
            Some(kind @ ("RUN_FINISHED" | "RUN_ERROR")) => {
                let Some(open) =
                    runs.iter_mut().find(|open| open.run.run_id == run_id && !open.ended)
                else {
                    continue;
                };
                open.ended = true;
                open.run.outcome = if kind == "RUN_FINISHED" { COMPLETED } else { FAILED };
                open.run.duration_ms = match (open.started, stamp(inner)) {
                    (Some(start), Some(end)) if end >= start => Some(end - start),
                    _ => None,
                };
            }
            _ => {}
        }
    }
    Ok(by_turn.into_values().flatten().map(|open| open.run).collect())
}

#[cfg(test)]
mod tests;
