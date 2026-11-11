# Experiments

Install `rb2-experiments` to enable the console's **Experiments** page: A/B tests that split a
base agent's new conversations across variant agents for a segment of users.

An experiment names a **base agent** (`support`), two to ten **variants** — each a registered agent
and a weight — and a **segment**:

- `members` — users pinned to a variant (`{"ada": "b"}`); always win.
- `users` — users always enrolled.
- `roles` (any of) and `user_properties` (all of, exact JSON match at a dot path of the user's
  directory record, as in evaluations) — who else is enrolled. When only `users` is given, nobody
  else is.
- `traffic_percent` — a stable sample of the users the criteria admit.

While an experiment is `running`, a new conversation that would go to the base agent — named by the
request or by default — goes to the enrolled user's variant agent instead. The variant is drawn once
per user from a stable hash, by weight, and remembered, so a person stays in their variant; a weight
change only affects users never drawn. Enrolment is re-checked on every new conversation, so taking
someone out of the segment, stopping the experiment or switching the extension off with a feature
flag takes effect on their next one. Existing conversations never move: a conversation is pinned to
its agent at first contact. One experiment may run per base agent. Anonymous principals and service
accounts are never enrolled.

Results are on the **Analytics** page, as provided datasets (`rb2.analytics.datasets`):

| Dataset | Grain |
| --- | --- |
| `experiments.assignments` | one enrolled user per experiment: variant, how enrolled, when |
| `experiments.conversations` | one pinned conversation: variant, agent, turns, failures, tokens, spend |
| `experiments.scores` | one online evaluation score of a pinned conversation (`rb2-evaluations`) |

To compare variants on quality, save an **online** evaluation definition with the metrics you care
about — an LLM judge registered as a metric provider, for example — and read `experiments.scores`.

The launcher gates the routes with `admin:experiments:read` and `admin:experiments:manage`.
Assignments are about a person and go with the tenant; exposures go with their conversation.
Deleting an experiment removes its assignments and exposures; stop it to keep its results.
