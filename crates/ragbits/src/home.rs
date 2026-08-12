//! Bare `ragbits`: a context-aware home menu. Where you run it decides what it offers — inside a
//! registered agent's dir it's develop/test/deploy/logs for that agent; inside a supported
//! framework project that ragbits doesn't know yet it offers to adopt it; anywhere else it offers
//! to create or register an agent. Launcher-wide actions (status, an agent's logs, up/down) ride
//! along whenever the registry or a running server makes them meaningful. Every entry dispatches
//! to the same code path as the explicit subcommand, so the menu is a front door, not a fork.

use std::path::PathBuf;

use anyhow::{bail, Result};
use inquire::{Confirm, Select};

use crate::{brand, cli, config, daemon, scaffold, server, wizard};

enum Action {
    Dev(String),
    Test(String),
    Redeploy(String),
    FollowLogs(String),
    PickLogs,
    RefreshSkills(PathBuf),
    RegisterHere(PathBuf),
    CreateNew,
    RegisterExisting,
    Status,
    UpForeground,
    UpBackground,
    Down,
}

struct Choice {
    label: String,
    action: Action,
}

impl Choice {
    fn new(label: impl Into<String>, action: Action) -> Self {
        Self { label: label.into(), action }
    }
}

impl std::fmt::Display for Choice {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.label)
    }
}

pub async fn run() -> Result<()> {
    let cfg = config::load()?;
    let cwd = std::env::current_dir()?;
    let cwd = cwd.canonicalize().unwrap_or(cwd);
    let client = crate::proxy::http_client();
    let server_running =
        crate::supervisor::probe_health(&client, &crate::upstream::Upstream::Tcp(cfg.server.port))
            .await;

    // Registered agent paths are canonicalized on registration, so a plain prefix check places
    // the cwd anywhere inside an agent's project.
    let here = cfg
        .agents
        .iter()
        .find(|(_, record)| cwd.starts_with(&record.path))
        .map(|(name, record)| (name.clone(), record.path.clone()));

    let mut choices: Vec<Choice> = Vec::new();
    if let Some((name, path)) = &here {
        println!(
            "{} — you're in {name}'s project{}.\n",
            brand::BRAND_DISPLAY,
            if server_running { " (launcher running)" } else { "" }
        );
        choices.push(Choice::new(
            format!("Develop {name} with your coding agent"),
            Action::Dev(name.clone()),
        ));
        choices
            .push(Choice::new(format!("Test {name} in the chat UI"), Action::Test(name.clone())));
        choices.push(Choice::new(
            format!("Deploy the current code (restart {name})"),
            Action::Redeploy(name.clone()),
        ));
        choices
            .push(Choice::new(format!("Follow {name}'s logs"), Action::FollowLogs(name.clone())));
        choices.push(Choice::new(
            "Refresh coding-agent skills in this project",
            Action::RefreshSkills(path.clone()),
        ));
    } else if let Some(framework) = config::sniff_framework(&cwd) {
        println!(
            "{} — this looks like a {} project {} doesn't know yet.\n",
            brand::BRAND_DISPLAY,
            scaffold::framework_display(&framework),
            brand::BRAND,
        );
        choices.push(Choice::new(
            "Set it up: register this directory as an agent",
            Action::RegisterHere(cwd.clone()),
        ));
        choices.push(Choice::new(
            "Install coding-agent guidance (CLAUDE.md / AGENTS.md / skills) here",
            Action::RefreshSkills(cwd.clone()),
        ));
        choices.push(Choice::new("Create a new agent instead", Action::CreateNew));
    } else {
        println!("Welcome to {} — let's get an agent running.\n", brand::BRAND_DISPLAY);
        choices.push(Choice::new("Create a new agent", Action::CreateNew));
        choices.push(Choice::new("Register an existing agent", Action::RegisterExisting));
    }

    if !cfg.agents.is_empty() {
        choices.push(Choice::new("Status of all registered agents", Action::Status));
        if here.is_none() {
            choices.push(Choice::new("Follow an agent's logs", Action::PickLogs));
        }
        if server_running {
            choices.push(Choice::new("Stop the launcher daemon", Action::Down));
        } else {
            choices.push(Choice::new("Start the launcher in the background", Action::UpBackground));
            choices.push(Choice::new("Run the launcher in the foreground", Action::UpForeground));
        }
    }

    // Esc / ctrl-c on the menu is "never mind", not a failure.
    let choice = match Select::new("What would you like to do?", choices).prompt() {
        Ok(choice) => choice,
        Err(
            inquire::InquireError::OperationCanceled | inquire::InquireError::OperationInterrupted,
        ) => return Ok(()),
        Err(err) => return Err(err.into()),
    };
    dispatch(choice.action, server_running).await
}

async fn dispatch(action: Action, server_running: bool) -> Result<()> {
    match action {
        Action::Dev(name) => cli::dev(&name, None),
        Action::Test(name) => test(&name, server_running).await,
        Action::Redeploy(name) => {
            if !server_running {
                bail!("the launcher isn't running — `{} up -d` first", brand::BRAND);
            }
            cli::server_action(&name, "stop").await?;
            cli::server_action(&name, "start").await?;
            print_chat_url(&name)
        }
        Action::FollowLogs(name) => cli::logs(&name, true, 200).await,
        Action::PickLogs => {
            let cfg = config::load()?;
            let name =
                Select::new("Which agent?", cfg.agents.keys().cloned().collect()).prompt()?;
            cli::logs(&name, true, 200).await
        }
        Action::RefreshSkills(path) => cli::skills_install(Some(path), None),
        Action::RegisterHere(path) => wizard::register_at(path),
        Action::CreateNew => wizard::create_new(),
        Action::RegisterExisting => wizard::register_existing(),
        Action::Status => cli::list().await,
        Action::UpForeground => server::up(config::load()?).await,
        Action::UpBackground => daemon::up_detached(config::load()?).await,
        Action::Down => daemon::down().await,
    }
}

/// Make the agent reachable and print where to chat with it: start it through a running
/// launcher, or offer to bring the launcher up first (autostart then covers the agent).
async fn test(name: &str, server_running: bool) -> Result<()> {
    if server_running {
        cli::server_action(name, "start").await?;
    } else {
        if !Confirm::new("The launcher isn't running — start it in the background?")
            .with_default(true)
            .prompt()?
        {
            return Ok(());
        }
        daemon::up_detached(config::load()?).await?;
        cli::server_action(name, "start").await?;
    }
    print_chat_url(name)
}

fn print_chat_url(name: &str) -> Result<()> {
    let cfg = config::load()?;
    let Some(record) = cfg.agents.get(name) else {
        bail!("no agent named {name:?}");
    };
    println!(
        "chat at {}",
        config::chat_url_at(name, record, cfg.server.port, cfg.server.public_url.as_deref())
    );
    Ok(())
}
