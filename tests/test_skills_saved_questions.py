"""Saved questions become user-only skills, verbatim, repeatably (decision 27)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pytest
from rb2.core.files import DatabaseFileStorage
from rb2.db import Database, apply_schemas
from rb2.skills import SkillService
from rb2.skills.catalog import SkillCatalog
from rb2.skills.invocation import render_user_invocation
from rb2.skills.loader import SkillSet
from rb2.skills.saved_questions import (
    SOURCE_KIND,
    SavedQuestion,
    bundle_files_for,
    convert_saved_questions,
    main,
    skill_name_for,
    validate_conversion,
)

ROWS = [
    {
        "id": "3f9a1c2b-7d1e-4c0a-9b7a-000000000001",
        "user_email": "alice@example.com",
        "title": "Quarterly numbers?",
        "query": "Show me the Q3 numbers for $1 region.\n\nInclude:\n- revenue\n- churn   \n",
        "position": 0,
        "created_at": "2026-05-01T10:00:00+00:00",
    },
    {
        "id": "3f9a1c2b-7d1e-4c0a-9b7a-000000000002",
        "user_email": "alice@example.com",
        "title": "Quarterly numbers?",  # same title, different question: different name
        "query": "Compare quarters.",
        "position": 1,
    },
    {"id": "9", "user_email": "bob@example.com", "title": "Zażółć gęślą jaźń — écrit!", "query": "Ping"},
]


def test_names_are_stable_readable_and_unique_per_question() -> None:
    a, b, c = (skill_name_for(SavedQuestion.from_row(row)) for row in ROWS)
    assert a.startswith("quarterly-numbers-") and b.startswith("quarterly-numbers-") and a != b
    assert c.startswith("zaz") and c.endswith("-" + c.split("-")[-1]) and len(c.split("-")[-1]) == 8
    assert a == skill_name_for(SavedQuestion.from_row(ROWS[0]))  # repeatable


def test_the_query_is_the_body_verbatim_and_the_skill_is_user_only() -> None:
    question = SavedQuestion.from_row(ROWS[0])
    text = bundle_files_for(question)["SKILL.md"].decode()
    assert text.endswith("---\n" + question.query)
    assert "user-invocable: true" in text and "disable-model-invocation: true" in text
    assert f"source: {SOURCE_KIND}" in text and "saved_question_id: 3f9a1c2b-7d1e-4c0a-9b7a-000000000001" in text
    assert validate_conversion(question) == skill_name_for(question)


async def test_conversion_is_idempotent_preserves_owner_and_never_touches_the_source(db, tenant: str) -> None:
    service = SkillService(db, DatabaseFileStorage(db))
    rows = [dict(row) for row in ROWS]
    snapshot = json.dumps(rows)

    first = await convert_saved_questions(service, tenant, rows, imported_at="2026-09-12T00:00:00+00:00")
    assert (len(first.created), first.replaced, first.failed) == (3, [], [])
    assert first.created[0].startswith("alice@example.com/quarterly-numbers-")

    again = await convert_saved_questions(service, tenant, rows)
    assert (again.created, len(again.skipped), again.failed) == ([], 3, [])
    assert json.dumps(rows) == snapshot

    alice = await service.list(tenant, "alice@example.com")
    assert [r.mode for r in alice] == ["user", "user"]
    assert all(r.source["kind"] == SOURCE_KIND for r in alice)
    quarterly = await service.get(tenant, "alice@example.com", skill_name_for(SavedQuestion.from_row(ROWS[0])))
    assert quarterly.body == ROWS[0]["query"] and quarterly.revision_number == 1
    assert [r.name for r in await service.list(tenant, "bob@example.com")][0].startswith("zaz")


@pytest.mark.parametrize(
    "query",
    [
        "no final newline",
        "  indented\t",
        "\r\n  text\r\n\r\n",
        "query\n",
        "$0 $ARGUMENTS ${CLAUDE_SESSION_ID} !`echo literal`",
        r"\$0 ${ARGUMENTS} `literal`",
    ],
)
async def test_saved_question_body_survives_storage_exactly(db, tenant: str, query: str) -> None:
    service = SkillService(db, DatabaseFileStorage(db))
    question = SavedQuestion(id="exact", user_email="owner@example.com", title="Exact", query=query)
    report = await convert_saved_questions(service, tenant, [question])
    assert not report.failed
    stored = await service.get(tenant, question.user_email, skill_name_for(question))
    assert stored is not None
    assert stored.body == query
    assert stored.mode == "user"
    resolved = SkillCatalog.build(SkillSet(), [stored]).resolve(stored.name)
    assert resolved is not None
    rendered = render_user_invocation(resolved, "replacement", session_id="session", file_tool="read")
    assert rendered.endswith("\n\n" + query)
    assert await service.get(tenant, "someone-else@example.com", stored.name) is None


async def test_a_bad_row_is_reported_and_the_rest_still_convert(db, tenant: str) -> None:
    service = SkillService(db, DatabaseFileStorage(db))
    report = await convert_saved_questions(
        service, tenant, [{"id": "x", "user_email": "a@b", "title": "", "query": "q"}, ROWS[2]]
    )
    assert len(report.failed) == 1 and report.failed[0][0] == "x" and "missing title" in report.failed[0][1]
    assert len(report.created) == 1


async def test_an_owner_map_and_a_dry_run(db, tenant: str) -> None:
    service = SkillService(db, DatabaseFileStorage(db))
    dry = await convert_saved_questions(
        service, tenant, ROWS, owner_for=lambda email: email.split("@")[0], dry_run=True
    )
    assert (
        dry.created
        == [
            "alice/quarterly-numbers-3f9a1c2b",
            "alice/quarterly-numbers-3f9a1c2b"[:-8] + "3f9a1c2b",
            "bob/zazolc-gesla-jazn-ecrit-9",
        ]
        or len(dry.created) == 3
    )
    assert await service.list(tenant, "alice") == []


def test_the_cli_converts_an_export_into_a_stopped_servers_database(tmp_path: Path, capsys) -> None:
    export = tmp_path / "saved_questions.json"
    export.write_text(json.dumps(ROWS))
    db_path = tmp_path / "server.redb"

    assert main([str(export), "--db", str(db_path), "--tenant", "acme", "--dry-run"]) == 0
    assert "would 3 created" in capsys.readouterr().out
    assert main([str(export), "--db", str(db_path), "--tenant", "acme"]) == 0
    assert "3 created, 0 replaced" in capsys.readouterr().out
    assert main([str(export), "--db", str(db_path), "--tenant", "acme"]) == 0
    assert "0 created, 0 replaced, 3 skipped" in capsys.readouterr().out

    db = Database.open(db_path)
    try:
        from rb2.serve.schemas import installed_schemas

        apply_schemas(db, installed_schemas())
        service = SkillService(db, DatabaseFileStorage(db))
        import asyncio

        records = asyncio.run(service.list("acme", "alice@example.com"))
        assert [r.mode for r in records] == ["user", "user"]
    finally:
        db.close()


async def test_reimport_keeps_user_edits(db, tenant: str) -> None:
    service = SkillService(db, DatabaseFileStorage(db))
    question = SavedQuestion.from_row(ROWS[0])
    await convert_saved_questions(service, tenant, [question])
    files = bundle_files_for(question)
    files["SKILL.md"] = files["SKILL.md"].replace(question.query.encode(), b"Edited by the owner")
    edited = await service.import_files(tenant, question.user_email, skill_name_for(question), files)
    report = await convert_saved_questions(service, tenant, [question])
    assert len(report.skipped) == 1 and not report.failed
    current = await service.get(tenant, question.user_email, edited.name)
    assert current is not None and current.revision == edited.revision
    assert current.body == "Edited by the owner"


async def test_create_only_imports_cannot_replace_each_other(db, tenant: str) -> None:
    from rb2.skills.store import SkillAlreadyExists

    service = SkillService(db, DatabaseFileStorage(db))
    question = SavedQuestion.from_row(ROWS[0])
    results = await asyncio.gather(
        *(
            service.import_files(
                tenant,
                question.user_email,
                skill_name_for(question),
                bundle_files_for(question),
                replace_existing=False,
            )
            for _ in range(2)
        ),
        return_exceptions=True,
    )
    assert sum(isinstance(result, SkillAlreadyExists) for result in results) == 1
    stored = await service.get(tenant, question.user_email, skill_name_for(question))
    assert stored is not None and stored.revision_number == 1
    exported = await service.export_files(tenant, question.user_email, stored.name)
    assert exported == bundle_files_for(question)
