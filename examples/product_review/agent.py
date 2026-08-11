# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "pydantic-ai-slim[openai,anthropic]>=2.1.0,<3",
#     "ddgs>=9",
#     "python-dotenv>=1.0",
# ]
# ///
"""Standalone Pydantic AI product-review aggregator — a multi-agent "should I buy this" workflow.

Given a product (and optionally what the buyer cares about most), it researches reviews and
returns an attributed, source-linked pros/cons summary — not the agent's own opinion.

Three agents, mirroring the proposal's fan-out:
- `planner_agent` — picks which review *source types* are worth checking for this product category
  (a $20 gadget and a $2,000 appliance want a different mix of expert / customer / forum sources).
- `reviewer_agent` — run once per chosen source type, concurrently (`asyncio.gather`), each backed
  by `web_search` (DuckDuckGo via `ddgs`, no API key). Extracts recurring praise, recurring
  complaints, and long-term reliability signals, citing real URLs.
- `synthesizer_agent` — reconciles the (possibly contradictory) findings into overall pros/cons, a
  best-for / not-for verdict, and direct answers to the buyer's stated priorities.

Usage:
    uv run examples/product_review/agent.py "Sony WH-1000XM6 headphones"
    uv run examples/product_review/agent.py "Sony WH-1000XM6" --priorities "battery life,comfort"

Prints a rendered Markdown summary. This file carries its own PEP 723 dependency block, so
`uv run` can execute it standalone with no prior `uv sync` — it does not depend on the rest of the
ragbits workspace.
"""

from __future__ import annotations

import argparse
import asyncio
import os
from datetime import datetime, timezone

from ddgs.ddgs import DDGS
from dotenv import load_dotenv
from pydantic import BaseModel
from pydantic_ai import Agent

load_dotenv()  # before constructing the agents below, so a .env-only PYDANTIC_AI_MODEL is respected

MAX_SEARCH_RESULTS = 5

# The attribution stance every prompt shares: aggregate what reviewers said, do not opine.
ATTRIBUTION = (
    "You are aggregating what published reviews and reviewers said about this product — you are "
    "not reviewing it yourself. Attribute claims to the sources you found and cite their URLs. "
    "If the evidence is thin or conflicting, say so plainly rather than inventing a consensus."
)

PLANNER_PROMPT = f"""\
You plan how to research reviews for a product before a purchase decision.

{ATTRIBUTION}

Given the product, choose which review SOURCE TYPES are worth checking for its category. The mix
differs by product: a cheap gadget lives on retailer/customer reviews and forums; an expensive
appliance also has editorial/expert reviews and long-term reliability discussion. Pick from:
- "expert_reviews"    — editorial / professional review outlets
- "customer_reviews"  — retailer & marketplace customer ratings
- "forums"            — community / enthusiast forum discussion
Return the source types that fit and a one-line reason for the mix.

The buyer's message may also state what they personally care about ("I care about battery life",
"is it easy to clean?", "will it last?"). Extract each such concern as a short `priorities` string;
return an empty list if the message names none. Do NOT invent priorities the buyer didn't express.
"""

REVIEWER_PROMPT = f"""\
You research ONE source type of reviews for a product and report what those reviewers said.

{ATTRIBUTION}

Use `web_search` (run several searches — vary phrasing, add the source type, add "review",
"problems", "long term") to find real reviews of the requested source type for this product.
Extract:
- recurring_praise: points multiple reviewers praise
- recurring_complaints: points multiple reviewers complain about, incl. long-term
  reliability/durability signals
- sources: the actual URLs you drew these from
Report only what you found; leave a list empty rather than padding it.
"""

SYNTHESIZER_PROMPT = f"""\
You reconcile per-source review findings into one honest summary for a buyer.

{ATTRIBUTION}

You are given findings from several source types, which may contradict each other (editorial
reviews may praise what customers report failing after months). Reconcile them:
- overall_pros / overall_cons: the honest, deduplicated picture across all sources
- best_for: who this product is a good fit for
- not_for: who should look elsewhere
- priority_answers: if the buyer named priorities, answer each one directly and specifically;
  otherwise return an empty list
Do not average away real disagreement — surface it.
"""


class SourcePlan(BaseModel):
    source_types: list[str]  # e.g. ["expert_reviews", "customer_reviews", "forums"]
    reasoning: str
    priorities: list[str]  # buyer concerns extracted from the message; empty when none are stated


class SourceFindings(BaseModel):
    source_type: str
    recurring_praise: list[str]
    recurring_complaints: list[str]
    sources: list[str]  # URLs cited


class Synthesis(BaseModel):
    overall_pros: list[str]
    overall_cons: list[str]
    best_for: str
    not_for: str
    priority_answers: list[str]


class ProductReviewSummary(BaseModel):
    product: str
    findings_by_source: list[SourceFindings]
    overall_pros: list[str]
    overall_cons: list[str]
    best_for: str
    not_for: str
    priority_answers: list[str]  # answers to buyer-specified priorities, if any
    generated_at: str


_MODEL = os.getenv("PYDANTIC_AI_MODEL", "openai:gpt-4o-mini")

planner_agent = Agent(_MODEL, output_type=SourcePlan, instructions=PLANNER_PROMPT)
reviewer_agent = Agent(_MODEL, output_type=SourceFindings, instructions=REVIEWER_PROMPT)
synthesizer_agent = Agent(_MODEL, output_type=Synthesis, instructions=SYNTHESIZER_PROMPT)


@reviewer_agent.tool_plain
def web_search(query: str) -> list[dict]:
    """Search the web and return the top results (title, url, snippet) for the given query."""
    print(f"\n[web_search] {query!r}")
    try:
        results = DDGS().text(query, max_results=MAX_SEARCH_RESULTS)
    except Exception as exc:  # noqa: BLE001 — one failed search shouldn't kill the reviewer
        print(f"  [web_search failed] {exc!r}")
        return []
    for r in results:
        print(f"  - {r['title']}: {r['href']}")
    return [{"title": r["title"], "url": r["href"], "snippet": r["body"]} for r in results]


def _planner_prompt(product: str) -> str:
    return f"Product: {product}\n\nChoose the review source types worth checking for this product."


def _reviewer_prompt(product: str, source_type: str, priorities: list[str] | None) -> str:
    lines = [f"Product: {product}", f"Source type to research: {source_type}"]
    if priorities:
        lines.append("The buyer especially cares about: " + ", ".join(priorities))
    lines.append("\nResearch this source type and report the findings.")
    return "\n".join(lines)


def _synth_prompt(product: str, findings: list[SourceFindings], priorities: list[str] | None) -> str:
    lines = [f"Product: {product}"]
    if priorities:
        lines.append("Buyer priorities to answer directly: " + ", ".join(priorities))
    lines.append("\nFindings by source type:")
    for f in findings:
        lines.append(f"\n## {f.source_type}")
        lines.append(f"Praise: {f.recurring_praise}")
        lines.append(f"Complaints: {f.recurring_complaints}")
        lines.append(f"Sources: {f.sources}")
    if not findings:
        lines.append("(No sources could be researched — say so and do not invent findings.)")
    lines.append("\nReconcile these into the buyer summary.")
    return "\n".join(lines)


def build_summary(product: str, findings_by_source: list[SourceFindings], synth: Synthesis) -> ProductReviewSummary:
    """Assemble the final record from the synthesizer's structured output plus the raw findings.

    The one place the ``Synthesis`` (verdict) and the per-source ``findings`` are combined into the
    served/CLI result — shared by both paths so they never diverge. ``generated_at`` is stamped in
    code, not by the model.
    """
    return ProductReviewSummary(
        product=product,
        findings_by_source=findings_by_source,
        generated_at=datetime.now(timezone.utc).isoformat(),
        **synth.model_dump(),  # the verdict fields live on Synthesis; don't re-list them here
    )


async def run_review_summary(product: str, priorities: list[str] | None = None) -> ProductReviewSummary:
    """Plan source types, research each in parallel, then synthesize the buyer summary."""
    plan = (await planner_agent.run(_planner_prompt(product))).output
    source_types = list(dict.fromkeys(plan.source_types))  # dedupe: the planner may repeat a type
    print(f"\n[plan] source types: {source_types} — {plan.reasoning}")

    # An explicit --priorities flag wins; otherwise use whatever the planner pulled from the prompt.
    priorities = priorities or plan.priorities

    results = await asyncio.gather(
        *(reviewer_agent.run(_reviewer_prompt(product, st, priorities)) for st in source_types),
        return_exceptions=True,  # a failed source is dropped, not fatal — the synthesis notes the gap
    )
    findings_by_source: list[SourceFindings] = []
    for source_type, result in zip(source_types, results):
        # BaseException, not Exception: gather(return_exceptions=True) can hand back a CancelledError
        # (a BaseException) for a cancelled child, and `result.output` on that would AttributeError.
        if isinstance(result, BaseException):
            print(f"[reviewer] {source_type} failed, skipping: {result!r}")
            continue
        findings_by_source.append(result.output)

    print("\n[synthesis] reconciling findings...")
    synth = (await synthesizer_agent.run(_synth_prompt(product, findings_by_source, priorities))).output

    return build_summary(product, findings_by_source, synth)


def _bullets(items: list[str]) -> str:
    return "\n".join(f"- {item}" for item in items) if items else "_none found_"


def render_markdown(summary: ProductReviewSummary) -> str:
    """Render a ProductReviewSummary as an attributed, source-linked Markdown report."""
    out = [f"# Review summary: {summary.product}", ""]

    if summary.priority_answers:
        out += ["## Your priorities", "", _bullets(summary.priority_answers), ""]

    out += ["## Overall pros", "", _bullets(summary.overall_pros), ""]
    out += ["## Overall cons", "", _bullets(summary.overall_cons), ""]
    out += ["## Verdict", "", f"**Best for:** {summary.best_for}", "", f"**Not for:** {summary.not_for}", ""]

    out += ["## What each source said", ""]
    for f in summary.findings_by_source:
        out += [f"### {f.source_type}", ""]
        out += ["**Praise**", "", _bullets(f.recurring_praise), ""]
        out += ["**Complaints**", "", _bullets(f.recurring_complaints), ""]
        links = "\n".join(f"- <{url}>" for url in f.sources) if f.sources else "_none cited_"
        out += ["**Sources**", "", links, ""]

    footer = f"_Aggregated from published reviews — not the agent's own opinion. Generated {summary.generated_at}._"
    out += ["---", footer]
    return "\n".join(out)


def main() -> None:
    parser = argparse.ArgumentParser(description="Aggregate product reviews into a buyer summary.")
    parser.add_argument("product", help='the product to research, e.g. "Sony WH-1000XM6 headphones"')
    parser.add_argument(
        "--priorities",
        default=None,
        help='comma-separated things the buyer cares about, e.g. "battery life,comfort"',
    )
    args = parser.parse_args()

    priorities = [p.strip() for p in args.priorities.split(",") if p.strip()] if args.priorities else None

    summary = asyncio.run(run_review_summary(args.product, priorities))
    print(f"\n{'=' * 88}\n")
    print(render_markdown(summary))


if __name__ == "__main__":
    main()
