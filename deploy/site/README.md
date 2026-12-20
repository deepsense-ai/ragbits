# Host the docs and installer

The public site uses a Google global external Application Load Balancer and Cloud CDN in front
of a private Cloud Storage bucket. The URL map selects a single release for the website, skills,
installer, launchers, chat archive, catalog and wheel index. Cloudflare serves DNS only.
Cloud Run is an optional alternative for private testing or a separate deployment.

## Public site infrastructure

Set `PROJECT`, `REGION`, `BUCKET` and the canonical HTTPS `ORIGIN`. Use a dedicated release bucket
with uniform access and public access prevention. Keep credentials, build inputs, old working
directories and logs out of it. Only put content approved for public download in this bucket.

For a new deployment, follow Google's [private backend bucket setup](https://cloud.google.com/load-balancing/docs/https/setup-global-ext-https-buckets).
Create the backend bucket `ragbits-static` with Cloud CDN enabled. Grant only the load balancer's
`service-PROJECT_NUMBER@https-lb.iam.gserviceaccount.com` identity the Storage Object Viewer
role for delivery. Use `FORCE_CACHE_ALL` with a 300-second edge TTL, a 60-second client TTL,
negative caching disabled and stale serving disabled. The URL map below is named `ragbits-site`.

Reserve global IPv4 and IPv6 addresses. Use [Certificate Manager DNS authorization](https://cloud.google.com/certificate-manager/docs/deploy-google-managed-dns-auth)
and keep the verification CNAME in DNS for renewal. Bind the certificate map and URL map to the
HTTPS proxy with global external managed forwarding rules on port 443. Before changing the apex
A and AAAA records, verify the certificate and the release using
`curl --resolve "ragbits.dev:443:$IPV4" https://ragbits.dev/revision.txt`. Keep DNS proxying disabled.

## Deploy a v2 tag with GitHub Actions

Download the successful tag run's `site` artifact as described below. Render it in a clean
checkout of the tag, scan the directory and unpacked downloads for secrets, then submit the
reviewed manifest digest. The `documentation` environment's base64-encoded `GCP_KEY` needs
access to the v2 backend bucket, release objects, URL map and CDN cache.

```sh
gh run download "$RUN_ID" -n site -D dist/site/public
bin/cloud_site.py --render-to dist/review --origin https://ragbits.dev
# Scan and review dist/review before dispatching.
gh workflow run deploy-docs.yml --ref "$TAG" -f project="$PROJECT" -f run_id="$RUN_ID" \
  -f manifest_sha256="$(deploy/site/manifest.sh dist/review)"
```

The workflow checks the rendered files against the digest and GitHub release, compares the
uploaded files byte for byte, validates the URL map and smoke-tests the public installer.

## Deploy or roll back a public release manually

Use the matching installer artifact described below. Run the following in a clean checkout
of its revision. Render into a fresh directory, scan the output and unpacked archives for secrets,
and compare all download hashes with the GitHub release. Use a new prefix for every release.

```sh
REV=$(git rev-parse HEAD)
OUT="dist/releases/$REV"
DEST="gs://$BUCKET/releases/$REV"
bin/cloud_site.py --render-to "$OUT" --origin "$ORIGIN"
gcloud storage rsync --recursive --no-clobber "$OUT" "$DEST" --project="$PROJECT"
gcloud storage objects update "$DEST/init" "$DEST/SHA256SUMS" --content-type='text/plain; charset=utf-8' --project="$PROJECT"
gcloud storage objects update "$DEST/chat/chat.tar.gz" --content-type=application/gzip --project="$PROJECT"
```

Verify the remote file list and hashes against the rendered directory. Set `REV` to the desired
full commit SHA for a rollout or rollback. The generated map includes routing tests for the
homepage, docs, installer, package index and Linux launcher. Review any existing map before
importing. The import replaces the complete map. Skip validation on initial creation if the
map does not exist yet, then validate it before pointing DNS at the load balancer.

```sh
python3 deploy/site/url_map.py --project "$PROJECT" --revision "$REV" > dist/url-map.json
gcloud compute url-maps validate --source=dist/url-map.json --global --load-balancing-scheme=EXTERNAL_MANAGED --project="$PROJECT"
# Continue only when loadSucceeded and testPassed are both true.
gcloud compute url-maps import ragbits-site --global --source=dist/url-map.json --project="$PROJECT"
gcloud compute url-maps invalidate-cdn-cache ragbits-site --path='/*' --global --project="$PROJECT"
curl -fsS "$ORIGIN/revision.txt"
deploy/site/smoke.sh "$ORIGIN"
```

Allow time for the new routing rules and caches to converge. Verify the served revision and
download hashes. Keep previous prefixes available for rollback.

## Prepare a matching installer artifact

Use a clean checkout and `uv`. Choose one path.

- **Packages workflow.** Check out the exact commit from a trusted successful run, then use
  `gh run download "$RUN_ID" -n site -D dist/site/public` in a fresh directory. The workflow
  tests native binaries and wheels on the target platforms. Verify `revision.txt` matches HEAD.
- **Before pushing.** On macOS with the Apple SDK, Node 22, npm, Rust and both macOS targets,
  run `deploy/site/build.sh "$PROJECT" "$REGION"`. This builds the chat and macOS launchers
  and wheels locally. Cloud Build compiles both static Linux launchers, four Linux wheels,
  the extension UIs and portable packages. The release gate checks all distributions.
  The command replaces `dist/site/public`. Cloud Build jobs already submitted may finish and
  incur charges if a local step fails.

## Optional Cloud Run provisioning

Use a billing-enabled project approved for the source and build costs. Run from the repository
root with an authenticated Google Cloud CLI. Set `PROJECT` to the project ID. The examples
use `europe-west1` throughout. Keep the same region for subsequent builds.

```sh
export PROJECT=your-project-id
export REGION=europe-west1
deploy/site/bootstrap.sh "$PROJECT" "$REGION"
```

Run bootstrap only for new resources. It stops on collisions. It enables IAM, Cloud Build,
Artifact Registry and Cloud Run. It creates a private `PROJECT-site-builds` bucket with public
access prevention and a 30-day lifecycle, a `ragbits-site` Docker repository and two service
accounts. The builder can write logs, use objects in that bucket and push to that repository.
The runtime account has no project roles. Limit bucket writers to trusted builders and operators.
Images are retained separately in Artifact Registry. Keep rollback digests when pruning them.

The operator needs permission to submit and inspect builds, read the project number, stage
and download build inputs and outputs, and act as the builder. Deploying additionally requires
Cloud Run deployment and access policy permissions, image read access and permission to act
as the runtime identity. No downloaded service account key is needed.

## Cloud Run with a read-only bucket mount

After provisioning, set `BUCKET` to a new, globally unique bucket name and `ORIGIN` to the canonical
HTTPS origin. Keep the release bucket separate from the build bucket, which expires its objects.
Run this once to grant the runtime service account read access only to the release bucket.

```sh
gcloud storage buckets create "gs://$BUCKET" --project="$PROJECT" --location="$REGION" \
  --uniform-bucket-level-access --public-access-prevention
gcloud storage buckets add-iam-policy-binding "gs://$BUCKET" --project="$PROJECT" \
  --member="serviceAccount:ragbits-site@$PROJECT.iam.gserviceaccount.com" --role=roles/storage.objectViewer
```

Build the nginx image once and repeat when the server configuration changes. The `server` target
contains no site files. Use the digest from the completed build as `SERVER_IMAGE`.

```sh
REPO="$REGION-docker.pkg.dev/$PROJECT/ragbits-site/server"
BUILD_ID=$(gcloud builds submit deploy/site --project="$PROJECT" --region="$REGION" \
  --service-account="projects/$PROJECT/serviceAccounts/ragbits-site-builder@$PROJECT.iam.gserviceaccount.com" \
  --gcs-source-staging-dir="gs://$PROJECT-site-builds/source" --config=deploy/site/server.yaml \
  --substitutions="_IMAGE=$REPO:$(git rev-parse HEAD)" --suppress-logs --format='value(id)')
DIGEST=$(gcloud builds describe "$BUILD_ID" --project="$PROJECT" --region="$REGION" \
  --format='value(results.images[0].digest)')
SERVER_IMAGE="$REPO@$DIGEST"
```

For each matching installer artifact, render into a fresh directory, then upload it under the
source commit. Never overwrite a prefix that a revision serves. Verify the uploaded files before
switching traffic. Keep previous prefixes and image digests for rollback.

```sh
REV=$(git rev-parse HEAD)
OUT="dist/releases/$REV"
bin/cloud_site.py --render-to "$OUT" --origin "$ORIGIN"
gcloud storage rsync --recursive --no-clobber "$OUT" "gs://$BUCKET/releases/$REV" --project="$PROJECT"
gcloud storage rsync --recursive --checksums-only --dry-run "$OUT" "gs://$BUCKET/releases/$REV" --project="$PROJECT"
```

The dry run should report no changes. Check for unexpected files under the prefix, scan the
unpacked archives and compare the downloads with the release checksums. If the gcloud CRC32C
helper is unavailable, compare the object list and download hashes against the rendered directory.
Deploy with the existing service access policy.
For a first deployment keep the service private until it has passed verification.

```sh
gcloud run deploy ragbits-site --project="$PROJECT" --region="$REGION" --image="$SERVER_IMAGE" \
  --service-account="ragbits-site@$PROJECT.iam.gserviceaccount.com" --execution-environment=gen2 \
  --port=8080 --min=0 --max=3 --memory=512Mi --cpu=1 \
  --add-volume="name=website,type=cloud-storage,bucket=$BUCKET,readonly=true,mount-options=only-dir=releases/$REV;implicit-dirs;file-mode=0444;dir-mode=0555" \
  --add-volume-mount=volume=website,mount-path=/srv/site
```

Check `/revision.txt` against `$REV` and run the smoke test below. When using a custom domain,
configure DNS with the records supplied by the Cloud Run domain mapping and wait for TLS.

## Alternative self-contained image

Use this mode on a service without a volume mounted at `/srv/site`. A mount would hide the
bundled files.

```sh
mise run docs:check
uv run --group website pytest tests/test_website.py tests/test_cloud_site.py tests/test_release_packages.py
bin/cloud_site.py --project "$PROJECT" --region "$REGION" --deploy-private
```

Omit `--deploy-private` for an image-only build. The flag enforces authenticated access,
including on an existing service. Use `--site DIRECTORY` for an alternate extracted artifact.
The tool checks the revision, launcher architectures, complete wheel matrix and chat manifest.
It regenerates the simple index, including hashes, from the validated wheels. Cloud Build
renders the docs, pins links to the revision, writes the HTTPS origin into `/init` and
tests the container before pushing it. Deployment uses the returned digest and scales from
zero to three instances. The default origin is the deterministic Cloud Run URL. If using a
custom domain, configure its HTTPS routing first and supply `--origin https://your-host`.

## Verify the private service

Start an authenticated proxy on loopback with an identity that can invoke the service.

```sh
gcloud run services proxy ragbits-site --project="$PROJECT" --region="$REGION" --port=8686
```

In a second terminal run `deploy/site/smoke.sh http://127.0.0.1:8686`. It uses a temporary
project, overrides the distribution URL for every nested download, runs `/init` without an
agent session, resolves dependencies and imports the native database module. A plain curl
to the hosted URL should return 401 or 403 while the service is private. Stop the proxy with
Ctrl+C. For an interactive install through the proxy, keep it running while using the project
and set `RAGBITS_DIST_URL=http://127.0.0.1:8686` in the shell that runs the installer.

## Cloud Run release and rollback

Before public access, publish the matching source revision and check its GitHub links. Review
`/revision.txt`, `/SHA256SUMS` and the installer flow. Public access exposes **every** download
in the selected release. Change the service's invoker policy only as a separate approved release action.
Keep the source bucket and registry private. Once public, repeat the smoke check against the
canonical HTTPS origin. From an empty directory, the user-facing command is
`curl -fsSL "$ORIGIN/init" | bash`. For only the CLI and chat, use `curl -fsSL "$ORIGIN/init" | bash -s -- --install-only`.

To roll back, select the last verified revision and route all traffic to it. This restores the
matching docs and downloads. It does not change invoker permissions.

```sh
gcloud run revisions list --service=ragbits-site --project="$PROJECT" --region="$REGION"
gcloud run services update-traffic ragbits-site --project="$PROJECT" --region="$REGION" \
    --to-revisions="$PREVIOUS_REVISION=100"
```
