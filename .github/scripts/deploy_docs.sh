#!/bin/bash

set -euo pipefail

# Keep the key outside the checkout: everything in the working directory is synced to a public bucket.
GCP_CREDS="$(mktemp)"
trap 'rm -f "$GCP_CREDS"' EXIT
echo "$GCP_KEY" | base64 -d > "$GCP_CREDS"
gcloud auth activate-service-account --key-file "$GCP_CREDS"
gcloud config set project ds-internal-db-ally

set -x

# Upload built docs to a bucket. Excluded paths are neither uploaded nor deleted. Keep the alternatives
# inside one group: gcloud only anchors the first `^` of the pattern correctly.
gcloud storage rsync . gs://ragbits-documentation --recursive \
    --exclude '^(\.git/|\.github/|gcp_creds\.json$)' \
    --delete-unmatched-destination-objects

# Invalidate cached content in the CDN
gcloud compute url-maps invalidate-cdn-cache ragbits-documentation-lb \
    --path "/*" --async
