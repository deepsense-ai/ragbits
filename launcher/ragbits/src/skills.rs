//! Install framework knowledge for coding agents into an agent project (`ragbits skills`, and the
//! last step of `ragbits init`).
//!
//! Two things land in the project, in each coding agent's place for them:
//!
//! - **Guidance**: a managed block in `CLAUDE.md` (Claude Code) or `AGENTS.md` (Codex, pi).
//! - **Skills**: every `ragbits-*` skill in this repository's `skills/`, and nothing else — the same
//!   set the website shows. Embedded at build time, so the bundle a binary installs is
//!   the one it was built with. Claude Code reads `.claude/skills/`, Codex `.agents/skills/`, pi
//!   `.pi/skills/`.
//! - **Claude Code's project settings** (`.claude/settings.json`), when the project has none: edits
//!   accepted and the project's own commands (`uv`, `ragbits`) allowed, so building is not a prompt
//!   per command. An existing file is the user's and is left alone.
//!
//! Idempotent: ragbits-owned skill folders are rewritten, a user-edited guidance file only ever has
//! its fenced managed block (`<!-- ragbits:begin/end -->`) replaced, and a skill folder of another
//! name is never touched.

use std::fs;
use std::path::{Path, PathBuf};

use anyhow::{Context, Result};
use include_dir::{include_dir, Dir, DirEntry};

use crate::scaffold::framework_display;

const AGENTS_MD: &str = include_str!("../assets/skills/AGENTS.md.tmpl");

/// What Claude Code may do in a project without asking: edit its files and run its two tools.
const CLAUDE_SETTINGS: &str = include_str!("../assets/skills/claude-settings.json");
/// The repository's `skills/`: every top-level folder with a `SKILL.md` is one skill.
static RAGBITS_SKILLS: Dir<'_> = include_dir!("$CARGO_MANIFEST_DIR/../../skills");

const BLOCK_BEGIN: &str = "<!-- ragbits:begin";
const BLOCK_END: &str = "<!-- ragbits:end -->";

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Tool {
    Claude,
    Codex,
    Pi,
}

impl Tool {
    pub fn all() -> [Tool; 3] {
        [Tool::Claude, Tool::Codex, Tool::Pi]
    }

    pub fn parse(name: &str) -> Option<Tool> {
        match name {
            "claude" => Some(Tool::Claude),
            "codex" => Some(Tool::Codex),
            "pi" => Some(Tool::Pi),
            _ => None,
        }
    }

    pub fn binary(&self) -> &'static str {
        match self {
            Tool::Claude => "claude",
            Tool::Codex => "codex",
            Tool::Pi => "pi",
        }
    }

    /// The guidance file this tool reads at the project root.
    fn guidance_file(&self) -> &'static str {
        match self {
            Tool::Claude => "CLAUDE.md",
            Tool::Codex | Tool::Pi => "AGENTS.md",
        }
    }

    /// Where this tool looks for skill folders, relative to the project root.
    fn skills_dir(&self) -> &'static str {
        match self {
            Tool::Claude => ".claude/skills",
            Tool::Codex => ".agents/skills",
            Tool::Pi => ".pi/skills",
        }
    }
}

/// Every skill this binary carries, as `(name, folder)`.
fn bundled() -> Vec<(&'static str, &'static Dir<'static>)> {
    RAGBITS_SKILLS
        .dirs()
        .filter(|dir| dir.get_file(dir.path().join("SKILL.md")).is_some())
        .filter_map(|dir| Some((dir.path().file_name()?.to_str()?, dir)))
        .collect()
}

/// Files and whole directories that an initial install would replace.
pub fn destinations(tool: Tool) -> Vec<PathBuf> {
    let mut paths = vec![PathBuf::from(tool.guidance_file())];
    paths.extend(bundled().into_iter().map(|(name, _)| Path::new(tool.skills_dir()).join(name)));
    paths
}

/// Install guidance and every bundled skill for `tool` into the project at `dir`. Returns the
/// paths written, relative to `dir` (one line per skill folder).
pub fn install(dir: &Path, framework: &str, tool: Tool) -> Result<Vec<String>> {
    let guidance = AGENTS_MD.replace("{{framework_display}}", framework_display(framework));
    write_managed(&dir.join(tool.guidance_file()), &guidance)?;
    let mut written = vec![tool.guidance_file().to_string()];
    for (name, skill) in bundled() {
        let target = dir.join(tool.skills_dir()).join(name);
        // Rewritten whole, so a file a newer bundle dropped does not linger and contradict it.
        if target.exists() {
            fs::remove_dir_all(&target)
                .with_context(|| format!("replacing {}", target.display()))?;
        }
        write_dir(skill, skill.path(), &target)?;
        written.push(format!("{}/{name}/", tool.skills_dir()));
    }
    if tool == Tool::Claude {
        let settings = dir.join(".claude/settings.json");
        if !settings.exists() {
            fs::write(&settings, CLAUDE_SETTINGS)
                .with_context(|| format!("writing {}", settings.display()))?;
            written.push(".claude/settings.json".to_string());
        }
    }
    Ok(written)
}

fn write_dir(dir: &Dir<'_>, root: &Path, target: &Path) -> Result<()> {
    for entry in dir.entries() {
        match entry {
            DirEntry::Dir(sub) => write_dir(sub, root, target)?,
            DirEntry::File(file) => {
                let relative: PathBuf = file.path().strip_prefix(root)?.to_path_buf();
                let path = target.join(relative);
                if let Some(parent) = path.parent() {
                    fs::create_dir_all(parent)?;
                }
                fs::write(&path, file.contents())
                    .with_context(|| format!("writing {}", path.display()))?;
            }
        }
    }
    Ok(())
}

/// Write the managed block: create the file, or replace only the fenced block inside an existing
/// (possibly user-edited) file, appending the block when no fence exists yet.
fn write_managed(path: &Path, block: &str) -> Result<()> {
    let block = block.trim_end();
    let content = match fs::read_to_string(path) {
        Ok(existing) => match (existing.find(BLOCK_BEGIN), existing.find(BLOCK_END)) {
            (Some(start), Some(end)) => {
                let after = end + BLOCK_END.len();
                format!("{}{}{}", &existing[..start], block, &existing[after..])
            }
            _ => format!("{}\n\n{}\n", existing.trim_end(), block),
        },
        Err(_) => format!("{block}\n"),
    };
    fs::write(path, content).with_context(|| format!("writing {}", path.display()))?;
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The names of the skills `install` writes.
    fn names() -> Vec<&'static str> {
        bundled().into_iter().map(|(name, _)| name).collect()
    }

    #[test]
    fn the_bundle_carries_the_ragbits_skills() {
        let names = names();
        for expected in [
            "ragbits-v2",
            "ragbits-agent-setup",
            "ragbits-channels",
            "ragbits-install-extension",
            "ragbits-run-server",
        ] {
            assert!(names.contains(&expected), "{expected} is not bundled (got {names:?})");
        }
        assert!(!names.iter().any(|n| n.ends_with(".md")), "a loose file became a skill");
    }

    #[test]
    fn every_tool_gets_every_skill_in_its_own_place() {
        let dir = tempfile::tempdir().expect("tempdir");
        for tool in Tool::all() {
            install(dir.path(), "pydantic_ai", tool).expect("install");
            for name in names() {
                let skill = dir.path().join(tool.skills_dir()).join(name).join("SKILL.md");
                assert!(skill.is_file(), "{} missing", skill.display());
            }
        }
        // Nested files travel with their skill.
        assert!(dir
            .path()
            .join(".claude/skills/ragbits-extension-authoring/references/parts.md")
            .is_file());
        assert!(dir.path().join("CLAUDE.md").is_file() && dir.path().join("AGENTS.md").is_file());
    }

    #[test]
    fn reinstalling_keeps_the_users_own_guidance_and_skills() {
        let dir = tempfile::tempdir().expect("tempdir");
        fs::write(dir.path().join("CLAUDE.md"), "# Mine\n\nKeep this.\n").unwrap();
        let own = dir.path().join(".claude/skills/my-skill/SKILL.md");
        fs::create_dir_all(own.parent().unwrap()).unwrap();
        fs::write(&own, "mine").unwrap();
        let stale = dir.path().join(".claude/skills/ragbits-v2/old.md");
        fs::create_dir_all(stale.parent().unwrap()).unwrap();
        fs::write(&stale, "from an older bundle").unwrap();

        install(dir.path(), "pydantic_ai", Tool::Claude).unwrap();
        install(dir.path(), "pydantic_ai", Tool::Claude).unwrap();

        let guidance = fs::read_to_string(dir.path().join("CLAUDE.md")).unwrap();
        assert!(guidance.starts_with("# Mine\n\nKeep this."));
        assert_eq!(guidance.matches(BLOCK_BEGIN).count(), 1, "the block is replaced, not appended");
        assert_eq!(fs::read_to_string(&own).unwrap(), "mine");
        assert!(!stale.exists(), "a file the bundle no longer has is gone");
    }

    #[test]
    fn claude_gets_project_settings_once_and_the_users_are_kept() {
        let dir = tempfile::tempdir().expect("tempdir");
        install(dir.path(), "pydantic_ai", Tool::Claude).unwrap();
        let settings = dir.path().join(".claude/settings.json");
        let parsed: serde_json::Value =
            serde_json::from_str(&fs::read_to_string(&settings).unwrap()).expect("valid JSON");
        assert_eq!(parsed["permissions"]["defaultMode"], "acceptEdits");

        fs::write(&settings, "{}").unwrap();
        install(dir.path(), "pydantic_ai", Tool::Claude).unwrap();
        assert_eq!(fs::read_to_string(&settings).unwrap(), "{}", "an existing file is the user's");
        assert!(!dir.path().join(".agents/settings.json").exists());
    }

    #[test]
    fn the_website_shows_exactly_the_skills_the_binary_installs() {
        // The skills page loads each SKILL.md from the site's /skills/, which is this same folder; a
        // skill missing from the page is one a user gets and cannot read about.
        let page = include_str!("../../../website/pages/skills.md");
        let mut shown: Vec<&str> = page
            .split("data-skill=\"skills/")
            .skip(1)
            .filter_map(|rest| rest.split('/').next())
            .collect();
        shown.sort_unstable();
        let mut installed = names();
        installed.sort_unstable();
        assert_eq!(shown, installed);
    }
}
