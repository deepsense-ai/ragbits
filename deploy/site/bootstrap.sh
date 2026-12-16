#!/usr/bin/env bash
# One-time provisioning in an empty, billing-enabled project. Stop on name collisions.
set -euo pipefail
project=${1:?usage: deploy/site/bootstrap.sh PROJECT_ID [REGION]}
region=${2:-europe-west1}
bucket="gs://$project-site-builds"
builder="serviceAccount:ragbits-site-builder@$project.iam.gserviceaccount.com"
for api in iam artifactregistry cloudbuild run; do
    gcloud services enable "$api.googleapis.com" --project="$project"
done
gcloud iam service-accounts create ragbits-site-builder --project="$project" --display-name='Ragbits site builds'
gcloud iam service-accounts create ragbits-site --project="$project" --display-name='Ragbits static site (no project roles)'
gcloud storage buckets create "$bucket" --project="$project" --location="$region" \
    --uniform-bucket-level-access --public-access-prevention
policy=$(mktemp)
trap 'rm -f "$policy"' EXIT
echo '{"rule":[{"action":{"type":"Delete"},"condition":{"age":30}}]}' > "$policy"
gcloud storage buckets update "$bucket" --project="$project" --lifecycle-file="$policy"
gcloud storage buckets add-iam-policy-binding "$bucket" --project="$project" \
    --member="$builder" --role=roles/storage.objectUser
gcloud artifacts repositories create ragbits-site --project="$project" --location="$region" --repository-format=docker
gcloud artifacts repositories add-iam-policy-binding ragbits-site --project="$project" --location="$region" \
    --member="$builder" --role=roles/artifactregistry.writer
gcloud projects add-iam-policy-binding "$project" --member="$builder" --role=roles/logging.logWriter --condition=None
