# Retention and erasure

Two different ways data leaves the system, with two different owners: **retention** is the operator aging content out by policy; **erasure** is the user deleting one conversation now. They are deliberately not the same mechanism.

## Retention: the framework ships the mechanism, the operator owns the policy

Nothing in the history store expires by default. Retention is an opt-in sweep: the operator sets a TTL per **data class**, measured from the conversation's last activity, and runs `python -m rb2.history purge` with `--replay-ttl-days` and/or `--memory-idle-days` (plus `--tenant` to limit scope and `--dry-run` to see what would go before anything does). Scheduling is deliberately left to the operator — cron, a Kubernetes CronJob, whatever the deployment already uses. The framework never deletes on its own.

The two purgeable classes age independently:

| Data class | What it is | Effect of purging |
| --- | --- | --- |
| **Replay** | The event log the user saw (`agui_events`, plus the transcript rows, the blob download links, the derived title, and free-text feedback comments) | The conversation disappears from replay in the history sidebar; nothing else changes |
| **Memory** | What the agent needs to continue (the conversation's `memory_journal` rows, the mirrored provider session transcript, and the session pointer) | The conversation becomes non-resumable but stays viewable |

Two things **never** expire under retention: usage accounting (`turns` / `llm_calls` — billing and audit data) and feedback **ratings** (a closed two-value enum, no user text, so thumbs-down rates stay measurable over conversations whose content has aged out). The conversation registry row also always stays, so aggregate stats keep working.

Each conversation is purged in one transaction under the same row lock the write path takes, and candidacy is re-checked under that lock — a conversation revived by a concurrent turn is skipped, never purged mid-flight.

## Erasure: the user's "delete this chat"

Erasure is the deliberate, user-initiated counterpart — per conversation, immediate, no TTL involved (see [Rename and delete conversations](rename-and-delete.md) for the endpoint). Everything retention spares goes too: both histories (replay **and** memory), the annotations, the referenced attachment blobs (unless another conversation still references the same content-addressed bytes), feedback ratings, any share grants and share links (a share is access control, not content — a TTL purge never touches it, only erasure revokes it), and every identifying field of the registry row. Billing rows follow consumer policy: tombstoned by default under a random anonymous key and scrubbed to pure billing (tokens, model, provider, timestamps), or deleted outright.

What remains is a **gravestone** — the registry row with `status='deleted'` and all identifying columns nulled. It exists so a run that was already streaming when the delete landed cannot resurrect the conversation by persisting late: the write path raises on a gravestone, and the erased id stays permanently dead.

One deliberate exception: a **bug report** filed against the conversation survives, scrubbed of every field that links it back or identifies its filer. It is an operational record with its own triage lifecycle — a team may be mid-triage — not conversation content.

**A note on annotations.** Write-time annotations (topic, language, sensitivity) survive a retention purge of the content by construction: an annotation is always a value from the annotator's declared closed label set — never a quote of what the user said — so keeping it after the content is gone leaks nothing. Erasure still removes them, and a gravestone is never re-annotated.

**Open follow-up.** Memory-journal reads start at the newest checkpoint, so rows behind it are dead for materialization — but they are kept today, deliberately: they are the rewind and audit trail. A pruning policy (trading rewind depth for disk, wired into `purge` like the existing TTLs) is a filed task, consciously deferred until the trade-off is decided.

## Decisions behind this

- **ADR 0010 — Write-time annotations are an opt-in, closed-label, best-effort seam.** Labels are always values from a closed set, which is what lets them outlive a content purge.
