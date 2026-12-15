#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.12"
# dependencies = ["packaging"]
# ///
"""Submit tracked working files to Google Cloud Build and download a fresh, unpublished package set."""

import argparse
import hashlib
import re
import shutil
import subprocess
import tempfile
import uuid
from pathlib import Path

from build_site import REPO
from release_packages import check

CONFIG = "cloudbuild.packages.yaml"
HELPERS = {CONFIG, "bin/build_native_wheels.sh", "bin/build_site.py", "bin/release_packages.py"}


def stage(directory: Path) -> str:
    """Stage only build inputs, including edits to tracked files. Hash all native inputs."""
    files = subprocess.check_output(
        [
            "git",
            "ls-files",
            "-z",
            "--",
            "core",
            "channels",
            "adapters",
            "extensions",
            "launcher/ragbits",
            "*.toml",
            "Cargo.lock",
            "uv.lock",
            "LICENSE",
            "README.md",
            ".gitignore",
            ".python-version",
        ],
        cwd=REPO,
        text=True,
    )
    digest = hashlib.sha256()
    for name in sorted(set(files.split("\0")) - {""} | HELPERS):
        source = REPO / name
        if not source.exists() and name not in HELPERS:
            continue
        if source.is_symlink() or not source.resolve().is_relative_to(REPO):
            raise ValueError(f"Refusing to stage link outside the source snapshot: {name}")
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        if name.startswith("core/rb2-db/") or name in HELPERS | {"Cargo.lock", "Cargo.toml"}:
            digest.update(name.encode() + b"\0" + hashlib.sha256(target.read_bytes()).digest())
    return digest.hexdigest()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True, help="Google Cloud project ID")
    parser.add_argument("--account", help="gcloud login to use for this run only (default: active login)")
    parser.add_argument("--region", default="global")
    parser.add_argument("--bucket", help="private bucket name (default: PROJECT_cloudbuild)")
    parser.add_argument("--no-cache", action="store_true", help="skip both native cache reads and writes")
    args = parser.parse_args()
    bucket = args.bucket or f"{args.project}_cloudbuild"
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]+", bucket):
        parser.error("Use a bucket name without gs:// or a path")
    gcloud = ["gcloud", f"--project={args.project}"]
    if args.account:
        gcloud.append(f"--account={args.account}")
    run_id = uuid.uuid4().hex
    root = f"gs://{bucket}/ragbits"
    remote = f"{root}/builds/{run_id}"
    output = REPO / "dist" / "cloud" / run_id
    with tempfile.TemporaryDirectory() as tmp:
        snapshot = Path(tmp)
        key = stage(snapshot)
        cache = "off" if args.no_cache else f"{root}/cache/{key}"
        (snapshot / ".gcloudignore").write_text("# Already filtered by git ls-files\n")
        submit = [
            *gcloud,
            "builds",
            "submit",
            str(snapshot),
            f"--config={snapshot / CONFIG}",
            f"--region={args.region}",
            f"--substitutions=_OUTPUT={remote},_CACHE={cache}",
        ]
        if args.bucket:
            submit.append(f"--gcs-source-staging-dir={root}/source")
        subprocess.run(submit, check=True)

    print(f"Downloading {remote} to {output}", flush=True)
    output.mkdir(parents=True)
    subprocess.run([*gcloud, "storage", "cp", f"{remote}/*.whl", f"{remote}/*.tar.gz", str(output)], check=True)
    check(output)


if __name__ == "__main__":
    main()
