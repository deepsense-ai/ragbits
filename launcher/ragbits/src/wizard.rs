//! The first-run / `ragbits new` wizard: create a new agent (scaffold + skills + register +
//! coding-agent hand-off) or register an existing one. Terminal-based on purpose — the end state
//! is handing the user to an interactive coding-agent session, which is a terminal program.

use std::path::PathBuf;

use anyhow::{bail, Context, Result};
use inquire::{Confirm, Select, Text};

use crate::config::{self, ProjectRecord};
use crate::skills::Tool;
use crate::{brand, coding_agent, scaffold};

pub async fn run() -> Result<()> {
    println!("Welcome to {} — let's get an agent running.\n", brand::BRAND_DISPLAY);
    let choice = Select::new(
        "What would you like to do?",
        vec!["Create a new agent", "Register an existing agent"],
    )
    .prompt()?;
    match choice {
        "Create a new agent" => create_new().await,
        _ => register_existing().await,
    }
}

pub async fn create_new() -> Result<()> {
    let name = Text::new("Agent name:")
        .with_help_message("lowercase letters, digits, dashes — it becomes the URL segment")
        .prompt()?;
    config::validate_name(&name)?;
    let mut cfg = config::load()?;
    // Registered projects, not just declarations: `up` withdraws a consumed declaration from the
    // file, so checking `cfg.projects` alone would miss everything a running launcher (or the
    // registry it left behind) knows, hand its name or port out again, and the next boot would
    // refuse the clash with nothing but a warning in its log.
    let known = crate::cli::known(&cfg).await?.projects;
    config::validate_project_names(known.keys().chain(std::iter::once(&name)))?;
    if known.contains_key(&name) {
        bail!("agent {name:?} is already registered");
    }

    let default_dir = std::env::current_dir()?.join(&name);
    let dir_raw = Text::new("Project directory:")
        .with_default(&default_dir.display().to_string())
        .prompt()?;
    let dir = PathBuf::from(dir_raw);

    let framework_display = Select::new(
        "Framework:",
        scaffold::FRAMEWORKS.iter().map(|(_, display, _)| *display).collect(),
    )
    .prompt()?;
    let (framework, _, _) = scaffold::FRAMEWORKS
        .iter()
        .find(|(_, display, _)| *display == framework_display)
        .expect("selected from the same list");

    let mut tool_options: Vec<String> = Tool::all()
        .into_iter()
        .map(|tool| {
            let missing = if coding_agent::available(tool) { "" } else { "  (not found on PATH)" };
            format!("{}{missing}", tool.binary())
        })
        .collect();
    tool_options.push("none — just scaffold".into());
    let tool_choice = Select::new("Develop it with which coding agent?", tool_options).prompt()?;
    let tool = Tool::parse(tool_choice.split_whitespace().next().unwrap_or(""));

    let repo = scaffold::find_ragbits_repo()?;
    scaffold::render(&name, framework, &dir, &repo)?;
    println!("scaffolded {}", dir.display());
    scaffold::ensure_chat_dist(&repo)?;

    for install_tool in Tool::all() {
        // Install guidance for every tool the user has (cheap, and a later `ragbits dev` with a
        // different tool just works); always include the chosen one.
        if Some(install_tool) == tool || coding_agent::available(install_tool) {
            for file in crate::skills::install(&dir, framework, install_tool)? {
                println!("installed {file}");
            }
        }
    }

    println!("running uv sync (first run downloads the world — hang tight) ...");
    let status = std::process::Command::new("uv")
        .arg("sync")
        .current_dir(&dir)
        .status()
        .context("running uv sync — is uv installed?")?;
    if !status.success() {
        bail!("uv sync failed in {} — fix and re-run `{} add`", dir.display(), brand::BRAND);
    }

    let port = {
        let mut view = cfg.clone();
        view.projects = known;
        config::allocate_port(&view)?
    };
    cfg.projects.insert(
        name.clone(),
        ProjectRecord {
            config: serde_json::Value::Null,
            path: dir.canonicalize()?,
            framework: framework.to_string(),
            command: vec!["uv".into(), "run".into(), "server.py".into()],
            port,
            socket: Some(config::agent_socket_path(&name)?),
            autostart: true,
            env_file: Some(".env".into()),
            env: Default::default(),
            domain: None,
            revisions: Vec::new(),
        },
    );
    config::save(&cfg)?;
    println!("registered {name:?} on port {port}");
    println!("next: copy .env.example to .env and add your model key");

    if let Some(tool) = tool {
        if coding_agent::available(tool)
            && Confirm::new(&format!("Open {} now to develop the agent?", tool.binary()))
                .with_default(true)
                .prompt()?
        {
            coding_agent::launch_interactive(
                tool,
                &dir,
                &coding_agent::kickoff_prompt(scaffold::framework_display(framework)),
            )?;
        }
    }
    println!(
        "\nserve it: {} up   (chat at http://127.0.0.1:{}/{name}/)",
        brand::BRAND,
        cfg.server.port
    );
    Ok(())
}

pub async fn register_existing() -> Result<()> {
    let dir_raw = Text::new("Agent project directory:").prompt()?;
    let dir = PathBuf::from(&dir_raw)
        .canonicalize()
        .with_context(|| format!("{dir_raw} does not exist"))?;
    register_at(dir).await
}

/// Register a known directory (the home menu's "set up this project" path — no dir prompt).
pub async fn register_at(dir: PathBuf) -> Result<()> {
    // The underscore swap exists to make a directory name URL- and DNS-safe, but for a directory
    // whose name begins or ends with `_` it produces the one hyphen placement `validate_name`
    // refuses — so trim, because a suggested default must always be accepted as offered.
    let default_name = dir
        .file_name()
        .map(|name| {
            name.to_string_lossy().to_lowercase().replace('_', "-").trim_matches('-').to_string()
        })
        .unwrap_or_default();
    let name = Text::new("Register as:").with_default(&default_name).prompt()?;

    let framework = match config::sniff_framework(&dir) {
        Some(framework) => framework,
        None => {
            let display = Select::new(
                "Framework (couldn't sniff it):",
                scaffold::FRAMEWORKS.iter().map(|(_, d, _)| *d).collect(),
            )
            .prompt()?;
            scaffold::FRAMEWORKS
                .iter()
                .find(|(_, d, _)| *d == display)
                .map(|(id, _, _)| id.to_string())
                .expect("selected from the same list")
        }
    };
    let command = Text::new("Start command:").with_default("uv run server.py").prompt()?;

    // The prompts above are the local provider's fields by hand, not rendered from its registration
    // schema: this flow also picks a framework from `scaffold::FRAMEWORKS` and hands off to a coding
    // agent, neither of which a schema can express. It is a local-development path, and it says so.
    crate::cli::add(crate::cli::AddArgs {
        name,
        spec: None,
        set: vec![
            format!("path={}", dir.display()),
            format!("framework={framework}"),
            format!("command={}", serde_json::to_string(&command_words(&command))?),
        ],
        autostart: true,
        domain: None,
        env: Vec::new(),
    })
    .await
}

/// The start command as the spec wants it — a list of words, not one string.
fn command_words(raw: &str) -> Vec<String> {
    raw.split_whitespace().map(str::to_string).collect()
}

/// Non-interactive scaffold+register (`ragbits new --name x --framework pydantic_ai`): the same
/// deterministic path the wizard takes, minus the prompts and the coding-agent hand-off.
pub async fn create_scripted(name: &str, framework: &str, dir: Option<PathBuf>) -> Result<()> {
    config::validate_name(name)?;
    if !scaffold::FRAMEWORKS.iter().any(|(id, _, _)| *id == framework) {
        bail!("unknown framework {framework:?}");
    }
    let mut cfg = config::load()?;
    // Same rule as `create_new`: duplicates and ports are judged against everything known — the
    // registry and unconsumed declarations — not the declarations file alone.
    let known = crate::cli::known(&cfg).await?.projects;
    config::validate_project_names(known.keys().chain(std::iter::once(&name.to_string())))?;
    if known.contains_key(name) {
        bail!("agent {name:?} is already registered");
    }
    let dir = match dir {
        Some(dir) => dir,
        None => std::env::current_dir()?.join(name),
    };
    let repo = scaffold::find_ragbits_repo()?;
    scaffold::render(name, framework, &dir, &repo)?;
    scaffold::ensure_chat_dist(&repo)?;
    for tool in Tool::all() {
        crate::skills::install(&dir, framework, tool)?;
    }
    let status = std::process::Command::new("uv")
        .arg("sync")
        .current_dir(&dir)
        .status()
        .context("running uv sync — is uv installed?")?;
    if !status.success() {
        bail!("uv sync failed in {}", dir.display());
    }
    let port = {
        let mut view = cfg.clone();
        view.projects = known;
        config::allocate_port(&view)?
    };
    cfg.projects.insert(
        name.to_string(),
        ProjectRecord {
            config: serde_json::Value::Null,
            path: dir.canonicalize()?,
            framework: framework.to_string(),
            command: vec!["uv".into(), "run".into(), "server.py".into()],
            port,
            socket: Some(config::agent_socket_path(&name)?),
            autostart: true,
            env_file: Some(".env".into()),
            env: Default::default(),
            domain: None,
            revisions: Vec::new(),
        },
    );
    config::save(&cfg)?;
    println!("scaffolded {} and registered {name:?} on port {port}", dir.display());
    Ok(())
}
