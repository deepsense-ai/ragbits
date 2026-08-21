# Rollout runbook: moving traffic between revisions

A project with more than one revision serves each cohort of users from exactly one revision,
chosen by hashing an opaque cohort key (@nb/adr/0030). A rollout is therefore not a deploy
command — it is an **edit to the weight table** of the project's `revisions`, and the shape of
that edit decides how many users get moved, and where. This page is the procedure and the three
rules it rests on.

## How a cohort picks a revision

`routing::assigned_revision` (`crates/ragbits/src/routing.rs`) does, literally:

```text
total  = sum(weight of every revision, in declared order)
bucket = fnv1a(cohort_key, project_name) % total
walk the revisions in declared order, subtracting each weight, until bucket < weight
```

So every cohort owns a fixed bucket in `[0, total)`, and each revision owns a **contiguous range**
of those buckets: the first revision `[0, w1)`, the second `[w1, w1+w2)`, and so on. A cohort is
moved when, and only when, its bucket changes hands between two revisions. There is no
launcher-side state — the assignment is recomputed per request from the table — which is what
makes the split stable across restarts, and what makes the table's *shape* matter.

Three things follow, and they are the whole runbook.

### Rule 1 — the sum of weights stays constant for the life of a rollout

`bucket = hash % total`. Change `total` and every cohort's bucket is recomputed against a
different modulus: essentially everyone is reshuffled, including users who were supposed to stay
on the stable revision. Weights are relative, so pick a **budget** up front — `100` is the
obvious one — and only ever move weight *between* revisions, never add or remove it.

```toml
# ok: 100 + 0  →  90 + 10  →  50 + 50  →  0 + 100      (total = 100 throughout)
# not ok: 100  →  100 + 10                            (total 100 → 110: everyone reshuffles)
```

Because the new revision enters at `weight = 0`, adding it costs nobody anything.

### Rule 2 — the revision order is never edited

Ranges are assigned by walking the list in order. Inserting a revision in front of another, or
swapping two, shifts every range after it — cohorts move between revisions that were not part of
the rollout at all. **New revisions are appended**; existing ones are never reordered. A revision
at weight `0` owns an empty range, so appending it (or removing it, see rule 3) disturbs nothing.

### Rule 3 — only a `weight = 0` revision is ever removed

`weight = 0` is the *drained* state: the revision's instances keep running and answering the
cohorts that still carry its cookie through their current request, but no bucket maps to it.
Removing a drained revision removes an empty range, so the ranges of every other revision are
unchanged. Removing a revision that still has weight is a reshuffle (its buckets are re-dealt
*and* the total drops — both rules broken at once).

Removing a revision also removes its instances and, on the Kubernetes provider, **their
storage** (`revisions` is exhaustive by contract — `contract/execution-provider/v1.md`). Each
instance owns its own database (@nb/adr/0025), so conversations held only on the old revision
go with it unless an aggregate is configured (@nb/adr/0036). Drain first, wait, then remove.

## The procedure

Budget `100`, stable revision `v1`, new build `v2`. Every step keeps `total = 100` and only
appends or touches weights in place.

| Step | `revisions` | Who moves |
| --- | --- | --- |
| 0. Before | `v1: 100` | — |
| 1. Append the canary, drained | `v1: 100`, `v2: 0` | nobody — `v2` owns `[100, 100)`, an empty range |
| 2. Canary | `v1: 90`, `v2: 10` | buckets `90–99` move `v1 → v2` |
| 3. Widen | `v1: 50`, `v2: 50` | buckets `50–89` move `v1 → v2`; the first canary users stay put |
| 4. Cut over | `v1: 0`, `v2: 100` | the remaining `0–49` move; `v1` is drained, still running |
| 5. Retire | `v2: 100` | nobody — `v1` owned an empty range |

Notice that widening never takes a user *back*: buckets that already belong to `v2` stay in
`v2`'s range as it grows leftward over `v1`'s. The same is true in reverse.

**Rollback** is the same table walked backwards. At step 3, `v1: 100, v2: 0` returns exactly the
cohorts that moved in steps 2–3 and nobody else — their conversations on `v1` are still there
(nothing was deleted), though whatever they wrote on `v2` stays on `v2` until an aggregate
serves it (@nb/adr/0030's "moving cohorts strands state" consequence). Never roll back by
*removing* `v2` while it carries weight; drain it first.

**Several revisions** work the same way — three-way splits, or two rollouts in flight — as long
as the budget is shared and the list only ever grows at the end:
`v1: 60, v2: 30, v3: 10` then `v1: 0, v2: 50, v3: 50` then retire `v1`.

### Verifying a step

- Every response from a multi-instance project carries `x-ragbits-revision` and
  `x-ragbits-instance`; a client with a `ragbits_cohort` cookie sees the same revision on every
  request until its bucket changes hands.
- `ragbits list` / the console's project details report each revision's `ready / desired`
  instances; a revision must be healthy **before** it is given weight, because the launcher
  fails over to a sibling revision only when the assigned one is unreachable — a canary with no
  ready instance is a canary whose users silently land back on `v1`.
- Within a revision, replica choice is rendezvous hashing over the replica set, so scaling
  `replicas` up or down never moves anyone across revisions — only weights do.

## Where the table lives, and the edit path today

`revisions` is part of the project record (`config.rs::RevisionRecord`: `id`, `weight`,
`replicas`, per-revision `path` / `command` / `env_file` / provider `config`). On the local
provider a revision's `path` is what makes an A/B of two checkouts; on Kubernetes the revision's
`config.source` names the image, and `updateStrategy: OnDelete` means a new build is always a
new revision, never a rolling update inside one (@nb/adr/0031).

Today the table is **declared, not edited**: a `config.toml` declaration with `revisions` is
registered once (the registry's import is create-only), and neither `ragbits submit` nor the admin
API rewrites the revisions of a registered project. A weight change on a live project therefore
has no supported write path yet; the procedure above describes the table it must produce at
each step, and @nb/task/0093 is the work that gives it one (with the invariants enforced at
the edge: refuse an edit that changes the total, reorders, or removes a weighted revision).
