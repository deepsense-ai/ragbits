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

/// The prompt a session opens with: the coding agent starts the conversation, and its first
/// question is open (ADR 0286). What it asks next, and how it builds, is the `ragbits-v2` skill's
/// "Build an app from a description" — kept there, where the website shows it too.
pub fn kickoff_prompt(framework_display: &str) -> String {
    format!(
        "This is a ragbits v2 project ({framework_display}), already scaffolded and installed. \
         Load the ragbits-v2 skill and follow its section \"Build an app from a description\". \
         Start now: ask me exactly one question, \"What do you want to build?\", and wait for \
         my answer."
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
        // The session was the last thing this command does: its failure is the command's, with
        // the same code, so a script that ran `ragbits dev` does not report success after a crash.
        tracing::warn!("{} exited with {status}", tool.binary());
        std::process::exit(status.code().unwrap_or(1));
    }
    Ok(())
}
