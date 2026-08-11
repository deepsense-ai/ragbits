# /// script
# requires-python = ">=3.10"
# dependencies = [
#     "ragbits-chat>=1.6",
#     "ragbits-agents>=1.6",
#     "python-dotenv>=1.0",
# ]
# ///
"""A **ragbits v1 application**: a documentation help desk built as a ``ChatInterface``.

This is the unit a v1 app ships — the class you would point ``ragbits api run`` at. It uses the v1
surface an app of this shape actually uses:

- ``create_live_update`` to show retrieval progress while it works,
- ``create_reference`` to cite the documents it answered from,
- ``create_state_update`` to remember, across turns, which topics this user has already asked about,
- ``create_followup_messages`` to suggest what to ask next,
- ``create_usage_response`` to report what the turn cost,
- ``ui_customization`` to brand the welcome screen.

Nothing here imports ragbits. ``server.py`` next to it is the entire v2 integration.

Run it the v1 way (needs the v1 server):     ragbits api run chat:KnowledgeDesk
Run it the v2 way:                           uv run examples/ragbits_knowledge_desk/server.py
"""

from __future__ import annotations

import os
from collections.abc import AsyncGenerator

from dotenv import load_dotenv
from ragbits.agents import Agent
from ragbits.chat.interface import ChatInterface
from ragbits.chat.interface.types import ChatContext, ChatResponseUnion, LiveUpdateType
from ragbits.chat.interface.ui_customization import HeaderCustomization, UICustomization
from ragbits.core.llms import LiteLLM

load_dotenv()

# A stand-in for the vector store a real desk would query — the retrieval shape is what matters here.
DOCS: list[dict[str, str]] = [
    {
        "title": "Conversation memory",
        "url": "https://example.test/docs/memory",
        "keywords": "memory history conversation remember context turn",
        "content": (
            "Agent memory is stored server-side per conversation and is never derived from the "
            "event log. Each turn appends only its delta; a rewrite stores a full checkpoint."
        ),
    },
    {
        "title": "Adapters",
        "url": "https://example.test/docs/adapters",
        "keywords": "adapter sdk framework pydantic openai claude ragbits entry point",
        "content": (
            "One adapter distribution per agent framework, resolved through the rb2.adapters "
            "entry-point group. The core serving layer never imports an SDK itself."
        ),
    },
    {
        "title": "Connections",
        "url": "https://example.test/docs/connections",
        "keywords": "connection oauth google calendar token grant scope tool",
        "content": (
            "A connection is an optional capability a user opts into. Granting it authorizes a "
            "scope; the framework refreshes the token and renders the tools per turn."
        ),
    },
    {
        "title": "Artifacts",
        "url": "https://example.test/docs/artifacts",
        "keywords": "artifact file upload download blob image attachment",
        "content": (
            "Files an agent produces are buffered per turn, stored in the tenant's blob store, and "
            "streamed as a link — the bytes never ride the event log."
        ),
    },
]

SYSTEM_PROMPT = """\
You are a documentation help desk. Answer only from the excerpts you are given, quoting the exact \
wording where it helps. If the excerpts do not cover the question, say so plainly and suggest what \
the reader could look for instead — never invent behaviour.
"""


def _retrieve(question: str, limit: int = 2) -> list[dict[str, str]]:
    """Keyword overlap against the corpus above — a real desk would query a vector store here."""
    terms = {word.strip(".,?!").lower() for word in question.split() if len(word) > 3}
    scored = [(len(terms & set(doc["keywords"].split())), doc) for doc in DOCS]
    return [doc for score, doc in sorted(scored, key=lambda pair: -pair[0]) if score][:limit]


class KnowledgeDesk(ChatInterface):
    """The v1 application. ``chat()`` is the whole contract."""

    conversation_history = True
    show_usage = True
    ui_customization = UICustomization(
        header=HeaderCustomization(title="Knowledge Desk", subtitle="ragbits v1, running on v2"),
        welcome_message="Ask me about ragbits — memory, adapters, connections, artifacts.",
        starter_questions=[
            "How is conversation memory stored?",
            "What does an adapter do?",
            "How do connections get their tokens?",
        ],
    )

    def __init__(self) -> None:
        self._llm = LiteLLM(os.getenv("RAGBITS_MODEL", "gpt-4o-mini"))

    async def chat(
        self,
        message: str,
        history: list[dict],
        context: ChatContext,
    ) -> AsyncGenerator[ChatResponseUnion, None]:
        yield self.create_live_update("retrieve", LiveUpdateType.START, "Searching the docs", message)

        docs = _retrieve(message)
        yield self.create_live_update(
            "retrieve",
            LiveUpdateType.FINISH,
            "Searching the docs",
            f"{len(docs)} matching page(s)" if docs else "no matching pages",
        )

        for doc in docs:
            yield self.create_reference(title=doc["title"], content=doc["content"], url=doc["url"])

        if not docs:
            yield self.create_text_response(
                "I could not find anything about that in the documentation. Try asking about "
                "memory, adapters, connections, or artifacts."
            )
            return

        excerpts = "\n\n".join(f"## {doc['title']}\n{doc['content']}" for doc in docs)
        agent = Agent(llm=self._llm, prompt=SYSTEM_PROMPT)
        agent.history = list(history)
        agent.keep_history = True

        handle = agent.run_streaming(f"Excerpts:\n{excerpts}\n\nQuestion: {message}")
        async for item in handle:
            if isinstance(item, str):
                yield self.create_text_response(item)

        yield self.create_usage_response(handle.usage)

        # State is how a v1 app remembers something *besides* the transcript. Here: the topics this
        # reader has already covered, which drives the follow-up suggestions below.
        seen = list(context.state.get("topics_seen", []))
        for doc in docs:
            if doc["title"] not in seen:
                seen.append(doc["title"])
        yield self.create_state_update({"topics_seen": seen})

        unread = [doc["title"] for doc in DOCS if doc["title"] not in seen]
        if unread:
            yield self.create_followup_messages([f"Tell me about {title.lower()}" for title in unread[:2]])
