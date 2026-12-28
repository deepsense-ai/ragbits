"""Carry the stock chat app inside this distribution, at build time.

`ragbits-ui build` composes a project's frontend from the extensions *that project* installs,
and an agent image is where that has to happen — the launcher's copy of a bundle
lives in the launcher's filesystem, which across workloads does not exist. So the
distribution carries the app source and the three packages it compiles, and an image build needs no
ragbits checkout: one `ragbits-ui build --out /ui` line, `node`, and the public npm registry.

A hook rather than `force-include` entries, for two reasons. `force-include` ignores exclusion
patterns, so a directory entry drags in `dist/`, `node_modules/` and `__tests__/` — and a *prebuilt*
`dist` in the wheel is the one thing this design rejects, since it would be composed from a different
extension set than the image installing it. And `force-include` paths resolve against the project
root, so `../../channels/web/...` exists when building in the repo and not when building from an sdist;
a hook can notice which it is.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path
from typing import Any

from hatchling.builders.hooks.plugin.interface import BuildHookInterface

#: What the app build reads, relative to the repo's `channels/web/`. The root `package.json` and its lock
#: ship verbatim: `workspaces` are globs, so they describe an npm workspace of exactly these members
#: (the extension-UI glob matches nothing here, and npm ignores a lock entry for a member it cannot
#: find), and `npm install` takes its resolutions from the lock this repo tested with. The base
#: tsconfig is what every package's own `tsconfig.json` extends, and Vite reads it per source file.
#: The script is the packages' `prepare`, which that `npm install` runs (it does nothing there).
SOURCES = (
    "package.json",
    "package-lock.json",
    "tsconfig.base.json",
    "apps/chat",
    "packages/agui",
    "packages/agui-react",
    "packages/chat",
    "scripts/prepare-from-git.mjs",
)

#: Build output, installed dependencies, and tests: none of them belong in a distribution.
SKIP = shutil.ignore_patterns("node_modules", "dist", "__pycache__", "__tests__", ".env.example")

#: Where the copy lands, relative to each target's root: under the web channel, which declares it
#: as the host app (`rb2.web.host_app`).
TARGET_PREFIX = {"wheel": "rb2/web/_app", "sdist": "src/rb2/web/_app"}


class UiSourceHook(BuildHookInterface):
    PLUGIN_NAME = "ragbits-ui-source"

    def initialize(self, version: str, build_data: dict[str, Any]) -> None:
        # An editable install would copy the app into site-packages while the code is imported from
        # the source tree, so `rb2.web.host_app.shipped_app_dir()` would not even find it — and a
        # developer builds the checkout anyway.
        if version == "editable":
            return
        prefix = TARGET_PREFIX.get(self.target_name)
        if prefix is None:
            return
        frontend = Path(self.root).parents[1] / "channels" / "web"
        if not (frontend / "apps" / "chat" / "package.json").is_file():
            # Building from an sdist, which already carries the copy this hook made for it.
            return
        self._staged = Path(tempfile.mkdtemp(prefix="ragbits-ui-src-"))
        for source in SOURCES:
            origin = frontend / source
            target = self._staged / source
            target.parent.mkdir(parents=True, exist_ok=True)
            if origin.is_dir():
                shutil.copytree(origin, target, ignore=SKIP)
            else:
                shutil.copy2(origin, target)
        for path in sorted(self._staged.rglob("*")):
            if path.is_file():
                build_data["force_include"][str(path)] = f"{prefix}/{path.relative_to(self._staged)}"

    def finalize(self, version: str, build_data: dict[str, Any], artifact_path: str) -> None:
        # Hatchling calls this only after a successful build: a build that errors between
        # `initialize` and here leaks the staged copy in $TMPDIR. The hook API offers no
        # failure-path callback to do better with; the prefix makes strays identifiable.
        if staged := getattr(self, "_staged", None):
            shutil.rmtree(staged, ignore_errors=True)
