"""Apply the tutorial's edits to the same Pydantic AI templates as ragbits init."""

from __future__ import annotations

import ast
import inspect
import re
import runpy
from html import unescape
from pathlib import Path

import pytest

from tests.test_scaffold_projects import REPO_ROOT, boot, render, reply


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
    assert example("server.py", "app.add_agent(") in (project / "server.py").read_text()
    (project / "brand").mkdir()
    (project / "brand/logo.svg").write_text('<svg xmlns="http://www.w3.org/2000/svg"/>')
    _replace_statement(project / "server.py", "app.add_channel(", example("server.py", "app.add_channel("))

    result = boot(project, tmp_path, "/brand/logo.svg", "TURN Where is order A-1042?")
    assert result["index"] == result["/brand/logo.svg"][0] == 200
    ui = result["config"]["ui"]
    assert ui["welcome"]["title"] == "How can we help?"
    assert ui["conversation_starters"][0] == "Where is order A-1042?"
    assert ui["logo_url"] == "brand/logo.svg"
    # The offline demo calls the tool the reader has just written, not the sample one it came with.
    text, calls = reply(result["turn"])
    assert [call["name"] for call in calls] == ["order_status"]
    assert "arriving" in calls[0]["result"] and calls[0]["result"] in text


@pytest.mark.parametrize("variant", ["direct", "function", "tools"])
def test_agent_guide_runs_the_documented_handler_offline(tmp_path, monkeypatch, tenant, db_conn, variant):
    from fastapi.testclient import TestClient

    from tests.test_serve_api import _run_payload, _sse_events

    guide = (REPO_ROOT / "website/pages/agents.md").read_text()
    examples = re.findall(r'^```python title="server.py"\n(.*?)^```', guide, re.M | re.S)
    (source,) = [example for example in examples if "rb2.create_app()" in example]
    if variant != "direct":
        blocks = re.findall(r"^```python\n(.*?)^```", guide, re.M | re.S)
        marker = "toolsets=build_tools()" if variant == "tools" else "prompt = build_input("
        (replacement,) = [block for block in blocks if marker in block]
        source = source.replace('app.add_agent(agent, name="helpdesk")', replacement)
    path = tmp_path / "server.py"
    path.write_text(source)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    namespace = runpy.run_path(str(path))
    app = namespace["app"]
    if variant != "direct":
        assert inspect.unwrap(app.agents()["helpdesk"].fn) is namespace["handle_turn"]
    with TestClient(app.fastapi(extensions={}, db=db_conn)) as client:
        for index in range(2):
            payload = _run_payload("guide", "hello", agent="helpdesk", run_id=f"run-{index}")
            payload["messages"][0]["id"] = f"user-{index}"
            response = client.post("/agui", json=payload)
            assert response.status_code == 200
            events = _sse_events(response.text)
            assert events[-1]["type"] == "RUN_FINISHED"
            assert any(event["type"] == "TEXT_MESSAGE_CONTENT" for event in events)
