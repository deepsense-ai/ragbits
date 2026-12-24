from pathlib import Path

from ragbits.core.sources.local import LocalFileSource

TEST_FILE_PATH = Path(__file__)


async def test_local_source_fetch():
    source = LocalFileSource(path=TEST_FILE_PATH)

    path = await source.fetch()

    assert path == TEST_FILE_PATH


async def test_local_source_list_sources():
    example_files = TEST_FILE_PATH.parent.parent.parent / "assets" / "md"

    sources = await LocalFileSource.list_sources(example_files, file_pattern="*.md")

    assert sum(1 for _ in sources) == 2
    assert all(isinstance(source, LocalFileSource) for source in sources)
    assert all(source.path.suffix == ".md" for source in sources)


async def test_local_source_list_sources_skips_directories(tmp_path: Path):
    (tmp_path / "notes.txt").write_text("notes")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "guide.txt").write_text("guide")

    top_level = await LocalFileSource.list_sources(tmp_path)
    recursive = await LocalFileSource.list_sources(tmp_path, file_pattern="**/*")

    assert [source.path for source in top_level] == [tmp_path / "notes.txt"]
    assert {source.path for source in recursive} == {tmp_path / "notes.txt", tmp_path / "docs" / "guide.txt"}
