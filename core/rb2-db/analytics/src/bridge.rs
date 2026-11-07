//! Value conversion for the wheel. Calculation rules stay in the same functions as the scanner.
use super::*;

fn rows(data: &Value, key: &str) -> Result<Vec<RowRead>> {
    Ok(serde_json::from_value(data[key].clone())?)
}
fn prices(data: &Value) -> Result<Vec<ModelPrice>> {
    Ok(serde_json::from_value(data["prices"].clone())?)
}
fn moment(data: &Value, field: &str) -> Result<DateTime<FixedOffset>> {
    datetime(data, field).ok_or_else(|| anyhow!("invalid {field}"))
}

pub fn calculate(operation: &str, data: Value) -> Result<Value> {
    Ok(match operation {
        "seed_prices" => serde_json::to_value(seed_prices())?,
        "resolve_price" => {
            let prices = prices(&data)?;
            let resolved = resolve_price(
                &prices,
                string(&data, "provider"),
                string(&data, "model"),
                moment(&data, "at")?,
            );
            json!(resolved.and_then(|price| prices
                .iter()
                .position(|candidate| std::ptr::eq(price, candidate))))
        }
        "call_cost" => {
            let price: Option<ModelPrice> = serde_json::from_value(data["price"].clone())?;
            json!(call_cost_usd(price.as_ref(), &data["row"]))
        }
        // One registry crossing for a whole batch: the seed is thousands of rows, a row at a time
        // would ship it thousands of times.
        "price_calls" => {
            let prices = prices(&data)?;
            let book = PriceBook::new(&prices);
            let rows = data["rows"].as_array().ok_or_else(|| anyhow!("rows must be a list"))?;
            json!(rows
                .iter()
                .map(|row| {
                    let (cost_usd, price_ref) = book.price_call(row);
                    json!({"cost_usd": cost_usd, "price_ref": price_ref})
                })
                .collect::<Vec<_>>())
        }
        "total_tokens" => json!(total_tokens(&data)),
        "labels" => json!(labels_with_roles(&data)),
        "turns" => {
            let event_rows = rows(&data, "event_rows")?;
            let (turns, subagents, spend) = turn_facts(
                &rows(&data, "turn_rows")?,
                &rows(&data, "call_rows")?,
                &event_rows,
                &mut || Ok(false),
            )?;
            let runs = subagent_runs(&event_rows, &turns, &mut || Ok(false))?;
            let tenant = string(&data, "tenant_id").unwrap_or("");
            let conversation = string(&data, "conversation_id").unwrap_or("");
            let agent = string(&data, "agent").unwrap_or("");
            json!({"turns": turns.iter().map(|turn| turn.row(tenant, conversation, agent)).collect::<Vec<_>>(),
                "subagents": subagents.iter().map(|sub| sub.row(tenant, conversation, agent)).collect::<Vec<_>>(),
                "subagent_runs": runs.iter().map(|run| run.row(tenant, conversation, agent)).collect::<Vec<_>>(),
                "spend": spend.iter().map(|group| group.row(tenant, conversation, agent)).collect::<Vec<_>>()})
        }
        "conversation" => {
            // Public fact dates share the scanner's policy: a missing offset means UTC.
            let mut turn_rows: Vec<Value> = serde_json::from_value(data["turns"].clone())?;
            for turn in &mut turn_rows {
                turn["created_at"] = json!(moment(turn, "created_at")?);
            }
            let turns: Vec<TurnFact> = serde_json::from_value(json!(turn_rows))?;
            let (mut row, labels) = conversation_row(
                string(&data, "tenant_id").unwrap_or(""),
                string(&data, "conversation_id").unwrap_or(""),
                &data["conversation"],
                moment(&data["conversation"], "created_at")?,
                &turns,
            );
            row["main_labels"] = json!(labels);
            row
        }
        "annotations" => {
            let raw_times: BTreeMap<i64, Value> = serde_json::from_value(data["times"].clone())?;
            let times = raw_times
                .into_iter()
                .map(|(index, at)| Ok((index, moment(&json!({"at": at}), "at")?)))
                .collect::<Result<BTreeMap<_, _>>>()?;
            let conversation = &data["conversation"];
            if annotations_of(conversation).is_empty() {
                return Ok(json!([]));
            }
            let created_at = moment(conversation, "created_at")?;
            json!(annotation_facts(conversation, &times, created_at)
                .iter()
                .map(|fact| fact.row(
                    string(&data, "tenant_id").unwrap_or(""),
                    string(&data, "conversation_id").unwrap_or(""),
                    conversation,
                    created_at,
                    int(&data, "conv_turns") as usize
                ))
                .collect::<Vec<_>>())
        }
        "pulse" => {
            let mut result = ScanResult::empty();
            result.totals = data["totals"].clone();
            result.truncated = data["stats"]["truncated"].as_bool().unwrap_or(false);
            result.summary_complete = data["stats"]["summary_complete"].as_bool().unwrap_or(true);
            for turn in data["turns"].as_array().ok_or_else(|| anyhow!("turns must be an array"))? {
                result.turn_points.push(TurnPoint {
                    agent: string(turn, "agent").unwrap_or("").into(),
                    tenant_id: string(turn, "tenant_id").unwrap_or("").into(),
                    conversation_id: string(turn, "conversation_id").unwrap_or("").into(),
                    status: string(turn, "status").map(str::to_owned),
                    at: moment(turn, "created_at")?,
                    total_tokens: int(turn, "total_tokens"),
                    failed: int(turn, "failed"),
                });
            }
            let mut out = pulse_payload(&result, moment(&data, "now")?);
            for row in out["recent"].as_array_mut().unwrap() {
                row.as_object_mut().unwrap().remove("tenant_id");
            }
            out
        }
        // The Access tab's per-user usage over host records: conversation rows for ownership and
        // turn fact rows for attribution (ADR 0127 §2; T12).
        "users" => {
            let mut result = ScanResult::empty();
            result.truncated = data["stats"]["truncated"].as_bool().unwrap_or(false);
            result.summary_complete = data["stats"]["summary_complete"].as_bool().unwrap_or(true);
            for conversation in data["conversations"]
                .as_array()
                .ok_or_else(|| anyhow!("conversations must be an array"))?
            {
                result.conversations.push((conversation.clone(), BTreeMap::new()));
            }
            for turn in data["turns"].as_array().ok_or_else(|| anyhow!("turns must be an array"))? {
                // A turn without a readable timestamp cannot be windowed; `users_payload` skips
                // it, so it is passed through rather than refused here.
                result.turns.push(turn.clone());
            }
            users_payload(&result, moment(&data, "now")?)
        }
        "project_add" | "project_finish" => {
            let mut totals = ProjectTotals::default();
            let state = &data["state"];
            for field in SUMMED {
                totals.sums.insert(field, int(state, field));
            }
            totals.billed_calls = int(state, "billed_calls");
            totals.priced_calls = int(state, "priced_calls");
            totals.cost_total = state["cost_total"].as_f64().unwrap_or(0.0);
            totals.max_latency_ms = opt_int(state, "max_latency_ms");
            if operation == "project_add" {
                totals.add(&data["fact"]);
                let mut out = totals.as_json(true);
                out["cost_total"] = json!(totals.cost_total);
                out
            } else {
                totals.as_json(data["complete"].as_bool().unwrap_or(true))
            }
        }
        "summary_add" | "summary_finish" => {
            let state = &data["state"];
            let mut summary = Summary {
                facts: int(state, "facts"),
                current_facts: int(state, "current_facts"),
                dimensions: serde_json::from_value(state["dimensions"].clone())?,
                labels: serde_json::from_value(state["labels"].clone())?,
                inexact_time_facts: int(state, "inexact_time_facts"),
                first_at: datetime(state, "first_at"),
                last_at: datetime(state, "last_at"),
            };
            let mut conversations: BTreeSet<(String, String)> =
                serde_json::from_value(state["conversations"].clone())?;
            if operation == "summary_add" {
                let fact = &data["fact"];
                let role = match string(fact, "role") {
                    Some("main") => "main",
                    Some("additional") => "additional",
                    _ => "seen_only",
                };
                summary.add(&AnnotationFact {
                    dimension: string(fact, "dimension").unwrap_or("").into(),
                    label: string(fact, "label").unwrap_or("").into(),
                    role,
                    version: String::new(),
                    turn_index: 0,
                    at: moment(fact, "at")?,
                    time_exact: int(fact, "time_exact") != 0,
                    dim_label_count: 0,
                    dim_seen_count: 0,
                });
                if state["track_conversations"].as_bool().unwrap_or(true) {
                    conversations.insert((
                        string(fact, "tenant_id").unwrap_or("").into(),
                        string(fact, "conversation_id").unwrap_or("").into(),
                    ));
                }
                json!({"facts": summary.facts, "current_facts": summary.current_facts, "dimensions": summary.dimensions,
                    "labels": summary.labels, "conversations": conversations, "inexact_time_facts": summary.inexact_time_facts,
                    "first_at": iso_opt(summary.first_at), "last_at": iso_opt(summary.last_at)})
            } else {
                summary.as_json(
                    opt_int(&data, "total_conversations"),
                    opt_int(&data, "annotated_conversations").unwrap_or(conversations.len() as i64),
                    data["complete"].as_bool().unwrap_or(true),
                )
            }
        }
        _ => return Err(anyhow!("unknown analytics operation: {operation}")),
    })
}
