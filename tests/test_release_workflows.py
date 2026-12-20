"""Exercise the tag-only release commands with the registry and GitHub CLIs stubbed out."""

import subprocess
from pathlib import Path

import pytest
import yaml

WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


def run_release(tmp_path, workflow, job, tag, dist_tag):
    steps = yaml.safe_load((WORKFLOWS / workflow).read_text())["jobs"][job]["steps"]
    command = steps[-1]["run"]
    # No credentials or external programs, including real npm and gh, in these shell tests.
    stubs = """
    sha256sum() { read -r checksum file && [[ "$checksum" == "$SHA256" && "$file" == "$FILE" ]]; }
    npm() { echo "npm $*"; }
    gh() { echo "gh $*"; }
    """
    return subprocess.run(
        ["/bin/bash", "-euc", stubs + command],
        cwd=tmp_path,
        env={
            "PATH": str(tmp_path),
            "GITHUB_REF_NAME": tag,
            "GITHUB_REPOSITORY": "deepsense-ai/ragbits",
            "DIST_TAG": dist_tag,
            "FILE": "library.tgz",
            "SHA256": "checksum",
        },
        capture_output=True,
        text=True,
    )


@pytest.mark.parametrize(
    ("tag", "dist_tag", "action", "prerelease"),
    [
        ("v2.0.0", "latest", "publish", "false"),
        ("v2.10.12", "latest", "publish", "false"),
        ("v2.0.0rc2", "latest", "stage publish", "true"),
        ("v2.1.0rc2", "next", "stage publish", "true"),
    ],
)
def test_release_commands(tmp_path, tag, dist_tag, action, prerelease):
    npm = run_release(tmp_path, "publish-npm-v2.yml", "publish", tag, dist_tag)
    npm.check_returncode()
    assert npm.stdout.startswith(f"npm {action} ./library.tgz --tag {dist_tag} ")
    github = run_release(tmp_path, "packages.yml", "release", tag, dist_tag)
    github.check_returncode()
    assert f"--prerelease={prerelease}" in github.stdout


@pytest.mark.parametrize(
    ("tag", "dist_tag"),
    [
        ("v2.0.0rc2", "next"),
        ("v2.0.0rc1", "latest"),
        ("v2.0.0", "next"),
        ("v2.0.0-beta.1", "latest"),
        ("v1.0.0", "latest"),
    ],
)
def test_unexpected_release_cannot_publish(tmp_path, tag, dist_tag):
    npm = run_release(tmp_path, "publish-npm-v2.yml", "publish", tag, dist_tag)
    assert npm.returncode != 0
    assert not npm.stdout
