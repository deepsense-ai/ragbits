#!/usr/bin/env bash
# Check built recipes as people will get them: rendered into projects by the templates of a release,
# with that release's packages from PyPI, and no model or key. Uses the release's own tests.
# Usage: check_recipes.sh BUILT RELEASE [REF]   (REF: templates and tests from another commit)
set -euo pipefail
built=$(cd "$1" && pwd) release=$2 ref=${3:-v$2}
repo=$(cd "$(dirname "$0")/../.." && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
jq -r '.recipes[].id' "$built/index.json" > "$work/ids"
if [ ! -s "$work/ids" ]; then
    echo "No recipe is offered for $release, so there is nothing to check."
    exit 0
fi
tests=tests/test_scaffold_projects.py
mkdir "$work/src"
git -C "$repo" archive "$ref" | tar -xf - -C "$work/src"
cd "$work/src"
if ! grep -q '^RECIPES = ' "$tests"; then
    echo "Ragbits $release cannot use recipes: its $tests does not check any." >&2
    exit 1
fi
# recipes/__init__.py of a project comes with the launcher, so it stays the release's own.
mkdir -p recipes
old=$(find recipes -mindepth 1 -maxdepth 1 -type d -exec basename {} \;)
find recipes -mindepth 1 -maxdepth 1 -type d -exec rm -rf {} +
needs=()
while IFS= read -r id; do
    file=$(jq -r --arg id "$id" '.recipes[] | select(.id == $id) | .file' "$built/index.json")
    # The published bytes, not the checkout's copy; the tests also read recipe.toml and page.md.
    python3 - "$built/$file" "$repo/recipes/$id" "recipes/$id" <<'PY'
import json, pathlib, shutil, sys
built, source, folder = map(pathlib.Path, sys.argv[1:])
folder.mkdir(parents=True)
for name in ("recipe.toml", "page.md"):
    if (source / name).exists():
        shutil.copyfile(source / name, folder / name)
for path, text in json.loads(built.read_bytes())["files"].items():
    target = folder / path.removeprefix("recipes/")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(text.encode())
PY
    while IFS= read -r need; do needs+=("$need"); done < <(jq -r --arg v "$release" '.manifest |
        (.extensions[] | "rb2-" + gsub("_"; "-") + "==" + $v), .dependencies[]' "$built/$file")
done < "$work/ids"
for name in rb2 rb2-db rb2-adapters-pydantic rb2-adapters-openai rb2-adapters-claude; do needs+=("$name==$release"); done
# --no-config: this repository's own overrides must not reach what people get.
uv venv --no-config --quiet --python 3.12 "$work/venv"
uv pip install --no-config --quiet --python "$work/venv/bin/python" "${needs[@]}" 'pytest~=8.3.3' 'pytest-asyncio~=0.24.0' 'httpx>=0.27'
run() {
    env -i PATH="$PATH" HOME="$work" LANG=C.UTF-8 "$work/venv/bin/python" -m pytest -p no:cacheprovider "$tests" "$@"
}
run --collect-only -q -k 'boots_offline_with_all_they_add' > "$work/cases" || { cat "$work/cases" >&2; exit 1; }
while IFS= read -r id; do
    for framework in $(jq -r --arg id "$id" '.recipes[] | select(.id == $id) | .frameworks[]' "$built/index.json"); do
        grep -qF "[$framework-$id]" "$work/cases" || { echo "No test covers $id with $framework." >&2; exit 1; }
    done
done < "$work/ids"
"$work/venv/bin/python" -I -c 'import rb2.core, sys; assert rb2.core.__file__.startswith(sys.prefix), rb2.core.__file__'
# The release's tests also name the recipes it knew. A withdrawn one must not stop the publishing.
select='(recipe or offline) and not test_the_recipes_are_found'
for id in $old; do grep -qxF "$id" "$work/ids" || select="$select and not $id"; done
run -q -k "$select"
