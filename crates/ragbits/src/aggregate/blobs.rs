//! The aggregate's blob side (@nb/adr/0036): bytes live *beside* the record, never in a row.
//!
//! A `core/blobs` row replicates like any other, but as metadata — the drain strips the bytes
//! before the envelope leaves the instance and PUTs them here first, by reference. The reference
//! is content-addressed (`blob://<sha256 hex>`, the same ref the instance minted locally), so a
//! PUT is idempotent and verifiable: the launcher hashes what arrives and refuses a body that is
//! not what its name claims. A turn is acknowledged only when every ref it carries is present —
//! the check in the turn route reads [`BlobStore::missing`] — which keeps @nb/adr/0032's "in the
//! aggregate ⇒ complete" without a 20 MB attachment inside a turn transaction.
//!
//! [`BlobStore`] is the seam an *engine* fills. [`DiskBlobStore`] — a directory on the launcher's
//! volume — is the only one today; object storage is the anticipated second. Bytes are keyed by
//! `(project, tenant, digest)`: the ADR names `(tenant, blob_ref)`, and the project in front is
//! the same call the record made when every generated table gained a `project` column — the
//! token an instance presents is project-scoped, so the isolation the store enforces must be too.

use std::fs;
use std::io::Write;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

use anyhow::{anyhow, Context, Result};
use sha2::{Digest, Sha256};

/// The scheme an instance's refs carry (`rb2.history.blobs.BLOB_SCHEME`).
pub const REF_SCHEME: &str = "blob://";

/// What one PUT came to. Both are success: content addressing makes a repeat upload a no-op.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PutOutcome {
    Stored,
    AlreadyPresent,
}

/// Bytes as a GET returns them, with the media type the uploader declared.
#[derive(Debug, Clone)]
pub struct Blob {
    pub media_type: String,
    pub bytes: Vec<u8>,
}

/// Why a PUT was refused rather than failed: the caller's fault, reported as such.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum PutRefused {
    /// The body's sha256 is not the digest it was uploaded under.
    DigestMismatch { expected: String, actual: String },
}

impl std::fmt::Display for PutRefused {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            PutRefused::DigestMismatch { expected, actual } => {
                write!(f, "body hashes to {actual}, not {expected}")
            }
        }
    }
}

impl std::error::Error for PutRefused {}

/// Reduce a ref to the 64 lowercase hex characters of its digest. Accepts the `blob://` form an
/// envelope carries and the bare digest a route path carries; refuses anything else, so a path
/// component can never be anything but a hex name.
pub fn digest_of(reference: &str) -> Option<String> {
    let hex = reference.strip_prefix(REF_SCHEME).unwrap_or(reference);
    let ok =
        hex.len() == 64 && hex.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b));
    ok.then(|| hex.to_string())
}

/// The engine seam. Methods block — the route layer moves them off the runtime — so a plain
/// filesystem is a complete implementation.
pub trait BlobStore: Send + Sync {
    /// Store `bytes` under `digest` for `(project, tenant)`. Idempotent; the engine verifies the
    /// digest and refuses a mismatch with [`PutRefused`] inside the error.
    fn put(
        &self,
        project: &str,
        tenant: &str,
        digest: &str,
        media_type: &str,
        bytes: &[u8],
    ) -> Result<PutOutcome>;

    /// The bytes and media type, or `None` when this tenant has no such blob.
    fn get(&self, project: &str, tenant: &str, digest: &str) -> Result<Option<Blob>>;

    /// Which of `digests` are *not* present — the gate the turn route applies before a turn with
    /// `blob_refs` is let into the record.
    fn missing(&self, project: &str, tenant: &str, digests: &[String]) -> Result<Vec<String>>;

    /// Drop a blob's bytes. Absent is not an error: a retention erase replicates as a deleted
    /// `core/blobs` row, and the drain may retry it.
    fn delete(&self, project: &str, tenant: &str, digest: &str) -> Result<()>;
}

/// A directory on the launcher's volume: `<root>/<project>/<tenant>/<digest>` holds the bytes,
/// `<digest>.media` the declared media type. Writes go through a temporary file in the same
/// directory and a rename, so a crash mid-upload leaves no half blob under a real name and a
/// presence check never sees one.
pub struct DiskBlobStore {
    root: PathBuf,
}

impl DiskBlobStore {
    pub fn open(root: &Path) -> Result<Self> {
        fs::create_dir_all(root)
            .with_context(|| format!("creating blob store at {}", root.display()))?;
        Ok(Self { root: root.to_path_buf() })
    }

    /// A tenant id is whatever a project minted it as; it becomes a directory name only when it
    /// could not be mistaken for a path. Anything else is addressed by its own hash, which keeps
    /// the mapping total and deterministic without ever trusting the string.
    fn tenant_dir(&self, project: &str, tenant: &str) -> PathBuf {
        let safe = !tenant.is_empty()
            && tenant != "."
            && tenant != ".."
            && tenant
                .bytes()
                .all(|b| b.is_ascii_alphanumeric() || b == b'-' || b == b'_' || b == b'.');
        let name = if safe {
            tenant.to_string()
        } else {
            format!("~{:x}", Sha256::digest(tenant.as_bytes()))
        };
        self.root.join(project).join(name)
    }

    fn paths(&self, project: &str, tenant: &str, digest: &str) -> (PathBuf, PathBuf) {
        let dir = self.tenant_dir(project, tenant);
        (dir.join(digest), dir.join(format!("{digest}.media")))
    }
}

/// Write through a sibling temporary file and a rename, so the target name only ever holds a
/// complete file. The temporary name is unique per process and call; two uploads of the same
/// blob racing each other both rename a complete copy, and rename is atomic, so the last one
/// wins with identical bytes.
fn write_atomic(target: &Path, contents: &[u8]) -> Result<()> {
    static COUNTER: AtomicU64 = AtomicU64::new(0);
    let dir = target.parent().ok_or_else(|| anyhow!("blob path has no parent"))?;
    let name = target
        .file_name()
        .and_then(|name| name.to_str())
        .ok_or_else(|| anyhow!("blob path has no file name"))?;
    let tmp = dir.join(format!(
        ".upload-{}-{}-{name}",
        std::process::id(),
        COUNTER.fetch_add(1, Ordering::Relaxed)
    ));
    let result = (|| -> Result<()> {
        let mut file = fs::File::create(&tmp)?;
        file.write_all(contents)?;
        file.sync_all()?;
        fs::rename(&tmp, target)?;
        Ok(())
    })();
    if result.is_err() {
        let _ = fs::remove_file(&tmp);
    }
    result
}

impl BlobStore for DiskBlobStore {
    fn put(
        &self,
        project: &str,
        tenant: &str,
        digest: &str,
        media_type: &str,
        bytes: &[u8],
    ) -> Result<PutOutcome> {
        let actual = format!("{:x}", Sha256::digest(bytes));
        if actual != digest {
            return Err(anyhow!(PutRefused::DigestMismatch {
                expected: digest.to_string(),
                actual,
            }));
        }
        let (data_path, media_path) = self.paths(project, tenant, digest);
        if data_path.is_file() {
            return Ok(PutOutcome::AlreadyPresent);
        }
        fs::create_dir_all(data_path.parent().expect("blob path has a parent"))?;
        // Media type first: a blob whose bytes are present is served with its type, and the
        // bytes' rename is the commit point the presence check keys on.
        write_atomic(&media_path, media_type.as_bytes())?;
        write_atomic(&data_path, bytes)?;
        Ok(PutOutcome::Stored)
    }

    fn get(&self, project: &str, tenant: &str, digest: &str) -> Result<Option<Blob>> {
        let (data_path, media_path) = self.paths(project, tenant, digest);
        let bytes = match fs::read(&data_path) {
            Ok(bytes) => bytes,
            Err(err) if err.kind() == std::io::ErrorKind::NotFound => return Ok(None),
            Err(err) => return Err(err).context("reading blob"),
        };
        let media_type = fs::read_to_string(&media_path).unwrap_or_default();
        let media_type =
            if media_type.is_empty() { "application/octet-stream".to_string() } else { media_type };
        Ok(Some(Blob { media_type, bytes }))
    }

    fn missing(&self, project: &str, tenant: &str, digests: &[String]) -> Result<Vec<String>> {
        Ok(digests
            .iter()
            .filter(|digest| !self.paths(project, tenant, digest).0.is_file())
            .cloned()
            .collect())
    }

    fn delete(&self, project: &str, tenant: &str, digest: &str) -> Result<()> {
        let (data_path, media_path) = self.paths(project, tenant, digest);
        for path in [data_path, media_path] {
            match fs::remove_file(&path) {
                Ok(()) => {}
                Err(err) if err.kind() == std::io::ErrorKind::NotFound => {}
                Err(err) => return Err(err).context("deleting blob"),
            }
        }
        Ok(())
    }
}
