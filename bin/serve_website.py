"""Serve the ragbits v2 website with its landing page at `/`.

`website/` is the web root; `/skills/...` maps to the repository's `skills/`, so the skills page can
load each SKILL.md. Usage: `python3 bin/serve_website.py [--bind ADDR] [--port PORT]`.
"""

from __future__ import annotations

import argparse
import functools
import http.server
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEBSITE = ROOT / "website"
SKILLS = ROOT / "skills"


class Handler(http.server.SimpleHTTPRequestHandler):
    def translate_path(self, path: str) -> str:
        url_path = path.split("?", 1)[0].split("#", 1)[0]
        if url_path == "/skills" or url_path.startswith("/skills/"):
            rel = url_path[len("/skills") :]
            return super().translate_path(rel).replace(str(WEBSITE), str(SKILLS), 1)
        return super().translate_path(path)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--bind", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8400)
    args = parser.parse_args()
    handler = functools.partial(Handler, directory=str(WEBSITE))
    with http.server.ThreadingHTTPServer((args.bind, args.port), handler) as server:
        print(f"ragbits v2 website: http://{args.bind}:{args.port}/", flush=True)
        server.serve_forever()


if __name__ == "__main__":
    main()
