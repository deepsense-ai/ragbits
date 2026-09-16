//! ragbits — the launcher. Registers agents, supervises their servers, reverse-proxies to them,
//! and (next milestone) scaffolds new agents with a coding agent of your choice.

mod admin;
mod admin_accounts;
mod admin_annotations;
mod admin_auth;
mod admin_permissions;
mod admin_roles;
mod admin_ui;
mod agent_image;
mod analytics_layout;
mod brand;
mod cli;
mod coding_agent;
mod config;
mod console_id_token;
mod console_oidc;
mod console_source;
mod conversation;
mod daemon;
mod deployment;
mod home;
mod host_reads;
mod identity;
mod metrics;
mod project_config;
mod provider;
mod proxy;
mod registry;
mod remote;
mod reports;
mod revocation;
mod routing;
mod scaffold;
mod scheduler;
mod server;
mod skills;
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
    // Pin the deployment before commands or spawned processes change working directories.
    std::env::set_var(brand::ENV_HOME, config::home_dir()?);
    // Rust ignores SIGPIPE, so a printing command panics on the first write past a closed pipe
    // instead of ending quietly: `ragbits list | head` exits 101, and any `| grep -q` under
    // `set -o pipefail` reports a match as a failed command. The default handler fixes both.
    //
    // `up` is deliberately left with Rust's behaviour. It is a supervisor, its log writer already
    // tolerates a closed stdout, and dying on SIGPIPE would kill it mid-supervision — every project
    // it started runs in its own process group and would survive as an orphan still holding a port.
    // Bare `ragbits` gets the same exemption: its home menu can run the foreground launcher
    // in-process (`Action::UpForeground`), and the menu itself is interactive — nobody pipes it.
    if !matches!(cli.command, Some(Command::Up { .. }) | None) {
        unsafe { libc::signal(libc::SIGPIPE, libc::SIG_DFL) };
    }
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
        Some(Command::Schema) => cli::schema().await,
        Some(Command::Submit(args)) => cli::submit(args).await,
        Some(Command::New { name: Some(name), framework: Some(framework), dir }) => {
            wizard::create_scripted(&name, &framework, dir).await
        }
        Some(Command::New { name: None, framework: None, dir: None }) => wizard::run().await,
        Some(Command::New { .. }) => {
            bail!("non-interactive `new` needs both --name and --framework")
        }
        Some(Command::Dev { name, tool }) => cli::dev(&name, tool.as_deref()).await,
        Some(Command::Skills { path, tool }) => cli::skills_install(path, tool.as_deref()),
        Some(Command::Add(args)) => cli::add(args).await,
        Some(Command::List { remote }) => cli::list(&remote).await,
        Some(Command::Remove { name, remote }) => cli::remove(&name, &remote).await,
        Some(Command::Start { name, remote }) => cli::server_action(&name, "start", &remote).await,
        Some(Command::Stop { name, remote }) => cli::server_action(&name, "stop", &remote).await,
        Some(Command::Logs { name, follow, tail, remote }) => {
            cli::logs(&name, follow, tail, &remote).await
        }
        Some(Command::Login { local, subject, .. }) if local => cli::login_local(subject).await,
        Some(Command::Login { remote, .. }) => cli::login(remote.as_deref()).await,
        Some(Command::Logout { local, .. }) if local => cli::logout_local().await,
        Some(Command::Logout { remote, .. }) => cli::logout(remote.as_deref()).await,
        Some(Command::Revoke { subject, undo, list }) => {
            cli::revoke(subject.as_deref(), undo, list).await
        }
    }
    .context("command failed")
}
