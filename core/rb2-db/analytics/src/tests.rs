use super::*;

fn scan_of(conversations: Vec<Value>, turns: Vec<Value>) -> ScanResult {
    ScanResult {
        conversations: conversations.into_iter().map(|c| (c, BTreeMap::new())).collect(),
        turns,
        turn_points: Vec::new(),
        annotations: Vec::new(),
        subagents: Vec::new(),
        dimensions: Vec::new(),
        agents: Vec::new(),
        summary: json!({}),
        totals: json!({}),
        stats: json!({}),
        truncated: false,
        summary_complete: true,
    }
}

fn turn(actor: Option<&str>, at: &str, tokens: i64, cost: Option<f64>) -> Value {
    json!({
        "tenant_id": "t", "conversation_id": "c1", "agent": "billing",
        "actor_user_id": actor, "created_at": at,
        "total_tokens": tokens, "priced_calls": if cost.is_some() {1} else {0},
        "unpriced_calls": if cost.is_some() {0} else {1}, "cost_usd": cost,
    })
}

fn now() -> DateTime<FixedOffset> {
    Utc.with_ymd_and_hms(2026, 8, 20, 12, 0, 0).unwrap().fixed_offset()
}

fn user<'a>(payload: &'a Value, id: &str) -> &'a Value {
    payload["users"]
        .as_array()
        .unwrap()
        .iter()
        .find(|row| row["user_id"] == json!(id))
        .unwrap_or_else(|| panic!("no row for {id} in {payload}"))
}

/// The rule the whole fold exists for: a shared conversation's turns belong to whoever wrote
/// them, not to the owner. Folding by the conversation's `user_id` would bill Ada for Grace's
/// tokens, which is the difference between a usage report and an invoice for someone else.
#[test]
fn spend_follows_the_writer_not_the_conversations_owner() {
    let result = scan_of(
        vec![json!({"user_id": "ada"})],
        vec![
            turn(Some("ada"), "2026-08-19T10:00:00+00:00", 100, Some(0.10)),
            turn(Some("grace"), "2026-08-19T11:00:00+00:00", 400, Some(0.40)),
        ],
    );
    let payload = users_payload(&result, now());

    assert_eq!(user(&payload, "ada")["total_tokens"], json!(100));
    assert_eq!(user(&payload, "grace")["total_tokens"], json!(400));
    // Ownership is still reported — as its own measure, answering its own question.
    assert_eq!(user(&payload, "ada")["conversations_owned"], json!(1));
    assert_eq!(user(&payload, "grace")["conversations_owned"], json!(0));
    assert_eq!(user(&payload, "grace")["conversations_written"], json!(1));
}

/// Turns no person drove are neither dropped nor attributed to somebody. A `user_id: null` row
/// inside `users` would render as a ghost user the console cannot manage or explain.
#[test]
fn turns_no_person_drove_are_summed_apart_from_every_user() {
    let result = scan_of(
        vec![],
        vec![
            turn(Some("ada"), "2026-08-19T10:00:00+00:00", 100, Some(0.10)),
            turn(None, "2026-08-19T10:05:00+00:00", 70, Some(0.07)),
        ],
    );
    let payload = users_payload(&result, now());

    assert_eq!(payload["users"].as_array().unwrap().len(), 1);
    assert_eq!(payload["unattributed"]["turns"], json!(1));
    assert_eq!(payload["unattributed"]["total_tokens"], json!(70));
    assert_eq!(payload["unattributed"]["user_id"], Value::Null);
}

/// Unknown is not zero: a user whose calls were all unpriceable has spent an amount this project
/// cannot state, and `$0.00` would claim it knows they spent nothing.
#[test]
fn unpriceable_spend_reports_unknown_rather_than_zero() {
    let result = scan_of(vec![], vec![turn(Some("ada"), "2026-08-19T10:00:00+00:00", 100, None)]);
    let payload = users_payload(&result, now());

    assert_eq!(user(&payload, "ada")["cost_usd"], Value::Null);
    assert_eq!(user(&payload, "ada")["unpriced_calls"], json!(1));
}

/// Lifetime measures count every turn; only the series is windowed. A turn older than the window
/// is left out of the buckets rather than clamped into the first one, which would draw a spike
/// that never happened.
#[test]
fn an_old_turn_counts_for_the_lifetime_total_but_not_the_series() {
    let result = scan_of(
        vec![],
        vec![
            turn(Some("ada"), "2026-01-01T10:00:00+00:00", 500, Some(0.50)),
            turn(Some("ada"), "2026-08-19T10:00:00+00:00", 100, Some(0.10)),
        ],
    );
    let payload = users_payload(&result, now());
    let ada = user(&payload, "ada");

    assert_eq!(ada["turns"], json!(2));
    assert_eq!(ada["total_tokens"], json!(600));
    assert_eq!(ada["window_turns"], json!(1));
    assert_eq!(ada["window_total_tokens"], json!(100));
    let series: i64 =
        ada["buckets"].as_array().unwrap().iter().map(|b| b["turns"].as_i64().unwrap()).sum();
    assert_eq!(series, 1, "only the in-window turn belongs to the series");
    assert_eq!(ada["buckets"].as_array().unwrap().len(), USER_WINDOW_DAYS as usize);
    // The activity bounds are lifetime, so they still see the old turn.
    assert_eq!(ada["first_activity_at"], json!("2026-01-01T10:00:00+00:00"));
}

/// A truncated scan is a sample; saying so is what stops the tab presenting it as the population.
#[test]
fn a_truncated_scan_marks_the_answer_inexact() {
    let mut result = scan_of(vec![], vec![turn(Some("ada"), "2026-08-19T10:00:00+00:00", 1, None)]);
    assert_eq!(users_payload(&result, now())["exact"], json!(true));
    result.truncated = true;
    assert_eq!(users_payload(&result, now())["exact"], json!(false));
}

/// Cancellation is checked during calculation after the reader has already returned its pages.
#[test]
fn cancellation_discards_the_conversation_being_calculated() {
    use std::cell::Cell;
    struct FixtureReader {
        exhausted: Cell<bool>,
        checks: Cell<usize>,
        pages: Cell<usize>,
    }
    impl Reader for FixtureReader {
        fn read_page(&self, table: &str, _after: Option<&[Value]>, _limit: usize) -> Result<Page> {
            self.pages.set(self.pages.get() + 1);
            let row = |key, value| RowRead { key, value };
            let rows = match table {
                "conversations" => vec![row(
                    vec![json!("t"), json!("c")],
                    json!({"sdk": "a", "created_at": "2026-08-01T12:00:00+00:00"}),
                )],
                "turns" => (0..100)
                    .map(|index| {
                        row(
                            vec![json!("t"), json!("c"), json!(index), json!(0)],
                            json!({"created_at": "2026-08-01T12:00:00+00:00", "input_tokens": 1}),
                        )
                    })
                    .collect(),
                "agui_events" => {
                    self.exhausted.set(true);
                    vec![]
                }
                _ => vec![],
            };
            Ok(Page { rows, next: None })
        }
        fn cancelled(&self) -> Result<bool> {
            if self.exhausted.get() {
                self.checks.set(self.checks.get() + 1);
            }
            Ok(self.checks.get() > 10)
        }
    }
    let reader =
        FixtureReader { exhausted: Cell::new(false), checks: Cell::new(0), pages: Cell::new(0) };
    let result = scan(&reader, &seed_prices(), ScanOptions::default()).unwrap();
    assert_eq!(reader.pages.get(), 4);
    assert_eq!(result.stats["stop_reason"], json!("cancelled"));
    assert_eq!(result.stats["scanned_conversations"], json!(0));
    assert!(result.conversations.is_empty());
    assert_eq!(result.totals["conversations"], json!(0));
    assert_eq!(result.totals["complete"], json!(false));
}

#[test]
fn expired_deadline_never_calls_storage() {
    struct Unreadable;
    impl Reader for Unreadable {
        fn read_page(&self, _: &str, _: Option<&[Value]>, _: usize) -> Result<Page> {
            panic!("deadline must precede any read")
        }
    }
    let result = scan(
        &Unreadable,
        &seed_prices(),
        ScanOptions { deadline: Some(Duration::ZERO), ..Default::default() },
    )
    .unwrap();
    assert_eq!(result.stats["stop_reason"], json!("deadline"));
    assert_eq!(result.stats["total_conversations"], Value::Null);
    assert!(result.truncated);
}

#[test]
fn seed_prices_cover_aliases_snapshots_and_cache_fallback() {
    let prices = seed_prices();
    for price in &prices {
        let at = iso(price.effective_from);
        let call = json!({"provider": price.provider, "model": price.model, "created_at": at,
            "input_tokens": 1_000_000, "output_tokens": 1_000_000, "cached_tokens": 1_000_000, "cache_write_tokens": 1_000_000});
        let expected = if price.provider == "openai" { 0.975 } else { 7.35 };
        assert!((call_row_cost_usd(&prices, &call).unwrap() - expected).abs() < 1e-12);
        let mut early = call.clone();
        early["created_at"] = json!("2025-12-31T23:59:59+00:00");
        assert_eq!(call_row_cost_usd(&prices, &early), None);
        early["created_at"] = json!("2026-08-01T12:00:00");
        assert_eq!(call_row_cost_usd(&prices, &early), None);
    }
}

#[test]
fn falsey_annotation_versions_keep_the_python_reference_semantics() {
    for version in [Value::Null, json!(false), json!(0), json!(""), json!([]), json!({})] {
        let rows = calculate(
            "annotations",
            json!({
                "tenant_id": "t", "conversation_id": "c", "conv_turns": 0, "times": {},
                "conversation": {"created_at": "2026-08-01T12:00:00+00:00", "metadata": {
                    "annotations": {"topic": {"main": "billing", "version": version}}
                }}
            }),
        )
        .unwrap();
        assert_eq!(rows[0]["version"], json!(""));
    }
}

#[test]
fn bridge_annotation_dates_accept_naive_utc_and_preserve_aware_offsets() {
    for suffix in ["", "+02:00"] {
        let at = format!("2026-08-01T12:00:02.123456{suffix}");
        let expected = if suffix.is_empty() { format!("{at}+00:00") } else { at.clone() };
        let result = bridge::calculate(
            "annotations",
            json!({
                "tenant_id": "t", "conversation_id": "c", "conv_turns": 1,
                "conversation": {"created_at": "2026-08-01T12:00:00", "metadata": {
                    "annotations": {"topic": {"main": "billing", "seen": ["billing", null, "old"]}}
                }},
                "times": {"0": at}
            }),
        )
        .unwrap();
        assert_eq!(result[0]["at"], json!(expected));
        assert_eq!(result[0]["conv_created_at"], json!("2026-08-01T12:00:00+00:00"));
        assert_eq!(result[0]["time_exact"], json!(1));
        assert_eq!(result[1]["time_exact"], json!(0));
        assert_eq!(result[0]["dim_seen_count"], json!(3));
    }
}
