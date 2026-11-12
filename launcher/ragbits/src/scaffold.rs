//! Render a new agent project from the embedded templates. Deterministic — the coding agent is
//! for the creative part afterwards, not for scaffolding.

use std::fs;
use std::path::Path;

use anyhow::{bail, Context, Result};

use crate::dist::Packages;

pub const FRAMEWORKS: &[(&str, &str, &str)] = &[
    // (framework id, display name, adapter distribution slug)
    ("pydantic_ai", "Pydantic AI", "pydantic"),
    ("claude_agent", "Claude Agent SDK", "claude"),
    ("openai_agents", "OpenAI Agents SDK", "openai"),
];

/// Where each framework's agent reads its model from: (framework id, environment variable,
/// default). The template reads the variable and `.env.example` names it, so choosing a model is a
/// `.env` edit — the one place a scaffolded project is told which model to run.
pub const MODEL_SETTINGS: &[(&str, &str, &str)] = &[
    ("pydantic_ai", "PYDANTIC_AI_MODEL", "openai:gpt-4o-mini"),
    ("claude_agent", "CLAUDE_AGENT_MODEL", "claude-haiku-4-5"),
    ("openai_agents", "OPENAI_AGENTS_MODEL", "gpt-4o-mini"),
];

fn model_setting(framework: &str) -> Result<(&'static str, &'static str)> {
    MODEL_SETTINGS
        .iter()
        .find(|(id, _, _)| *id == framework)
        .map(|(_, env, default)| (*env, *default))
        .with_context(|| format!("no model setting for framework {framework:?}"))
}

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
///
/// From the site there is nothing to build: `install.sh` unpacked a prebuilt chat UI, and a
/// missing one is reported rather than fatal — the project still runs, headless.
pub fn ensure_chat_dist(packages: &Packages) -> Result<()> {
    let repo = match packages {
        Packages::Checkout(repo) => repo,
        Packages::Index(url) => {
            if crate::dist::installed_chat_dist().is_none() {
                eprintln!(
                    "warning: no chat UI installed — rerun `curl -LsSf {url}/install.sh | sh` to get it"
                );
            }
            return Ok(());
        }
    };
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

/// Where the pyproject's package-sources section starts. Everything from this line on is the
/// checkout form, replaced wholesale by [`INDEX_SOURCES`] when packages come from the site.
const SOURCES_MARKER: &str = "# ragbits:package-sources";
const INDEX_SOURCES: &str = include_str!("../assets/templates/pyproject.index.toml.tmpl");

/// Render the project into `target` (must not already contain a pyproject/server.py).
/// `packages` says where uv resolves ragbits from: path sources into a checkout, or the site's index.
pub fn render(name: &str, framework: &str, target: &Path, packages: &Packages) -> Result<()> {
    if target.join("pyproject.toml").exists() || target.join("server.py").exists() {
        bail!("{} already looks like a project — refusing to scaffold over it", target.display());
    }
    fs::create_dir_all(target)?;
    let slug = adapter_slug(framework)?;
    let (model_env, model_default) = model_setting(framework)?;
    let fn_name = name.replace('-', "_");
    let (ragbits_repo, dist_url) = match packages {
        Packages::Checkout(repo) => (repo.display().to_string(), String::new()),
        Packages::Index(url) => (String::new(), url.clone()),
    };
    for template in templates(framework)? {
        let content = match (template.relative_path, packages) {
            ("pyproject.toml", Packages::Index(_)) => {
                let head = template
                    .content
                    .split_once(SOURCES_MARKER)
                    .map(|(head, _)| head)
                    .context("pyproject.toml.tmpl lost its package-sources marker")?;
                format!("{head}{INDEX_SOURCES}")
            }
            _ => template.content.to_string(),
        };
        let rendered = content
            .replace("{{name}}", name)
            .replace("{{fn_name}}", &fn_name)
            .replace("{{adapter_slug}}", slug)
            .replace("{{ragbits_repo}}", &ragbits_repo)
            .replace("{{dist_url}}", &dist_url)
            .replace("{{framework_display}}", framework_display(framework))
            .replace("{{model_env}}", model_env)
            .replace("{{model_default}}", model_default);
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

    fn checkout() -> Packages {
        Packages::Checkout("/checkout".into())
    }

    /// Every framework the wizard offers, so a new one cannot be added without rendering.
    fn frameworks() -> impl Iterator<Item = &'static str> {
        FRAMEWORKS.iter().map(|(id, _, _)| *id)
    }

    fn rendered(framework: &str) -> Vec<(String, String)> {
        let dir = tempfile::tempdir().expect("tempdir");
        render("my-agent", framework, dir.path(), &checkout()).expect("render");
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
    fn the_model_is_one_named_setting_the_agent_actually_reads() {
        // Choosing a model is a `.env` edit: `.env.example` names the variable, and the template
        // has to read that same variable — a rename on one side would leave the documented
        // setting doing nothing.
        for framework in frameworks() {
            let (env, default) = model_setting(framework).expect("every framework has one");
            let files = rendered(framework);
            let env_example = &files.iter().find(|(n, _)| n == ".env.example").expect(".env").1;
            assert!(
                env_example.contains(&format!("# {env}={default}")),
                "{framework}: .env.example does not name {env}"
            );
            let reads = files
                .iter()
                .filter(|(n, _)| n.ends_with(".py"))
                .any(|(_, c)| c.contains(&format!("os.environ.get(\"{env}\", \"{default}\")")));
            assert!(reads, "{framework}: no template reads {env} with the documented default");
        }
    }

    #[test]
    fn a_template_imports_ragbits_only_through_its_public_api() {
        // The Claude template imported a model helper from `rb2.history.config` after it moved
        // to the demo module, so a scaffolded Claude project died on its first import. A
        // template names the public surface — `rb2`, `rb2.web`, `rb2.core.config` — and
        // configures the model itself; demo and storage internals are not its to reach into.
        for framework in frameworks() {
            for (name, content) in rendered(framework) {
                for forbidden in ["rb2.demo", "rb2.history", "rb2.serve."] {
                    assert!(
                        !content.contains(forbidden),
                        "{framework}/{name} imports {forbidden}, which is not public API"
                    );
                }
            }
        }
    }

    #[test]
    fn an_agent_name_becomes_a_python_identifier_where_one_is_needed() {
        // The name is a URL segment (`[a-z0-9-]+`) and the function name is derived from it, so a
        // hyphen has to survive into the URL and not into the `def`.
        let dir = tempfile::tempdir().expect("tempdir");
        render("trip-concierge", "pydantic_ai", dir.path(), &checkout()).expect("render");
        let server = fs::read_to_string(dir.path().join("server.py")).expect("server.py");

        assert!(server.contains("trip_concierge"), "the function name is the underscored form");
        assert!(server.contains("\"trip-concierge\""), "the agent is served under its own name");
    }

    #[test]
    fn scaffolding_refuses_to_render_over_an_existing_project() {
        let dir = tempfile::tempdir().expect("tempdir");
        fs::write(dir.path().join("server.py"), "# mine\n").expect("write");

        let refusal =
            render("my-agent", "pydantic_ai", dir.path(), &checkout()).expect_err("must refuse");

        assert!(refusal.to_string().contains("already looks like a project"));
        assert_eq!(fs::read_to_string(dir.path().join("server.py")).unwrap(), "# mine\n");
    }

    #[test]
    fn the_chat_ui_is_built_where_this_repository_actually_keeps_it() {
        // `ensure_chat_dist` ran npm in `frontend/` for a release after the per-context restructure
        // renamed that directory, because the `dist` check beside it was converted and the build was
        // not. Both halves are asserted against the checkout, so the next move fails here rather than
        // on someone's first `ragbits init`.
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
    fn from_the_site_the_pyproject_names_the_index_and_no_checkout() {
        let dir = tempfile::tempdir().expect("tempdir");
        let site = Packages::Index("https://site.example".into());
        render("my-agent", "pydantic_ai", dir.path(), &site).expect("render");
        let pyproject = fs::read_to_string(dir.path().join("pyproject.toml")).expect("pyproject");

        let parsed: toml::Value = toml::from_str(&pyproject).expect("valid TOML");
        let index = &parsed["tool"]["uv"]["index"][0];
        assert_eq!(index["url"].as_str(), Some("https://site.example/simple/"));
        assert_eq!(index["name"].as_str(), Some("ragbits"));
        assert!(parsed["tool"]["uv"].get("sources").is_none(), "no path sources from the site");
        assert!(!pyproject.contains("{{"), "an unsubstituted placeholder survived");
        assert!(
            pyproject.contains("\"rb2-adapters-pydantic\","),
            "the adapter is still a dependency"
        );
    }

    #[test]
    fn an_unknown_framework_is_named_in_the_refusal() {
        let dir = tempfile::tempdir().expect("tempdir");
        let refusal = render("my-agent", "langchain", dir.path(), &checkout()).expect_err("refuse");
        assert!(refusal.to_string().contains("langchain"), "{refusal}");
    }
}
