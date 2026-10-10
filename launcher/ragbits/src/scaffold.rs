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

/// Build the shared chat UI (`channels/web/apps/chat/dist`) if the checkout doesn't have one yet.
/// The launcher hands this dist to agents as `RAGBITS_FRONTEND_DIST`, which a scaffolded `server.py`
/// passes to `WebChannel.set_frontend`, so on a fresh checkout a newly created agent would
/// otherwise come up headless with a dead chat link.
pub fn ensure_chat_dist(repo: &Path) -> Result<()> {
    let dist = repo.join("channels/web/apps/chat/dist");
    if dist.join("index.html").is_file() {
        return Ok(());
    }
    println!("building the chat UI (first run only) ...");
    // `channels/web`, the npm workspace root whose package.json declares `apps/chat`. It was
    // `frontend/` until the per-context restructure moved it; the `dist` check above was converted
    // and this was not, so every scaffold ran npm in a directory a fresh clone does not have — and
    // reported it as a missing Node.
    let frontend = repo.join("channels/web");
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
/// launcher binary / cwd looking for `core/rb2`.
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
            if dir.join("core/rb2/pyproject.toml").exists() {
                return Ok(dir.to_path_buf());
            }
        }
    }
    bail!("cannot find a ragbits checkout for the scaffold's dev package sources — set RAGBITS_REPO")
}

#[cfg(test)]
mod tests {
    use super::*;

    /// Every framework the wizard offers, so a new one cannot be added without rendering.
    fn frameworks() -> impl Iterator<Item = &'static str> {
        FRAMEWORKS.iter().map(|(id, _, _)| *id)
    }

    fn rendered(framework: &str) -> Vec<(String, String)> {
        let dir = tempfile::tempdir().expect("tempdir");
        render("my-agent", framework, dir.path(), Path::new("/checkout")).expect("render");
        let mut files: Vec<_> = fs::read_dir(dir.path())
            .expect("read_dir")
            .map(|entry| {
                let entry = entry.expect("entry");
                (
                    entry.file_name().to_string_lossy().into_owned(),
                    fs::read_to_string(entry.path()).expect("read"),
                )
            })
            .collect();
        files.sort();
        files
    }

    #[test]
    fn no_placeholder_survives_rendering_for_any_framework() {
        // A placeholder added to one template and not to the substitution map ships as literal
        // `{{fn_name}}` in someone's server.py — a syntax error on the first run, and one nothing
        // here was watching for.
        for framework in frameworks() {
            for (name, content) in rendered(framework) {
                assert!(
                    !content.contains("{{"),
                    "{framework}/{name} still has an unsubstituted placeholder"
                );
            }
        }
    }

    #[test]
    fn every_framework_renders_a_pyproject_and_a_server() {
        for framework in frameworks() {
            let names: Vec<_> = rendered(framework).into_iter().map(|(name, _)| name).collect();
            for required in ["pyproject.toml", "server.py", ".env.example", ".gitignore"] {
                assert!(
                    names.iter().any(|n| n == required),
                    "{framework} rendered no {required} (got {names:?})"
                );
            }
        }
    }

    #[test]
    fn the_pyproject_depends_on_the_adapter_for_the_chosen_framework() {
        for (framework, _, slug) in FRAMEWORKS {
            let (_, pyproject) = rendered(framework)
                .into_iter()
                .find(|(name, _)| name == "pyproject.toml")
                .expect("a pyproject");
            assert!(
                pyproject.contains(&format!("\"rb2-adapters-{slug}\",")),
                "{framework} does not depend on rb2-adapters-{slug}"
            );
            // Not a duplicate TOML key: the adapter sources are spelled out one per SDK, so a
            // templated entry alongside them would render an unparseable file.
            let sources = pyproject.matches(&format!("rb2-adapters-{slug} = {{")).count();
            assert_eq!(sources, 1, "{framework} renders {sources} sources for its own adapter");
        }
    }

    #[test]
    fn an_agent_name_becomes_a_python_identifier_where_one_is_needed() {
        // The name is a URL segment (`[a-z0-9-]+`) and the function name is derived from it, so a
        // hyphen has to survive into the URL and not into the `def`.
        let dir = tempfile::tempdir().expect("tempdir");
        render("trip-concierge", "pydantic_ai", dir.path(), Path::new("/checkout"))
            .expect("render");
        let server = fs::read_to_string(dir.path().join("server.py")).expect("server.py");

        assert!(server.contains("trip_concierge"), "the function name is the underscored form");
        assert!(server.contains("\"trip-concierge\""), "the agent is served under its own name");
    }

    #[test]
    fn scaffolding_refuses_to_render_over_an_existing_project() {
        let dir = tempfile::tempdir().expect("tempdir");
        fs::write(dir.path().join("server.py"), "# mine\n").expect("write");

        let refusal = render("my-agent", "pydantic_ai", dir.path(), Path::new("/checkout"))
            .expect_err("must refuse");

        assert!(refusal.to_string().contains("already looks like a project"));
        assert_eq!(fs::read_to_string(dir.path().join("server.py")).unwrap(), "# mine\n");
    }

    #[test]
    fn the_chat_ui_is_built_where_this_repository_actually_keeps_it() {
        // `ensure_chat_dist` ran npm in `frontend/` for a release after the per-context restructure
        // renamed that directory, because the `dist` check beside it was converted and the build was
        // not. Both halves are asserted against the checkout, so the next move fails here rather than
        // on someone's first `ragbits new`.
        let repo = find_ragbits_repo().expect("this test runs inside a ragbits checkout");

        let workspace = repo.join("channels/web");
        assert!(
            workspace.join("package.json").is_file(),
            "{} is not an npm workspace root",
            workspace.display()
        );
        assert!(
            repo.join("channels/web/apps/chat").is_dir(),
            "the `apps/chat` workspace `ensure_chat_dist` builds does not live there any more"
        );
        assert!(
            !repo.join("frontend").join("package.json").is_file(),
            "`frontend/` is a workspace root again — ensure_chat_dist may be pointing at the wrong one"
        );
    }

    #[test]
    fn an_unknown_framework_is_named_in_the_refusal() {
        let dir = tempfile::tempdir().expect("tempdir");
        let refusal = render("my-agent", "langchain", dir.path(), Path::new("/checkout"))
            .expect_err("refuse");
        assert!(refusal.to_string().contains("langchain"), "{refusal}");
    }
}
