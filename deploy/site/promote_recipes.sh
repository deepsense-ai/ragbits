#!/usr/bin/env bash
# Publish the reviewed recipes at /recipes/v1/, apart from the site's releases. Removes nothing: a
# recipe file never changes and stays, so an index someone already read keeps working.
set -euo pipefail
export CLOUDSDK_CORE_PROJECT="${PROJECT:?}" CLOUDSDK_CORE_DISABLE_PROMPTS=1
recipes="${1:-dist/recipes}"
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
test -z "$(find "$recipes" -type l -print -quit)"
# May be empty: a release that no recipe fits yet, or all of them withdrawn.
files=$(jq -r '.recipes[].file' "$recipes/index.json")
jq -e '.format == 1' "$recipes/index.json" > /dev/null
bucket=$(gcloud compute backend-buckets describe ragbits-static --format='value(bucketName)')
[[ "$bucket" =~ ^[a-z0-9][a-z0-9.-]+$ ]]
gcloud compute url-maps describe ragbits-site --global --format=json > "$work/map.json"
jq -e 'any(.pathMatchers[].routeRules[]; any(.matchRules[]; .prefixMatch == "/recipes/"))' "$work/map.json" > /dev/null || {
    echo 'The site has no route for /recipes/. Promote the site once with this version of routes.py.' >&2
    exit 1
}
dest="gs://$bucket/recipes/v1"
json='application/json; charset=utf-8'
mkdir "$work/copy"
for file in $files; do
    gcloud storage cp --no-clobber --content-type="$json" --cache-control='public, max-age=31536000, immutable' \
        "$recipes/$file" "$dest/$file"
    gcloud storage cp "$dest/$file" "$work/copy/$file"
    cmp "$recipes/$file" "$work/copy/$file"
done
# Only now can a list name them. The installer's list goes last: it sends people to the launcher,
# which reads the index.
gcloud storage cp --content-type="$json" --cache-control='public, max-age=60' "$recipes/index.json" "$dest/index.json"
gcloud storage cp --content-type='text/plain; charset=utf-8' --cache-control='public, max-age=60' \
    "$recipes/recipes.txt" "$dest/recipes.txt"
gcloud compute url-maps invalidate-cdn-cache ragbits-site --global --path='/recipes/v1/*'
public() {
    local file
    for file in $files index.json recipes.txt; do
        curl -fsS "https://ragbits.dev/recipes/v1/$file" | cmp - "$recipes/$file" || return 1
    done
}
for attempt in {1..30}; do
    if public; then exit 0; fi
    sleep 10
done
echo 'The public recipes did not converge. Compare the lists in the bucket with the site.' >&2
exit 1
