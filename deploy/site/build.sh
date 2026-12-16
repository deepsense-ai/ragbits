#!/usr/bin/env bash
# Produce the same installer artifact as Packages without needing a published GitHub ref.
set -euo pipefail
cd "$(git rev-parse --show-toplevel)"
project=${1:?usage: deploy/site/build.sh PROJECT_ID [REGION]}
region=${2:-europe-west1}
[[ $(uname -s) == Darwin ]] || { echo "Use a Mac with both Rust targets and the Apple SDK." >&2; exit 1; }
[[ -z $(git status --porcelain) ]] || { echo "Use a clean checkout." >&2; exit 1; }
rev=$(git rev-parse HEAD)
build=$(mktemp -d "${TMPDIR:-/tmp}/ragbits-site.XXXXXXXX")
trap 'rm -rf "$build"' EXIT
base="gs://$project-site-builds"
sa="projects/$project/serviceAccounts/ragbits-site-builder@$project.iam.gserviceaccount.com"
remote="$base/linux/$rev/$(uuidgen)"
mkdir "$build/linux" "$build/cli" "$build/web"
git archive "$rev" Cargo.toml Cargo.lock core launcher/ragbits launcher/console/dist contract skills |
    tar -xf - -C "$build/linux"
echo '# Already filtered by git archive' > "$build/linux/.gcloudignore"
gcloud builds submit "$build/linux" --project="$project" --region="$region" \
    --service-account="$sa" --gcs-source-staging-dir="$base/source" \
    --config=deploy/site/linux.yaml --substitutions="_OUTPUT=$remote" &
linux_job=$!
bin/cloud_packages.py --project="$project" --region="$region" --service-account="$sa" \
    --bucket="$project-site-builds" --output="$build/python"
for cpu in aarch64 x86_64; do
    cargo build --locked --release -p ragbits --target "$cpu-apple-darwin"
    cp "target/$cpu-apple-darwin/release/ragbits" "$build/cli/ragbits-macos-$cpu"
done
git archive "$rev" channels/web extensions | tar -xf - -C "$build/web"
npm --prefix "$build/web/channels/web" ci --no-audit --no-fund
npm --prefix "$build/web/channels/web" run build --workspace=apps/chat
wait "$linux_job"
CLOUDSDK_STORAGE_SLICED_OBJECT_DOWNLOAD_THRESHOLD=0 gcloud storage cp --project="$project" "$remote/ragbits-linux-*" "$build/cli/"
[[ $(git rev-parse HEAD) == "$rev" && -z $(git status --porcelain) ]] || {
    echo "Checkout changed during the build." >&2; exit 1;
}
uv run --no-project --python 3.12 python bin/build_site.py --strict --cli "$build/cli" \
    --wheels "$build/python" --chat "$build/web/channels/web/apps/chat/dist"
echo "$rev" > dist/site/public/revision.txt
