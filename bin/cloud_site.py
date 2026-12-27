#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["packaging", "markdown==3.10.3"]
# ///
"""Render a static release or build a Cloud Run image from a Packages site artifact."""

import argparse
import json
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

from build_site import PLATFORMS, REPO, catalog, sha256, write_index
from build_website import installer_origin
from release_packages import check


def stage(site: Path, dest: Path, revision: str) -> None:
    """Only copy the downloads. Regenerate the catalog and hash-pinned index from the validated wheels."""
    if (site / "revision.txt").read_text().strip() != revision:
        raise ValueError("Check out the exact commit that produced the site artifact")
    if any(p.is_symlink() for p in site.rglob("*")):
        raise ValueError("Symlink in site artifact")
    check(site / "wheels", wheels_only=True)
    public = dest / "public"
    (public / "cli").mkdir(parents=True)
    (public / "chat").mkdir()
    (public / "revision.txt").write_text(revision + "\n")
    for platform in PLATFORMS:
        path = site / "cli" / f"ragbits-{platform}"
        with path.open("rb") as binary:
            header = binary.read(20)
        if platform.startswith("macos-"):
            cpu = 0x0100000C if platform.endswith("aarch64") else 0x01000007
            valid = header[:4] == b"\xcf\xfa\xed\xfe" and int.from_bytes(header[4:8], "little") == cpu
        else:
            cpu = 183 if platform.endswith("aarch64") else 62
            valid = header[:6] == b"\x7fELF\x02\x01" and int.from_bytes(header[18:20], "little") == cpu
        if not valid:
            raise ValueError(f"Wrong executable format or architecture for {path.name}")
        target = public / "cli" / path.name
        shutil.copyfile(path, target)
        target.chmod(0o755)
    chat = site / "chat/chat.tar.gz"
    with tarfile.open(chat, "r:gz") as archive:
        for member in archive:
            if (
                not (member.isfile() or member.isdir())
                or Path(member.name).is_absolute()
                or ".." in Path(member.name).parts
            ):
                raise ValueError(f"Unsafe chat archive entry: {member.name}")
        manifest = archive.extractfile("ragbits-ui.json")
        if not archive.getmember("index.html").size or not manifest or json.load(manifest).get("runtimeApi") != 1:
            raise ValueError("Chat host does not support extension modules")
    shutil.copyfile(chat, public / "chat/chat.tar.gz")
    wheels = write_index(public, list((site / "wheels").glob("*.whl")))
    (public / "extensions.json").write_text(json.dumps({"extensions": catalog(wheels)}, indent=2) + "\n")
    # Keep ignored files, developer credentials and unrelated sources out of the upload.
    paths = ["website", "skills", "contract", "recipes", "bin/build_website.py", "bin/recipe_files.py", "deploy/site"]
    # The recipe pages show agents the lines that connect a recipe, from the launcher's templates.
    paths += ["bin/recipe_pages.py", "launcher/ragbits/assets/templates"]
    paths.append("pyproject.toml")  # its version decides which recipes are offered
    for name in subprocess.check_output(["git", "ls-files", "-z", "--", *paths], cwd=REPO, text=True).split("\0"):
        if not name:
            continue
        source = REPO / name
        if source.is_symlink():
            raise ValueError(f"Unexpected symlink: {name}")
        target = dest / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
    for name in ("Dockerfile", "nginx.conf"):
        shutil.copyfile(dest / "deploy/site" / name, dest / name)
    (dest / ".gcloudignore").write_text("# Only selected inputs are staged.\n")
    (dest / ".dockerignore").write_text("*\n!nginx.conf\n!public/\n")


def render(site: Path, output: Path, revision: str, origin: str) -> None:
    """Prepare a fresh bucket prefix with only public files, including all installer downloads."""
    if output.exists():
        raise FileExistsError(output)
    origin = installer_origin(origin)
    if not origin.startswith("https://"):
        raise ValueError("The installer requires a canonical HTTPS origin")
    with tempfile.TemporaryDirectory() as tmp:
        stage(site, Path(tmp), revision)
        public = Path(tmp) / "public"
        # Render only the tracked files copied by stage(). Ignored local files must stay private.
        subprocess.run(
            [sys.executable, "bin/build_website.py", "--out", "public", "--source-ref", revision, "--dist-url", origin],
            cwd=tmp,
            check=True,
        )
        subprocess.run(["bash", "-n", str(public / "init")], check=True)
        downloads = sorted(p for folder in ("cli", "chat", "wheels") for p in (public / folder).iterdir())
        (public / "SHA256SUMS").write_text("".join(f"{sha256(p)}  {p.relative_to(public)}\n" for p in downloads))
        shutil.copytree(public, output)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", help="Google Cloud project for image builds")
    parser.add_argument("--region", default="europe-west1")
    parser.add_argument("--site", type=Path, default=REPO / "dist/site/public")
    parser.add_argument("--origin", help="Canonical HTTPS origin (default: deterministic Cloud Run URL)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--deploy-private", action="store_true", help="Deploy the exact image with IAM authentication")
    mode.add_argument("--render-to", type=Path, help="Render public files locally for Cloud Storage without deploying")
    args = parser.parse_args()
    project, region = args.project, args.region
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=REPO):
        parser.error("Use a clean checkout of the artifact revision")
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=REPO, text=True).strip()
    if args.render_to:
        if not args.origin:
            parser.error("--render-to requires --origin")
        render(args.site, args.render_to, revision, args.origin)
        return
    if not project or not all(re.fullmatch(r"[a-z][a-z0-9-]+", part) for part in (project, region)):
        parser.error("Expected a project ID and region")
    gcloud = ["gcloud", f"--project={project}", "--quiet"]
    number = subprocess.check_output(
        [*gcloud, "projects", "describe", project, "--format=value(projectNumber)"], text=True
    ).strip()
    origin = installer_origin(args.origin or f"https://ragbits-site-{number}.{region}.run.app")
    if not origin.startswith("https://"):
        parser.error("The installer requires a canonical HTTPS origin")
    repository = f"{region}-docker.pkg.dev/{project}/ragbits-site/site"
    account = f"ragbits-site-builder@{project}.iam.gserviceaccount.com"
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        stage(args.site, dest, revision)
        cmd = [
            *gcloud,
            "builds",
            "submit",
            tmp,
            f"--region={region}",
            f"--service-account=projects/{project}/serviceAccounts/{account}",
            f"--gcs-source-staging-dir=gs://{project}-site-builds/source",
            f"--config={dest}/deploy/site/cloudbuild.yaml",
            f"--substitutions=_ORIGIN={origin},_REVISION={revision},_IMAGE={repository}:{revision}",
            "--suppress-logs",
            "--format=value(id)",
        ]
        build_id = subprocess.check_output(cmd, text=True).strip()
    result = json.loads(
        subprocess.check_output(
            [*gcloud, "builds", "describe", build_id, f"--region={region}", "--format=json"], text=True
        )
    )
    image = result["results"]["images"][0]
    if result["status"] != "SUCCESS" or image["name"] != f"{repository}:{revision}":
        raise RuntimeError("Unexpected Cloud Build result")
    immutable = repository + "@" + image["digest"]
    print(immutable, flush=True)
    if args.deploy_private:
        subprocess.run(
            [
                *gcloud,
                "run",
                "deploy",
                "ragbits-site",
                f"--region={region}",
                f"--image={immutable}",
                f"--service-account=ragbits-site@{project}.iam.gserviceaccount.com",
                "--port=8080",
                "--min=0",
                "--max=3",
                "--memory=512Mi",
                "--cpu=1",
                "--invoker-iam-check",
                "--no-allow-unauthenticated",
            ],
            check=True,
        )


if __name__ == "__main__":
    main()
