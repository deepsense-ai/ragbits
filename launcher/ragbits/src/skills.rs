//! Install framework knowledge for coding agents into an agent project.
//!
//! Same content, tool-appropriate placement: claude code reads `CLAUDE.md` + `.claude/skills/`,
//! codex and pi read `AGENTS.md`. Idempotent: ragbits-owned files are overwritten; a user-edited
//! guidance file only ever has its fenced managed block (`<!-- ragbits:begin/end -->`) replaced.

use std::fs;
use std::path::Path;

use anyhow::{Context, Result};

use crate::scaffold::framework_display;

const AGENTS_MD: &str = include_str!("../assets/skills/AGENTS.md.tmpl");
const SKILL_AGENT: &str = include_str!("../assets/skills/claude/ragbits-agent/SKILL.md");
const SKILL_SERVE: &str = include_str!("../assets/skills/claude/ragbits-serve/SKILL.md");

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
}

/// Install guidance for `tool` into the project at `dir`.
pub fn install(dir: &Path, framework: &str, tool: Tool) -> Result<Vec<String>> {
    let guidance = AGENTS_MD.replace("{{framework_display}}", framework_display(framework));
    let mut written = Vec::new();
    match tool {
        Tool::Claude => {
            write_managed(&dir.join("CLAUDE.md"), &guidance)?;
            written.push("CLAUDE.md".into());
            for (name, content) in [("ragbits-agent", SKILL_AGENT), ("ragbits-serve", SKILL_SERVE)] {
                let path = dir.join(".claude/skills").join(name).join("SKILL.md");
                if let Some(parent) = path.parent() {
                    fs::create_dir_all(parent)?;
                }
                fs::write(&path, content)?;
                written.push(format!(".claude/skills/{name}/SKILL.md"));
            }
        }
        Tool::Codex | Tool::Pi => {
            write_managed(&dir.join("AGENTS.md"), &guidance)?;
            written.push("AGENTS.md".into());
        }
    }
    Ok(written)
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
