"""Serve the ragbits v2 website with its landing page at `/` — and the installer with it.

The web root is the built site (`dist/website`, from `bin/build_website.py`), rebuilt whenever a file
under `website/` is newer than the last build, so an edit shows on the next reload.
`/skills/...` maps to the repository's `skills/`, so the skills page can
load each SKILL.md.

The website is also where `curl -LsSf <site>/install.sh | sh` installs from:

- `/install.sh` is `website/install.sh` with `@DIST_URL@` replaced by the origin the request reached
  (its `Host`, and `X-Forwarded-Proto` behind a proxy), so the script fetches everything else from
  the same server it came from — localhost, a private network or a public host alike.
- `/init` is `website/init`, the same way: install, create a project with the skills, and open
  Claude Code in it (`curl -fsSL <site>/init | bash`).
- `/cli/`, `/chat/`, `/wheels/`, `/simple/` and `/extensions.json` come from the artifacts directory
  (`dist/site/public`), which `mise run site:build` fills. Without it they answer 404, and the
  website itself still works.

Use this server for development only. A reverse proxy must overwrite the forwarded host and
scheme with trusted values. For static hosting use build_website.py --dist-url instead.

Usage: `uv run --group website python bin/serve_website.py [--bind ADDR] [--port PORT] [--artifacts DIR]`.
"""

from __future__ import annotations

import argparse
import functools
import http.server
import threading
from pathlib import Path

import build_website

ROOT = Path(__file__).resolve().parent.parent
WEBSITE = ROOT / "website"
BUILT = build_website.OUT
SKILLS = ROOT / "skills"
ARTIFACTS = ROOT / "dist/site/public"

#: URL prefixes served from the artifacts directory instead of `website/`.
ARTIFACT_PREFIXES = ("/cli/", "/chat/", "/wheels/", "/simple/")
ARTIFACT_FILES = ("/extensions.json",)
#: Scripts piped into a shell, served with `@DIST_URL@` replaced by the origin the request reached.
INSTALLERS = {f"/{name}": name for name in build_website.INSTALLERS}


class Handler(http.server.SimpleHTTPRequestHandler):
    artifacts: Path = ARTIFACTS
    source_ref = "main"
    built_at: float = 0.0
    build_lock = threading.Lock()

    @classmethod
    def rebuild_if_stale(cls) -> None:
        with cls.build_lock:
            newest = build_website.newest_source()
            if newest <= cls.built_at:
                return
            try:
                build_website.build(BUILT, source_ref=cls.source_ref)
            except SystemExit as error:  # a page the layout cannot fill: say so, keep serving the last build
                print(f"website build failed: {error}", flush=True)
            cls.built_at = newest

    def translate_path(self, path: str) -> str:
        # The base implementation normalizes the path and drops `..` segments; resolve against
        # the built site with it, then swap the root for the two trees mounted beside it.
        url_path = path.split("?", 1)[0].split("#", 1)[0]
        if url_path == "/skills" or url_path.startswith("/skills/"):
            rel = url_path[len("/skills") :]
            return super().translate_path(rel).replace(str(BUILT), str(SKILLS), 1)
        if url_path.startswith(ARTIFACT_PREFIXES) or url_path in ARTIFACT_FILES:
            return super().translate_path(url_path).replace(str(BUILT), str(self.artifacts), 1)
        return super().translate_path(path)

    def origin(self) -> str:
        scheme = self.headers.get("X-Forwarded-Proto", "http").split(",")[0].strip() or "http"
        host = (
            self.headers.get("X-Forwarded-Host")
            or self.headers.get("Host")
            or "{}:{}".format(*self.server.server_address[:2])
        )
        return build_website.installer_origin(f"{scheme}://{host}")

    def do_GET(self) -> None:  # noqa: N802 - http.server's naming
        script = INSTALLERS.get(self.path.split("?", 1)[0])
        if script:
            self.send_installer(script)
            return
        self.rebuild_if_stale()
        super().do_GET()

    def do_HEAD(self) -> None:  # noqa: N802
        script = INSTALLERS.get(self.path.split("?", 1)[0])
        if script:
            self.send_installer(script, body=False)
            return
        super().do_HEAD()

    def send_installer(self, name: str, body: bool = True) -> None:
        try:
            origin = self.origin()
        except ValueError:
            self.send_error(400, "Invalid installer origin")
            return
        script = (WEBSITE / name).read_text().replace("@DIST_URL@", origin).encode()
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
    parser.add_argument("--source-ref", type=build_website.validate_source_ref, default="main")
    args = parser.parse_args()
    Handler.source_ref = args.source_ref
    Handler.artifacts = args.artifacts.resolve()
    Handler.rebuild_if_stale()
    handler = functools.partial(Handler, directory=str(BUILT))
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
