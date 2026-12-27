//! The first-run / `ragbits init` wizard: create a new agent (scaffold + skills + configure +
//! coding-agent hand-off). Terminal-based on purpose — the end state
//! is handing the user to an interactive coding-agent session, which is a terminal program.

use std::path::PathBuf;

use anyhow::{bail, Context, Result};
use inquire::{Confirm, MultiSelect, Select, Text};

use crate::config::{self, ProjectRecord};
use crate::dist::Packages;
use crate::skills::Tool;
use crate::{brand, coding_agent, recipe_source, recipes, scaffold};

pub async fn run() -> Result<()> {
    println!("Welcome to {} — let's get an agent running.\n", brand::BRAND_DISPLAY);
    create_new().await
}

pub async fn create_new() -> Result<()> {
    let name = Text::new("Agent name:")
        .with_help_message("lowercase letters, digits, dashes — the stable project identity")
        .prompt()?;
    config::validate_name(&name)?;
    let mut cfg = config::Config::default();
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

    let (picked, source) = pick_recipes(framework).await?;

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

    // Each extension chosen is a dependency and a file in extensions/ holding its configuration;
    // the rest are a `uv add` and a file away later.
    let offered: Vec<String> = scaffold::EXTENSIONS
        .iter()
        .map(|(id, _, description)| format!("{id} — {description}"))
        .collect();
    let extensions: Vec<String> = MultiSelect::new("Extensions to configure:", offered)
        .with_help_message("space to pick, enter to confirm — each one is a file in extensions/")
        .prompt()?
        .iter()
        .filter_map(|choice| choice.split_whitespace().next().map(str::to_string))
        .collect();

    let packages = Packages::locate()?;
    let tools: Vec<_> = Tool::all()
        .into_iter()
        .filter(|&candidate| Some(candidate) == tool || coding_agent::available(candidate))
        .collect();
    scaffold::preflight_tools(&dir, &tools)?;
    scaffold::render(&name, framework, &dir, &packages, &extensions, &picked)?;
    scaffold::ensure_env(&dir)?;
    println!("scaffolded {} (packages from {})", dir.display(), packages.describe());
    scaffold::ensure_chat_dist(&packages)?;

    for install_tool in tools {
        for file in crate::skills::install(&dir, framework, install_tool)? {
            println!("installed {file}");
        }
    }

    println!("running uv sync (first run downloads the world — hang tight) ...");
    let status = scaffold::uv_sync(&dir, &packages)?;
    if !status.success() {
        bail!(
            "uv sync failed in {} — fix and run `{} up` from the project directory",
            dir.display(),
            brand::BRAND
        );
    }

    let port = config::FIRST_PROJECT_PORT;
    cfg.set_project(
        name.clone(),
        ProjectRecord {
            config: serde_json::Value::Null,
            path: dir.canonicalize()?,
            framework: framework.to_string(),
            command: vec!["uv".into(), "run".into(), "server.py".into()],
            port,
            socket: None,
            autostart: true,
            env_file: Some(".env".into()),
            env: Default::default(),
            revisions: Vec::new(),
            withhold_conversations: false,
        },
    );
    let home = dir.join(".ragbits");
    config::create_private_dir(&home)?;
    let config_path = home.join("config.toml");
    std::fs::write(&config_path, toml::to_string_pretty(&cfg)?)?;
    config::restrict_to_owner(&config_path)?;
    println!("configured {name:?} on port {port}");
    println!("its values are in config.py, its extensions one file each in extensions/");
    report_recipes(&picked, &source);
    println!("next: add your model key to .env (created from .env.example)");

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
        "\nfrom the project directory, run {} up   (chat at http://127.0.0.1:{}/)",
        brand::BRAND,
        cfg.server.port
    );
    Ok(())
}

/// Ask which recipes to start from, and fetch them. Returns them and where they came from.
async fn pick_recipes(framework: &str) -> Result<(Vec<recipes::Recipe>, String)> {
    let catalog = match recipe_source::Catalog::open().await {
        Ok(catalog) => catalog,
        Err(error) => {
            println!("no recipes to pick from: {error}");
            return Ok(Default::default());
        }
    };
    let offered = catalog.offered(framework);
    if offered.is_empty() {
        return Ok(Default::default());
    }
    let lines = offered.iter().map(|(_, title, goal)| format!("{title} — {goal}")).collect();
    let ids: Vec<&str> = MultiSelect::new("Recipes to start from:", lines)
        .with_help_message(
            "space to pick, enter to confirm — each one is a file in recipes/, none is fine",
        )
        .raw_prompt()?
        .iter()
        .map(|choice| offered[choice.index].0)
        .collect();
    Ok((catalog.choose(&ids.join(","), framework).await?, catalog.describe()))
}

/// Say which recipes the project has, where they came from and which variables they still need.
fn report_recipes(picked: &[recipes::Recipe], source: &str) {
    if picked.is_empty() {
        return;
    }
    let titles: Vec<&str> = picked.iter().map(|recipe| recipe.title.as_str()).collect();
    println!("recipes from {source}, one file each in recipes/: {}", titles.join(", "));
    for variable in recipes::required(picked) {
        println!("set {} in .env: {}", variable.name, variable.description);
    }
}

/// Non-interactive scaffold+configure (`ragbits init --name x --framework pydantic_ai`): the same
/// deterministic path the wizard takes, minus the prompts and the coding-agent hand-off.
pub async fn create_scripted(
    name: &str,
    framework: &str,
    dir: Option<PathBuf>,
    extensions: &[String],
    recipe_list: Option<&str>,
) -> Result<()> {
    config::validate_name(name)?;
    if !scaffold::FRAMEWORKS.iter().any(|(id, _, _)| *id == framework) {
        bail!("unknown framework {framework:?}");
    }
    let recipe_list = recipe_list.unwrap_or("");
    let (mut picked, mut source) = (Vec::new(), String::new());
    // Without the flag nothing is asked of the site.
    if recipe_source::split(recipe_list).next().is_some() {
        let catalog = recipe_source::Catalog::open()
            .await
            .context("--recipes needs the recipe list; init works without the flag")?;
        picked = catalog.choose(recipe_list, framework).await?;
        source = catalog.describe();
    }
    let mut cfg = config::Config::default();
    let dir = match dir {
        Some(dir) => dir,
        None => std::env::current_dir()?.join(name),
    };
    let packages = Packages::locate()?;
    scaffold::preflight_tools(&dir, &Tool::all())?;
    scaffold::render(name, framework, &dir, &packages, extensions, &picked)?;
    scaffold::ensure_env(&dir)?;
    scaffold::ensure_chat_dist(&packages)?;
    for tool in Tool::all() {
        crate::skills::install(&dir, framework, tool)?;
    }
    let status = scaffold::uv_sync(&dir, &packages)?;
    if !status.success() {
        bail!("uv sync failed in {}", dir.display());
    }
    let port = config::FIRST_PROJECT_PORT;
    cfg.set_project(
        name.to_string(),
        ProjectRecord {
            config: serde_json::Value::Null,
            path: dir.canonicalize()?,
            framework: framework.to_string(),
            command: vec!["uv".into(), "run".into(), "server.py".into()],
            port,
            socket: None,
            autostart: true,
            env_file: Some(".env".into()),
            env: Default::default(),
            revisions: Vec::new(),
            withhold_conversations: false,
        },
    );
    let home = dir.join(".ragbits");
    config::create_private_dir(&home)?;
    let config_path = home.join("config.toml");
    std::fs::write(&config_path, toml::to_string_pretty(&cfg)?)?;
    config::restrict_to_owner(&config_path)?;
    println!("scaffolded {} and configured {name:?} on port {port}", dir.display());
    report_recipes(&picked, &source);
    Ok(())
}
