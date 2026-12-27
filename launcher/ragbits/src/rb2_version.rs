//! Whether the project's installed `rb2` is the release this launcher belongs to.
//!
//! The launcher and the Python packages are released together and installed separately, so
//! upgrading one leaves the other behind. That is reported, not refused: a neighbouring release
//! usually works, and the launcher cannot know which one does not. When the project does not come
//! up, the mismatch is reported beside the failure. An `rb2` installed from a checkout keeps the
//! version it was installed with whatever its source says since, so it is never compared.

use std::fmt;
use std::path::{Path, PathBuf};

/// A release: `2.0.0-rc.2` in Cargo's spelling, `2.0.0rc2` in Python's.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord)]
struct Release {
    numbers: [u64; 3],
    /// (alpha, beta, candidate or final; its number), so a final release sorts last.
    stage: (u8, u64),
}

const STAGES: [&str; 3] = ["a", "b", "rc"];
const FINAL: u8 = STAGES.len() as u8;

impl Release {
    /// `None` for a version of any other shape: nothing is claimed about it.
    fn parse(version: &str) -> Option<Self> {
        let version = version.split('+').next()?.to_ascii_lowercase();
        let end = version.find(|c: char| c != '.' && !c.is_ascii_digit()).unwrap_or(version.len());
        let (numbers, stage) = version.split_at(end);
        let numbers: Vec<u64> = numbers
            .trim_end_matches('.')
            .split('.')
            .map(|n| n.parse().ok())
            .collect::<Option<_>>()?;
        let stage: String = stage.chars().filter(|c| !matches!(c, '-' | '.' | '_')).collect();
        let digits = stage.find(|c: char| c.is_ascii_digit()).unwrap_or(stage.len());
        let (name, number) = stage.split_at(digits);
        let rank = match name {
            "" if number.is_empty() => {
                return Some(Self { numbers: triple(&numbers)?, stage: (FINAL, 0) })
            }
            "a" | "alpha" => 0,
            "b" | "beta" => 1,
            "rc" | "c" => 2,
            _ => return None,
        };
        let number = if number.is_empty() { 0 } else { number.parse().ok()? };
        Some(Self { numbers: triple(&numbers)?, stage: (rank, number) })
    }
}

fn triple(numbers: &[u64]) -> Option<[u64; 3]> {
    let at = |index: usize| numbers.get(index).copied().unwrap_or(0);
    (numbers.len() <= 3).then(|| [at(0), at(1), at(2)])
}

/// Python's spelling, which is what `uv` takes and the site's paths use.
impl fmt::Display for Release {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let [major, minor, patch] = self.numbers;
        write!(f, "{major}.{minor}.{patch}")?;
        match STAGES.get(usize::from(self.stage.0)) {
            Some(stage) => write!(f, "{stage}{}", self.stage.1),
            None => Ok(()),
        }
    }
}

/// This launcher's version, in Python's spelling.
pub fn current() -> String {
    let version = env!("CARGO_PKG_VERSION");
    Release::parse(version).map_or(version.to_string(), |release| release.to_string())
}

/// Whether this launcher is `required` or newer; `None` when that is not a release.
pub fn satisfies(required: &str) -> Option<bool> {
    Some(Release::parse(env!("CARGO_PKG_VERSION"))? >= Release::parse(required)?)
}

/// The command that updates the launcher from `site`.
pub fn update_launcher(site: &str) -> String {
    format!("curl -fsSL {site}/init | bash -s -- --install-only")
}

/// Both versions and the command that brings them together, when the project in `dir` runs with an
/// `rb2` of another release. `None` when they match or when that cannot be told.
pub fn mismatch(dir: &Path, command: &[String]) -> Option<String> {
    // Any other program brings its own Python, and the project's `.venv` says nothing about it.
    if Path::new(command.first()?).file_name()? != "uv" {
        return None;
    }
    explain(dir, env!("CARGO_PKG_VERSION"), &installed(&environment(dir)?)?, &crate::dist::site())
}

fn explain(dir: &Path, launcher: &str, rb2: &str, site: &str) -> Option<String> {
    let (launcher, rb2) = (Release::parse(launcher)?, Release::parse(rb2)?);
    let (what, command) = match rb2.cmp(&launcher) {
        std::cmp::Ordering::Equal => return None,
        std::cmp::Ordering::Less => ("Update the project", update_project(dir, &launcher)?),
        std::cmp::Ordering::Greater => ("Update the launcher", update_launcher(site)),
    };
    Some(format!(
        "this launcher is version {launcher}, but the project has rb2 {rb2} installed. {what} and \
         start again:\n    {command}"
    ))
}

/// The `uv add` that moves the project's ragbits packages to `release`. A project made from the
/// site names one release's wheel index, which has to move with them.
fn update_project(dir: &Path, release: &Release) -> Option<String> {
    let raw = std::fs::read_to_string(dir.join("pyproject.toml")).ok()?;
    let pyproject: toml::Table = toml::from_str(&raw).ok()?;
    let packages: Vec<&str> = pyproject
        .get("project")?
        .get("dependencies")?
        .as_array()?
        .iter()
        .filter_map(|dependency| dependency.as_str())
        .map(name_and_extras)
        .filter(|name| *name == "rb2" || name.starts_with("rb2-") || name.starts_with("rb2["))
        .collect();
    let index = pyproject
        .get("tool")
        .and_then(|tool| tool.get("uv")?.get("index")?.as_array())
        .into_iter()
        .flatten()
        .filter(|index| index.get("name").and_then(|name| name.as_str()) == Some("ragbits"))
        .find_map(|index| index.get("url")?.as_str()?.split_once("/versions/"))
        .map(|(site, _)| format!("--index ragbits={site}/versions/v{release}/simple/ "));
    let packages: Vec<String> = packages
        .iter()
        .map(|package| {
            // A release's own index carries nothing else, so there the project stays unpinned.
            let pin = if index.is_some() { String::new() } else { format!("=={release}") };
            // Brackets are a pattern to the shell.
            let quote = if package.contains('[') { "'" } else { "" };
            format!("{quote}{package}{pin}{quote}")
        })
        .collect();
    let packages = if packages.is_empty() { format!("rb2=={release}") } else { packages.join(" ") };
    Some(format!("uv add {}{packages}", index.unwrap_or_default()))
}

/// `rb2-slack[http]` of `rb2-slack[http]>=2; python_version > "3.10"`.
fn name_and_extras(requirement: &str) -> &str {
    let requirement = requirement.trim();
    let end = requirement
        .find(|c: char| !(c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '.')))
        .unwrap_or(requirement.len());
    match requirement[end..].starts_with('[').then(|| requirement.find(']')).flatten() {
        Some(close) => &requirement[..=close],
        None => &requirement[..end],
    }
}

/// The virtual environment `uv run` uses in `dir`: the project's, or its workspace's.
fn environment(dir: &Path) -> Option<PathBuf> {
    if let Some(chosen) = std::env::var_os("UV_PROJECT_ENVIRONMENT").filter(|v| !v.is_empty()) {
        return Some(dir.join(chosen));
    }
    let is_workspace = |root: &Path| {
        std::fs::read_to_string(root.join("pyproject.toml"))
            .ok()
            .and_then(|raw| toml::from_str::<toml::Table>(&raw).ok())
            .is_some_and(|table| {
                table.get("tool").and_then(|tool| tool.get("uv")?.get("workspace")).is_some()
            })
    };
    dir.ancestors()
        .map(|root| (root, root.join(".venv")))
        .find(|(root, venv)| venv.is_dir() && (*root == dir || is_workspace(root)))
        .map(|(_, venv)| venv)
}

/// The version of the `rb2` in this environment, read off its metadata directory. `None` when there
/// is none, or when it is installed from a directory.
fn installed(environment: &Path) -> Option<String> {
    for python in std::fs::read_dir(environment.join("lib")).ok()?.flatten() {
        let Ok(packages) = std::fs::read_dir(python.path().join("site-packages")) else { continue };
        for package in packages.flatten() {
            let name = package.file_name();
            let Some(version) = name
                .to_str()
                .and_then(|name| name.strip_prefix("rb2-")?.strip_suffix(".dist-info"))
            else {
                continue;
            };
            let from_a_directory = std::fs::read(package.path().join("direct_url.json"))
                .ok()
                .and_then(|raw| serde_json::from_slice::<serde_json::Value>(&raw).ok())
                .is_some_and(|source| source.get("dir_info").is_some());
            return (!from_a_directory).then(|| version.to_owned());
        }
    }
    None
}

#[cfg(test)]
mod tests {
    use super::*;

    fn release(version: &str) -> Release {
        Release::parse(version).unwrap_or_else(|| panic!("{version} did not parse"))
    }

    #[test]
    fn cargo_and_python_spell_the_same_release_differently() {
        assert_eq!(release("2.0.0-rc.2"), release("2.0.0rc2"));
        assert_eq!(release("2.0.0-rc.2").to_string(), "2.0.0rc2");
        assert_eq!(release("2.1.0").to_string(), "2.1.0");
        assert_eq!(release("2.1"), release("2.1.0"));
        assert_eq!(release("2.0.0-alpha.1"), release("2.0.0a1"));
        assert!(release("2.0.0rc2") < release("2.0.0rc10"));
        assert!(release("2.0.0rc10") < release("2.0.0"));
        assert!(release("2.0.0") < release("2.0.1-rc.1"));
        for other in ["", "main", "2.0.0.post1", "2.0.0.dev3", "1.2.3.4"] {
            assert_eq!(Release::parse(other), None, "{other}");
        }
    }

    #[test]
    fn this_launchers_own_version_is_one_it_can_compare() {
        assert!(Release::parse(env!("CARGO_PKG_VERSION")).is_some());
    }

    fn project(dependencies: &str, uv: &str) -> tempfile::TempDir {
        let dir = tempfile::tempdir().unwrap();
        let pyproject = format!(
            "[project]\nname = \"p\"\nversion = \"0\"\ndependencies = {dependencies}\n{uv}"
        );
        std::fs::write(dir.path().join("pyproject.toml"), pyproject).unwrap();
        dir
    }

    fn install(dir: &Path, version: &str) -> PathBuf {
        let info = dir.join(format!(".venv/lib/python3.12/site-packages/rb2-{version}.dist-info"));
        std::fs::create_dir_all(&info).unwrap();
        // Its neighbours start with the same letters.
        std::fs::create_dir_all(info.with_file_name("rb2_db-9.9.9.dist-info")).unwrap();
        info
    }

    #[test]
    fn an_older_project_is_moved_to_the_launchers_release_and_its_index_with_it() {
        let site = project(
            r#"["rb2", "rb2-adapters-pydantic", "httpx>=1"]"#,
            "[[tool.uv.index]]\nname = \"ragbits\"\nurl = \"https://site/versions/v2.0.0rc1/simple/\"\n",
        );
        let text = explain(site.path(), "2.0.0-rc.2", "2.0.0rc1", "").unwrap();
        assert!(text.contains("launcher is version 2.0.0rc2"), "{text}");
        assert!(text.contains("rb2 2.0.0rc1"), "{text}");
        assert!(text.ends_with(
            "uv add --index ragbits=https://site/versions/v2.0.0rc2/simple/ rb2 rb2-adapters-pydantic"
        ));

        let pypi = project(r#"["rb2==2.0.0rc1", "rb2-slack[http] >= 2"]"#, "");
        let text = explain(pypi.path(), "2.0.0-rc.2", "2.0.0rc1", "").unwrap();
        assert!(text.ends_with("uv add rb2==2.0.0rc2 'rb2-slack[http]==2.0.0rc2'"), "{text}");
    }

    #[test]
    fn an_older_launcher_is_updated_from_the_site_it_came_from() {
        let dir = project(r#"["rb2"]"#, "");
        let text = explain(dir.path(), "2.0.0-rc.1", "2.0.0", "https://site").unwrap();
        assert!(text.ends_with("curl -fsSL https://site/init | bash -s -- --install-only"));
        assert!(explain(dir.path(), "2.0.0-rc.2", "2.0.0rc2", "").is_none());
    }

    #[test]
    fn only_a_released_rb2_in_the_projects_own_environment_is_compared() {
        let uv = ["uv".to_string(), "run".into(), "server.py".into()];
        let dir = project(r#"["rb2"]"#, "");
        assert_eq!(mismatch(dir.path(), &uv), None, "nothing installed yet");
        let info = install(dir.path(), "1.0.0");
        assert!(mismatch(dir.path(), &uv).unwrap().contains("rb2 1.0.0"));
        assert_eq!(mismatch(dir.path(), &["python3".into(), "server.py".into()]), None);
        // An unrelated environment further up is not the one `uv run` uses here.
        let nested = dir.path().join("nested");
        std::fs::create_dir(&nested).unwrap();
        assert_eq!(mismatch(&nested, &uv), None);

        std::fs::write(
            info.join("direct_url.json"),
            r#"{"url": "file:///checkout/core/rb2", "dir_info": {"editable": true}}"#,
        )
        .unwrap();
        assert_eq!(mismatch(dir.path(), &uv), None, "a checkout is never compared");
    }
}
