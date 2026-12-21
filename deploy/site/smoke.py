"""Install from an isolated preview and check the sources recorded in uv.lock."""

import argparse
import http.server
import os
import subprocess
import tempfile
import threading
from pathlib import Path
from urllib.request import urlopen

import tomllib


class Preview(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format, *args):
        # uv probes the index for third-party packages before falling back to PyPI.
        pass


def smoke(origin):
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        env = dict(
            os.environ,
            RAGBITS_DIST_URL=origin,
            RAGBITS_INIT_PLAIN="1",
            RAGBITS_INIT_NO_AGENT="1",
            RAGBITS_INIT_DIR=str(root / "demo"),
            RAGBITS_INSTALL_DIR=str(root / "bin"),
            RAGBITS_INIT_EXTENSIONS="search,feedback",
            RAGBITS_INIT_FRAMEWORK="pydantic_ai",
            RAGBITS_INIT_MODEL="test",
            RAGBITS_HOME=str(root / "home"),
            XDG_DATA_HOME=str(root / "data"),
            HOME=str(root),
            UV_CACHE_DIR=str(root / "cache"),
        )
        for key in ("RAGBITS_REPO", "UV_INDEX", "UV_INDEX_URL", "UV_DEFAULT_INDEX", "VIRTUAL_ENV"):
            env.pop(key, None)
        version = urlopen(origin + "/version").read().decode().strip()
        script = urlopen(origin + "/init").read()
        for flags in (["--install-only"], []):
            subprocess.run(["bash", "-s", "--", *flags], input=script, cwd=root, env=env, check=True)
            if flags:
                assert not (root / "demo").exists()
            assert (root / "data/ragbits/chat/ragbits-ui.json").is_file()
            assert (root / "data/ragbits/dist-url").read_text().strip() == f"{origin}/versions/v{version}"
        demo = root / "demo"
        deps = tomllib.loads((demo / "uv.lock").read_text())["package"]
        packages = {p["name"]: p for p in deps if p["name"] == "rb2" or p["name"].startswith("rb2-")}
        assert {"rb2", "rb2-db", "rb2-adapters-pydantic", "rb2-search", "rb2-feedback"} <= packages.keys()
        for pkg in packages.values():
            assert pkg["version"] == version
            assert pkg["wheels"] and all(w["url"].startswith("https://files.pythonhosted.org/") for w in pkg["wheels"])
        subprocess.run(
            [
                "uv",
                "run",
                "--no-sync",
                "python",
                "-c",
                "import rb2, rb2.db._native, rb2.adapters.pydantic, extensions.search, extensions.feedback",
            ],
            cwd=demo,
            env=env,
            check=True,
        )
        print(f"Verified {len(packages)} Python packages from PyPI, version {version}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()

    def handler(*params):
        return Preview(*params, directory=str(args.directory.resolve()))

    with http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler) as server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            smoke(f"http://127.0.0.1:{server.server_port}")
        finally:
            server.shutdown()
