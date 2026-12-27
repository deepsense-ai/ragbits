//! Render a new agent project from the embedded templates. Deterministic — the coding agent is
//! for the creative part afterwards, not for scaffolding.

use std::fs;
use std::io::Write;
use std::path::Path;

use anyhow::{bail, Context, Result};

use crate::dist::Packages;
use crate::recipes::{self, Recipe};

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

/// The extensions `ragbits init` offers to configure: (extension id, distribution, what it
/// does). Each one chosen is a dependency in the pyproject and a file `extensions/<id>.py` holding its
/// configuration; the template is `assets/templates/extensions/<id>.py.tmpl`.
pub const EXTENSIONS: &[(&str, &str, &str)] = &[
    ("feedback", "rb2-feedback", "thumbs up or down on an answer"),
    ("search", "rb2-search", "search across a user's own conversations"),
    ("shares", "rb2-shares", "share a conversation with a colleague"),
    ("bugreports", "rb2-bugreports", "report a problem with an answer"),
    ("onboarding", "rb2-onboarding", "a guided tour for a first-time user"),
];

fn extension_template(id: &str) -> Result<&'static str> {
    Ok(match id {
        "feedback" => include_str!("../assets/templates/extensions/feedback.py.tmpl"),
        "search" => include_str!("../assets/templates/extensions/search.py.tmpl"),
        "shares" => include_str!("../assets/templates/extensions/shares.py.tmpl"),
        "bugreports" => include_str!("../assets/templates/extensions/bugreports.py.tmpl"),
        "onboarding" => include_str!("../assets/templates/extensions/onboarding.py.tmpl"),
        other => bail!(
            "unknown extension {other:?} — ragbits init offers {}",
            EXTENSIONS.iter().map(|(id, _, _)| *id).collect::<Vec<_>>().join(", ")
        ),
    })
}

/// The app config's house style, per framework: (its annotation, its docstring). Editable only where
/// the template reads it on every turn — Pydantic AI through `@agent.instructions`, the OpenAI
/// template by building its agent per turn. The Claude adapter holds its system prompt from boot, so
/// there a console edit would change nothing until a restart, and the field says so instead.
fn house_style(framework: &str) -> (&'static str, &'static str) {
    match framework {
        "claude_agent" => {
            ("str", "The Claude adapter holds its prompt from boot: change it here and restart.")
        }
        _ => (
            "Annotated[str, rb2.Editable()]",
            "Read on every turn: a console edit reaches the next answer.",
        ),
    }
}

fn model_setting(framework: &str) -> Result<(&'static str, &'static str)> {
    MODEL_SETTINGS
        .iter()
        .find(|(id, _, _)| *id == framework)
        .map(|(_, env, default)| (*env, *default))
        .with_context(|| format!("no model setting for framework {framework:?}"))
}

pub fn framework_display(framework: &str) -> &'static str {
    match framework {
        "pi" => return "Pi",
        "langgraph" => return "LangGraph",
        "ragbits" | "ragbits_chat" => return "Ragbits v1",
        _ => {}
    }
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
/// From the site there is nothing to build: `/init` unpacked a prebuilt chat UI, and a
/// missing one is reported rather than fatal — the project still runs, headless.
pub fn ensure_chat_dist(packages: &Packages) -> Result<()> {
    let repo = match packages {
        Packages::Checkout(repo) => repo,
        Packages::Index(url) => {
            if crate::dist::installed_chat_dist().is_none() {
                eprintln!(
                    "warning: no chat UI installed — rerun `curl -fsSL {url}/init | bash -s -- --install-only` to get it"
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
            Template {
                relative_path: "demo.py",
                content: include_str!("../assets/templates/pydantic_ai/demo.py.tmpl"),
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
        Template {
            relative_path: "config.py",
            content: include_str!("../assets/templates/config.py.tmpl"),
        },
        Template {
            relative_path: "extensions/__init__.py",
            content: include_str!("../assets/templates/extensions/__init__.py.tmpl"),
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

/// The pyproject's adapter dependency line. Chosen extensions' distributions are inserted right
/// after it, so the template itself stays valid TOML with no placeholder of its own for them.
const ADAPTER_DEPENDENCY: &str = "    \"rb2-adapters-{{adapter_slug}}\",\n";

/// Parse a comma-separated `--extensions` list into the ids [`EXTENSIONS`] offers, refusing any
/// other and dropping repeats.
pub fn parse_extensions(list: &str) -> Result<Vec<String>> {
    let mut chosen: Vec<String> = Vec::new();
    for id in list.split(',').map(str::trim).filter(|id| !id.is_empty()) {
        extension_template(id)?;
        if !chosen.iter().any(|seen| seen == id) {
            chosen.push(id.to_string());
        }
    }
    Ok(chosen)
}

/// Refuse collisions before writing even the first template. A symlinked parent
/// could otherwise redirect a nested file into an unrelated project.
fn check_destination(root: &Path, relative: &Path, keep_file: bool) -> Result<()> {
    let target = root.join(relative);
    let mut path = root.to_path_buf();
    for component in relative {
        path.push(component);
        match fs::symlink_metadata(&path) {
            Err(e) if e.kind() == std::io::ErrorKind::NotFound => break,
            Err(e) => return Err(e.into()),
            Ok(meta) if path != target && meta.is_dir() => {}
            Ok(meta) if path == target && keep_file && meta.is_file() => {}
            Ok(_) => bail!("refusing to scaffold over {}", path.display()),
        }
    }
    Ok(())
}

pub fn preflight_tools(root: &Path, tools: &[crate::skills::Tool]) -> Result<()> {
    for &tool in tools {
        for path in crate::skills::destinations(tool) {
            check_destination(root, &path, false)?;
        }
        if tool == crate::skills::Tool::Claude {
            check_destination(root, Path::new(".claude/settings.json"), true)?;
        }
    }
    Ok(())
}

fn write_new(path: &Path, contents: &[u8]) -> Result<()> {
    fs::OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(path)
        .and_then(|mut file| file.write_all(contents))
        .with_context(|| format!("writing {}", path.display()))
}

/// Render the project into `target` without replacing existing files.
/// `packages` says where uv resolves ragbits from: path sources into a checkout, or the site's index.
/// `extensions` are the ids from [`EXTENSIONS`] to configure: each is a dependency and a file in
/// `extensions/`. `recipes` add their files in `recipes/`, their own extensions and requirements, and
/// their welcome text and variables in config.py.
pub fn render(
    name: &str,
    framework: &str,
    target: &Path,
    packages: &Packages,
    extensions: &[String],
    recipes: &[Recipe],
) -> Result<()> {
    if target.join("pyproject.toml").exists() || target.join("server.py").exists() {
        bail!("{} already looks like a project — refusing to scaffold over it", target.display());
    }
    let mut per_extension = Vec::new();
    let mut dependencies = String::new();
    let mut required: Vec<String> = Vec::new();
    for id in extensions {
        extension_template(id)?;
    }
    let mut ids: Vec<&str> = extensions.iter().map(String::as_str).collect();
    ids.extend(
        recipes::extensions(recipes).into_iter().filter(|id| !extensions.iter().any(|e| e == id)),
    );
    for id in ids {
        required.push(recipes::extension_distribution(id));
        // A recipe may need an extension init has no file for: it is on, with its defaults.
        if EXTENSIONS.iter().any(|(known, _, _)| *known == id) {
            per_extension.push((format!("extensions/{id}.py"), extension_template(id)?));
        }
    }
    for requirement in recipes::dependencies(recipes) {
        if !required.iter().any(|seen| seen == requirement) {
            required.push(requirement.to_string());
        }
    }
    for requirement in required {
        // A JSON string is a TOML one: a requirement may hold quotes, in an environment marker.
        dependencies.push_str(&format!("    {},\n", serde_json::Value::from(requirement)));
    }
    let recipe_files = recipes::files(recipes)?;
    let slug = adapter_slug(framework)?;
    let (model_env, model_default) = model_setting(framework)?;
    let (house_style_type, house_style_doc) = house_style(framework);
    let (ragbits_repo, dist_url) = match packages {
        Packages::Checkout(repo) => (repo.display().to_string(), String::new()),
        Packages::Index(url) => (String::new(), url.clone()),
    };
    let mut all: Vec<(String, &str)> = templates(framework)?
        .into_iter()
        .map(|template| (template.relative_path.to_string(), template.content))
        .collect();
    all.extend(per_extension);
    for relative in
        all.iter().map(|(path, _)| path).chain(recipe_files.iter().map(|(path, _)| path))
    {
        check_destination(target, Path::new(relative), false)?;
    }
    for path in [".ragbits/config.toml", "uv.lock", ".venv"] {
        check_destination(target, Path::new(path), false)?;
    }
    check_destination(target, Path::new(".env"), true)?;
    let mut written: Vec<(String, String)> = Vec::new();
    for (relative_path, template) in all {
        let template = recipes::resolve_markers(template, !recipes.is_empty());
        let content = match (relative_path.as_str(), packages) {
            ("pyproject.toml", Packages::Index(_)) => {
                let head = template
                    .split_once(SOURCES_MARKER)
                    .map(|(head, _)| head)
                    .context("pyproject.toml.tmpl lost its package-sources marker")?;
                format!("{head}{INDEX_SOURCES}")
            }
            _ => template,
        };
        let content = if relative_path == "pyproject.toml" {
            if !content.contains(ADAPTER_DEPENDENCY) {
                bail!("pyproject.toml.tmpl lost its adapter dependency line");
            }
            content.replacen(ADAPTER_DEPENDENCY, &format!("{ADAPTER_DEPENDENCY}{dependencies}"), 1)
        } else {
            content
        };
        let rendered = content
            .replace("{{name}}", name)
            .replace("{{adapter_slug}}", slug)
            .replace("{{ragbits_repo}}", &ragbits_repo)
            .replace("{{dist_url}}", &dist_url)
            .replace("{{framework_display}}", framework_display(framework))
            .replace("{{model_env}}", model_env)
            .replace("{{model_default}}", model_default)
            .replace("{{house_style_type}}", house_style_type)
            .replace("{{house_style_doc}}", house_style_doc);
        written.push((relative_path, rendered));
    }
    add_recipes(&mut written, recipes)?;
    let templated = written.iter().map(|(path, text)| (path, text.as_bytes()));
    for (relative_path, contents) in templated.chain(recipe_files.iter().map(|(p, c)| (p, *c))) {
        let path = target.join(relative_path);
        if let Some(parent) = path.parent() {
            fs::create_dir_all(parent)?;
        }
        write_new(&path, contents)?;
    }
    Ok(())
}

/// Merge what the recipes declare into the rendered config.py and .env.example.
fn add_recipes(files: &mut [(String, String)], recipes: &[Recipe]) -> Result<()> {
    let at = |name: &str| {
        files.iter().position(|(path, _)| path == name).with_context(|| format!("no {name}"))
    };
    let (config, example) = (at("config.py")?, at(".env.example")?);
    files[example].1 = recipes::env_example(&files[example].1, &files[config].1, recipes)?;
    files[config].1 = recipes::config(&files[config].1, recipes)?;
    Ok(())
}

// uv refuses --refresh in offline mode, even with a local wheel index.
fn refresh_index(packages: &Packages, offline: &str) -> bool {
    matches!(packages, Packages::Index(_))
        && !matches!(offline.trim().to_ascii_lowercase().as_str(), "1" | "true" | "yes" | "on")
}

/// `uv sync` in a new project. From the site's index it revalidates uv's cache (`--refresh`): the
/// site's builds keep one version number for now, and without it uv installs the wheel it cached
/// under that name from an earlier build, however old.
pub fn uv_sync(target: &Path, packages: &Packages) -> Result<std::process::ExitStatus> {
    let mut command = std::process::Command::new("uv");
    command.arg("sync").current_dir(target);
    if refresh_index(packages, &std::env::var("UV_OFFLINE").unwrap_or_default()) {
        command.arg("--refresh");
    }
    command.status().context("running uv sync — is uv installed?")
}

/// Give a new project the `.env` its launcher configuration names. `.env.example` holds no secret:
/// the local-development switch and commented-out names. Without the file `ragbits up` stops at
/// "reading env file", which was the first thing a new project ran into. An existing `.env` is kept.
pub fn ensure_env(target: &Path) -> Result<()> {
    let env = target.join(".env");
    let example = target.join(".env.example");
    if !env.exists() && example.is_file() {
        write_new(&env, &fs::read(&example)?)?;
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
    bail!(
        "cannot find a ragbits checkout for the scaffold's dev package sources — set RAGBITS_REPO"
    )
}

#[cfg(test)]
mod tests {
    use super::*;

    fn checkout() -> Packages {
        Packages::Checkout("/checkout".into())
    }

    #[test]
    fn only_online_index_installs_refresh_the_cache() {
        let index = Packages::Index("file:///wheels".into());
        for offline in ["1", "true", "TRUE", "yes", "on"] {
            assert!(!refresh_index(&index, offline));
        }
        for online in ["", "false", "0"] {
            assert!(refresh_index(&index, online));
            assert!(!refresh_index(&checkout(), online));
        }
    }

    /// Every framework the wizard offers, so a new one cannot be added without rendering.
    fn frameworks() -> impl Iterator<Item = &'static str> {
        FRAMEWORKS.iter().map(|(id, _, _)| *id)
    }

    /// Every extension the wizard offers, so a new template cannot ship unrendered.
    fn every_extension() -> Vec<&'static str> {
        EXTENSIONS.iter().map(|(id, _, _)| *id).collect()
    }

    fn rendered(framework: &str) -> Vec<(String, String)> {
        rendered_with(framework, &[])
    }

    fn rendered_with(framework: &str, extensions: &[&str]) -> Vec<(String, String)> {
        rendered_from(framework, extensions, &[])
    }

    /// Every file the scaffold wrote, by its path relative to the project (`extensions/search.py`).
    fn rendered_from(
        framework: &str,
        extensions: &[&str],
        recipes: &[Recipe],
    ) -> Vec<(String, String)> {
        let dir = tempfile::tempdir().expect("tempdir");
        let extensions: Vec<String> = extensions.iter().map(|id| id.to_string()).collect();
        render("my-agent", framework, dir.path(), &checkout(), &extensions, recipes)
            .expect("render");
        fn walk(root: &Path, dir: &Path, files: &mut Vec<(String, String)>) {
            for entry in fs::read_dir(dir).expect("read_dir") {
                let path = entry.expect("entry").path();
                if path.is_dir() {
                    walk(root, &path, files);
                } else {
                    let relative = path.strip_prefix(root).expect("under root");
                    files.push((
                        relative.to_string_lossy().replace('\\', "/"),
                        fs::read_to_string(&path).expect("read"),
                    ));
                }
            }
        }
        let mut files = Vec::new();
        walk(dir.path(), dir.path(), &mut files);
        files.sort();
        files
    }

    fn file<'a>(files: &'a [(String, String)], name: &str) -> &'a str {
        &files.iter().find(|(n, _)| n == name).unwrap_or_else(|| panic!("no {name}")).1
    }

    #[test]
    fn no_placeholder_survives_rendering_for_any_framework() {
        // A placeholder added to one template and not to the substitution map ships as literal
        // `{{name}}` in someone's server.py — a syntax error on the first run, and one nothing
        // here was watching for.
        for framework in frameworks() {
            for (name, content) in rendered_with(framework, &every_extension()) {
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
            for required in [
                "pyproject.toml",
                "server.py",
                ".env.example",
                ".gitignore",
                "config.py",
                "extensions/__init__.py",
            ] {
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
    fn the_model_is_one_app_config_field_the_agent_actually_reads() {
        // The model's default is in config.py, bound to the variable `.env.example` names, and the
        // agent reads the field — a rename on one side would leave the documented setting doing
        // nothing.
        for framework in frameworks() {
            let (env, default) = model_setting(framework).expect("every framework has one");
            let files = rendered(framework);
            assert!(
                file(&files, ".env.example").contains(&format!("# {env}={default}")),
                "{framework}: .env.example does not name {env}"
            );
            assert!(
                file(&files, "config.py")
                    .contains(&format!("model: Annotated[str, rb2.Env(\"{env}\")] = \"{default}\"")),
                "{framework}: config.py does not bind the model to {env} with the documented default"
            );
            let reads = files
                .iter()
                .filter(|(n, _)| n.ends_with(".py") && n != "config.py")
                .any(|(_, c)| c.contains("config.model"));
            assert!(reads, "{framework}: the agent does not read config.model");
            assert!(
                files.iter().all(|(_, c)| !c.contains(&format!("os.environ.get(\"{env}\""))),
                "{framework}: a template still reads {env} around the app config"
            );
        }
    }

    #[test]
    fn the_server_serves_the_app_config_and_loads_the_extensions_package() {
        for framework in frameworks() {
            let server = file(&rendered(framework), "server.py").to_string();
            for wired in
                ["app.set_app_config(config)", "app.configure(rb2.load_extensions(extensions))"]
            {
                assert!(server.contains(wired), "{framework}/server.py does not call {wired}");
            }
        }
    }

    #[test]
    fn the_house_style_is_editable_only_where_a_turn_reads_it() {
        // Pydantic AI reads it through `@agent.instructions` and the OpenAI template builds its agent
        // per turn; the Claude adapter holds its prompt from boot, where a console edit would change
        // nothing until a restart.
        for framework in frameworks() {
            let config = file(&rendered(framework), "config.py").to_string();
            let editable = config.contains("house_style: Annotated[str, rb2.Editable()]");
            assert_eq!(editable, framework != "claude_agent", "{framework}");
        }
    }

    #[test]
    fn each_chosen_extension_is_a_dependency_and_a_file_of_its_own() {
        let files = rendered_with("pydantic_ai", &["search", "feedback"]);
        let pyproject: toml::Value =
            toml::from_str(file(&files, "pyproject.toml")).expect("valid TOML");
        let dependencies: Vec<&str> = pyproject["project"]["dependencies"]
            .as_array()
            .expect("a list")
            .iter()
            .map(|dependency| dependency.as_str().expect("a string"))
            .collect();
        assert_eq!(dependencies, ["rb2", "rb2-adapters-pydantic", "rb2-search", "rb2-feedback"]);
        assert!(file(&files, "extensions/search.py").contains("extension = search("));
        assert!(file(&files, "extensions/feedback.py").contains("extension = feedback("));
        assert!(!files.iter().any(|(n, _)| n == "extensions/shares.py"), "only what was chosen");
    }

    #[test]
    fn every_offered_extension_renders_a_file_binding_its_extension() {
        let ids: Vec<&str> = EXTENSIONS.iter().map(|(id, _, _)| *id).collect();
        let files = rendered_with("pydantic_ai", &ids);
        for (id, distribution, _) in EXTENSIONS {
            let module = distribution.replacen("rb2-", "rb2.", 1).replace('-', "_");
            let source = file(&files, &format!("extensions/{id}.py"));
            assert!(source.contains(&format!("from {module} import")), "{id} imports {module}");
            assert!(source.contains("\nextension = "), "{id} binds `extension`");
        }
    }

    #[test]
    fn an_unknown_extension_is_named_in_the_refusal() {
        let refusal = parse_extensions("feedback, nope").expect_err("refuse");
        assert!(refusal.to_string().contains("\"nope\""), "{refusal}");
        assert_eq!(parse_extensions(" search,search ,feedback,").unwrap(), ["search", "feedback"]);
    }

    #[test]
    fn a_template_imports_ragbits_only_through_its_public_api() {
        // The Claude template imported a model helper from `rb2.history.config` after it moved
        // to the demo module, so a scaffolded Claude project died on its first import. A
        // template names the public surface — `rb2`, `rb2.web`, `rb2.core.config` — and
        // configures the model itself; demo and storage internals are not its to reach into.
        for framework in frameworks() {
            for (name, content) in rendered_with(framework, &every_extension()) {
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
    fn a_project_without_recipes_has_no_trace_of_them() {
        for framework in frameworks() {
            for (name, content) in rendered(framework) {
                assert!(
                    !name.contains("recipe") && !content.to_lowercase().contains("recipe"),
                    "{framework}/{name} mentions recipes"
                );
            }
        }
    }

    #[test]
    fn every_selection_of_recipes_renders_whole() {
        for framework in frameworks() {
            for picked in recipes::tests::selections(framework) {
                let files = rendered_from(framework, &[], &picked);
                for (path, contents) in recipes::files(&picked).unwrap() {
                    assert_eq!(
                        file(&files, &path).as_bytes(),
                        contents,
                        "{path} is copied as it is"
                    );
                }
                for (name, content) in &files {
                    assert!(!content.contains("ragbits:recipes"), "{framework}/{name}");
                    assert!(!content.contains("ragbits:no-recipes"), "{framework}/{name}");
                }
                let server = file(&files, "server.py");
                let agent = files.iter().find(|(name, _)| name == "agent.py");
                let agent = agent.map_or(server, |(_, content)| content.as_str());
                assert!(server.contains("\nrecipes.setup(app)\n"), "{framework}");
                assert!(agent.contains("recipes.instructions()"), "{framework}");
                assert!(agent.contains("recipes.tools()"), "{framework}");
                toml::from_str::<toml::Value>(file(&files, "pyproject.toml")).expect("valid TOML");
            }
        }
    }

    #[test]
    fn a_recipes_manifest_is_merged_into_the_project() {
        let files = rendered_from("pydantic_ai", &["search"], &[recipes::tests::sample()]);
        let pyproject: toml::Value = toml::from_str(file(&files, "pyproject.toml")).unwrap();
        let dependencies: Vec<_> = pyproject["project"]["dependencies"]
            .as_array()
            .unwrap()
            .iter()
            .filter_map(|dependency| dependency.as_str())
            .collect();
        assert_eq!(
            dependencies,
            ["rb2", "rb2-adapters-pydantic", "rb2-search", "rb2-auth-google", "httpx>=0.27"]
        );
        assert!(files.iter().any(|(name, _)| name == "extensions/search.py"));
        assert!(!files.iter().any(|(name, _)| name == "extensions/auth_google.py"));

        let config = file(&files, "config.py");
        for part in [
            "    title: str = \"Say \\\"hi\\\"\"\n    \"\"\"The title",
            "    message: str = \"Zażółć {{name}}.\"\n    \"\"\"The text",
            "list[str] = [\n        \"a1\",\n        \"a2\",\n        \"a3\",\n    ]\n    \"\"\"The",
            "    \"\"\"The Anthropic API key.\"\"\"\n\n    slack_bot_token: Annotated[str | None, \
             rb2.Env(\"SLACK_BOT_TOKEN\"), rb2.Secret()] = None\n    \"\"\"The bot's token.\"\"\"\n\n\n\
             class Config(",
            "    slack_team_id: Annotated[str | None, rb2.Env(\"SLACK_TEAM_ID\")] = None\n    \
             \"\"\"The workspace.\"\"\"\n\n    welcome: Welcome\n",
        ] {
            assert!(config.contains(part), "{part}\nis not in\n{config}");
        }
        assert_eq!(config.matches("OPENAI_API_KEY").count(), 1, "bound by the template already");
        let example = file(&files, ".env.example");
        assert!(example.contains("# Required: The bot's token.\n# SLACK_BOT_TOKEN=\n"));
        assert_eq!(example.matches("OPENAI_API_KEY").count(), 1);
    }

    #[test]
    fn project_names_never_become_python_bindings() {
        for framework in ["pydantic_ai", "openai_agents"] {
            for name in ["3d-search", "class", "app", "agent", "build-agent", "trip-concierge"] {
                let dir = tempfile::tempdir().unwrap();
                render(name, framework, dir.path(), &checkout(), &[], &[]).unwrap();
                let server = fs::read_to_string(dir.path().join("server.py")).unwrap();
                let source =
                    if framework == "pydantic_ai" { "agent" } else { "factory=build_agent" };
                assert!(server.contains(&format!("app.add_agent({source}, name=\"{name}\"")));
                assert_eq!(crate::config::sniff_framework(dir.path()).as_deref(), Some(framework));
            }
        }
    }

    #[test]
    fn preflight_protects_every_generated_path_before_rendering() {
        let picked = recipes::all().unwrap();
        for (file, _) in rendered_from("pydantic_ai", &every_extension(), &picked) {
            let dir = tempfile::tempdir().unwrap();
            let path = dir.path().join(file);
            fs::create_dir_all(path.parent().unwrap()).unwrap();
            fs::write(&path, "original").unwrap();
            let ids = every_extension().iter().map(|id| id.to_string()).collect::<Vec<_>>();
            assert!(render("demo", "pydantic_ai", dir.path(), &checkout(), &ids, &picked).is_err());
            assert_eq!(fs::read(&path).unwrap(), b"original");
            assert_eq!(fs::read_dir(dir.path()).unwrap().count(), 1);
        }
        let dir = tempfile::tempdir().unwrap();
        fs::create_dir_all(dir.path().join(".agents/skills/ragbits-v2")).unwrap();
        assert!(preflight_tools(dir.path(), &crate::skills::Tool::all()).is_err());
    }

    #[test]
    fn distribution_names_do_not_shadow_dependencies() {
        for name in ["rb2", "pydantic", "fastapi", "openai", "a--b"] {
            let dir = tempfile::tempdir().unwrap();
            render(name, "pydantic_ai", dir.path(), &checkout(), &[], &[]).unwrap();
            let text = fs::read_to_string(dir.path().join("pyproject.toml")).unwrap();
            let parsed: toml::Value = toml::from_str(&text).unwrap();
            assert_eq!(
                parsed["project"]["name"].as_str().unwrap(),
                format!("ragbits-project-{name}")
            );
            assert_eq!(crate::config::infer_name(dir.path()).unwrap(), name);
        }
    }

    #[test]
    fn scaffolding_refuses_to_render_over_an_existing_project() {
        let dir = tempfile::tempdir().expect("tempdir");
        fs::write(dir.path().join("server.py"), "# mine\n").expect("write");

        let refusal = render("my-agent", "pydantic_ai", dir.path(), &checkout(), &[], &[])
            .expect_err("must refuse");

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
        render("my-agent", "pydantic_ai", dir.path(), &site, &[], &[]).expect("render");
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
        let refusal =
            render("my-agent", "langchain", dir.path(), &checkout(), &[], &[]).expect_err("refuse");
        assert!(refusal.to_string().contains("langchain"), "{refusal}");
    }
}
