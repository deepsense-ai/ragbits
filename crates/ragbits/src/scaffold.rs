//! Render a new agent project from the embedded templates. Deterministic — the coding agent is
//! for the creative part afterwards, not for scaffolding.

use std::fs;
use std::path::Path;

use anyhow::{bail, Context, Result};

pub const FRAMEWORKS: &[(&str, &str, &str)] = &[
    // (framework id, display name, adapter distribution slug)
    ("pydantic_ai", "Pydantic AI", "pydantic"),
    ("claude_agent", "Claude Agent SDK", "claude"),
    ("openai_agents", "OpenAI Agents SDK", "openai"),
];

pub fn framework_display(framework: &str) -> &'static str {
    FRAMEWORKS
        .iter()
        .find(|(id, _, _)| *id == framework)
        .map(|(_, display, _)| *display)
        .unwrap_or("your framework")
}

/// Build the shared chat UI (`frontend/apps/chat/dist`) if the checkout doesn't have one yet.
/// The launcher hands this dist to agents that never called `set_frontend`, so on a fresh
/// checkout a newly created agent would otherwise come up API-only with a dead chat link.
pub fn ensure_chat_dist(repo: &Path) -> Result<()> {
    let dist = repo.join("frontend/apps/chat/dist");
    if dist.join("index.html").is_file() {
        return Ok(());
    }
    println!("building the chat UI (first run only) ...");
    let frontend = repo.join("frontend");
    let npm = |args: &[&str]| -> Result<bool> {
        let status = std::process::Command::new("npm")
            .args(args)
            .current_dir(&frontend)
            .status()
            .context("running npm — is Node.js installed?")?;
        Ok(status.success())
    };
    if !npm(&["install", "--no-audit", "--no-fund"])? {
        bail!("npm install failed in {}", frontend.display());
    }
    if !npm(&["run", "build", "--workspace=apps/chat"])? {
        bail!("npm run build --workspace=apps/chat failed in {}", frontend.display());
    }
    Ok(())
}

fn adapter_slug(framework: &str) -> Result<&'static str> {
    FRAMEWORKS
        .iter()
        .find(|(id, _, _)| *id == framework)
        .map(|(_, _, slug)| *slug)
        .with_context(|| format!("unknown framework {framework:?}"))
}

struct Template {
    relative_path: &'static str,
    content: &'static str,
}

fn templates(framework: &str) -> Result<Vec<Template>> {
    let per_framework: &[Template] = match framework {
        "pydantic_ai" => &[
            Template {
                relative_path: "server.py",
                content: include_str!("../assets/templates/pydantic_ai/server.py.tmpl"),
            },
            Template {
                relative_path: "agent.py",
                content: include_str!("../assets/templates/pydantic_ai/agent.py.tmpl"),
            },
        ],
        "openai_agents" => &[
            Template {
                relative_path: "server.py",
                content: include_str!("../assets/templates/openai_agents/server.py.tmpl"),
            },
            Template {
                relative_path: "agent.py",
                content: include_str!("../assets/templates/openai_agents/agent.py.tmpl"),
            },
        ],
        "claude_agent" => &[Template {
            relative_path: "server.py",
            content: include_str!("../assets/templates/claude_agent/server.py.tmpl"),
        }],
        other => bail!("unknown framework {other:?}"),
    };
    let mut all = vec![
        Template {
            relative_path: "pyproject.toml",
            content: include_str!("../assets/templates/pyproject.toml.tmpl"),
        },
        Template {
            relative_path: ".env.example",
            content: include_str!("../assets/templates/env.example.tmpl"),
        },
        Template {
            relative_path: ".gitignore",
            content: include_str!("../assets/templates/gitignore.tmpl"),
        },
    ];
    all.extend(
        per_framework
            .iter()
            .map(|t| Template { relative_path: t.relative_path, content: t.content }),
    );
    Ok(all)
}

/// Render the project into `target` (must not already contain a pyproject/server.py).
/// `ragbits_repo` is where the (unpublished) ragbits packages live — the pyproject's uv sources
/// point there until the packages release.
pub fn render(name: &str, framework: &str, target: &Path, ragbits_repo: &Path) -> Result<()> {
    if target.join("pyproject.toml").exists() || target.join("server.py").exists() {
        bail!("{} already looks like a project — refusing to scaffold over it", target.display());
    }
    fs::create_dir_all(target)?;
    let slug = adapter_slug(framework)?;
    let fn_name = name.replace('-', "_");
    for template in templates(framework)? {
        let rendered = template
            .content
            .replace("{{name}}", name)
            .replace("{{fn_name}}", &fn_name)
            .replace("{{adapter_slug}}", slug)
            .replace("{{ragbits_repo}}", &ragbits_repo.display().to_string())
            .replace("{{framework_display}}", framework_display(framework));
        let path = target.join(template.relative_path);
        fs::write(&path, rendered).with_context(|| format!("writing {}", path.display()))?;
    }
    Ok(())
}

/// Locate a ragbits checkout for the pyproject's dev sources: `$RAGBITS_REPO`, or walk up from the
/// launcher binary / cwd looking for `packages/ragbits`.
pub fn find_ragbits_repo() -> Result<std::path::PathBuf> {
    if let Ok(repo) = std::env::var("RAGBITS_REPO") {
        return Ok(std::path::PathBuf::from(repo));
    }
    let mut candidates = vec![std::env::current_dir()?];
    if let Ok(exe) = std::env::current_exe() {
        candidates.extend(exe.ancestors().map(Path::to_path_buf));
    }
    for base in candidates {
        for dir in base.ancestors() {
            if dir.join("packages/ragbits/pyproject.toml").exists() {
                return Ok(dir.to_path_buf());
            }
        }
    }
    bail!("cannot find a ragbits checkout for the scaffold's dev package sources — set RAGBITS_REPO")
}
