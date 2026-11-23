"""Serve the ragbits v2 website with its landing page at `/` — and the installer with it (ADR 0277).

`website/` is the web root; `/skills/...` maps to the repository's `skills/`, so the skills page can
load each SKILL.md.

The website is also where `curl -LsSf <site>/install.sh | sh` installs from:

- `/install.sh` is `website/install.sh` with `@DIST_URL@` replaced by the origin the request reached
  (its `Host`, and `X-Forwarded-Proto` behind a proxy), so the script fetches everything else from
  the same server it came from — localhost, a development host or a public host alike.
- `/init` is `website/init`, the same way: install, create a project with the skills, and open
  Claude Code in it (`curl -fsSL <site>/init | bash`, ADR 0286).
- `/cli/`, `/chat/`, `/wheels/`, `/simple/` and `/extensions.json` come from the artifacts directory
  (`dist/site/public`), which `mise run site:build` fills. Without it they answer 404, and the
  website itself still works.

Usage: `python3 bin/serve_website.py [--bind ADDR] [--port PORT] [--artifacts DIR]`.
"""

from __future__ import annotations

import argparse
import functools
import http.server
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEBSITE = ROOT / "website"
SKILLS = ROOT / "skills"
ARTIFACTS = ROOT / "dist/site/public"

#: URL prefixes served from the artifacts directory instead of `website/`.
ARTIFACT_PREFIXES = ("/cli/", "/chat/", "/wheels/", "/simple/")
ARTIFACT_FILES = ("/extensions.json",)
#: Scripts piped into a shell, served with `@DIST_URL@` replaced by the origin the request reached.
INSTALLERS = {"/install.sh": "install.sh", "/init": "init"}


class Handler(http.server.SimpleHTTPRequestHandler):
    artifacts: Path = ARTIFACTS

    def translate_path(self, path: str) -> str:
        # The base implementation normalizes the path and drops `..` segments; resolve against
        # `website/` with it, then swap the root for the two trees mounted beside it.
        url_path = path.split("?", 1)[0].split("#", 1)[0]
        if url_path == "/skills" or url_path.startswith("/skills/"):
            rel = url_path[len("/skills") :]
            return super().translate_path(rel).replace(str(WEBSITE), str(SKILLS), 1)
        if url_path.startswith(ARTIFACT_PREFIXES) or url_path in ARTIFACT_FILES:
            return super().translate_path(url_path).replace(str(WEBSITE), str(self.artifacts), 1)
        return super().translate_path(path)

    def origin(self) -> str:
        scheme = self.headers.get("X-Forwarded-Proto", "http").split(",")[0].strip() or "http"
        host = (
            self.headers.get("X-Forwarded-Host")
            or self.headers.get("Host")
            or "{}:{}".format(*self.server.server_address[:2])
        )
        return f"{scheme}://{host}"

    def do_GET(self) -> None:  # noqa: N802 - http.server's naming
        script = INSTALLERS.get(self.path.split("?", 1)[0])
        if script:
            self.send_installer(script)
            return
        super().do_GET()

    def do_HEAD(self) -> None:  # noqa: N802
        script = INSTALLERS.get(self.path.split("?", 1)[0])
        if script:
            self.send_installer(script, body=False)
            return
        super().do_HEAD()

    def send_installer(self, name: str, body: bool = True) -> None:
        script = (WEBSITE / name).read_text().replace("@DIST_URL@", self.origin()).encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/x-shellscript; charset=utf-8")
        self.send_header("Content-Length", str(len(script)))
        # Piped into sh: never a cached copy that names a binary this server no longer has.
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        if body:
            self.wfile.write(script)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8400)
    parser.add_argument("--artifacts", type=Path, default=ARTIFACTS, help="what `mise run site:build` wrote")
    args = parser.parse_args()
    Handler.artifacts = args.artifacts.resolve()
    handler = functools.partial(Handler, directory=str(WEBSITE))
    with http.server.ThreadingHTTPServer((args.bind, args.port), handler) as server:
        print(f"ragbits v2 website: http://{args.bind}:{args.port}/", flush=True)
        if not (Handler.artifacts / "cli").is_dir():
            print(f"  no installer artifacts in {Handler.artifacts} — run `mise run site:build` first", flush=True)
        else:
            print(f"  installer: curl -LsSf http://{args.bind}:{args.port}/install.sh | sh", flush=True)
            print(f"  new project with Claude Code: curl -fsSL http://{args.bind}:{args.port}/init | bash", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
