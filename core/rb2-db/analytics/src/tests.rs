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
    let result = scan(&reader, ScanOptions::default()).unwrap();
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
    let result =
        scan(&Unreadable, ScanOptions { deadline: Some(Duration::ZERO), ..Default::default() })
            .unwrap();
    assert_eq!(result.stats["stop_reason"], json!("deadline"));
    assert_eq!(result.stats["total_conversations"], Value::Null);
    assert!(result.truncated);
}

/// The demo models keep the rates and the 2026-01-01 version the frozen fixture was priced at, so
/// a re-snapshot of the seed cannot move a number the fixture pins.
#[test]
fn seed_prices_keep_the_demo_models_and_their_cache_fallback() {
    let prices = seed_prices();
    let demo = [
        ("openai", "gpt-4o-mini", 0.975),
        ("openai", "gpt-4o-mini-2024-07-18", 0.975),
        ("anthropic", "claude-haiku-4-5", 7.35),
        ("anthropic", "claude-haiku-4-5-20251001", 7.35),
    ];
    for (provider, model, expected) in demo {
        let call = json!({"provider": provider, "model": model, "created_at": "2026-01-01T00:00:00+00:00",
            "input_tokens": 1_000_000, "output_tokens": 1_000_000, "cached_tokens": 1_000_000, "cache_write_tokens": 1_000_000});
        let book = PriceBook::new(&prices);
        assert!((book.price_call(&call).0.unwrap() - expected).abs() < 1e-12, "{provider}/{model}");
        let mut early = call.clone();
        early["created_at"] = json!("2025-12-31T23:59:59+00:00");
        assert_eq!(book.price_call(&early), (None, None));
        early["created_at"] = json!("2026-08-01T12:00:00");
        assert_eq!(book.price_call(&early), (None, None));
    }
    assert!(prices.len() > 1000);
}

/// The stamp-time rule (ADR 0124): a registry row is the operator's word and wins; a call the
/// registry cannot price answers what the framework itself reported; a call with neither is
/// unpriced — and the ref says which it was.
#[test]
fn price_call_names_what_priced_the_call() {
    let prices = seed_prices();
    let book = PriceBook::new(&prices);
    let call = json!({"sdk": "ragbits", "provider": "openai", "model": "gpt-4o-mini", "created_at": "2026-08-01T12:00:00+00:00",
        "input_tokens": 1_000_000, "output_tokens": 0, "reported_cost_usd": 0.5});
    assert_eq!(
        book.price_call(&call),
        (Some(0.15), Some("registry:openai/gpt-4o-mini@2026-01-01T00:00:00+00:00".into()))
    );
    let mut unlisted = call.clone();
    unlisted["model"] = json!("gpt-4o-2099");
    assert_eq!(book.price_call(&unlisted), (Some(0.5), Some("reported:ragbits".into())));
    let mut undated = unlisted.clone();
    undated["created_at"] = Value::Null;
    assert_eq!(book.price_call(&undated), (Some(0.5), Some("reported:ragbits".into())));
    let mut bare = unlisted.clone();
    bare["reported_cost_usd"] = Value::Null;
    assert_eq!(book.price_call(&bare), (None, None));
}

/// Readers sum what was stamped, never re-price: a stored figure is the spend, a stored null is
/// an unpriced call however well the registry could price it today, and a row from before the
/// stamp — no key at all — is unpriced too, until `ragbits history reprice` visits it.
#[test]
fn readers_sum_the_stamped_cost_and_never_price_a_row_themselves() {
    let dated = |cost: Value| {
        json!({"provider": "openai", "model": "gpt-4o-mini", "created_at": "2026-08-01T12:00:00+00:00",
            "input_tokens": 1_000_000, "output_tokens": 0, "cost_usd": cost})
    };
    assert_eq!(stored_cost_usd(&dated(json!(0.5))), Some(0.5));
    assert_eq!(stored_cost_usd(&dated(Value::Null)), None);
    let mut legacy = dated(Value::Null);
    legacy.as_object_mut().unwrap().remove("cost_usd");
    assert_eq!(stored_cost_usd(&legacy), None);
}

/// A LiteLLM-style id names its provider in the model (`openai/gpt-4o-mini`); the seed keys the
/// bare name. The prefix resolves the row whether or not the call also carries the provider — a
/// bare name with no provider at all stays unpriced rather than guessed.
#[test]
fn a_provider_prefixed_model_prices_as_its_bare_name() {
    let prices = seed_prices();
    let at = Utc.with_ymd_and_hms(2026, 8, 1, 12, 0, 0).unwrap().fixed_offset();
    let bare = resolve_price(&prices, Some("openai"), Some("gpt-4o-mini"), at).unwrap();
    for (provider, model) in [(Some("openai"), "openai/gpt-4o-mini"), (None, "openai/gpt-4o-mini")]
    {
        let hit = resolve_price(&prices, provider, Some(model), at).unwrap();
        assert!(std::ptr::eq(hit, bare), "{provider:?}/{model}");
    }
    assert!(resolve_price(&prices, None, Some("gpt-4o-mini"), at).is_none());
    assert!(resolve_price(&prices, Some("anthropic"), Some("openai/gpt-4o-mini"), at).is_none());
    // A provider family (`bedrock_converse`, `vertex_ai-anthropic_models`) is seeded under the
    // routing prefix a caller actually writes.
    assert!(resolve_price(
        &prices,
        Some("bedrock"),
        Some("anthropic.claude-haiku-4-5-20251001-v1:0"),
        at
    )
    .is_some());
    assert!(resolve_price(&prices, Some("vertex_ai"), Some("vertex_ai/claude-sonnet-4-5"), at)
        .is_some());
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
