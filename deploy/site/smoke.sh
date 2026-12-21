#!/usr/bin/env bash
# Run only against your own trusted release. Use the local gcloud proxy for private Cloud Run.
set -euo pipefail
origin=${1%/}
case "$origin" in https://*|http://127.0.0.1:*|http://localhost:*) ;; *) exit 2 ;; esac
scratch=$(mktemp -d)
trap 'rm -rf "$scratch"' EXIT
cd "$scratch"
export RAGBITS_DIST_URL="$origin" RAGBITS_INIT_PLAIN=1 RAGBITS_INIT_NO_AGENT=1
export RAGBITS_INIT_DIR="$scratch/demo" RAGBITS_INIT_FRAMEWORK=pydantic_ai
export RAGBITS_INSTALL_DIR="$scratch/bin" XDG_DATA_HOME="$scratch/data" RAGBITS_HOME="$scratch/home"
unset RAGBITS_REPO OPENAI_API_KEY
for route in / /docs.html /extensions.json /simple/rb2/ /skills/ragbits-v2/SKILL.md; do
    curl -fsS "$origin$route" -o /dev/null
done
curl -fsS "$origin/init" -o init
bash -n init
if grep -F '@DIST_URL@' init; then exit 1; fi
bash init --install-only </dev/null
test ! -e demo
bin/ragbits --help >/dev/null
RAGBITS_INIT_EXTENSIONS=search,feedback RAGBITS_INIT_MODEL=test bash init </dev/null
grep -Fx PYDANTIC_AI_MODEL=test demo/.env
bin/ragbits --help >/dev/null
test -s data/ragbits/chat/ragbits-ui.json
test -s demo/server.py
test -s demo/extensions/search.py
test -s demo/extensions/feedback.py
index=$origin
if grep -Fq 'ARTIFACT_SOURCE="github"' init; then
    version=$(curl -fsS "$origin/version")
    index="$origin/versions/v$version"
    test "$(cat data/ragbits/dist-url)" = "$index"
fi
grep -F "$index/simple/" demo/pyproject.toml
cd demo
uv sync
uv run --no-sync python -c "import rb2, rb2.db._native, rb2.adapters.pydantic, extensions.search, extensions.feedback"
