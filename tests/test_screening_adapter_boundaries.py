"""Strict policy refuses opaque SDK execution before tool side effects."""

import importlib

import pytest


@pytest.mark.parametrize(
    "module, name",
    [
        ("rb2.adapters.openai.adapter", "OpenAIFunctionAdapter"),
        ("rb2.adapters.pydantic.adapter", "PydanticFunctionAdapter"),
        ("rb2.adapters.ragbits.adapter", "RagbitsFunctionAdapter"),
        ("rb2.adapters.ragbits.chat_interface", "RagbitsChatAdapter"),
    ],
)
async def test_opaque_function_and_chat_paths_are_refused_before_execution(module, name, monkeypatch):
    monkeypatch.delenv("RAGBITS_SCREENING_FAILURE_POLICY", raising=False)
    cls = getattr(importlib.import_module(module), name)
    adapter = cls.__new__(cls)
    with pytest.raises(ValueError, match="native SDK"):
        await anext(adapter._stream(None))


async def test_pydantic_native_tool_is_refused_before_it_runs(monkeypatch):
    from pydantic_ai import Agent
    from pydantic_ai.models.test import TestModel
    from rb2.adapters.pydantic import PydanticAgentAdapter

    monkeypatch.delenv("RAGBITS_SCREENING_FAILURE_POLICY", raising=False)

    def native() -> str:
        raise AssertionError("must not execute")

    adapter = PydanticAgentAdapter(agent=Agent(TestModel(), tools=[native]))
    with pytest.raises(ValueError, match="native SDK"):
        await anext(adapter._stream(None))


async def test_claude_native_allowlist_is_refused(monkeypatch):
    from rb2.adapters.claude.adapter import ClaudeAgentAdapter

    monkeypatch.delenv("RAGBITS_SCREENING_FAILURE_POLICY", raising=False)
    adapter = ClaudeAgentAdapter(model="test", allowed_tools=["Bash"])
    with pytest.raises(ValueError, match="native SDK"):
        await anext(adapter._stream(None))


def test_pi_builtin_tools_are_refused(monkeypatch):
    from rb2.adapters.pi.adapter import PiAgentAdapter

    monkeypatch.delenv("RAGBITS_SCREENING_FAILURE_POLICY", raising=False)
    adapter = PiAgentAdapter(tools=["bash"])
    with pytest.raises(ValueError, match="native SDK"):
        adapter._command(None, None, None)
