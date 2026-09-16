"""Query plans stay within the supplied schema and cannot execute arbitrary code."""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError
from rb2.analytics.access import require_launcher_read
from rb2.analytics.query import QueryPlan, QueryRequest

SCHEMAS = {"turns": {"agent": "string", "total_tokens": "integer"}}


def test_grouped_query_uses_real_columns():
    plan = QueryPlan(
        title="Tokens per agent",
        explanation="Sum tokens for each agent",
        table="turns",
        columns=["total_tokens"],
        group_by=["agent"],
        aggregates={"total_tokens": "sum"},
        sort=[{"column": "total_tokens", "direction": "desc"}],
    )
    assert plan.panel(SCHEMAS)["config"] == {
        "plugin": "Datagrid",
        "columns": ["total_tokens"],
        "group_by": ["agent"],
        "split_by": [],
        "aggregates": {"total_tokens": "sum"},
        "sort": [["total_tokens", "desc"]],
        "filter": [],
    }


@pytest.mark.parametrize(
    "changes",
    [
        {"table": "users"},
        {"columns": ["secret"]},
        {"group_by": ["unknown"]},
        {"aggregates": {"agent": "sum"}},
        {"filters": [{"column": "missing", "operator": "==", "value": 1}]},
    ],
)
def test_unknown_references_and_invalid_aggregations_rejected(changes):
    values = dict(title="Query", explanation="", table="turns", columns=["total_tokens"])
    values.update(changes)
    with pytest.raises(ValueError):
        QueryPlan(**values).panel(SCHEMAS)


def test_code_and_blank_requests_rejected():
    with pytest.raises(ValidationError):
        QueryPlan(title="Query", explanation="", table="turns", columns=["agent"], expressions={"x": "code"})
    with pytest.raises(ValidationError):
        QueryRequest(question="  ", schemas=SCHEMAS)


async def test_agent_generates_validated_panel_without_live_model(monkeypatch):
    import pydantic_ai
    from pydantic_ai.models.test import TestModel
    from rb2.analytics.query import generate_query

    real_agent = pydantic_ai.Agent
    model = TestModel(
        custom_output_args={
            "title": "Tokens",
            "explanation": "Sum by agent",
            "table": "turns",
            "columns": ["total_tokens"],
            "group_by": ["agent"],
        }
    )
    monkeypatch.setattr(pydantic_ai, "Agent", lambda *args, **kwargs: real_agent(model, **kwargs))
    panel = await generate_query(QueryRequest(question="Tokens by agent", schemas=SCHEMAS))
    assert panel["config"]["group_by"] == ["agent"]
    assert panel["table"] == "turns"
