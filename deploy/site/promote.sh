#!/usr/bin/env bash
# Promote only the reviewed static artifact. No credentials in the upload tree.
set -euo pipefail
export CLOUDSDK_CORE_PROJECT="${PROJECT:?}" CLOUDSDK_CORE_DISABLE_PROMPTS=1
site="${1:-dist/public}"
here=$(cd "$(dirname "$0")" && pwd)
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
revision=$(cat "$site/revision.txt")
version=$(cat "$site/version")
test -z "$(find "$site" -type l -print -quit)"
digest=$("$here/manifest.sh" "$site")
bucket=$(gcloud compute backend-buckets describe ragbits-static --format='value(bucketName)')
[[ "$bucket" =~ ^[a-z0-9][a-z0-9.-]+$ ]]
gcloud compute url-maps describe ragbits-site --global --format=json > "$work/live.json"
python3 "$here/routes.py" "$work/live.json" "$PROJECT" "$revision" "$version" "$digest" > "$work/new.json"
gcloud compute url-maps validate --source="$work/new.json" --global --load-balancing-scheme=EXTERNAL_MANAGED --format=json |
    jq -e '.result.loadSucceeded and .result.testPassed'

upload() {
    local source=$1 dest=$2 copy=$3
    mkdir "$copy"
    gcloud storage rsync --recursive --no-clobber "$source" "$dest"
    gcloud storage rsync --recursive "$dest" "$copy"
    diff -qr "$source" "$copy"
}
# The version endpoint can only select a snapshot after the snapshot is complete.
upload "$site/versions/v$version" "gs://$bucket/versions/v$version" "$work/snapshot"
dest="gs://$bucket/releases/$revision-$digest"
upload "$site" "$dest" "$work/release"
gcloud storage objects update "$dest/init" "$dest/version" "$dest/SHA256SUMS" "gs://$bucket/versions/v$version/SHA256SUMS" \
    --content-type='text/plain; charset=utf-8' --cache-control='no-store'
test "$(gcloud compute url-maps describe ragbits-site --global --format='value(fingerprint)')" = "$(jq -r .fingerprint "$work/live.json")"
gcloud compute url-maps import ragbits-site --global --source="$work/new.json"
gcloud compute url-maps invalidate-cdn-cache ragbits-site --global --path='/*'
for attempt in {1..60}; do
    if curl -fsS 'https://ragbits.dev/version?smoke=1' | cmp - "$site/version" &&
       curl -fsS 'https://ragbits.dev/init?smoke=1' | cmp - "$site/init" &&
       curl -fsS "https://ragbits.dev/versions/v$version/simple/rb2/" | cmp - "$site/simple/rb2/index.html" &&
       curl -fsS "https://ragbits.dev/versions/v$version/SHA256SUMS" | cmp - "$site/SHA256SUMS" &&
       curl -fsS https://ragbits.dev/docs.html | cmp - "$site/docs.html"; then
        exit 0
    fi
    sleep 10
done
echo 'The public site did not converge. Inspect the active URL map.' >&2
exit 1
