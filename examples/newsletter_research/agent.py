# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "pydantic-ai-slim[openai,anthropic]>=2.1.0,<3",
#     "ddgs>=9",
#     "python-dotenv>=1.0",
# ]
# ///
"""Standalone multi-agent newsletter research pipeline (Pydantic AI).

A scheduled research assistant that would, every week: monitor sources (arXiv/HF/blogs) → dedupe
against everything previously covered → score relevance against a persistent interest profile →
deep-read the top candidates with a subagent that fetches full papers → draft the issue → deliver it
(Slack/email). Four agents, orchestrated in plain Python (like the old ``product_review`` example):

- ``monitor_agent``   — scans sources for recent, relevant work → a list of ``Candidate``s.
- ``scorer_agent``    — scores each candidate against the reader's interest profile.
- ``deep_read_agent`` — the subagent: fetches a paper's full text and distills a ``DeepRead``.
- ``writer_agent``    — drafts the issue from the deep reads, in the profile's house style.

Usage:
    uv run examples/newsletter_research/agent.py
    uv run examples/newsletter_research/agent.py "LLM agents, evals, retrieval-augmented generation"

The first message (a comma-separated interest list) can be passed as CLI args; otherwise it prompts.

WHAT IS REAL vs. WHAT IS A FRAMEWORK GAP
----------------------------------------
The multi-agent research pipeline is real Pydantic AI and runs end to end. The four things a
production version needs *from the framework* do not exist yet, so this example stubs them and
prints a loud banner (never a silent fake) each time it falls back:

- persistent typed interest profile + coverage ledger  (``profile.py``)
- scheduling + pipeline-grain idempotency / dedupe      (no module — see README)
- eval harness (LLM-as-judge over a golden set)         (``evals.py``)
- enforced per-run token/cost budget + degradation      (``budget.py``)

None of the four is planned; the README's *Framework gaps* section records each one.

This file carries its own PEP 723 dependency block, so ``uv run`` can execute it standalone with no
prior ``uv sync`` — it does not depend on the rest of the ragbits workspace.
"""

from __future__ import annotations

import asyncio
import os
import re
import sys
from profile import InterestProfile, ProfileStore, ephemeral
from urllib.request import Request, urlopen

from _gaps import degraded, with_fallback
from budget import DEFAULT_MAX_DEEP_READS, RunBudget
from ddgs.ddgs import DDGS
from dotenv import load_dotenv
from pydantic import BaseModel, Field
from pydantic_ai import Agent

load_dotenv()  # before constructing agents below, so a .env-only PYDANTIC_AI_MODEL is respected

MODEL = os.getenv("PYDANTIC_AI_MODEL", "openai:gpt-4o-mini")
MAX_SEARCH_RESULTS = 6
RELEVANCE_CUTOFF = 0.5  # candidates below this are dropped before deep-reading


# --- shared data shapes ---------------------------------------------------------------------------


class Candidate(BaseModel):
    """One piece of work the monitor surfaced."""

    id: str = Field(description="Stable id: arXiv id or canonical URL — used for cross-run dedupe.")
    title: str
    url: str
    source: str = Field(description="Where it came from, e.g. arxiv / huggingface / blog.")
    snippet: str = Field(description="Abstract or blurb as found.")


class ScoredCandidate(BaseModel):
    candidate: Candidate
    relevance: float = Field(ge=0, le=1, description="Fit to the reader's interest profile, 0..1.")
    rationale: str


class DeepRead(BaseModel):
    title: str
    url: str
    summary: str = Field(description="Faithful summary of the full text — no claims not in the source.")
    key_points: list[str]
    why_it_matters: str


class IssueEntry(BaseModel):
    heading: str
    body: str
    url: str


class IssueDraft(BaseModel):
    title: str
    intro: str
    entries: list[IssueEntry]
    signoff: str

    def to_markdown(self) -> str:
        parts = [f"# {self.title}\n", f"{self.intro}\n"]
        for e in self.entries:
            parts.append(f"## {e.heading}\n\n{e.body}\n\n[Read more]({e.url})\n")
        parts.append(f"\n{self.signoff}\n")
        return "\n".join(parts)


# --- tools (SDK-native; the framework provides none of these) -------------------------------------


def search_sources(query: str) -> list[dict]:
    """Search the web for recent work matching the query (title, url, snippet)."""
    print(f"\n[search] {query!r}", file=sys.stderr)
    results = DDGS().text(query, max_results=MAX_SEARCH_RESULTS)
    return [{"title": r["title"], "url": r["href"], "snippet": r["body"]} for r in results]


def fetch_paper(url: str) -> str:
    """Fetch a paper/blog page's text so the deep-read subagent can read the full thing.

    Best-effort: fetches the URL and crudely strips markup, truncating to keep the prompt bounded.
    (A production version — arXiv/HF-aware full-text extraction — is a tool concern, not a framework
    one; kept deliberately simple here.)
    """
    print(f"\n[fetch] {url}", file=sys.stderr)
    try:
        req = Request(url, headers={"User-Agent": "newsletter-research-example/0.1"})
        with urlopen(req, timeout=20) as resp:  # noqa: S310 - example fetch
            raw = resp.read(200_000).decode("utf-8", errors="ignore")
    except Exception as exc:  # noqa: BLE001 - degrade to the snippet rather than failing the run
        return f"(could not fetch {url}: {exc}; rely on the abstract/snippet instead)"
    # Crude tag strip — enough for an LLM to read; not trying to be a real HTML parser.
    text = re.sub(r"<[^>]+>", " ", raw)
    text = re.sub(r"\s+", " ", text)
    return text[:12_000]


# --- agents ---------------------------------------------------------------------------------------

monitor_agent = Agent(
    MODEL,
    output_type=list[Candidate],
    instructions=(
        "You monitor arXiv, Hugging Face, and ML blogs for recent, notable work. Given a set of "
        "reader interests, call `search_sources` several times (vary phrasing, name specific venues) "
        "and return a deduplicated list of the most relevant recent candidates. Prefer primary "
        "sources; set `id` to the arXiv id when you can, otherwise the canonical URL."
    ),
)
monitor_agent.tool_plain(search_sources)

scorer_agent = Agent(
    MODEL,
    output_type=list[ScoredCandidate],
    instructions=(
        "You score candidates against a reader's interest profile. For each candidate, return a "
        "relevance in [0,1] and a one-sentence rationale grounded in the profile's topics and "
        "feedback. Be discriminating — most candidates should not score near 1."
    ),
)

deep_read_agent = Agent(
    MODEL,
    output_type=DeepRead,
    instructions=(
        "You are a careful research reader. Call `fetch_paper` on the given URL, read the full text, "
        "and produce a faithful summary, 3-5 key points, and why it matters. Never state a claim "
        "the source does not support; if the fetch was thin, say what you could and no more."
    ),
)
deep_read_agent.tool_plain(fetch_paper)

writer_agent = Agent(
    MODEL,
    output_type=IssueDraft,
    instructions=(
        "You draft a research newsletter issue from a set of deep reads, in the reader's house "
        "style. One entry per deep read: a punchy heading, a tight 2-3 sentence body faithful to the "
        "summary, and the source URL. Add a short intro and a brief signoff. Do not invent papers."
    ),
)


# --- delivery sink (SDK/example-level, not a framework feature) -----------------------------------


def deliver(channel: str, issue: IssueDraft) -> None:
    """Deliver the drafted issue. Here it prints to stdout; a real sink would post to Slack / email.

    Delivery is an SDK-native tool concern (like `search_sources`), not a framework capability — the
    framework observes and renders tool calls but ships no Slack/email integration of its own.
    """
    print(f"\n{'=' * 88}\n[deliver → {channel}]\n{'=' * 88}\n")
    print(issue.to_markdown())


# --- orchestration --------------------------------------------------------------------------------


async def research(
    interests: list[str], *, tenant: str = "demo", budget_usd: float = 2.0
) -> tuple[InterestProfile, list[str], list[DeepRead]]:
    """The research half of a weekly pass: monitor → dedupe → score → deep-read top-N.

    Returns the (ephemeral, today) profile, the ids of what was covered this run, and the deep reads.
    Shared by the standalone ``run_issue`` and the served turn in ``server.py`` so both drive the same
    pipeline. The profile store, coverage ledger, and budget enforcement are stubbed and fall back
    with announced banners (see the module docstring and the README's *Framework gaps*).
    """
    store = ProfileStore()
    budget = RunBudget(limit_usd=budget_usd)

    # 1. Load the persistent interest profile — typed-store gap → ephemeral, one-run-only profile.
    profile: InterestProfile = with_fallback(
        lambda: store.load(tenant),
        fallback_value=ephemeral(tenant, interests),
        fallback_desc="using an ephemeral in-memory profile (forgets everything at process exit)",
    )
    if not profile.topics:
        profile.topics = interests

    # 2. Monitor sources.
    monitor = await monitor_agent.run(
        f"Reader interests: {', '.join(profile.topics)}. Find recent, notable work across arXiv, "
        "Hugging Face, and ML blogs."
    )
    candidates = monitor.output
    print(f"\n[monitor] {len(candidates)} candidate(s)", file=sys.stderr)

    # 3. Dedupe against the coverage ledger. The dedupe logic is real; the ledger is empty every run
    #    because there is no persistence (cross-run idempotency is the scheduling gap).
    fresh = [c for c in candidates if c.id not in profile.covered_ids]
    if len(fresh) < len(candidates):
        print(f"[dedupe] dropped {len(candidates) - len(fresh)} already-covered", file=sys.stderr)

    # 4. Score against the profile and keep what clears the bar.
    scored = (
        await scorer_agent.run(
            f"Profile topics: {', '.join(profile.topics)}\n"
            f"Reader feedback: {profile.reader_feedback or '(none yet)'}\n"
            f"Candidates:\n" + "\n".join(f"- [{c.id}] {c.title}: {c.snippet}" for c in fresh)
        )
    ).output
    ranked = sorted(
        (s for s in scored if s.relevance >= RELEVANCE_CUTOFF),
        key=lambda s: s.relevance,
        reverse=True,
    )
    print(f"[score] {len(ranked)} above cutoff", file=sys.stderr)

    # 5. Budget-aware fan-out — budget gap → fixed cap instead of live-budget degradation.
    n = with_fallback(
        lambda: budget.deep_read_count(len(ranked)),
        fallback_value=min(len(ranked), DEFAULT_MAX_DEEP_READS),
        fallback_desc=f"capping deep-reads at {DEFAULT_MAX_DEEP_READS} (no enforced budget to degrade against)",
    )
    top = ranked[:n]

    # 6. Deep-read each survivor with the subagent.
    deep_reads: list[DeepRead] = []
    for s in top:
        dr = await deep_read_agent.run(
            f"Deep-read this candidate.\nTitle: {s.candidate.title}\nURL: {s.candidate.url}\n"
            f"Why it was picked: {s.rationale}"
        )
        deep_reads.append(dr.output)

    # 7. Record coverage so next week dedupes — typed-store + scheduling gap → announced no-op.
    with degraded(fallback="not recording coverage; next run cannot dedupe against this issue"):
        store.mark_covered(tenant, [s.candidate.id for s in top])

    return profile, [s.candidate.id for s in top], deep_reads


def writer_prompt(profile: InterestProfile, deep_reads: list[DeepRead]) -> str:
    """The prompt handed to ``writer_agent`` to draft the issue from the deep reads."""
    return (
        f"House style: {profile.style_notes or 'concise, technical, skimmable'}\n"
        f"Draft this week's issue from these deep reads:\n"
        + "\n\n".join(f"### {d.title}\n{d.summary}\nWhy it matters: {d.why_it_matters}" for d in deep_reads)
    )


async def run_issue(interests: list[str], *, tenant: str = "demo", budget_usd: float = 2.0) -> IssueDraft:
    """One weekly pipeline pass: research → draft → deliver."""
    profile, _covered, deep_reads = await research(interests, tenant=tenant, budget_usd=budget_usd)
    draft = (await writer_agent.run(writer_prompt(profile, deep_reads))).output
    deliver("stdout", draft)
    return draft


def main() -> None:
    raw = " ".join(sys.argv[1:]).strip()
    if not raw:
        try:
            raw = input("Reader interests (comma-separated): ").strip()
        except EOFError:
            print()
            return
    interests = [t.strip() for t in raw.split(",") if t.strip()] or ["large language models"]
    asyncio.run(run_issue(interests))


if __name__ == "__main__":
    main()
