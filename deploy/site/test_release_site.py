"""Offline regression checks for the public inputs and the site routing."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import live_check
import release_site
import routes
import url_map

#: The gcloud commands promote_recipes.sh uses, on a directory. Records what it writes, in order.
GCLOUD = r"""#!/usr/bin/env bash
set -euo pipefail
clobber=1 paths=()
for arg in "$@"; do
  case "$arg" in
    --no-clobber) clobber=0 ;;
    --*) ;;
    *) paths+=("${arg/#gs:\/\/bucket-name/$BUCKET}") ;;
  esac
done
case "$*" in
  "compute backend-buckets describe "*) echo bucket-name ;;
  "compute url-maps describe "*) cat "$STATE/map.json" ;;
  "compute url-maps invalidate-cdn-cache "*) echo invalidate >> "$STATE/log" ;;
  "storage cp "*)
    source=${paths[2]} dest=${paths[3]}
    [ ! -d "$dest" ] || dest="$dest/$(basename "$source")"
    if [ "$clobber" = 1 ] || [ ! -e "$dest" ]; then
      cp "$source" "$dest"
      case "$dest" in "$BUCKET"/*) basename "$dest" >> "$STATE/log" ;; esac
    fi ;;
  *) exit 2 ;;
esac
"""


class SiteTests(unittest.TestCase):
    def test_release_callback_and_integrity(self):
        template = (release_site.ROOT / "website/init").read_text()
        shell = template[template.index("resolve_release() {") : template.index("main() {")]
        with tempfile.TemporaryDirectory() as work:
            for version, payload, expected in [
                ("2.0.0rc2", "abc", 0),
                ("2.0.0", "abc", 0),
                ("2.0.0rc3", "bad", 1),
                ("2.0.0/../../escape", "abc", 1),
                ("", "abc", 1),
            ]:
                with self.subTest(version=version, payload=payload):
                    # Only "abc" matches the pinned SHA-256.
                    script = (
                        shell
                        + r"""
set -eu
ARTIFACT_SOURCE=github
DIST_URL=https://ragbits.dev
PROTO='=https'
PLATFORM=linux-x86_64
die() { exit 1; }
say() { :; }
curl() {
  case "$*" in
    *" https://ragbits.dev/version") echo "$VERSION" ;;
    *" https://ragbits.dev/versions/v$VERSION/SHA256SUMS -o "*)
        for file in ragbits-linux-x86_64 chat.tar.gz; do
          echo "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad  $file"
        done > "${!#}" ;;
    *" https://github.com/deepsense-ai/ragbits/releases/download/v$VERSION/"*) printf '%s' "$PAYLOAD" > "${!#}" ;;
    *) exit 2 ;;
  esac
}
resolve_release
download_release .
"""
                    )
                    result = subprocess.run(
                        ["bash", "-c", script],
                        cwd=work,
                        capture_output=True,
                        env=dict(os.environ, VERSION=version, PAYLOAD=payload),
                    )
                    self.assertEqual(result.returncode, expected, result.stderr)
                    if payload == "bad":
                        self.assertIn(b"checksum mismatch", result.stderr)

    def test_announcement_precedes_the_network(self):
        template = (release_site.ROOT / "website/init").read_text().replace("@DIST_URL@", release_site.ORIGIN)
        script = template.replace("@ARTIFACT_SOURCE@", "github").removesuffix('main "$@"\n')
        script += "curl() { echo network; return 7; }\n" + 'main "$@"\n'
        with tempfile.TemporaryDirectory() as home:
            env = {"HOME": home, "PATH": "/usr/bin:/bin", "RAGBITS_INIT_NO_AGENT": "1"}
            for flags in (["--install-only"], []):
                result = subprocess.run(
                    ["bash", "-s", "--", *flags],
                    input=script,
                    cwd=home,
                    env=env,
                    capture_output=True,
                    text=True,
                    start_new_session=True,
                )
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("could not fetch the current ragbits version", result.stderr)
                self.assertTrue(result.stdout.lstrip().startswith("This script installs, without sudo:"))
                self.assertIn(f"{home}/.local/bin/ragbits", result.stdout)
                self.assertEqual(os.listdir(home), [])

    def test_recipes_fit_the_installed_release(self):
        template = (release_site.ROOT / "website/init").read_text().replace("@DIST_URL@", release_site.ORIGIN)
        script = template.replace("@ARTIFACT_SOURCE@", "github").removesuffix('main "$@"\n')
        script += r"""
curl() {
  case "$*" in
    *" https://ragbits.dev/version") echo "$VERSION" ;;
    *" https://ragbits.dev/recipes/v1/recipes.txt")
        echo "demo|2.0.0rc3|pydantic_ai|reader|Demo|A|B"
        echo "newer|2.0.0|pydantic_ai|reader|Newer|A|B" ;;
    *) return 7 ;;
  esac
}
main
"""
        with tempfile.TemporaryDirectory() as home:
            env = {"HOME": home, "PATH": "/usr/bin:/bin", "RAGBITS_INIT_PLAIN": "1", "RAGBITS_INIT_NO_AGENT": "1"}
            env["RAGBITS_INIT_FRAMEWORK"] = "pydantic_ai"
            for version, recipes, expected in [
                ("2.0.0rc3", "demo", "the installer failed"),
                ("2.0.0rc3", "other", "on offer for this release: demo)"),
                # The lists went live before the release that can use them.
                ("2.0.0rc2", "demo", "on offer for this release: none)"),
            ]:
                result = subprocess.run(
                    ["bash", "-s"],
                    input=script,
                    cwd=home,
                    env=env | {"RAGBITS_INIT_RECIPES": recipes, "VERSION": version},
                    capture_output=True,
                    text=True,
                    start_new_session=True,
                )
                self.assertIn(expected, result.stderr)

    def test_only_matching_pypi_wheels(self):
        file = "rb2-2.0.0-py3-none-any.whl"
        wheel = dict(
            filename=file,
            packagetype="bdist_wheel",
            digests={"sha256": "a" * 64},
            url=f"https://files.pythonhosted.org/packages/{file}",
            yanked=False,
        )

        def links(entry):
            with patch.object(release_site, "fetch", return_value={"urls": [entry]}):
                return release_site.wheel_links(
                    "rb2", "2.0.0", {file: "a" * 64}, lambda _: ("rb2", "2.0.0", "portable"), set()
                )

        self.assertIn("#sha256=", links(wheel)[0][0])
        for change in (
            {"digests": {"sha256": "b" * 64}},
            {"yanked": True},
            {"url": f"https://example.org/{file}"},
            {"packagetype": "sdist"},
        ):
            with self.assertRaises(ValueError):
                links(wheel | change)

    def test_switch_and_rollback_preserve_legacy_wheels(self):
        live = url_map.url_map("example", "a" * 40)
        old = "/releases/" + "a" * 40
        rules = live["pathMatchers"][0]["routeRules"]
        for letter in ("b", "c", "b"):
            live["status"] = {"quotaUsage": {"units": "154"}}
            live = routes.promote(live, "example", letter * 40, "2.0.0rc2", letter * 64)
            self.assertNotIn("status", live)
            self.assertEqual(
                [t["path"] for t in live["tests"] if "expectedOutputUrl" not in t],
                ["/versions/v2.0.0rc2/SHA256SUMS", "/recipes/v1/index.json", "/recipes/v1/recipes.txt"],
            )
            self.assertEqual(len(rules), 11)
            self.assertEqual([m["prefixMatch"] for m in rules[10]["matchRules"]], ["/recipes/"])
            self.assertNotIn("routeAction", rules[10])
            self.assertEqual(rules[4]["routeAction"]["urlRewrite"]["pathPrefixRewrite"], old + "/wheels/")
            self.assertEqual(
                rules[8]["routeAction"]["urlRewrite"]["pathTemplateRewrite"],
                "/versions/{tag}/simple/{package}/index.html",
            )
            self.assertTrue(
                rules[1]["routeAction"]["urlRewrite"]["pathPrefixRewrite"].startswith("/releases/" + letter * 40)
            )
        # The map as promoted before recipes had a route.
        rules.pop()
        routes.promote(live, "example", "d" * 40, "2.0.0rc2", "d" * 64)
        self.assertEqual(len(rules), 11)
        with self.assertRaises(ValueError):
            routes.promote(live, "wrong", "a" * 40, "2.0.0rc2", "a" * 64)

    def test_publishing_recipes(self):
        """Against a directory as the bucket: files first, lists last, nothing removed."""
        here = Path(release_site.ROOT) / "deploy/site"
        with tempfile.TemporaryDirectory() as work:
            root = Path(work)
            bucket, stubs = root / "bucket", root / "bin"
            published = bucket / "recipes/v1"
            published.mkdir(parents=True)
            stubs.mkdir()
            (stubs / "gcloud").write_text(GCLOUD)
            (stubs / "curl").write_text('#!/usr/bin/env bash\nurl=${!#}\ncat "$BUCKET/${url#https://ragbits.dev/}"\n')
            (stubs / "sleep").write_text("#!/bin/sh\n")
            for stub in stubs.iterdir():
                stub.chmod(0o755)

            def publish(name, content, routed=True):
                site = root / f"site-{name}"
                site.mkdir(exist_ok=True)
                offered = [{"id": "demo", "file": f"{name}.json"}] if content else []
                if content:
                    (site / f"{name}.json").write_text(content)
                (site / "index.json").write_text(json.dumps({"format": 1, "recipes": offered}))
                (site / "recipes.txt").write_text(name if content else "")
                rule = {"matchRules": [{"prefixMatch": "/recipes/"}]}
                (root / "map.json").write_text(json.dumps({"pathMatchers": [{"routeRules": [rule] if routed else []}]}))
                (root / "log").write_text("")
                result = subprocess.run(
                    [here / "promote_recipes.sh", site],
                    env=dict(
                        os.environ,
                        PATH=f"{stubs}:{os.environ['PATH']}",
                        PROJECT="example",
                        BUCKET=str(bucket),
                        STATE=str(root),
                    ),
                    capture_output=True,
                    text=True,
                )
                return result, (root / "log").read_text().split()

            result, log = publish("demo-1", "one", routed=False)
            self.assertIn("no route", result.stderr)
            self.assertEqual((result.returncode, log), (1, []))
            result, log = publish("demo-1", "one")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(log, ["demo-1.json", "index.json", "recipes.txt", "invalidate"])
            result, log = publish("demo-2", "two")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual((published / "demo-1.json").read_text(), "one")
            self.assertEqual((published / "recipes.txt").read_text(), "demo-2")
            # Withdraw the fix again: the first file is still there and is not written twice.
            result, log = publish("demo-1", "one")
            self.assertEqual((result.returncode, log), (0, ["index.json", "recipes.txt", "invalidate"]), result.stderr)
            # Nothing on offer: the lists are emptied, the files stay.
            result, log = publish("none", None)
            self.assertEqual((result.returncode, log), (0, ["index.json", "recipes.txt", "invalidate"]), result.stderr)
            self.assertEqual((published / "recipes.txt").read_text(), "")
            self.assertTrue((published / "demo-1.json").exists())
            publish("demo-1", "one")
            # A damaged file in the bucket is found before any list names it.
            (published / "demo-2.json").write_text("damaged")
            result, log = publish("demo-2", "two")
            self.assertEqual((result.returncode, log), (1, []))
            self.assertEqual((published / "recipes.txt").read_text(), "demo-1")

    def test_live_check_follows_the_readme(self):
        readme = (release_site.ROOT / "README.md").read_text()
        script = live_check.quick_start(readme)
        self.assertTrue(script.startswith("curl -fsSL https://ragbits.dev/init"))
        self.assertIn("def order_status", script)
        self.assertNotIn(live_check.FOREGROUND, script)
        with self.assertRaises(ValueError):
            live_check.quick_start(readme.replace("ragbits status --json", "ragbits status"))
