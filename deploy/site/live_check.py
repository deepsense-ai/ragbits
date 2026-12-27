"""Follow the released README against ragbits.dev, as a newcomer would, in a temporary home.

Fails when the site, PyPI and GitHub offer different versions, or when a README command does not work.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.request import Request, urlopen

ORIGIN = "https://ragbits.dev"
REPO = "deepsense-ai/ragbits"
FOREGROUND = "ragbits up\n"  # never returns; the README's later `up -d --wait` covers it
RUN_LIMIT = 300


def get(url, **headers):
    with urlopen(Request(url, headers={"User-Agent": "ragbits-site-check", **headers}), timeout=30) as response:
        return response.read().decode()


def versions():
    token = os.environ.get("GH_TOKEN")
    auth = {"Authorization": f"Bearer {token}"} if token else {}
    releases = json.loads(get(f"https://api.github.com/repos/{REPO}/releases?per_page=50", **auth))
    v2 = [r for r in releases if re.fullmatch(r"v2\.\d+\.\d+(rc\d+)?", r["tag_name"]) and not r["draft"]]
    if not v2:
        raise ValueError("No published v2 release on GitHub")
    return {
        "ragbits.dev": get(f"{ORIGIN}/version").strip(),
        "PyPI": json.loads(get("https://pypi.org/pypi/rb2/json"))["info"]["version"],
        "GitHub": max(v2, key=lambda r: r["published_at"])["tag_name"][1:],
    }


def quick_start(readme):
    """The README's own commands, in order, with its example tool added to agent.py."""
    install = re.findall(r"^curl .*--install-only$", readme, re.M)
    section = re.search(r"^## Quick start\n(.*?)^### ", readme, re.M | re.S)
    if len(install) != 1 or not section:
        raise ValueError("The README's install command or quick start has moved; update live_check.py")
    steps = [install[0] + "\n"]
    for language, code in re.findall(r"^```(\w+)\n(.*?)^```$", section[1], re.M | re.S):
        if language == "sh" and code != FOREGROUND:
            steps.append(code)
        elif language == "python" and code.startswith("@agent."):
            steps.append(f"cat >> agent.py <<'PYTHON'\n\n\n{code}PYTHON\n")
    script = "".join(steps)
    for command in ("ragbits init ", "agent.py", "ragbits up -d --wait", "ragbits status --json"):
        if command not in script:
            raise ValueError(f"The README's quick start no longer has {command!r}; update live_check.py")
    return script


TURN = {
    "threadId": "site-check",
    "runId": "site-check",
    "tools": [],
    "context": [],
    "state": None,
    "messages": [{"id": "u1", "role": "user", "content": "hello"}],
    "forwardedProps": {},
}


def follow(script, port):
    with tempfile.TemporaryDirectory() as work:
        # Nothing from the caller's own ragbits, uv or model setup may leak in.
        drop = ("RAGBITS_", "UV_", "XDG_", "VIRTUAL_ENV", "PYDANTIC_AI_")
        env = {k: v for k, v in os.environ.items() if not k.startswith(drop) and not k.endswith(("_API_KEY", "_TOKEN"))}
        env.update(HOME=work, PATH=f"{work}/.local/bin:{env['PATH']}", RAGBITS_PORT=str(port), TURN=json.dumps(TURN))
        body = f"""
set -euxo pipefail
trap 'code=$?; [ $code = 0 ] || tail -40 .ragbits/state/server.log || true; ragbits down || true; exit $code' EXIT
{script}
test "$(command -v ragbits)" = "$HOME/.local/bin/ragbits"
ragbits restart --wait
curl -fsS -o /dev/null http://127.0.0.1:{port}/
curl -fsS --max-time 30 -H 'Content-Type: application/json' -d "$TURN" http://127.0.0.1:{port}/agui > "$HOME/turn"
grep -q RUN_FINISHED "$HOME/turn"
if grep RUN_ERROR "$HOME/turn"; then exit 1; fi
"""
        path = Path(work) / "quick-start.sh"
        path.write_text(body)
        subprocess.run(["bash", str(path)], cwd=work, env=env, stdin=subprocess.DEVNULL, check=True, timeout=RUN_LIMIT)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--readme", type=Path, help="Follow this file instead of the released README")
    parser.add_argument("--port", type=int, default=18500)
    args = parser.parse_args()
    found = versions()
    print("Versions:", ", ".join(f"{place} {version}" for place, version in found.items()), flush=True)
    if len(set(found.values())) != 1:
        sys.exit("The site, PyPI and GitHub offer different versions. Promote the release to ragbits.dev.")
    tag = "v" + found["ragbits.dev"]
    readme = (
        args.readme.read_text() if args.readme else get(f"https://raw.githubusercontent.com/{REPO}/{tag}/README.md")
    )
    follow(quick_start(readme), args.port)
    print(f"The README quick start works with {tag}")


if __name__ == "__main__":
    main()
