"""A turn's files into its Slack thread (``rb2.slack.delivery``): read only through the runtime's own
authorization as the principal the turn ran as, bounded in number, size and type — a large file is
never loaded — and every file that stays out has a reason; a URL is never what is delivered."""

from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

from rb2.slack.delivery import MAX_FILES, Undelivered, deliver_files, safe_filename
from rb2.slack.renderer import ARTIFACT_EVENT, IMAGE_EVENT, ProducedFile, ReplyTarget

TARGET = ReplyTarget(team_id="T1", channel_id="C1", thread_ts="1.0", user_id="U1")
OWNER = SimpleNamespace(tenant_key="t", user_id="location-1")
SOMEONE_ELSE = SimpleNamespace(tenant_key="t", user_id="person-2")
SHA = "a" * 64


@dataclass
class Row:
    owner: str
    mime_type: str
    size: int
    data: bytes


class FakeFiles:
    """The files extension's service: answers only for the file's owner, as ``FilesService`` does."""

    def __init__(self, rows: dict[str, Row]) -> None:
        self.rows, self.downloads = rows, []

    async def owned(self, principal, file_id):
        row = self.rows.get(file_id)
        return row if row is not None and row.owner == principal.user_id else None

    async def download(self, principal, file_id):
        self.downloads.append(file_id)
        row = await self.owned(principal, file_id)
        return (row, row.data) if row is not None else None


class FakeRuntime:
    def __init__(self, files: FakeFiles | None = None, blobs: dict | None = None) -> None:
        self.extensions = {"files": SimpleNamespace(hooks=SimpleNamespace(service=files))} if files else {}
        self.blobs, self.blob_reads = blobs or {}, []

    async def read_blob(self, principal, blob_id):
        self.blob_reads.append((principal.user_id, blob_id))
        found = self.blobs.get(blob_id)
        return found if found is not None and principal.user_id == OWNER.user_id else None


class Uploader:
    def __init__(self, fail: bool = False) -> None:
        self.uploads, self.fail = [], fail

    async def upload_data(self, *, channel, thread_ts, data, filename, title):
        if self.fail:
            raise RuntimeError("missing_scope")
        self.uploads.append({"channel": channel, "thread_ts": thread_ts, "data": data, "filename": filename})


def generated(file_id: str, name: str = "report.pdf") -> ProducedFile:
    return ProducedFile(name, "application/pdf", file_id)


async def test_a_generated_file_is_read_as_the_turns_principal_and_put_in_the_thread():
    files = FakeFiles({"f1": Row(OWNER.user_id, "application/pdf", 3, b"pdf")})
    uploader = Uploader()
    (outcome,) = await deliver_files(FakeRuntime(files), OWNER, uploader, TARGET, [generated("f1")])
    assert outcome.delivered and outcome.note is None
    assert uploader.uploads == [{"channel": "C1", "thread_ts": "1.0", "data": b"pdf", "filename": "report.pdf"}]


async def test_a_file_the_principal_may_not_read_is_not_delivered():
    files = FakeFiles({"f1": Row(OWNER.user_id, "application/pdf", 3, b"pdf")})
    uploader = Uploader()
    (outcome,) = await deliver_files(FakeRuntime(files), SOMEONE_ELSE, uploader, TARGET, [generated("f1")])
    assert outcome.reason is Undelivered.UNAVAILABLE and uploader.uploads == []
    assert "kept with this conversation in the project" in (outcome.note or "")


async def test_a_large_file_is_refused_on_its_declared_size_before_a_byte_is_read():
    files = FakeFiles({"f1": Row(OWNER.user_id, "application/pdf", 50 * 1024 * 1024, b"")})
    (outcome,) = await deliver_files(FakeRuntime(files), OWNER, Uploader(), TARGET, [generated("f1")])
    assert outcome.reason is Undelivered.TOO_LARGE and files.downloads == []


async def test_active_content_is_never_put_in_a_thread():
    files = FakeFiles({"f1": Row(OWNER.user_id, "text/html", 10, b"<script>")})
    svg = ProducedFile("chart.svg", "image/svg+xml", "art-1", ARTIFACT_EVENT, blob_id=SHA)
    runtime = FakeRuntime(files, blobs={SHA: (b"<svg onload=x>", "image/svg+xml")})
    uploader = Uploader()
    outcomes = await deliver_files(runtime, OWNER, uploader, TARGET, [generated("f1", "page.html"), svg])
    assert [o.reason for o in outcomes] == [Undelivered.TYPE, Undelivered.TYPE] and uploader.uploads == []


async def test_an_artifact_is_read_by_its_blob_and_an_outside_url_names_nothing():
    runtime = FakeRuntime(blobs={SHA: (b"\x89PNG", "image/png")})
    uploader = Uploader()
    artifact = ProducedFile("chart.png", "image/png", "art-1", ARTIFACT_EVENT, blob_id=SHA)
    outside = ProducedFile("an image", "image/*", "img-1", IMAGE_EVENT, blob_id=None)
    outcomes = await deliver_files(runtime, OWNER, uploader, TARGET, [artifact, outside])
    assert [o.delivered for o in outcomes] == [True]  # the outside image is not even attempted
    assert runtime.blob_reads == [(OWNER.user_id, SHA)]
    assert uploader.uploads[0]["data"] == b"\x89PNG"


async def test_only_the_first_few_files_go_and_the_rest_say_why():
    rows = {f"f{i}": Row(OWNER.user_id, "text/csv", 1, b"x") for i in range(MAX_FILES + 2)}
    outcomes = await deliver_files(
        FakeRuntime(FakeFiles(rows)), OWNER, Uploader(), TARGET, [generated(f"f{i}", f"{i}.csv") for i in range(7)]
    )
    assert [o.reason for o in outcomes] == [None] * MAX_FILES + [Undelivered.TOO_MANY] * 2


async def test_a_refused_upload_or_a_client_without_uploads_is_a_reason_not_a_failure():
    files = FakeFiles({"f1": Row(OWNER.user_id, "application/pdf", 3, b"pdf")})
    (refused,) = await deliver_files(FakeRuntime(files), OWNER, Uploader(fail=True), TARGET, [generated("f1")])
    (no_uploads,) = await deliver_files(FakeRuntime(files), OWNER, object(), TARGET, [generated("f1")])
    assert refused.reason is no_uploads.reason is Undelivered.UPLOAD_FAILED
    (no_service,) = await deliver_files(FakeRuntime(), OWNER, Uploader(), TARGET, [generated("f1")])
    assert no_service.reason is Undelivered.UNAVAILABLE


def test_a_produced_files_name_is_a_plain_file_name():
    assert safe_filename("../../etc/passwd") == "passwd"
    assert safe_filename("report <final>.pdf") == "report _final_.pdf"
    assert safe_filename("...") == "file"


async def test_a_note_names_the_file_escaped():
    files = FakeFiles({"f1": Row(OWNER.user_id, "application/zip", 3, b"zip")})
    (outcome,) = await deliver_files(FakeRuntime(files), OWNER, Uploader(), TARGET, [generated("f1", "<!channel>.zip")])
    assert "<!channel>" not in (outcome.note or "") and "&lt;!channel&gt;" in (outcome.note or "")
