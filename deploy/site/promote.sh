#!/usr/bin/env bash
# Run from the repository root after verifying the rendered release.
set -euo pipefail
export CLOUDSDK_CORE_PROJECT="${PROJECT:?}" CLOUDSDK_CORE_DISABLE_PROMPTS=1
revision=$(git rev-parse HEAD)
test "$(cat dist/public/revision.txt)" = "$revision"
bucket=$(gcloud compute backend-buckets describe ragbits-static --format='value(bucketName)')
[[ "$bucket" =~ ^[a-z0-9][a-z0-9.-]+$ ]]
dest="gs://$bucket/releases/$revision"

# Refuse to replace custom routes or a different site's configuration.
current=$(curl -fsS "$ORIGIN/revision.txt")
python3 deploy/site/url_map.py --project "$PROJECT" --revision "$current" > dist/expected.json
python3 deploy/site/url_map.py --project "$PROJECT" --revision "$revision" > dist/new.json
gcloud compute url-maps describe ragbits-site --global --format=json > dist/live.json
jq -e --slurpfile expected dist/expected.json '
  del(.id,.kind,.creationTimestamp,.fingerprint,.selfLink,.description) == $expected[0]
' dist/live.json
gcloud compute url-maps validate --source=dist/new.json --global --load-balancing-scheme=EXTERNAL_MANAGED --format=json |
  jq -e '.loadSucceeded and .testPassed'

gcloud storage rsync --recursive --no-clobber dist/public "$dest"
gcloud storage objects update "$dest/init" "$dest/SHA256SUMS" --content-type='text/plain; charset=utf-8'
gcloud storage objects update "$dest/chat/chat.tar.gz" --content-type=application/gzip
mkdir dist/remote
gcloud storage rsync --recursive "$dest" dist/remote
diff -qr dist/public dist/remote
test "$(gcloud compute url-maps describe ragbits-site --global --format='value(fingerprint)')" = "$(jq -r .fingerprint dist/live.json)"
gcloud compute url-maps import ragbits-site --global --source=dist/new.json
gcloud compute url-maps invalidate-cdn-cache ragbits-site --global --path='/*'
for attempt in {1..60}; do
    if [[ "$(curl -fsS "$ORIGIN/revision.txt")" == "$revision" ]]; then
        curl -fsS "$ORIGIN/SHA256SUMS" | diff - dist/public/SHA256SUMS && exit 0
    fi
    sleep 10
done
echo 'The public site did not converge on the selected release.' >&2
exit 1
