//! Launching a coding agent (claude code / codex / pi) in an agent project — every CLI
//! difference lives here, so flag drift between the three tools has one place to land.

use std::path::Path;
use std::process::Command;

use anyhow::{Context, Result};

use crate::skills::Tool;

pub fn available(tool: Tool) -> bool {
    which(tool.binary())
}

fn which(binary: &str) -> bool {
    std::env::var_os("PATH")
        .map(|paths| {
            std::env::split_paths(&paths).any(|dir| {
                let candidate = dir.join(binary);
                candidate.is_file()
            })
        })
        .unwrap_or(false)
}

/// The prompt a fresh session opens with: point the coding agent at the installed guidance.
pub fn kickoff_prompt(framework_display: &str) -> String {
    format!(
        "This is a fresh {framework_display} agent project for the ragbits serving framework. \
         Read the project guidance (CLAUDE.md / AGENTS.md and any installed skills), then help me \
         implement the agent's behaviour in agent.py — ask me what the agent should do."
    )
}

/// Hand the terminal over to an interactive coding-agent session in `dir`.
/// All three CLIs accept an initial prompt as a positional argument.
pub fn launch_interactive(tool: Tool, dir: &Path, prompt: &str) -> Result<()> {
    let status =
        Command::new(tool.binary()).arg(prompt).current_dir(dir).status().with_context(|| {
            format!("launching {} — is it installed and on PATH?", tool.binary())
        })?;
    if !status.success() {
        tracing::warn!("{} exited with {status}", tool.binary());
    }
    Ok(())
}
