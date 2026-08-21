//! Bare `ragbits`: a context-aware home menu. Where you run it decides what it offers — inside a
//! registered agent's dir it's develop/test/deploy/logs for that agent; inside a supported
//! framework project that ragbits doesn't know yet it offers to adopt it; anywhere else it offers
//! to create or register an agent. Launcher-wide actions (status, an agent's logs, up/down) ride
//! along whenever the registry or a running server makes them meaningful. Every entry dispatches
//! to the same code path as the explicit subcommand, so the menu is a front door, not a fork.

use std::path::PathBuf;

use anyhow::{bail, Result};
use inquire::{Confirm, Select};

use crate::provider::Timeouts;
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
    RemoteStatus(String),
    RemoteLogs(String),
    RemoteLogin(String),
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
    let server_running = crate::upstream::probe_health(
        &client,
        &crate::upstream::Upstream::Tcp(cfg.server.port),
        Timeouts::LOOPBACK.health,
    )
    .await;

    // Every configured remote is probed now, in parallel with the work below, so the menu never
    // waits on the slowest of them longer than the probe timeout (@nb/adr/0034).
    let mut probes = tokio::task::JoinSet::new();
    for (name, entry) in &cfg.remotes {
        let remote = crate::remote::resolve(&cfg, Some(Some(name)))
            .map(|r| r.expect("a named remote resolves to Some"));
        let (name, url) = (name.clone(), entry.url.clone());
        probes.spawn(async move {
            let outcome = match remote {
                Ok(remote) => crate::remote::RemoteClient::probe(remote).await,
                Err(err) => Err(format!("{err:#}")),
            };
            (name, url, outcome)
        });
    }

    // Asked of the launcher when one is running, because it holds the registry (@nb/adr/0025);
    // read from the registry itself when none is.
    let projects = cli::known(&cfg).await?.projects;

    // Registered agent paths are canonicalized on registration, so a plain prefix check places
    // the cwd anywhere inside an agent's project.
    let here = projects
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

    if !projects.is_empty() {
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

    // One section per remote: a live one offers the same status/logs entries as the local launcher;
    // a dead or logged-out one is a single dimmed line naming the fix, plus a login entry when
    // that is the fix.
    let mut remotes: Vec<(String, String, Result<String, String>)> = Vec::new();
    while let Some(joined) = probes.join_next().await {
        if let Ok(probe) = joined {
            remotes.push(probe);
        }
    }
    remotes.sort_by(|a, b| a.0.cmp(&b.0));
    for (name, url, outcome) in remotes {
        match outcome {
            Ok(subject) => {
                println!("Remote {name} ({url}) — logged in as {subject}");
                choices.push(Choice::new(
                    format!("Status of {name}'s projects"),
                    Action::RemoteStatus(name.clone()),
                ));
                choices.push(Choice::new(
                    format!("Follow a project's logs on {name}"),
                    Action::RemoteLogs(name),
                ));
            }
            Err(reason) => {
                println!("\x1b[2mRemote {name} ({url}) — {reason}\x1b[0m");
                if reason.contains("login") {
                    choices
                        .push(Choice::new(format!("Log in to {name}"), Action::RemoteLogin(name)));
                }
            }
        }
    }
    if !cfg.remotes.is_empty() {
        println!();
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
    let local = cli::RemoteArg::default();
    match action {
        Action::Dev(name) => cli::dev(&name, None).await,
        Action::Test(name) => test(&name, server_running).await,
        Action::Redeploy(name) => {
            if !server_running {
                bail!("the launcher isn't running — `{} up -d` first", brand::BRAND);
            }
            cli::server_action(&name, "stop", &local).await?;
            cli::server_action(&name, "start", &local).await?;
            print_chat_url(&name).await
        }
        Action::FollowLogs(name) => cli::logs(&name, true, 200, &local).await,
        Action::PickLogs => {
            let cfg = config::load()?;
            let names = cli::known(&cfg).await?.projects.keys().cloned().collect();
            let name = Select::new("Which agent?", names).prompt()?;
            cli::logs(&name, true, 200, &local).await
        }
        Action::RefreshSkills(path) => cli::skills_install(Some(path), None),
        Action::RegisterHere(path) => wizard::register_at(path).await,
        Action::CreateNew => wizard::create_new().await,
        Action::RegisterExisting => wizard::register_existing().await,
        Action::Status => cli::list(&local).await,
        Action::RemoteStatus(name) => cli::list(&cli::RemoteArg { remote: Some(name) }).await,
        Action::RemoteLogs(name) => {
            let cfg = config::load()?;
            let remote = crate::remote::resolve_required(&cfg, Some(&name))?;
            let client = crate::remote::RemoteClient::open(remote)?;
            let answer = client.get("/ragbits/api/agents").await?;
            if !answer.status.is_success() {
                bail!("{name}: {}: {}", answer.status, answer.text());
            }
            let names: Vec<String> = answer.json()?["agents"]
                .as_array()
                .map(|agents| {
                    agents.iter().filter_map(|a| a["name"].as_str().map(str::to_owned)).collect()
                })
                .unwrap_or_default();
            if names.is_empty() {
                bail!("no projects registered on {name}");
            }
            let project = Select::new("Which project?", names).prompt()?;
            cli::logs(&project, true, 200, &cli::RemoteArg { remote: Some(name) }).await
        }
        Action::RemoteLogin(name) => cli::login(Some(&name)).await,
        Action::UpForeground => server::up(config::load()?).await,
        Action::UpBackground => daemon::up_detached(config::load()?).await,
        Action::Down => daemon::down().await,
    }
}

/// Make the agent reachable and print where to chat with it: start it through a running
/// launcher, or offer to bring the launcher up first (autostart then covers the agent).
async fn test(name: &str, server_running: bool) -> Result<()> {
    if server_running {
        cli::server_action(name, "start", &cli::RemoteArg::default()).await?;
    } else {
        if !Confirm::new("The launcher isn't running — start it in the background?")
            .with_default(true)
            .prompt()?
        {
            return Ok(());
        }
        daemon::up_detached(config::load()?).await?;
        cli::server_action(name, "start", &cli::RemoteArg::default()).await?;
    }
    print_chat_url(name).await
}

async fn print_chat_url(name: &str) -> Result<()> {
    let cfg = config::load()?;
    let known = cli::known(&cfg).await?;
    let Some(record) = known.projects.get(name) else {
        bail!("no agent named {name:?}");
    };
    println!(
        "chat at {}",
        config::chat_url_at(name, record, cfg.server.port, cfg.server.public_url.as_deref())
    );
    Ok(())
}
