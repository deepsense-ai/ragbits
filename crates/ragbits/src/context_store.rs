//! The build context stored beside the image (@nb/adr/0031, @nb/adr/0033, #144).
//!
//! `ragbits submit --remote --context <dir>` uploads a tarball; this module is what the launcher
//! does with it before the provider ever sees a spec:
//!
//! 1. **Inspect** it on arrival ([`inspect`]): a `.dockerignore` is mandatory, a `.git` history
//!    is refused, and a secret scan runs over the entries — because a context is a directory dump
//!    that will eventually contain a `.env` or a private key, and the registry keeps what it is
//!    handed for as long as the image lives. The builder trusts what it receives; the gate is here.
//! 2. **Push** it to the deployment's registry as an OCI 1.1 artifact ([`ContextStore::push`]),
//!    named by digest, in the repository the image will be pushed to — so one credential and one
//!    garbage-collection policy cover both. The spec's `source.context` becomes that reference and
//!    the provider's builder pulls it with `oras` (hence the oras unpack annotation on the layer).
//! 3. **Attach** it to the image once the provider reports the digest it built
//!    ([`ContextStore::attach`]): a second, tiny manifest with `subject` = the image manifest, which
//!    is what makes the registry cascade the context's lifetime to the image's (#134 verified this
//!    against Artifact Registry; the `OCI-Subject` response header is the proof the registry took
//!    the subject, and its absence is logged rather than papered over with a fallback tag).
//!
//! The registry is spoken to over the distribution API directly (blob upload, manifest put, the
//! referrers list) with a token-exchange client small enough to read in one sitting — pulling an
//! OCI library into the launcher for three endpoints would cost more than it saves.

use std::collections::{BTreeMap, HashMap, HashSet};
use std::io::Read;
use std::sync::Mutex;
use std::time::Duration;

use anyhow::{bail, Context, Result};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

use crate::brand;

/// The OCI `artifactType` of a stored context. The provider matches on the same string
/// (`rb2.provider_kubernetes.builds.spec.CONTEXT_ARTIFACT_TYPE`).
pub const CONTEXT_ARTIFACT_TYPE: &str = "application/vnd.rb2.build-context.v1+tar";
const LAYER_MEDIA_TYPE: &str = "application/vnd.oci.image.layer.v1.tar+gzip";
const MANIFEST_MEDIA_TYPE: &str = "application/vnd.oci.image.manifest.v1+json";
const INDEX_MEDIA_TYPE: &str = "application/vnd.oci.image.index.v1+json";
const EMPTY_MEDIA_TYPE: &str = "application/vnd.oci.empty.v1+json";
const EMPTY_BLOB: &[u8] = b"{}";
/// `oras pull` extracts a layer carrying this annotation into `<output>/<title>`; the builder's
/// `pull-context` init container relies on it, and `CONTEXT_TITLE` is the directory it expects.
const ANNOTATION_UNPACK: &str = "io.deis.oras.content.unpack";
pub const CONTEXT_TITLE: &str = "context";
/// Ragbits's own annotations on the artifact, for whoever browses the registry later.
const ANNOTATION_PROJECT: &str = "dev.rb2.project";
const ANNOTATION_DOCKERIGNORE: &str = "dev.rb2.dockerignore.sha256";
const ANNOTATION_SCAN: &str = "dev.rb2.secret-scan";
/// On the referrer manifest: the image it was attached to, which is how `is_attached` recognises
/// its own work in a referrers list.
const ANNOTATION_IMAGE: &str = "dev.ragbits.image";

const DEFAULT_MAX_BYTES: u64 = 64 * 1024 * 1024;
const REQUEST_TIMEOUT: Duration = Duration::from_secs(60);
/// Entries larger than this are not content-scanned (they are wheels, models, media); their names
/// still are.
const SCAN_CONTENT_LIMIT: u64 = 1024 * 1024;

// --- configuration ----------------------------------------------------------------------------

/// `[provider.context_store]`.
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ContextStoreConfig {
    /// Repository prefix contexts are pushed under — `{registry}/{project}` — and it must be the
    /// prefix the provider's builder pushes images under (`RAGBITS_BUILD_REGISTRY`), because the
    /// context is attached to the image *in the same repository*; a different one cannot hold a
    /// referrer of it.
    pub registry: String,
    #[serde(default)]
    pub auth: ContextStoreAuth,
    /// Largest compressed context accepted on upload. Advertised to the CLI, which refuses before
    /// sending.
    #[serde(default = "default_max_bytes")]
    pub max_bytes: u64,
}

fn default_max_bytes() -> u64 {
    DEFAULT_MAX_BYTES
}

#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize, Default)]
#[serde(rename_all = "kebab-case")]
pub enum ContextStoreAuth {
    /// `user:password` from [`brand::ENV_CONTEXT_STORE_CREDENTIAL`], exchanged for a bearer token
    /// when the registry asks for one. Any registry; for Artifact Registry a service-account key
    /// as `_json_key_base64:<key>`.
    #[default]
    Basic,
    /// The pod's service-account token from the GCE metadata server, as Artifact Registry's
    /// `oauth2accesstoken` user — Workload Identity, no secret at rest. GKE only.
    GcpMetadata,
    /// Anonymous. A kind/minikube registry; never production.
    None,
}

impl ContextStoreConfig {
    pub fn credential() -> Option<String> {
        std::env::var(brand::ENV_CONTEXT_STORE_CREDENTIAL).ok().filter(|v| !v.is_empty())
    }

    pub fn validate(&self) -> Result<()> {
        let (host, path) = self.registry.split_once('/').unwrap_or((&self.registry, ""));
        if host.is_empty() || host.contains("://") {
            bail!(
                "provider.context_store.registry is `host[/path]` without a scheme, got {:?}",
                self.registry
            );
        }
        if path.ends_with('/') || path.contains('@') || path.contains(':') {
            bail!(
                "provider.context_store.registry is a repository prefix, not a reference: {:?}",
                self.registry
            );
        }
        if self.auth == ContextStoreAuth::Basic {
            match Self::credential() {
                Some(cred) if cred.contains(':') => {}
                Some(_) => bail!("{} must be `user:password`", brand::ENV_CONTEXT_STORE_CREDENTIAL),
                None => bail!(
                    "provider.context_store.auth = \"basic\" needs {} in the environment",
                    brand::ENV_CONTEXT_STORE_CREDENTIAL
                ),
            }
        }
        if self.max_bytes == 0 {
            bail!("provider.context_store.max_bytes must be positive");
        }
        Ok(())
    }
}

// --- inspection ---------------------------------------------------------------------------------

/// What an accepted context looked like — recorded on the artifact, not just logged.
#[derive(Debug, Clone)]
pub struct Inspection {
    pub entries: usize,
    pub dockerignore_sha256: String,
}

/// One reason a context is refused, worded for the person who packed it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Finding {
    pub path: String,
    pub reason: String,
}

impl std::fmt::Display for Finding {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        write!(f, "{}: {}", self.path, self.reason)
    }
}

#[derive(Debug)]
pub enum Refusal {
    /// Not a gzipped tar, or an entry outside the root.
    Malformed(String),
    /// The policy gate: every finding, so one round-trip fixes them all.
    Rejected(Vec<Finding>),
}

impl std::fmt::Display for Refusal {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::Malformed(why) => write!(f, "the context is not a usable tar.gz: {why}"),
            Self::Rejected(findings) => {
                writeln!(f, "the context was refused before anything was stored:")?;
                for finding in findings {
                    writeln!(f, "  - {finding}")?;
                }
                write!(f, "fix the files or exclude them in .dockerignore, then submit again")
            }
        }
    }
}

impl std::error::Error for Refusal {}

/// The mandatory `.dockerignore` check and the secret scan, on the bytes as they arrived.
pub fn inspect(archive: &[u8]) -> std::result::Result<Inspection, Refusal> {
    let mut tar = tar::Archive::new(flate2::read::GzDecoder::new(archive));
    let entries = tar.entries().map_err(|e| Refusal::Malformed(e.to_string()))?;
    let mut findings = Vec::new();
    let mut count = 0usize;
    let mut dockerignore: Option<Vec<u8>> = None;
    let mut seen_git = false;
    for entry in entries {
        let mut entry = entry.map_err(|e| Refusal::Malformed(e.to_string()))?;
        let path = entry.path().map_err(|e| Refusal::Malformed(e.to_string()))?;
        let path =
            path.to_string_lossy().trim_start_matches("./").trim_end_matches('/').to_string();
        if path.is_empty() {
            continue;
        }
        if path.split('/').any(|seg| seg == "..") || path.starts_with('/') {
            return Err(Refusal::Malformed(format!("entry {path:?} escapes the context root")));
        }
        count += 1;
        let segments: Vec<&str> = path.split('/').collect();
        let name = segments.last().copied().unwrap_or("");
        let is_file = entry.header().entry_type().is_file();
        if segments.first() == Some(&".git") {
            if !seen_git {
                findings.push(Finding {
                    path: ".git".into(),
                    reason:
                        "a git history travels with the context; `.git` must be in .dockerignore"
                            .into(),
                });
                seen_git = true;
            }
            continue;
        }
        if path == ".dockerignore" && is_file {
            let mut bytes = Vec::new();
            entry.read_to_end(&mut bytes).map_err(|e| Refusal::Malformed(e.to_string()))?;
            dockerignore = Some(bytes);
            continue;
        }
        if let Some(reason) = refused_name(name) {
            findings.push(Finding { path: path.clone(), reason: reason.into() });
            continue;
        }
        if !is_file || entry.size() > SCAN_CONTENT_LIMIT || entry.size() == 0 {
            continue;
        }
        let mut bytes = Vec::with_capacity(entry.size() as usize);
        entry.read_to_end(&mut bytes).map_err(|e| Refusal::Malformed(e.to_string()))?;
        if bytes.iter().take(8192).any(|b| *b == 0) {
            continue; // binary
        }
        let text = String::from_utf8_lossy(&bytes);
        for (line_no, line) in text.lines().enumerate() {
            if let Some(what) = secret_in(line) {
                findings.push(Finding {
                    path: format!("{path}:{}", line_no + 1),
                    reason: format!("looks like {what}"),
                });
                break; // one finding per file is enough to name it
            }
        }
    }
    match dockerignore {
        None => findings.insert(
            0,
            Finding {
                path: ".dockerignore".into(),
                reason: "missing — a .dockerignore at the context root is mandatory (@nb/adr/0031)"
                    .into(),
            },
        ),
        Some(ref bytes) if bytes.iter().all(|b| b.is_ascii_whitespace()) => findings.insert(
            0,
            Finding {
                path: ".dockerignore".into(),
                reason: "is empty; it has to exclude at least .git and .env".into(),
            },
        ),
        Some(_) => {}
    }
    if !findings.is_empty() {
        return Err(Refusal::Rejected(findings));
    }
    Ok(Inspection {
        entries: count,
        dockerignore_sha256: hex(&Sha256::digest(dockerignore.unwrap_or_default())),
    })
}

/// File names that are a secret by convention, whatever they contain.
fn refused_name(name: &str) -> Option<&'static str> {
    const ENV_EXAMPLES: [&str; 5] =
        [".env.example", ".env.sample", ".env.template", ".env.dist", ".env.schema"];
    if (name == ".env" || name.starts_with(".env.")) && !ENV_EXAMPLES.contains(&name) {
        return Some("an environment file; secrets reach an instance through the spec's `secrets`, never the image");
    }
    if matches!(name, "id_rsa" | "id_dsa" | "id_ecdsa" | "id_ed25519") {
        return Some("an SSH private key");
    }
    for suffix in [".pem", ".key", ".p12", ".pfx", ".jks", ".keystore"] {
        if name.ends_with(suffix) {
            return Some("a key or certificate store");
        }
    }
    if matches!(name, ".netrc" | ".pypirc" | ".npmrc" | ".git-credentials") {
        return Some("a credentials file for a package index or remote");
    }
    None
}

/// A token shape: prefix, the length of the run that follows it, the run's character class, and
/// what to call it.
type TokenShape = (&'static str, usize, fn(char) -> bool, &'static str);

/// A token-shaped substring in one line: well-known prefixes followed by the run of characters
/// their issuer uses. No regex crate; each shape is a prefix plus a counted character class.
fn secret_in(line: &str) -> Option<&'static str> {
    if line.contains("-----BEGIN ") && line.contains(" PRIVATE KEY-----") {
        return Some("a PEM private key");
    }
    let shapes: [TokenShape; 14] = [
        ("AKIA", 16, |c| c.is_ascii_uppercase() || c.is_ascii_digit(), "an AWS access key id"),
        ("ASIA", 16, |c| c.is_ascii_uppercase() || c.is_ascii_digit(), "an AWS access key id"),
        ("ghp_", 36, |c| c.is_ascii_alphanumeric(), "a GitHub personal token"),
        ("gho_", 36, |c| c.is_ascii_alphanumeric(), "a GitHub OAuth token"),
        ("ghs_", 36, |c| c.is_ascii_alphanumeric(), "a GitHub app token"),
        (
            "github_pat_",
            22,
            |c| c.is_ascii_alphanumeric() || c == '_',
            "a GitHub fine-grained token",
        ),
        ("glpat-", 20, |c| c.is_ascii_alphanumeric() || c == '-' || c == '_', "a GitLab token"),
        ("xoxb-", 10, |c| c.is_ascii_alphanumeric() || c == '-', "a Slack bot token"),
        ("xoxp-", 10, |c| c.is_ascii_alphanumeric() || c == '-', "a Slack user token"),
        ("AIza", 35, |c| c.is_ascii_alphanumeric() || c == '-' || c == '_', "a Google API key"),
        (
            "sk-ant-",
            20,
            |c| c.is_ascii_alphanumeric() || c == '-' || c == '_',
            "an Anthropic API key",
        ),
        (
            "sk-proj-",
            20,
            |c| c.is_ascii_alphanumeric() || c == '-' || c == '_',
            "an OpenAI API key",
        ),
        ("sk_live_", 20, |c| c.is_ascii_alphanumeric(), "a Stripe live key"),
        ("hf_", 30, |c| c.is_ascii_alphanumeric(), "a Hugging Face token"),
    ];
    for (prefix, run, class, what) in shapes {
        let mut rest = line;
        while let Some(at) = rest.find(prefix) {
            let tail = &rest[at + prefix.len()..];
            if tail.chars().take(run).filter(|c| class(*c)).count() == run {
                // Placeholders in docs and examples: the run is all one character or says so.
                let sample: String = tail.chars().take(run).collect();
                let placeholder = sample.chars().all(|c| c == sample.chars().next().unwrap_or('x'))
                    || sample.to_ascii_lowercase().contains("xxxx")
                    || sample.to_ascii_lowercase().contains("example");
                if !placeholder {
                    return Some(what);
                }
            }
            rest = &rest[at + prefix.len()..];
        }
    }
    None
}

// --- the registry client ------------------------------------------------------------------------

/// What `push` hands back: the reference the spec names (`{registry}/{project}@sha256:…`).
#[derive(Debug, Clone)]
pub struct StoredContext {
    pub reference: String,
}

pub struct ContextStore {
    config: ContextStoreConfig,
    http: reqwest::Client,
    /// Bearer tokens by repository, from the registry's own token service.
    tokens: Mutex<HashMap<String, String>>,
    /// `(context reference, image reference)` pairs attached since boot. The registry is the
    /// record; this only saves asking it again every tick.
    attached: Mutex<HashSet<(String, String)>>,
}

impl ContextStore {
    pub fn new(config: ContextStoreConfig) -> Result<Self> {
        config.validate()?;
        let http = reqwest::Client::builder()
            .timeout(REQUEST_TIMEOUT)
            .redirect(reqwest::redirect::Policy::none())
            .build()
            .context("building the registry client")?;
        Ok(Self {
            config,
            http,
            tokens: Mutex::new(HashMap::new()),
            attached: Mutex::new(HashSet::new()),
        })
    }

    pub fn config(&self) -> &ContextStoreConfig {
        &self.config
    }

    pub fn max_bytes(&self) -> u64 {
        self.config.max_bytes
    }

    /// Whether `reference` names something in this store: the only contexts the launcher attaches
    /// are the ones it pushed.
    pub fn owns(&self, reference: &str) -> bool {
        reference.starts_with(&format!("{}/", self.config.registry))
            && reference.contains("@sha256:")
    }

    fn repository(&self, project: &str) -> (String, String) {
        let (host, prefix) =
            self.config.registry.split_once('/').unwrap_or((&self.config.registry, ""));
        let name =
            if prefix.is_empty() { project.to_string() } else { format!("{prefix}/{project}") };
        (host.to_string(), name)
    }

    fn split_reference(&self, reference: &str) -> Result<(String, String, String)> {
        let (repo, digest) = reference.rsplit_once('@').context("a reference pinned by digest")?;
        let (host, name) = repo.split_once('/').context("a reference with a host")?;
        Ok((host.to_string(), name.to_string(), digest.to_string()))
    }

    fn scheme(host: &str) -> &'static str {
        let bare = host.split(':').next().unwrap_or(host);
        if matches!(bare, "localhost" | "127.0.0.1" | "::1" | "[::1]")
            || host.ends_with(".svc")
            || host.contains(".svc:")
        {
            "http"
        } else {
            "https"
        }
    }

    /// Push the tarball as an OCI artifact into `{registry}/{project}`, named by digest.
    pub async fn push(
        &self,
        project: &str,
        archive: &[u8],
        inspection: &Inspection,
    ) -> Result<StoredContext> {
        let (host, name) = self.repository(project);
        let layer_digest = format!("sha256:{}", hex(&Sha256::digest(archive)));
        let empty_digest = format!("sha256:{}", hex(&Sha256::digest(EMPTY_BLOB)));
        self.ensure_blob(&host, &name, &empty_digest, EMPTY_BLOB).await?;
        self.ensure_blob(&host, &name, &layer_digest, archive).await?;
        let mut annotations = BTreeMap::new();
        annotations.insert("org.opencontainers.image.created".to_string(), now_rfc3339());
        annotations.insert(ANNOTATION_PROJECT.to_string(), project.to_string());
        annotations
            .insert(ANNOTATION_DOCKERIGNORE.to_string(), inspection.dockerignore_sha256.clone());
        annotations
            .insert(ANNOTATION_SCAN.to_string(), format!("clean; {} entries", inspection.entries));
        let manifest = serde_json::json!({
            "schemaVersion": 2,
            "mediaType": MANIFEST_MEDIA_TYPE,
            "artifactType": CONTEXT_ARTIFACT_TYPE,
            "config": { "mediaType": EMPTY_MEDIA_TYPE, "digest": empty_digest, "size": EMPTY_BLOB.len() },
            "layers": [{
                "mediaType": LAYER_MEDIA_TYPE,
                "digest": layer_digest,
                "size": archive.len(),
                "annotations": {
                    "org.opencontainers.image.title": CONTEXT_TITLE,
                    ANNOTATION_UNPACK: "true",
                },
            }],
            "annotations": annotations,
        });
        let body = serde_json::to_vec(&manifest)?;
        let digest = format!("sha256:{}", hex(&Sha256::digest(&body)));
        self.put_manifest(&host, &name, &digest, &body).await?;
        // A human handle beside the digest, and a shield against a "delete untagged" cleanup
        // policy taking the context before its image exists.
        let tag = format!("ctx-{}", &digest[7..23]);
        self.put_manifest(&host, &name, &tag, &body).await?;
        Ok(StoredContext { reference: format!("{host}/{name}@{digest}") })
    }

    /// Attach the stored context to the image built from it: a copy of the context manifest with
    /// `subject` = the image manifest. Returns whether the registry confirmed the subject
    /// (`OCI-Subject`); `false` means it stored the manifest but will not list it as a referrer,
    /// so the lifetime cascade is not in force — the operator is told, nothing else changes.
    pub async fn attach(&self, context: &str, image: &str) -> Result<bool> {
        let (host, name, context_digest) = self.split_reference(context)?;
        let (image_host, image_name, image_digest) = self.split_reference(image)?;
        if (host.as_str(), name.as_str()) != (image_host.as_str(), image_name.as_str()) {
            bail!("context {context} and image {image} are in different repositories; a referrer must share one");
        }
        let manifest_url =
            format!("{}://{host}/v2/{name}/manifests/{context_digest}", Self::scheme(&host));
        let response = self
            .send(&host, &name, "pull", || {
                self.http.get(&manifest_url).header(reqwest::header::ACCEPT, MANIFEST_MEDIA_TYPE)
            })
            .await?;
        if !response.status().is_success() {
            bail!("reading the stored context {context}: {}", response.status());
        }
        let mut manifest: serde_json::Value =
            response.json().await.context("the context manifest")?;
        let head_url =
            format!("{}://{host}/v2/{name}/manifests/{image_digest}", Self::scheme(&host));
        let head = self
            .send(&host, &name, "pull", || {
                self.http.head(&head_url).header(
                    reqwest::header::ACCEPT,
                    format!(
                        "{MANIFEST_MEDIA_TYPE}, {INDEX_MEDIA_TYPE}, \
                         application/vnd.docker.distribution.manifest.v2+json, \
                         application/vnd.docker.distribution.manifest.list.v2+json"
                    ),
                )
            })
            .await?;
        if !head.status().is_success() {
            bail!("the image {image} is not in the registry yet: {}", head.status());
        }
        let header =
            |key: &str| head.headers().get(key).and_then(|v| v.to_str().ok()).map(str::to_string);
        let media_type = header("content-type").unwrap_or_else(|| MANIFEST_MEDIA_TYPE.to_string());
        let size: u64 = header("content-length")
            .and_then(|v| v.parse().ok())
            .context("the image manifest's size")?;
        manifest["subject"] =
            serde_json::json!({ "mediaType": media_type, "digest": image_digest, "size": size });
        manifest["annotations"][ANNOTATION_IMAGE] = serde_json::Value::String(image.to_string());
        let body = serde_json::to_vec(&manifest)?;
        let digest = format!("sha256:{}", hex(&Sha256::digest(&body)));
        let response = self.put_manifest(&host, &name, &digest, &body).await?;
        let confirmed = response.headers().get("oci-subject").is_some();
        self.attached.lock().unwrap().insert((context.to_string(), image.to_string()));
        Ok(confirmed)
    }

    /// Whether `context` is already a referrer of `image` — asked of the registry once, then
    /// remembered for the process lifetime.
    pub async fn is_attached(&self, context: &str, image: &str) -> Result<bool> {
        if self.attached.lock().unwrap().contains(&(context.to_string(), image.to_string())) {
            return Ok(true);
        }
        let (host, name, _) = self.split_reference(context)?;
        let (_, _, image_digest) = self.split_reference(image)?;
        let url = format!(
            "{}://{host}/v2/{name}/referrers/{image_digest}?artifactType={CONTEXT_ARTIFACT_TYPE}",
            Self::scheme(&host)
        );
        let response = self.send(&host, &name, "pull", || self.http.get(&url)).await?;
        if response.status() == reqwest::StatusCode::NOT_FOUND {
            return Ok(false); // no referrers API: every attach is a first attach, and idempotent anyway
        }
        if !response.status().is_success() {
            bail!("listing referrers of {image}: {}", response.status());
        }
        let index: serde_json::Value = response.json().await.context("the referrers index")?;
        // Artifact Registry answers `"manifests": null` for an empty list (#134).
        let found = index["manifests"]
            .as_array()
            .map(|manifests| {
                manifests.iter().any(|m| {
                    m["artifactType"] == CONTEXT_ARTIFACT_TYPE
                        && m["annotations"][ANNOTATION_IMAGE].as_str() == Some(image)
                })
            })
            .unwrap_or(false);
        if found {
            self.attached.lock().unwrap().insert((context.to_string(), image.to_string()));
        }
        Ok(found)
    }

    async fn ensure_blob(&self, host: &str, name: &str, digest: &str, bytes: &[u8]) -> Result<()> {
        let scheme = Self::scheme(host);
        let head = self
            .send(host, name, "push,pull", || {
                self.http.head(format!("{scheme}://{host}/v2/{name}/blobs/{digest}"))
            })
            .await?;
        if head.status().is_success() {
            return Ok(());
        }
        let started = self
            .send(host, name, "push,pull", || {
                self.http.post(format!("{scheme}://{host}/v2/{name}/blobs/uploads/"))
            })
            .await?;
        if started.status() != reqwest::StatusCode::ACCEPTED {
            bail!("starting a blob upload to {host}/{name}: {}", started.status());
        }
        let location = started
            .headers()
            .get(reqwest::header::LOCATION)
            .and_then(|v| v.to_str().ok())
            .context("the registry gave no upload location")?
            .to_string();
        let location = if location.starts_with("http") {
            location
        } else {
            format!("{scheme}://{host}{location}")
        };
        let separator = if location.contains('?') { '&' } else { '?' };
        let url = format!("{location}{separator}digest={digest}");
        let body = bytes.to_vec();
        let done = self
            .send(host, name, "push,pull", || {
                self.http
                    .put(&url)
                    .header(reqwest::header::CONTENT_TYPE, "application/octet-stream")
                    .header(reqwest::header::CONTENT_LENGTH, body.len())
                    .body(body.clone())
            })
            .await?;
        if !done.status().is_success() {
            bail!(
                "uploading {digest} to {host}/{name}: {} {}",
                done.status(),
                done.text().await.unwrap_or_default()
            );
        }
        Ok(())
    }

    async fn put_manifest(
        &self,
        host: &str,
        name: &str,
        reference: &str,
        body: &[u8],
    ) -> Result<reqwest::Response> {
        let url = format!("{}://{host}/v2/{name}/manifests/{reference}", Self::scheme(host));
        let body = body.to_vec();
        let response = self
            .send(host, name, "push,pull", || {
                self.http
                    .put(&url)
                    .header(reqwest::header::CONTENT_TYPE, MANIFEST_MEDIA_TYPE)
                    .body(body.clone())
            })
            .await?;
        if !response.status().is_success() {
            bail!(
                "storing manifest {reference} in {host}/{name}: {} {}",
                response.status(),
                response.text().await.unwrap_or_default()
            );
        }
        Ok(response)
    }

    /// Send with whatever the registry wants: a cached bearer token for the repository, else the
    /// configured credential; on a `Bearer` challenge, exchange the credential at the realm the
    /// challenge names and retry once.
    async fn send<F>(
        &self,
        host: &str,
        name: &str,
        actions: &str,
        build: F,
    ) -> Result<reqwest::Response>
    where
        F: Fn() -> reqwest::RequestBuilder,
    {
        let cached = self.tokens.lock().unwrap().get(name).cloned();
        let first = match cached {
            Some(token) => build().bearer_auth(token),
            None => self.with_credential(build()).await?,
        };
        let response = first.send().await.with_context(|| format!("reaching {host}"))?;
        if response.status() != reqwest::StatusCode::UNAUTHORIZED {
            return Ok(response);
        }
        let challenge = response
            .headers()
            .get(reqwest::header::WWW_AUTHENTICATE)
            .and_then(|v| v.to_str().ok())
            .unwrap_or_default()
            .to_string();
        let Some(params) = challenge.strip_prefix("Bearer ") else {
            bail!("{host} refused the context-store credential ({})", response.status());
        };
        let params = parse_challenge(params);
        let realm = params.get("realm").context("a Bearer challenge without a realm")?;
        let mut token_url =
            reqwest::Url::parse(realm).with_context(|| format!("token realm {realm:?}"))?;
        {
            let mut query = token_url.query_pairs_mut();
            if let Some(service) = params.get("service") {
                query.append_pair("service", service);
            }
            let scope = params
                .get("scope")
                .cloned()
                .unwrap_or_else(|| format!("repository:{name}:{actions}"));
            query.append_pair("scope", &scope);
        }
        let exchange = self.with_credential(self.http.get(token_url)).await?;
        let answer =
            exchange.send().await.with_context(|| format!("the token service of {host}"))?;
        if !answer.status().is_success() {
            bail!(
                "the token service of {host} refused the context-store credential: {}",
                answer.status()
            );
        }
        let body: serde_json::Value = answer.json().await.context("the token response")?;
        let token = body["token"]
            .as_str()
            .or_else(|| body["access_token"].as_str())
            .context("the token response carries no token")?
            .to_string();
        self.tokens.lock().unwrap().insert(name.to_string(), token.clone());
        build().bearer_auth(token).send().await.with_context(|| format!("reaching {host}"))
    }

    async fn with_credential(
        &self,
        request: reqwest::RequestBuilder,
    ) -> Result<reqwest::RequestBuilder> {
        Ok(match self.config.auth {
            ContextStoreAuth::None => request,
            ContextStoreAuth::Basic => {
                let credential = ContextStoreConfig::credential()
                    .with_context(|| format!("{} is unset", brand::ENV_CONTEXT_STORE_CREDENTIAL))?;
                let (user, password) = credential.split_once(':').context("`user:password`")?;
                request.basic_auth(user, Some(password))
            }
            ContextStoreAuth::GcpMetadata => {
                request.basic_auth("oauth2accesstoken", Some(self.gcp_token().await?))
            }
        })
    }

    async fn gcp_token(&self) -> Result<String> {
        let response = self
            .http
            .get("http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/token")
            .header("Metadata-Flavor", "Google")
            .send()
            .await
            .context("the GCE metadata server (is the launcher on GKE with Workload Identity?)")?;
        let body: serde_json::Value =
            response.json().await.context("the metadata token response")?;
        body["access_token"]
            .as_str()
            .map(str::to_string)
            .context("the metadata server returned no access_token")
    }
}

/// `realm="https://…",service="…",scope="…"` into a map; quotes optional.
fn parse_challenge(params: &str) -> HashMap<String, String> {
    params
        .split(',')
        .filter_map(|pair| {
            let (key, value) = pair.trim().split_once('=')?;
            Some((key.trim().to_string(), value.trim().trim_matches('"').to_string()))
        })
        .collect()
}

fn hex(bytes: &[u8]) -> String {
    bytes.iter().map(|b| format!("{b:02x}")).collect()
}

fn now_rfc3339() -> String {
    let secs = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_secs())
        .unwrap_or_default();
    // Civil-from-days (Howard Hinnant), so no chrono dependency for one timestamp.
    let days = (secs / 86_400) as i64;
    let (h, m, s) = ((secs % 86_400) / 3600, (secs % 3600) / 60, secs % 60);
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = z - era * 146_097;
    let yoe = (doe - doe / 1460 + doe / 36_524 - doe / 146_096) / 365;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let day = doy - (153 * mp + 2) / 5 + 1;
    let month = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = yoe + era * 400 + i64::from(month <= 2);
    format!("{year:04}-{month:02}-{day:02}T{h:02}:{m:02}:{s:02}Z")
}

/// The stored-context references a registry record names, by revision id — the project-wide
/// `config` stands for the implicit revision, and each declared revision's own `config` for
/// itself — so the attach loop knows what to look for in the provider's status.
pub fn stored_contexts(record: &crate::config::ProjectRecord) -> Vec<(String, String)> {
    fn context_of(config: &serde_json::Value) -> Option<String> {
        let source = config.get("source")?;
        (source.get("kind")?.as_str()? == "dockerfile")
            .then(|| source.get("context")?.as_str().map(str::to_string))?
    }
    let mut out = Vec::new();
    if record.revisions.is_empty() {
        if let Some(context) = context_of(&record.config) {
            out.push((crate::routing::IMPLICIT_REVISION.to_string(), context));
        }
    }
    for revision in &record.revisions {
        let config = if revision.config.is_null() { &record.config } else { &revision.config };
        if let Some(context) = context_of(config) {
            out.push((revision.id.clone(), context));
        }
    }
    out
}

/// Rewrite a submitted spec's `source` around the context that was just stored: `kind` becomes
/// `dockerfile` and `context` the stored reference; `dockerfile`, `source_url` and
/// `source_revision` are kept as the uploader declared them.
pub fn name_context_in(config: &mut serde_json::Value, stored: &StoredContext) -> Result<()> {
    if config.is_null() {
        *config = serde_json::json!({});
    }
    let object = config.as_object_mut().context("config is an object")?;
    let source = object.entry("source").or_insert_with(|| serde_json::json!({}));
    let source = source.as_object_mut().context("config.source is an object")?;
    if let Some(kind) = source.get("kind").and_then(|k| k.as_str()) {
        if kind != "dockerfile" {
            bail!("a context was uploaded but config.source.kind is {kind:?}; an uploaded context is a dockerfile source");
        }
    }
    source.insert("kind".into(), "dockerfile".into());
    source.insert("context".into(), stored.reference.clone().into());
    Ok(())
}
