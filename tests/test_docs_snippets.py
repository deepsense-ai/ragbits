"""Every Python block on the site's Home page and in the tutorials builds a serving app.

A snippet is executed as a module (``__name__`` is not ``"__main__"``, so ``app.run()`` never
runs) and, when it defines ``app``, built through ``RagbitsApp.fastapi()`` — the point where
extension declarations, connections and hooks are validated. A block that defines no app is
an agent or tool module; it is written next to the server blocks so a sibling import resolves.
"""

from __future__ import annotations

import re
import sys
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from rb2.serve.application import RagbitsApp

ROOT = Path(__file__).resolve().parents[1]
DOCS = ROOT / "docs"
# Tutorials in nav order: a later tutorial may import the agent module an earlier one wrote.
TUTORIALS = re.findall(r"(tutorials/[a-z0-9_-]+\.md)", (ROOT / "mkdocs.yml").read_text())
PAGES = [DOCS / "index.md", *(DOCS / page for page in TUTORIALS)]
BLOCK = re.compile(r"```python(?: hl_lines=\"[^\"]*\")?\n(.*?)```", re.DOTALL)
FENCED_INCLUDE = "--8<--"
SNIPPET_ENV = {
    "OPENAI_API_KEY": "sk-test",
    "GOOGLE_CLIENT_ID": "test-client-id",
    "GOOGLE_CLIENT_SECRET": "test-client-secret",
    "BASE_URL": "http://127.0.0.1:8100",
    "EMBED_SIGNING_SECRET": "test-embed-secret",
    "MAPS_API_KEY": "test-maps-key",
}


@dataclass(frozen=True)
class Snippet:
    page: str
    index: int
    code: str

    def __str__(self) -> str:
        return f"{self.page}#{self.index}"


def snippets() -> Iterator[Snippet]:
    for page in PAGES:
        blocks = BLOCK.findall(page.read_text())
        for index, raw in enumerate(blocks, 1):
            if FENCED_INCLUDE in raw:
                continue
            code = raw
            if raw.startswith("    "):
                code = "\n".join(line[4:] for line in raw.splitlines())
            yield Snippet(page.relative_to(DOCS).as_posix(), index, code)


@dataclass(frozen=True)
class ServerSnippet:
    snippet: Snippet
    modules: dict[str, str]

    def __str__(self) -> str:
        return str(self.snippet)


def is_agent_module(code: str) -> bool:
    return "flight_agent = Agent(" in code and "create_app()" not in code


def server_snippets() -> list[ServerSnippet]:
    """Pair every server block with the agent and tool modules it imports.

    ``agent`` is the most recent agent block on the same page; the per-SDK names resolve across
    pages, so a tutorial may build on the agent an earlier one wrote.
    """
    agents: dict[str, str] = {}
    calendar_tools = ""
    servers: list[ServerSnippet] = []
    page_agent: dict[str, str] = {}
    for snippet in snippets():
        code = snippet.code
        if is_agent_module(code):
            sdk = "pydantic_agent" if "from pydantic_ai import" in code else "openai_agent"
            agents[sdk] = code
            page_agent[snippet.page] = code
            continue
        if "class GoogleCalendarTools" in code and "create_app()" not in code:
            calendar_tools = code
            continue
        if "create_app()" not in code and "FastAPI(" not in code:
            continue
        modules = {**agents, "calendar_tools": calendar_tools}
        modules["agent"] = page_agent.get(snippet.page, agents.get("pydantic_agent", ""))
        servers.append(ServerSnippet(snippet, modules))
    return servers


@pytest.fixture(autouse=True)
def snippet_environment(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[None]:
    for key, value in SNIPPET_ENV.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("RAGBITS_MEMORY_KEY", Fernet.generate_key().decode())
    (tmp_path / "skills").mkdir()
    monkeypatch.chdir(tmp_path)
    yield


@pytest.mark.parametrize("server", server_snippets(), ids=str)
def test_every_server_snippet_builds_an_app(
    server: ServerSnippet, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    for name, code in server.modules.items():
        (tmp_path / f"{name}.py").write_text(code)
    monkeypatch.syspath_prepend(str(tmp_path))
    for module in ("agent", "pydantic_agent", "openai_agent", "calendar_tools"):
        sys.modules.pop(module, None)
    namespace: dict[str, object] = {"__name__": "docs_snippet", "__file__": str(tmp_path / "server.py")}
    code = server.snippet.code
    uses_tools = "GoogleCalendarTools" in code
    defines_or_imports_tools = "from calendar_tools import" in code or "class GoogleCalendarTools" in code
    if uses_tools and not defines_or_imports_tools:
        code = "from calendar_tools import GoogleCalendarTools\n" + code
    exec(compile(code, str(server.snippet), "exec"), namespace)
    app = namespace.get("app")
    if not isinstance(app, RagbitsApp):
        return
    if "adapter" in namespace:
        app.fastapi(adapters={"travel": namespace["adapter"]})
    else:
        app.fastapi()
