# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "pydantic-ai-slim[openai,anthropic]>=2.1.0,<3",
#     "python-dotenv>=1.0",
# ]
# ///
"""Standalone Pydantic AI agent that turns a request (and any attached file) into a report file.

The point of this example is artifacts flowing in *both* directions:
- **in** — when served, the user can attach a document/image in the chat composer; it rides the
  trailing user message as native AG-UI multimodal content and the model reads it directly.
- **out** — the `write_report` tool hands a generated markdown file back with
  `rb2.emit_artifact(...)`; the serving layer stores the bytes as a tenant blob and streams a
  `ragbits.artifact` event, which the frontend renders as a download card.

Usage:
    uv run examples/agent_artifacts/agent.py
    uv run examples/agent_artifacts/agent.py "Draft a one-page project brief for a mobile app"

Runs as an interactive chatbot; produced reports are printed inline (there is no upload in the CLI —
attaching files needs the web UI, `mise r examples:agent-artifacts`).

This file carries its own PEP 723 dependency block, so `uv run` executes it standalone with no prior
`uv sync`. `rb2.emit_artifact` is imported from the workspace when present (the served case);
standalone it falls back to a local stub that just prints the file, so the agent runs either way.
"""

from __future__ import annotations

import os
import sys

from dotenv import load_dotenv
from pydantic_ai import Agent

load_dotenv()  # before constructing Agent below, so a .env-only PYDANTIC_AI_MODEL is respected

try:
    # The real sink-backed emitter when running inside the ragbits serving layer.
    from rb2.serve import emit_artifact
except ImportError:  # standalone `uv run` — no workspace, so just show what would be delivered.

    def emit_artifact(name: str, data: bytes, mime_type: str) -> None:
        print(f"\n[artifact] {name} ({mime_type}, {len(data)} bytes)\n{data.decode('utf-8', 'replace')}")


SYSTEM_PROMPT = """\
You are a report-writing assistant. The user asks for a short document — a brief, summary, plan, or
a writeup of a file they attached. If a file is attached, read it and base the report on its
contents.

Always deliver the finished document by calling `write_report(filename, markdown)` exactly once,
with a concise, well-structured markdown report and a short kebab-case filename ending in `.md`
(e.g. `project-brief.md`). After calling it, reply with one sentence telling the user the report is
ready to download — do not paste the whole report back into the chat.
"""

report_agent = Agent(
    os.getenv("PYDANTIC_AI_MODEL", "openai:gpt-4o-mini"),
    instructions=SYSTEM_PROMPT,
)


@report_agent.tool_plain
def write_report(filename: str, markdown: str) -> str:
    """Deliver the finished report as a downloadable markdown file. Call once, at the end."""
    emit_artifact(filename, markdown.encode("utf-8"), "text/markdown")
    return f"Delivered {filename} ({len(markdown)} characters)."


def main() -> None:
    print("Report agent. Type 'exit' or 'quit' (or Ctrl-D) to stop.\n")

    message_history: list = []
    pending_input = " ".join(sys.argv[1:])

    while True:
        if pending_input:
            user_input, pending_input = pending_input, ""
        else:
            try:
                user_input = input("You: ").strip()
            except EOFError:
                print()
                break

        if not user_input:
            continue
        if user_input.lower() in {"exit", "quit"}:
            break

        result = report_agent.run_sync(user_input, message_history=message_history)
        message_history = result.all_messages()
        print(f"\nAssistant: {result.output}\n")


if __name__ == "__main__":
    main()
