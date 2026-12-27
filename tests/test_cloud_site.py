"""Contract checks for the private installer site. No cloud credentials required."""

import io
import json
import tarfile
from pathlib import Path

import pytest


@pytest.fixture
def cloud(monkeypatch):
    pytest.importorskip("markdown")
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1] / "bin"))
    import cloud_site

    return cloud_site


def test_catalog_imports_match_workspace(cloud):
    import build_site

    projects = build_site.workspace_projects()
    catalog = {row["name"]: row["module"] for row in build_site.catalog(dict.fromkeys(projects, []))}
    assert catalog["rb2"] == "rb2"
    assert catalog["rb2-db"] == "rb2.db"
    assert catalog["rb2-adapters-pydantic"] == "rb2.adapters.pydantic"
    assert catalog["rb2-auth-google"] == "rb2.auth_google"
    assert catalog["rb2-feedback"] == "rb2.feedback"


def test_site_artifact(cloud, tmp_path, monkeypatch):
    artifact = tmp_path / "site"
    for folder in ("cli", "chat", "wheels"):
        (artifact / folder).mkdir(parents=True)
    (artifact / "revision.txt").write_text("revision")
    (artifact / "secret").write_text("never upload this")
    (artifact / "wheels/rb2-0.1.0-py3-none-any.whl").write_bytes(b"wheel")
    with pytest.raises(ValueError, match="exact commit"):
        cloud.stage(artifact, tmp_path / "wrong", "other")
    with pytest.raises(ValueError, match="Missing"):
        cloud.stage(artifact, tmp_path / "missing", "revision")
    monkeypatch.setattr(cloud, "check", lambda *args, **kwargs: None)
    for platform in cloud.PLATFORMS:
        arm = platform.endswith("aarch64")
        if platform.startswith("macos"):
            header = b"\xcf\xfa\xed\xfe" + (0x0100000C if arm else 0x01000007).to_bytes(4, "little")
        else:
            header = b"\x7fELF\x02\x01" + bytes(12) + (183 if arm else 62).to_bytes(2, "little")
        (artifact / "cli" / f"ragbits-{platform}").write_bytes(header)
    with tarfile.open(artifact / "chat/chat.tar.gz", "w:gz") as chat:
        for name, content in [("index.html", b"page"), ("ragbits-ui.json", b'{"runtimeApi":1}')]:
            info = tarfile.TarInfo(name)
            info.size = len(content)
            chat.addfile(info, io.BytesIO(content))
    dest = tmp_path / "filtered"
    cloud.stage(artifact, dest, "revision")
    assert not list(dest.rglob("secret"))
    assert "#sha256=" in (dest / "public/simple/rb2/index.html").read_text()
    assert json.loads((dest / "public/extensions.json").read_text())["extensions"][0]["module"] == "rb2"
    (artifact / "cli/ragbits-linux-aarch64").write_bytes(b"not an executable")
    with pytest.raises(ValueError, match="architecture"):
        cloud.stage(artifact, tmp_path / "bad", "revision")


def test_apple_wheel_inputs(cloud, tmp_path):
    import cloud_packages

    source = tmp_path / "apple"
    source.mkdir()
    for arch in ("arm64", "x86_64"):
        (source / f"rb2_db-0.1.0-cp310-abi3-macosx_11_0_{arch}.whl").touch()
    cloud_packages.stage_macos(tmp_path, source)
    assert len(list((tmp_path / "macos").iterdir())) == 2
    (source / "rb2_db-0.1.0-cp310-abi3-macosx_11_0_arm64.whl").unlink()
    second = tmp_path / "other"
    second.mkdir()
    with pytest.raises(ValueError, match="one rb2-db wheel"):
        cloud_packages.stage_macos(second, source)


def test_bucket_release_contains_only_public_files(cloud, tmp_path, monkeypatch):
    def stage(site, dest, revision):
        import shutil

        (dest / "bin").mkdir()
        for name in ("bin/build_website.py", "bin/recipe_files.py", "bin/recipe_pages.py", "pyproject.toml"):
            shutil.copyfile(cloud.REPO / name, dest / name)
        shutil.copytree(cloud.REPO / "website", dest / "website")
        (dest / "private").write_text("build inputs")
        for directory in ("cli", "chat", "wheels"):
            path = dest / "public" / directory
            path.mkdir(parents=True)
            (path / "download").write_bytes(b"test")

    monkeypatch.setattr(cloud, "stage", stage)
    output = tmp_path / "release"
    revision = "a" * 40
    cloud.render(tmp_path, output, revision, "https://example.org")
    assert not (output / "private").exists()
    assert "https://example.org/init" in (output / "init").read_text()
    assert revision in (output / "agents.html").read_text()
    assert (output / "SHA256SUMS").read_text().splitlines() == [
        f"{cloud.sha256(output / folder / 'download')}  {folder}/download" for folder in ("chat", "cli", "wheels")
    ]
    with pytest.raises(FileExistsError):
        cloud.render(tmp_path, output, revision, "https://example.org")
