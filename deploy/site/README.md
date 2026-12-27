# Host the docs and installer

The public site uses a Google global external Application Load Balancer and Cloud CDN in front
of a private Cloud Storage bucket. The URL map selects one release for the website, skills, installer, version and package
metadata. GitHub Releases hosts the launchers and chat archive. PyPI hosts the Python wheels. Cloudflare serves DNS only.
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

Use **Deploy documentation** on the public `v2` branch with the successful tag run ID from
**Packages**. Leave the manifest field empty for a preview. This builds the docs and package
catalog from the release tag and uses the workflow checkout's `website/init`, so installer
fixes can ship without republishing the packages. The preview verifies the tag commit and
release assets, compares PyPI wheel hashes with GitHub, tests both installation modes and
scans the upload directory. Review the `ragbits-site` artifact and its digest in the job summary.

```sh
gh workflow run deploy-docs.yml --ref v2 -f run_id="$RUN_ID"
# After reviewing the preview, use the same run ID and the digest from the summary.
gh workflow run deploy-docs.yml --ref v2 -f run_id="$RUN_ID" -f manifest_sha256="$DIGEST"
```

The `documentation` environment must allow the protected `v2` branch. Set environment variables
`GCP_PROJECT`, `GCP_PROVIDER` (the full Workload Identity Federation provider resource name) and
`GCP_SERVICE_ACCOUNT` (deployment service account email). Restrict federation to the public
repository, deployment workflow, environment and approved refs. The account needs to read the
backend bucket, list, create, read and update object metadata in the release bucket, validate
and update the URL map, poll global operations and invalidate the CDN cache.

### Publish, fix or withdraw a recipe

Recipes are served at `/recipes/v1/`, outside the release directories, so they change without a
release and no site promotion or rollback touches them. `v1` is the version of the format.

1. Change `recipes/<id>/` following `recipes/README.md`, and merge it. A new recipe is a new folder, a
   fix is an edit, and a withdrawal deletes the folder. `requires` is the oldest Ragbits version that can
   run the recipe. Only one version of a recipe is on offer: raising `requires` hides it from older ones.
2. Preview. This builds the files, scans them and runs every recipe offline with the packages of the
   release that ragbits.dev serves. Review the `ragbits-recipes` artifact and the digest in the summary.
3. Publish the same commit with that digest.

```sh
gh workflow run deploy-docs.yml --ref v2 -f publish=recipes
gh workflow run deploy-docs.yml --ref v2 -f publish=recipes -f manifest_sha256="$DIGEST"
```

**Publish the recipes again after promoting every release.** A recipe that needs a newer release than the
one ragbits.dev serves is left out of both lists, because it could not be checked. The promotion does not
change the lists, so such a recipe appears only with the next publishing. The lists may be empty: with
2.0.0rc2, which has no `ragbits init --recipes`, they are, and the installer shows no recipe screen. The
installer and the launcher also compare `requires` themselves, so a list that is ahead of the installed
release does no harm.

To roll back, revert the commit and publish again. Recipe files are named after their content and are
never removed or replaced, so the old one is still there and only `index.json` and `recipes.txt`
change. A withdrawn recipe is no longer offered, but its file can still be downloaded by its full
name. If one must disappear, for example because it holds a secret, delete the object by hand and
invalidate its path. Projects already created from a recipe are not changed.

The first time, promote the site once with this version of `routes.py`, which adds the `/recipes/`
route. The deployment account must also be allowed to replace the two lists, which in Cloud Storage
needs `storage.objects.delete`. Grant it only for `recipes/v1/index.json` and `recipes/v1/recipes.txt`
with an IAM condition on the object name. Until then publishing fails before the lists change.

The lists are uploaded with a lifetime of 60 seconds and the recipe files with a year. The backend's
`FORCE_CACHE_ALL` mode overrides both: everything is kept for 300 seconds at the edge and 60 seconds
by clients. Publishing therefore invalidates `/recipes/v1/*`, and a client may see the old list
for another minute.

Check recipes locally against a release, with its tag fetched:

```sh
uv run --no-project --python 3.12 python bin/recipe_files.py --release "$VERSION" --out dist/recipes
deploy/site/check_recipes.sh dist/recipes "$VERSION"
```

### Check the public site

After each promotion, `check-site.yml` follows the released README on Linux and macOS against
ragbits.dev. It also fails when the site, PyPI and GitHub offer different versions, so expect a
failure between publishing a tag and promoting it. The daily schedule only runs from the
default branch. Run the same check locally, in a temporary home, with `python3 deploy/site/live_check.py`.

### Installer contract

`GET /version` returns the active Python version as plain text, for example `2.0.0rc2`. Each
release installer reads it once, including in install-only mode. It uses that version to fetch
the CLI and chat from GitHub Releases and checks their SHA-256 digests before installation.
The recorded distribution URL ends in `/versions/v2.0.0rc2` for this example. The launcher
uses that URL for the catalog and a hash-pinned HTML index linking directly to PyPI files.
A saved script follows future promotions while existing projects keep their selected index.

### Check locally or promote manually

Use a fresh output directory and a local copy of the public tag. The smoke test installs real
release artifacts into a temporary home using a loopback preview.

```sh
deploy/site/release_site.py "$TAG" --out dist/review
uv run --no-project --python 3.12 python deploy/site/smoke.py dist/review
gitleaks dir --redact dist/review
deploy/site/manifest.sh dist/review
# With the reviewed tree and an authenticated deployment account:
PROJECT="$PROJECT" deploy/site/promote.sh dist/review
```

Promotion requires the existing `ragbits-site` map and `ragbits-static` backend. It validates
the new routes, uploads the immutable version directory first and verifies both uploads byte
for byte. The map switches only if the previous fingerprint still matches. Legacy download
paths stay on the original release for old lockfiles and installers. After invalidation the
workflow checks the public docs, version, installer, index and checksums. A failed check after
the switch requires manual rollback. Rebuild and promote the previous release to roll back.
Keep the original map for a return to the original hosting layout.

## Self-contained hosting

The following Cloud Run options package their own downloads. They use the local installer mode
and can run independently of the public release index.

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
