//! The build half of `ragbits submit --remote` (ADR 0028): build the
//! project's image on this machine from the Dockerfile and wheelhouse the binary carries, stamp
//! provenance from the local checkout, push it to the registry the launcher's provider names, and
//! hand back the digest-pinned reference the registration then carries. The launcher never builds.

use std::path::{Path, PathBuf};
use std::process::Stdio;

use anyhow::{bail, Context, Result};

use crate::brand;

/// The reference recipe, `contract/agent-image/v1.md` made concrete. Used unless the project has
/// a `Dockerfile` of its own.
pub const DOCKERFILE: &str = include_str!("../assets/agent-image/Dockerfile");
/// The reference `.dockerignore`, applied as the Dockerfile's own ignore file when the project
/// root has none — a courtesy that keeps `.git`, virtualenvs and `.env` out of `COPY . /app/`.
const DOCKERIGNORE: &str = include_str!("../assets/agent-image/dockerignore");

/// The wheels of `ragbits`, `rb2-auth` and `rb2-db` at this binary's version, embedded by
/// `build.rs` from `RAGBITS_WHEELHOUSE`; empty when the binary was built without one.
mod wheelhouse {
    include!(concat!(env!("OUT_DIR"), "/wheelhouse.rs"));
}

/// The one platform the embedded wheelhouse serves: `rb2-db` is a native wheel, built for the
/// x86_64 Linux the reference base images run on. Passed to the build explicitly so a developer on
/// an arm64 machine gets an image the cluster can run, not one that matches their laptop.
pub const PLATFORM: &str = "linux/amd64";

/// The conformance runner this build gates on, spelled once (it is both looked up and named in the
/// error that says it is missing).
const CONFORM_BIN: &str = "ragbits-conform";

pub struct BuildRequest<'a> {
    /// The build context: the project root.
    pub project: &'a Path,
    /// The registry prefix the launcher's provider reported, e.g. `registry.example.com/agents`.
    pub registry: &'a str,
    /// The project name — the repository under the registry.
    pub name: &'a str,
    /// Run `ragbits-conform` against the pushed image before handing the reference back.
    pub conform: bool,
}

/// Build, push, (conform), and return `<registry>/<name>@<digest>`.
pub async fn build_and_push(request: BuildRequest<'_>) -> Result<String> {
    let project = request
        .project
        .canonicalize()
        .with_context(|| format!("project root {}", request.project.display()))?;
    if !project.is_dir() {
        bail!("{} is not a directory", project.display());
    }
    let docker = which("docker").context(
        "`docker` not found on PATH — `ragbits submit --remote` builds the image on this machine \
         with `docker buildx`; install Docker (or pass --image to register an image built \
         elsewhere)",
    )?;
    let buildx = tokio::process::Command::new(&docker)
        .args(["buildx", "version"])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .await;
    if !matches!(buildx, Ok(status) if status.success()) {
        bail!("`docker buildx` is unavailable — the build needs the buildx plugin (Docker 23+)");
    }
    if wheelhouse::WHEELS.is_empty() {
        bail!(
            "this {} binary carries no wheelhouse, so it cannot build an agent image: build it \
             with `mise run ragbits:build` (RAGBITS_WHEELHOUSE set), or pass --image to register an \
             image built elsewhere",
            brand::BRAND
        );
    }

    // 1. The build context of ragbits's own: Dockerfile + wheelhouse, in a temp dir that goes away
    //    with this function. The project's own Dockerfile wins over the reference one.
    let tmp = TempDir::new()?;
    let wheels = tmp.path().join("wheelhouse");
    std::fs::create_dir(&wheels)?;
    for (name, bytes) in wheelhouse::WHEELS {
        std::fs::write(wheels.join(name), bytes)?;
    }
    let dockerfile = match project.join("Dockerfile") {
        own if own.is_file() => {
            eprintln!("using the project's own {}", own.display());
            own
        }
        _ => {
            let path = tmp.path().join("Dockerfile");
            std::fs::write(&path, DOCKERFILE)?;
            path
        }
    };
    // 2. A missing .dockerignore is a warning, not a gate. With the reference Dockerfile the
    //    reference ignore file rides beside it in the temp dir as `Dockerfile.dockerignore`, which
    //    BuildKit reads for exactly that Dockerfile; nothing is ever written into the project.
    if !project.join(".dockerignore").is_file() {
        if dockerfile.starts_with(tmp.path()) {
            eprintln!(
                "warning: {} has no .dockerignore — applying the reference one (excludes .git, \
                 virtualenvs, .env, wheels, ui/dist); add your own to control what `COPY . /app/` \
                 ships",
                project.display()
            );
            std::fs::write(
                PathBuf::from(format!("{}.dockerignore", dockerfile.display())),
                DOCKERIGNORE,
            )?;
        } else {
            eprintln!(
                "warning: {} has no .dockerignore — its own Dockerfile ships whatever `COPY` \
                 names, .git, virtualenvs and .env included",
                project.display()
            );
        }
    }

    // Provenance from the local checkout: the labels ragbits-conform enforces.
    let git = Provenance::read(&project);
    let tag = git.tag();
    let repository = format!("{}/{}", request.registry.trim_end_matches('/'), request.name);
    let tagged = format!("{repository}:{tag}");

    // 3. Build and push in one go, streaming the toolchain's output; the digest lands in the
    //    metadata file.
    let metadata = tmp.path().join("metadata.json");
    eprintln!("building {tagged} ({PLATFORM}) from {}", project.display());
    let status = tokio::process::Command::new(&docker)
        .arg("buildx")
        .arg("build")
        .arg("--file")
        .arg(&dockerfile)
        .arg("--platform")
        .arg(PLATFORM)
        .arg("--build-context")
        .arg(format!("wheelhouse={}", wheels.display()))
        .arg("--build-arg")
        .arg(format!("GIT_REVISION={}", git.revision))
        .arg("--build-arg")
        .arg(format!("GIT_SOURCE={}", git.source))
        .arg("--push")
        .arg("--tag")
        .arg(&tagged)
        .arg("--metadata-file")
        .arg(&metadata)
        .arg(&project)
        .stdin(Stdio::null())
        .status()
        .await
        .context("running `docker buildx build`")?;
    if !status.success() {
        bail!("`docker buildx build` failed ({status}) — see its output above");
    }
    let digest = read_digest(&metadata)?;
    let pinned = format!("{repository}@{digest}");
    eprintln!("pushed {tagged} as {digest}");

    // Conformance is the gate that replaced the launcher's on-arrival inspection (ADR 0028).
    if request.conform {
        match which(CONFORM_BIN) {
            Some(conform) => {
                eprintln!("running {CONFORM_BIN} against {pinned}");
                let status = tokio::process::Command::new(conform)
                    .args(["--image", &pinned])
                    .stdin(Stdio::null())
                    .status()
                    .await
                    .context("running ragbits-conform")?;
                if !status.success() {
                    bail!(
                        "{pinned} does not conform to contract/agent-image ({status}); not \
                         registered — fix the project, or pass --no-conform to register anyway"
                    );
                }
            }
            // Not a note. A gate that lets an unchecked image through because the tool that
            // judges it happens to be missing is not a gate — and the failure it hides is exactly
            // the one the contract exists for (ADR 0028), silently, at registration time.
            None => bail!(conform_unavailable(&pinned)),
        }
    }
    Ok(pinned)
}

/// What to say when the conformance gate cannot run because its tool is missing.
///
/// Its own function so the wording is reviewable and testable: it is read by someone whose deploy
/// just stopped, and it has to answer all three of their questions — what went wrong, how to fix
/// it, and how to proceed deliberately without it.
fn conform_unavailable(pinned: &str) -> String {
    let tool = CONFORM_BIN;
    let brand = brand::BRAND;
    format!(
        "`{tool}` is not on PATH, so the conformance gate cannot run — and {pinned} would be \
         registered without anything having checked it against contract/agent-image.\n\n\
         `{tool}` ships with the `{brand}` distribution:\n\
         \u{20}\u{20}• from a {brand} checkout — run through its venv (`uv run {brand} submit …`), \
         or activate it first\n\
         \u{20}\u{20}• elsewhere — install the `{brand}` distribution, or put its venv's `bin/` on PATH\n\n\
         To register this image anyway, knowing nothing checked it: --no-conform"
    )
}

/// `containerimage.digest` from `--metadata-file`.
fn read_digest(path: &Path) -> Result<String> {
    let raw = std::fs::read(path).context("the build produced no metadata file")?;
    let metadata: serde_json::Value = serde_json::from_slice(&raw).context("build metadata")?;
    metadata["containerimage.digest"]
        .as_str()
        .filter(|d| d.starts_with("sha256:"))
        .map(str::to_owned)
        .context("the build metadata names no image digest — was the push refused?")
}

/// What the local checkout says about itself; `unknown` where git does not answer, which is what
/// the Dockerfile defaults to and what ragbits-conform counts as absent — with a warning here, so
/// the absence is never an accident.
struct Provenance {
    revision: String,
    source: String,
    short: Option<String>,
    dirty: bool,
}

impl Provenance {
    fn read(project: &Path) -> Self {
        let git = |args: &[&str]| -> Option<String> {
            let output = std::process::Command::new("git")
                .arg("-C")
                .arg(project)
                .args(args)
                .stderr(Stdio::null())
                .output()
                .ok()?;
            output
                .status
                .success()
                .then(|| String::from_utf8_lossy(&output.stdout).trim().to_owned())
        };
        let revision = git(&["rev-parse", "HEAD"]);
        let source = git(&["remote", "get-url", "origin"]);
        let dirty = git(&["status", "--porcelain"]).is_some_and(|s| !s.is_empty());
        if revision.is_none() {
            eprintln!(
                "warning: {} is not a git checkout — org.opencontainers.image.revision stays \
                 `unknown`, which ragbits-conform counts as absent",
                project.display()
            );
        } else if source.is_none() {
            eprintln!(
                "warning: no `origin` remote — org.opencontainers.image.source stays `unknown`, \
                 which ragbits-conform counts as absent"
            );
        }
        if dirty {
            eprintln!(
                "warning: the working tree has uncommitted changes — the image is stamped with \
                 HEAD's revision but built from what is on disk; the tag says `-dirty`"
            );
        }
        Self {
            short: revision.as_ref().map(|r| r.chars().take(12).collect()),
            revision: revision.unwrap_or_else(|| "unknown".into()),
            source: source.unwrap_or_else(|| "unknown".into()),
            dirty,
        }
    }

    /// `<sha12>` for a clean checkout; `<sha12>-dirty-<utc stamp>` for a dirty one and
    /// `untracked-<utc stamp>` outside git, so two builds of the same HEAD never overwrite each
    /// other's tag. The registration carries the digest anyway; the tag is for the human.
    fn tag(&self) -> String {
        let stamp = || chrono::Utc::now().format("%Y%m%d%H%M%S").to_string();
        match (&self.short, self.dirty) {
            (Some(sha), false) => sha.clone(),
            (Some(sha), true) => format!("{sha}-dirty-{}", stamp()),
            (None, _) => format!("untracked-{}", stamp()),
        }
    }
}

fn which(program: &str) -> Option<PathBuf> {
    let path = std::env::var_os("PATH")?;
    std::env::split_paths(&path).map(|dir| dir.join(program)).find(|p| p.is_file())
}

/// A directory under the system temp dir, removed on drop.
struct TempDir(PathBuf);

impl TempDir {
    fn new() -> Result<Self> {
        let path = std::env::temp_dir().join(format!(
            "{}-submit-{}-{:x}",
            brand::BRAND,
            std::process::id(),
            rand::random::<u64>()
        ));
        std::fs::create_dir_all(&path)?;
        Ok(Self(path))
    }
    fn path(&self) -> &Path {
        &self.0
    }
}

impl Drop for TempDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_missing_gate_answers_all_three_questions_its_reader_has() {
        // Whoever reads this has a deploy that just stopped. Naming the tool is not enough: it has
        // to say what went unchecked, how to get the tool, and how to go on without it on purpose.
        let message = conform_unavailable("registry.example.com/agents/travel@sha256:abc");

        assert!(message.contains(CONFORM_BIN), "names the tool that is missing");
        assert!(
            message.contains("registry.example.com/agents/travel@sha256:abc"),
            "names the image"
        );
        assert!(message.contains("contract/agent-image"), "says what would have judged it");
        assert!(message.contains("uv run"), "says how to get the tool from a checkout");
        assert!(message.contains("--no-conform"), "names the deliberate way past it");
        assert!(!message.contains("{"), "no unrendered format placeholder survived");
    }

    #[test]
    fn the_missing_gate_reads_as_a_refusal_not_a_note() {
        let message = conform_unavailable("img@sha256:abc");
        assert!(
            message.contains("would be registered without anything having checked it"),
            "the reason it refuses has to be the reason, not a mention of the tool"
        );
    }
}
