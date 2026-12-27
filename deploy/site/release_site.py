#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["markdown==3.10.3", "packaging"]
# ///
"""Render a public Ragbits tag with a small, immutable PyPI link index."""

import argparse
import concurrent.futures
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from urllib.parse import urlsplit

REPO = "deepsense-ai/ragbits"
ORIGIN = "https://ragbits.dev"
ROOT = Path(__file__).resolve().parents[2]


def fetch(url):
    return json.loads(
        subprocess.check_output(["curl", "-q", "--proto", "=https", "-fsSL", "--retry", "3", "--max-time", "60", url])
    )


def github_assets(tag, revision):
    if fetch(f"https://api.github.com/repos/{REPO}/commits/{tag}")["sha"] != revision:
        raise ValueError("Local release tag differs from GitHub")
    release = fetch(f"https://api.github.com/repos/{REPO}/releases/tags/{tag}")
    if release["draft"] or release["tag_name"] != tag:
        raise ValueError("Expected a published release")
    assets = {}
    for item in release["assets"]:
        name = item["name"]
        digest = item["digest"] or ""
        if name in assets or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError(f"Bad release asset: {name}")
        assets[name] = digest.removeprefix("sha256:")
    return assets


def wheel_links(name, version, assets, wheel_kind, platforms):
    data = fetch(f"https://pypi.org/pypi/{name}/{version}/json")
    links = []
    kinds = set()
    for entry in data["urls"]:
        if entry["packagetype"] != "bdist_wheel":
            continue
        file, url, digest = entry["filename"], entry["url"], entry["digests"]["sha256"]
        parsed = urlsplit(url)
        if (
            parsed.scheme != "https"
            or parsed.netloc != "files.pythonhosted.org"
            or parsed.query
            or parsed.fragment
            or not parsed.path.endswith("/" + file)
            or entry["yanked"]
            or assets.get(file) != digest
        ):
            raise ValueError(f"Unverified PyPI wheel: {file}")
        project, wheel_version, kind = wheel_kind(Path(file))
        if project != name or str(wheel_version) != version or kind in kinds:
            raise ValueError(f"Unexpected wheel: {file}")
        kinds.add(kind)
        links.append((url + "#sha256=" + digest, file))
    if kinds != (platforms if name == "rb2-db" else {"portable"}):
        raise ValueError(f"Incomplete wheel set for {name}")
    return sorted(links)


def render(source, out, tag, revision, assets):
    sys.path.insert(0, str(source / "bin"))
    import build_site
    import build_website
    import release_packages

    version = tag[1:]
    projects = build_site.workspace_projects()
    if not projects or any(p["version"] != version for _, p in projects.values()):
        raise ValueError("Workspace version does not match release")
    pages = build_website.build(out, source_ref=revision, dist_url=ORIGIN)
    init = out / "init"
    # A saved installer must also work for tags that predate the version endpoint.
    template = (ROOT / "website/init").read_text()
    init.write_text(template.replace("@DIST_URL@", ORIGIN).replace("@ARTIFACT_SOURCE@", "github"))
    subprocess.run(["bash", "-n", init], check=True)
    (out / "version").write_text(version + "\n")
    (out / "revision.txt").write_text(revision + "\n")
    index = out / "simple"
    index.mkdir()
    names = sorted(projects)
    (index / "index.html").write_text(build_site.page("Simple index", [(n + "/", n) for n in names]))

    def write_project(name):
        links = wheel_links(name, version, assets, release_packages.wheel_kind, release_packages.PLATFORMS)
        (index / name).mkdir()
        (index / name / "index.html").write_text(build_site.page("Links for " + name, links))
        return len(links)

    with concurrent.futures.ThreadPoolExecutor(6) as pool:
        wheels = sum(pool.map(write_project, names))
    catalog = build_site.catalog({name: [] for name in names})
    (out / "extensions.json").write_text(json.dumps({"extensions": catalog}, indent=2) + "\n")
    files = ["chat.tar.gz", *("ragbits-" + platform for platform in build_site.PLATFORMS)]
    (out / "SHA256SUMS").write_text("".join(f"{assets[name]}  {name}\n" for name in files))
    snapshot = out / "versions" / tag
    shutil.copytree(index, snapshot / "simple")
    # The build writes recipes.txt from the tag's recipes. Older tags have none, and the installer copes.
    (out / "recipes.txt").touch()
    for name in ("SHA256SUMS", "extensions.json", "recipes.txt"):
        shutil.copyfile(out / name, snapshot / name)
    print(f"{tag} ({revision}): {pages} pages, {len(names)} packages, {wheels} PyPI wheels, {len(files)} GitHub assets")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag")
    parser.add_argument("--repo", type=Path, default=ROOT, help="Local ragbits repository with the release tag")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    if not re.fullmatch(r"v2\.\d+\.\d+(rc\d+)?", args.tag):
        parser.error("Expected a v2 release tag")
    if args.out.exists():
        parser.error("Use a fresh output directory")
    git = ["git", "-C", str(args.repo), "rev-parse", "--verify", f"refs/tags/{args.tag}^{{commit}}"]
    revision = subprocess.check_output(git, text=True).strip()
    assets = github_assets(args.tag, revision)
    # Older tags have no recipes, and git archive refuses a path that is not there.
    listing = ["git", "-C", args.repo, "ls-tree", "--name-only", revision, "recipes"]
    recipes = subprocess.check_output(listing, text=True).split()
    # Export the selected tag without local build products or credentials.
    with tempfile.TemporaryDirectory() as work:
        source = Path(work) / "src"
        with tempfile.TemporaryFile() as archive:
            subprocess.run(
                [
                    "git",
                    "-C",
                    args.repo,
                    "archive",
                    revision,
                    "bin",
                    "website",
                    "skills",
                    "contract",
                    "core",
                    "adapters",
                    "channels",
                    "extensions",
                    "pyproject.toml",
                    *recipes,
                ],
                stdout=archive,
                check=True,
            )
            archive.seek(0)
            with tarfile.open(fileobj=archive) as tar:
                if any(not (m.isfile() or m.isdir()) for m in tar):
                    raise ValueError("Unexpected link in release source")
                tar.extractall(source, filter="data")
        public = Path(work) / "public"
        render(source, public, args.tag, revision, assets)
        shutil.copytree(public, args.out)


if __name__ == "__main__":
    main()
