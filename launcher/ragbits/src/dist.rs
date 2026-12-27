//! Where a new project gets its Python packages and the chat UI from.
//!
//! Two sources, checked in order:
//!
//! - **A checkout** of this repository — `$RAGBITS_REPO`, or one found above the working directory or
//!   the binary. The scaffold's `pyproject.toml` points uv at it with editable path sources, and the
//!   chat UI is built in place. This is how ragbits is developed.
//! - **The site** the installer came from — for now the website, served by `bin/serve_website.py`.
//!   Without a checkout, the scaffold names the site's wheel index (`<site>/simple/`), and the chat
//!   UI is the prebuilt one `/init` unpacked into `<data dir>/ragbits/chat`. This is how ragbits
//!   is used.

use std::path::{Path, PathBuf};

use anyhow::{bail, Result};

use crate::{brand, scaffold};

/// Where the installer is served when this launcher recorded no site.
const DEFAULT_SITE: &str = "https://ragbits.dev";

/// The site this launcher installs from, without a trailing slash: `RAGBITS_DIST_URL`, else the one
/// `/init` recorded in `<data dir>/ragbits/dist-url` — the website that served it. `None` for a
/// binary built from a checkout and never installed.
pub fn dist_url() -> Option<String> {
    let recorded = || std::fs::read_to_string(data_dir()?.join("dist-url")).ok();
    std::env::var(brand::ENV_DIST_URL)
        .ok()
        .or_else(recorded)
        .map(|url| url.trim().trim_end_matches('/').to_string())
        .filter(|url| !url.is_empty())
}

/// The root of that site, whichever release's packages it names, or ragbits's own site.
pub fn site() -> String {
    let url = dist_url().unwrap_or_else(|| DEFAULT_SITE.into());
    url.split("/versions/").next().unwrap_or(DEFAULT_SITE).to_string()
}

/// `$XDG_DATA_HOME/ragbits`, or `~/.local/share/ragbits` — the same on macOS, because that is where the
/// installer writes, not where macOS would put application data.
fn data_dir() -> Option<PathBuf> {
    let data = match std::env::var_os("XDG_DATA_HOME").filter(|v| !v.is_empty()) {
        Some(dir) => PathBuf::from(dir),
        None => directories::BaseDirs::new()?.home_dir().join(".local/share"),
    };
    Some(data.join(brand::BRAND))
}

/// Where a scaffolded project's ragbits packages resolve from.
#[derive(Debug, Clone, PartialEq, Eq)]
pub enum Packages {
    /// Editable path sources into a ragbits checkout.
    Checkout(PathBuf),
    /// The site's PEP 503 index, at `<url>/simple/`.
    Index(String),
}

impl Packages {
    /// A checkout when one is found, the site otherwise.
    pub fn locate() -> Result<Packages> {
        if let Ok(repo) = scaffold::find_ragbits_repo() {
            return Ok(Packages::Checkout(repo));
        }
        match dist_url() {
            Some(url) => Ok(Packages::Index(url)),
            None => bail!(
                "no ragbits checkout and no site to install packages from — run the installer \
                 (`curl -fsSL <website>/init | bash -s -- --install-only`), set RAGBITS_DIST_URL, or set RAGBITS_REPO"
            ),
        }
    }

    pub fn describe(&self) -> String {
        match self {
            Packages::Checkout(repo) => format!("the ragbits checkout at {}", repo.display()),
            Packages::Index(url) => format!("{url}/simple/"),
        }
    }
}

/// The prebuilt chat UI `/init` unpacks into `<data dir>/ragbits/chat`.
pub fn installed_chat_dist() -> Option<PathBuf> {
    let dist = data_dir()?.join("chat");
    has_index(&dist).then_some(dist)
}

pub fn has_index(dist: &Path) -> bool {
    dist.join("index.html").is_file()
}

#[cfg(test)]
mod tests {
    #[test]
    fn the_install_extension_skill_finds_the_catalog_beside_the_projects_index() {
        // The skill is plain markdown a coding agent reads. With no fixed site URL, it derives the
        // catalog from the index `ragbits init` wrote; a renamed index would leave it nothing to read.
        let skill = include_str!("../../../skills/ragbits-install-extension/SKILL.md");
        let index = include_str!("../assets/templates/pyproject.index.toml.tmpl");
        assert!(index.contains("name = \"ragbits\""));
        assert!(skill.contains("`ragbits`") && skill.contains("extensions.json"));
    }
}
