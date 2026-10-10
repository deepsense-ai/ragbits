"""``rb2-onboarding`` (ADR 0149): release notes for *What's new* and the tour milestone."""

from __future__ import annotations

from pathlib import Path

import pytest
import rb2
import rb2.onboarding
from fastapi.testclient import TestClient
from rb2.onboarding.store import MILESTONES, erase_tenant
from rb2.web import WebChannel


@pytest.fixture
def signed_in(tenant, monkeypatch):
    monkeypatch.setenv("RAGBITS_TENANT_ID", tenant)
    monkeypatch.setenv("RAGBITS_AUTH_DISABLED", "1")
    monkeypatch.setenv("RAGBITS_USER_ID", "alice")


def serve(db, **declared) -> TestClient:
    app = rb2.create_app()
    rb2.onboarding.register(app, **declared)
    return TestClient(
        app.fastapi(db=db, extensions={"web": WebChannel().extension(), "onboarding": rb2.onboarding.extension()})
    )


def write(directory: Path, name: str, text: str) -> None:
    (directory / name).write_text(text, encoding="utf-8")


# --- off until declared ------------------------------------------------------------------------


def test_an_undeclared_feature_is_announced_empty_and_serves_nothing(db_conn, signed_in):
    with serve(db_conn) as client:
        assert client.get("/api/config").json()["features"]["onboarding"] == {}
        assert client.get("/api/onboarding/release-notes/latest").status_code == 404
        assert client.get("/api/onboarding/tour").status_code == 404
        assert client.post("/api/onboarding/tour/completed").status_code == 404


def test_each_feature_is_declared_on_its_own(tmp_path, db_conn, signed_in):
    with serve(db_conn, tour=True) as client:
        assert client.get("/api/config").json()["features"]["onboarding"] == {"tour": True, "release_notes": False}
        assert client.get("/api/onboarding/release-notes/latest").status_code == 404
    with serve(db_conn, release_notes=tmp_path) as client:
        assert client.get("/api/config").json()["features"]["onboarding"] == {"tour": False, "release_notes": True}
        assert client.get("/api/onboarding/tour").status_code == 404


# --- release notes -----------------------------------------------------------------------------


def test_the_newest_note_is_served_with_its_title_and_never_cached(tmp_path, db_conn, signed_in):
    write(tmp_path, "2026-09-01.md", "Older.")
    write(
        tmp_path,
        "2026-09-30-hotel-prices.md",
        "---\ntitle: Hotel prices in every answer\n---\n\nFares now show **hotels**.",
    )
    with serve(db_conn, release_notes=tmp_path) as client:
        response = client.get("/api/onboarding/release-notes/latest")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "id": "2026-09-30-hotel-prices",
        "title": "Hotel prices in every answer",
        "markdown": "Fares now show **hotels**.",
    }


def test_a_title_falls_back_to_the_slug_then_the_date(tmp_path, db_conn, signed_in):
    write(tmp_path, "2026-09-30-saved-searches.md", "Body.")
    with serve(db_conn, release_notes=tmp_path) as client:
        assert client.get("/api/onboarding/release-notes/latest").json()["title"] == "Saved searches"
    write(tmp_path, "2026-10-01.md", "Body.")
    with serve(db_conn, release_notes=tmp_path) as client:
        assert client.get("/api/onboarding/release-notes/latest").json()["title"] == "Release of 2026-10-01"


def test_an_empty_directory_is_a_204_and_a_note_added_later_is_published_without_a_restart(
    tmp_path, db_conn, signed_in
):
    with serve(db_conn, release_notes=tmp_path) as client:
        response = client.get("/api/onboarding/release-notes/latest")
        assert response.status_code == 204
        assert response.headers["cache-control"] == "no-store"
        write(tmp_path, "2026-09-30.md", "New.")
        assert client.get("/api/onboarding/release-notes/latest").json()["id"] == "2026-09-30"


@pytest.mark.parametrize(
    ("name", "text", "complaint"),
    [
        ("README.md", "Every Markdown file is a release.", "YYYY-MM-DD"),
        ("september.md", "Body.", "YYYY-MM-DD"),
        ("2026-02-30.md", "Body.", "2026-02-30"),
        ("2026-09-30-Hotel_Prices.md", "Body.", "YYYY-MM-DD"),
        ("2026-09-30.md", "---\ntitle: never closed\n", "never closed"),
        ("2026-09-30.md", "---\njust words\n---\nBody.", "key: value"),
    ],
)
def test_a_malformed_directory_fails_the_app_at_startup(tmp_path, name, text, complaint):
    write(tmp_path, name, text)
    with pytest.raises(ValueError, match=complaint):
        rb2.onboarding.register(rb2.create_app(), release_notes=tmp_path)


def test_a_missing_directory_fails_the_app_at_startup(tmp_path):
    with pytest.raises(ValueError, match="does not exist"):
        rb2.onboarding.register(rb2.create_app(), release_notes=tmp_path / "missing")


def test_a_note_that_went_bad_after_startup_is_skipped_for_the_one_before_it(tmp_path, db_conn, signed_in):
    write(tmp_path, "2026-09-01.md", "Fine.")
    with serve(db_conn, release_notes=tmp_path) as client:
        write(tmp_path, "2026-09-30.md", "---\nbroken\n")
        write(tmp_path, "2026-09-29-x.md", "---\nalso: broken")
        write(tmp_path, "2026-02-30.md", "An impossible date added since startup.")
        assert client.get("/api/onboarding/release-notes/latest").json()["id"] == "2026-09-01"


def test_a_note_dated_in_the_future_waits_for_its_day(tmp_path):
    from datetime import date

    from rb2.onboarding.release_notes import latest_release_note

    write(tmp_path, "2026-09-01.md", "Out now.")
    write(tmp_path, "2026-12-01-launch.md", "Written ahead.")
    assert latest_release_note(tmp_path, today=lambda: date(2026, 10, 1)).id == "2026-09-01"
    assert latest_release_note(tmp_path, today=lambda: date(2026, 12, 1)).id == "2026-12-01-launch"


def test_windows_line_endings_and_blank_frontmatter_lines_read_like_any_note(tmp_path):
    from rb2.onboarding.release_notes import read_release_note

    (tmp_path / "2026-09-30.md").write_bytes(b"---\r\ntitle: Hotels\r\n\r\n---\r\n\r\nBody.\r\n")
    note = read_release_note(tmp_path / "2026-09-30.md")
    assert note.title == "Hotels"
    assert note.markdown == "Body.\n"


def test_a_quoted_frontmatter_title_reads_without_its_quotes(tmp_path):
    from rb2.onboarding.release_notes import read_release_note

    (tmp_path / "2026-09-30.md").write_text('---\ntitle: "Hotels: now priced"\n---\nBody.\n')
    (tmp_path / "2026-10-01.md").write_text("---\ntitle: 'It's here'\n---\nBody.\n")
    assert read_release_note(tmp_path / "2026-09-30.md").title == "Hotels: now priced"
    assert read_release_note(tmp_path / "2026-10-01.md").title == "It's here"


# --- the tour milestone ------------------------------------------------------------------------


def test_a_first_time_user_has_not_finished_the_tour_and_finishing_it_sticks(db_conn, signed_in):
    with serve(db_conn, tour=True) as client:
        assert client.get("/api/onboarding/tour").json() == {"completed": False}
        assert client.post("/api/onboarding/tour/completed").status_code == 204
        assert client.get("/api/onboarding/tour").json() == {"completed": True}


def test_finishing_again_keeps_the_first_time(db_conn, tenant, signed_in):
    with serve(db_conn, tour=True) as client:
        client.post("/api/onboarding/tour/completed")
        with db_conn.read() as view:
            first = view.get(MILESTONES, (tenant, "alice"))
        client.post("/api/onboarding/tour/completed")
        with db_conn.read() as view:
            again = view.get(MILESTONES, (tenant, "alice"))
    assert first is not None
    assert again == first


def test_the_milestone_is_per_person(db_conn, signed_in, monkeypatch):
    with serve(db_conn, tour=True) as client:
        client.post("/api/onboarding/tour/completed")
    monkeypatch.setenv("RAGBITS_USER_ID", "bob")
    with serve(db_conn, tour=True) as client:
        assert client.get("/api/onboarding/tour").json() == {"completed": False}


def test_erasing_a_tenant_takes_its_milestones(db_conn, tenant, signed_in):
    with serve(db_conn, tour=True) as client:
        client.post("/api/onboarding/tour/completed")
    with db_conn.write_sync(MILESTONES.module_id) as txn:
        assert erase_tenant(txn, tenant) == {MILESTONES.name: 1}
    with db_conn.read() as view:
        assert view.get(MILESTONES, (tenant, "alice")) is None
