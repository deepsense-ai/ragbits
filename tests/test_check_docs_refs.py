"""The docs checker's ADR-number uniqueness guard (``bin/check_docs_refs.py``)."""

from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("check_docs_refs", ROOT / "bin" / "check_docs_refs.py")
assert _spec is not None and _spec.loader is not None
check_docs_refs = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(check_docs_refs)


def _records(adr_dir: Path, *names: str) -> None:
    for name in names:
        (adr_dir / name).write_text("# A decision\n", encoding="utf-8")


def test_distinct_numbers_pass(tmp_path: Path) -> None:
    _records(tmp_path, "0001-one.md", "0002-two.md", "README.md", "renumbered-records.md")

    assert check_docs_refs.check_unique_adr_numbers(tmp_path) == []


def test_a_shared_number_is_reported_once_with_every_record(tmp_path: Path) -> None:
    _records(tmp_path, "0007-b.md", "0007-a.md", "0007-c.md", "0008-other.md")

    problems = check_docs_refs.check_unique_adr_numbers(tmp_path)

    assert problems == ["docs/adr/: ADR 0007 is taken by 3 records: 0007-a.md, 0007-b.md, 0007-c.md"]


def test_each_duplicated_number_is_its_own_problem(tmp_path: Path) -> None:
    _records(tmp_path, "0003-x.md", "0003-y.md", "0004-x.md", "0004-y.md", "0005-z.md")

    problems = check_docs_refs.check_unique_adr_numbers(tmp_path)

    assert [p.split(" is taken")[0] for p in problems] == ["docs/adr/: ADR 0003", "docs/adr/: ADR 0004"]


def test_the_repository_record_has_unique_numbers() -> None:
    assert check_docs_refs.check_unique_adr_numbers() == []
