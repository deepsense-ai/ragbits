# Shared analytics fixtures

`scan.json` was captured from the Python calculation at `69d839d2553b9b534a70465d56e02ae99eb71956`
before that implementation was removed. Inputs are storage rows with datetime values represented
as ISO 8601 strings; `malformed` deliberately remains a string on the Python storage side.

The cases cover multiple tenants sharing a conversation id, an excluded non-string agent,
a gravestone, an empty conversation, multiple source rows per turn, mixed models and statuses,
unharvested work, explicit and missing token totals, priced/undated/unknown calls, message markers,
subagent deduplication, annotation role precedence, missing annotation times, falsey versions,
sub-millisecond duration precision, pulse windows and whole-conversation retention limits.

`tests/test_analytics_shared.py` supplies the rows through a real redb snapshot;
`the_calculation_matches_the_frozen_python_reference` in `../src/tests.rs` supplies them through
the module's own `Reader` seam. Both force one-row pages and compare all facts, summaries, totals,
coverage and pulse outputs. The shared calculation retains its additional actor and tenant fields;
the tests remove only those deliberate payload differences before comparing the Python reference.

Treat expected values as the compatibility contract: when a calculation intentionally changes,
review the expected numbers and the relevant public interface together. Do not regenerate this
file from the shared implementation merely to make a failing assertion pass.

The `llm_calls` inputs carry `cost_usd` and `price_ref` as the store stamps them at write time
(ADR 0124) — the same figures the calculation used to derive from the seed at read time, so every
expected number is unchanged. The undated and unknown-model calls carry a null: unpriced when
written, unpriced when read.

The `spend` table (one row per turn and call purpose) was added to the calculation after the Python
reference was frozen. Its expected rows were reviewed by hand against the `llm_calls` inputs — none
carries a `purpose`, so every group is `answer` — and because spend rows count toward the retained-row
limit, `returned_rows` and the `limit: 10` case's retention moved with them: that case now keeps only
the first conversation, so the second one's turns also leave the pulse.

The `subagent_runs` table (one row per declared sub-agent run, ADR 0251) was added the same way. No
input row carries a `ragbits.subagent` envelope, so every case expects it empty and no other number
moved; its rules are tested beside the fold, in `../src/runs/tests.rs`.
