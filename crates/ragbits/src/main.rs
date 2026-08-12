//! ragbits — the launcher. Registers agents, supervises their servers, reverse-proxies to them,
//! and (next milestone) scaffolds new agents with a coding agent of your choice.

mod admin;
mod admin_auth;
mod admin_ui;
mod analytics;
mod brand;
mod cli;
mod coding_agent;
mod config;
mod daemon;
mod home;
mod proxy;
mod routing;
mod scaffold;
mod server;
mod skills;
mod supervisor;
mod upstream;
mod wizard;

use anyhow::{bail, Context, Result};
use clap::Parser;

use crate::cli::{Cli, Command};

#[tokio::main]
async fn main() -> Result<()> {
    tracing_subscriber::fmt()
        .with_env_filter(
            tracing_subscriber::EnvFilter::try_from_default_env()
                .unwrap_or_else(|_| "info,hyper=warn".into()),
        )
        .init();

    let cli = Cli::parse();
    match cli.command {
        // Bare `ragbits` is the context-aware home menu: what it offers depends on where you are
        // (a registered agent's dir, an unadopted framework project, or a fresh dir) and whether
        // the launcher is running. Serving stays behind an explicit `up`.
        None => home::run().await,
        // Explicit `up` serves even with nothing registered — the home page carries the
        // "create your first agent" instructions.
        Some(Command::Up { daemon: false }) => server::up(config::load()?).await,
        Some(Command::Up { daemon: true }) => daemon::up_detached(config::load()?).await,
        Some(Command::Down) => daemon::down().await,
        Some(Command::Submit(args)) => cli::submit(args).await,
        Some(Command::New { name: Some(name), framework: Some(framework), dir }) => {
            wizard::create_scripted(&name, &framework, dir)
        }
        Some(Command::New { name: None, framework: None, dir: None }) => wizard::run(),
        Some(Command::New { .. }) => {
            bail!("non-interactive `new` needs both --name and --framework")
        }
        Some(Command::Dev { name, tool }) => cli::dev(&name, tool.as_deref()),
        Some(Command::Skills { path, tool }) => cli::skills_install(path, tool.as_deref()),
        Some(Command::Add(args)) => cli::add(args),
        Some(Command::List) => cli::list().await,
        Some(Command::Remove { name }) => cli::remove(&name),
        Some(Command::Start { name }) => cli::server_action(&name, "start").await,
        Some(Command::Stop { name }) => cli::server_action(&name, "stop").await,
        Some(Command::Logs { name, follow, tail }) => cli::logs(&name, follow, tail).await,
    }
    .context("command failed")
}
