"""Apply the tutorial's edits to the same Pydantic AI templates as ragbits init."""

from __future__ import annotations

import ast
import re
from html import unescape
from pathlib import Path

from tests.test_scaffold_projects import REPO_ROOT, boot, render


def _replace_statement(path: Path, prefix: str, replacement: str) -> None:
    source = path.read_text()
    (original,) = [
        segment
        for node in ast.parse(source).body
        if (segment := ast.get_source_segment(source, node)) and segment.startswith(prefix)
    ]
    path.write_text(source.replace(original, replacement, 1))


def test_first_agent_tutorial_runs_offline_with_custom_branding(tmp_path: Path, monkeypatch) -> None:
    tutorial = (REPO_ROOT / "website/pages/tutorial-first-agent.md").read_text()
    project = render("helpdesk", "pydantic_ai", tmp_path / "helpdesk")

    def example(filename: str, marker: str) -> str:
        blocks = re.findall(
            rf'<pre data-lang="python" data-file="{re.escape(filename)}"><code>(.*?)</code>', tutorial, re.S
        )
        (snippet,) = [unescape(block) for block in blocks if marker in block]
        return snippet

    # init seeds .env from the example. Exercise the documented override through load_dotenv.
    monkeypatch.delenv("PYDANTIC_AI_MODEL", raising=False)
    (override,) = re.findall(r"echo (PYDANTIC_AI_MODEL=test) >> [.]env</code>", unescape(tutorial))
    (project / ".env").write_text((project / ".env.example").read_text() + "\n" + override + "\n")

    config = project / "config.py"
    source = config.read_text()
    for field in ("model:", "house_style:"):
        assert example("config.py", field) in source
    _replace_statement(config, "class Welcome(", example("config.py", "class Welcome"))

    agent = project / "agent.py"
    agent.write_text(agent.read_text() + "\n\n" + example("agent.py", "@agent.tool_plain") + "\n")
    (project / "brand").mkdir()
    (project / "brand/logo.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    _replace_statement(project / "server.py", "app.add_channel(", example("server.py", "app.add_channel("))

    result = boot(project, tmp_path, "/brand/logo.svg", "TURN")
    assert result["index"] == result["/brand/logo.svg"][0] == 200
    ui = result["config"]["ui"]
    assert ui["welcome"]["title"] == "How can we help?"
    assert ui["conversation_starters"][0] == "Where is order A-1042?"
    assert ui["logo_url"] == "brand/logo.svg"
    status, stream = result["turn"]
    assert status == 200 and "RUN_FINISHED" in stream and "RUN_ERROR" not in stream
