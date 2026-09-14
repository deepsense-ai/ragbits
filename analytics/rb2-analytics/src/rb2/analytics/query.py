"""A schema-grounded analytics agent. Produces a read-only Perspective query, never code or SQL."""

from __future__ import annotations

import asyncio
import json
import logging
from typing import Literal

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, model_validator

logger = logging.getLogger(__name__)
ColumnType = Literal["string", "integer", "float", "boolean", "date", "datetime"]


class QueryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: str = Field(min_length=1, max_length=4000)
    schemas: dict[str, dict[str, ColumnType]]

    @model_validator(mode="after")
    def bounded(self) -> QueryRequest:
        if not self.question.strip() or not 1 <= len(self.schemas) <= 32:
            raise ValueError("A question and between 1 and 32 tables are required")
        for name, columns in self.schemas.items():
            if not 1 <= len(name) <= 100 or not 1 <= len(columns) <= 256:
                raise ValueError("Invalid table schema")
            if any(not 1 <= len(column) <= 128 for column in columns):
                raise ValueError("Invalid column name")
        return self


class QueryFilter(BaseModel):
    model_config = ConfigDict(extra="forbid")
    column: str
    operator: Literal["==", "!=", ">", ">=", "<", "<=", "contains", "is null", "is not null"]
    value: str | float | bool | None = None


class QuerySort(BaseModel):
    model_config = ConfigDict(extra="forbid")
    column: str
    direction: Literal["asc", "desc"]


class QueryPlan(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=160)
    explanation: str = Field(max_length=2000)
    table: str
    columns: list[str] = Field(min_length=1, max_length=32)
    group_by: list[str] = Field(default_factory=list, max_length=8)
    split_by: list[str] = Field(default_factory=list, max_length=4)
    filters: list[QueryFilter] = Field(default_factory=list, max_length=20)
    sort: list[QuerySort] = Field(default_factory=list, max_length=8)
    aggregates: dict[str, Literal["sum", "avg", "count", "distinct count", "min", "max", "last"]] = Field(
        default_factory=dict
    )
    plugin: Literal["Datagrid", "Y Bar", "Y Line", "X Bar"] = "Datagrid"

    def panel(self, schemas: dict[str, dict[str, ColumnType]]) -> dict:
        schema = schemas.get(self.table)
        referenced = self.columns + self.group_by + self.split_by + list(self.aggregates)
        referenced += [item.column for item in self.filters] + [item.column for item in self.sort]
        if schema is None or any(column not in schema for column in referenced):
            raise ValueError("The generated query references an unavailable table or column")
        for column, aggregate in self.aggregates.items():
            if aggregate in {"sum", "avg"} and schema[column] not in {"integer", "float"}:
                raise ValueError("Numeric aggregation requires a numeric column")
        return {
            "title": self.title,
            "explanation": self.explanation,
            "table": self.table,
            "config": {
                "plugin": self.plugin,
                "columns": self.columns,
                "group_by": self.group_by,
                "split_by": self.split_by,
                "aggregates": self.aggregates,
                "sort": [[item.column, item.direction] for item in self.sort],
                "filter": [
                    [item.column, item.operator]
                    if item.operator in {"is null", "is not null"}
                    else [item.column, item.operator, item.value]
                    for item in self.filters
                ],
            },
        }


async def generate_query(body: QueryRequest) -> dict:
    try:
        from pydantic_ai import Agent
        from pydantic_ai.usage import UsageLimits
        from rb2.history.config import pydantic_ai_model

        agent = Agent(
            pydantic_ai_model(),
            output_type=QueryPlan,
            instructions=(
                "You are the Ragbits analytics query agent. Turn the question into a Perspective panel. "
                "Use only the supplied table and column names. Never invent data or claim to have read rows. "
                "The browser executes your query against its loaded snapshot, which may be truncated. "
                "Explain the grain, filters and aggregation. Business-prefixed tables describe historical "
                "and channel activity; dotted table names are application datasets with their own domain; other "
                "tables describe Ragbits activity. Do not combine totals across these families. "
                "Cost and tokens must not be summed over annotations or tool facts. Prefer Datagrid unless "
                "a chart was requested. If a request is only partly expressible, describe that limitation."
            ),
        )
        result = await asyncio.wait_for(
            agent.run(json.dumps(body.model_dump()), usage_limits=UsageLimits(request_limit=3)),
            20,
        )
        return result.output.panel(body.schemas)
    except (ImportError, ModuleNotFoundError) as exc:
        raise HTTPException(503, "Install rb2-analytics[agent] to enable the analytics agent") from exc
    except ValueError as exc:
        raise HTTPException(422, "The agent could not produce a valid query for these tables") from exc
    except asyncio.TimeoutError as exc:
        raise HTTPException(504, "The analytics agent timed out; try a simpler question") from exc
    except Exception as exc:
        logger.exception("Analytics query generation failed")
        raise HTTPException(503, "The analytics agent is unavailable; check the project's model configuration") from exc
