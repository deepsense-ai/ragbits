//! The launcher supervises one configured project and serves its operator console.

mod admin;
mod admin_access;
mod admin_accounts;
mod admin_annotations;
mod admin_auth;
mod admin_permissions;
mod admin_report_triage;
mod admin_roles;
mod admin_ui;
mod analytics_layout;
mod brand;
mod cli;
mod coding_agent;
mod config;
mod console_github;
mod console_id_token;
mod console_oidc;
mod console_source;
mod conversation;
mod daemon;
mod deployment;
mod developer_sign_in;
mod dist;
mod host_reads;
mod identity;
mod identity_links;
mod log_browser;
mod metrics;
mod project_config;
mod provider;
mod proxy;
mod rb2_version;
mod recipe_source;
mod recipes;
mod registry;
mod remote;
mod reports;
mod revocation;
mod routing;
mod scaffold;
mod scheduler;
mod server;
mod shared_auth;
mod skills;
mod store;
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
        .with_writer(std::io::stderr)
        .init();

    let cli = Cli::parse();
    // Pin the deployment before commands or spawned processes change working directories.
    std::env::set_var(brand::ENV_HOME, config::home_dir()?);
    // Printing commands should exit quietly when the reader closes the pipe.
    if !matches!(cli.command, Some(Command::Up { .. }) | None) {
        unsafe { libc::signal(libc::SIGPIPE, libc::SIG_DFL) };
    }
    match cli.command {
        Some(Command::Users) => cli::users::run().await,
        None => server::up(config::load()?, true).await,
        Some(Command::Up { daemon: true, readiness, .. }) => {
            daemon::up_detached(config::load()?, readiness, false).await
        }
        Some(Command::Restart { readiness }) => {
            daemon::up_detached(config::load()?, readiness, true).await
        }
        Some(Command::Up { readiness, .. }) if readiness.wait => bail!("--wait requires --daemon"),
        Some(Command::Up { detached, .. }) => server::up(config::load()?, !detached).await,
        Some(Command::Down) => daemon::down().await,
        Some(Command::Schema) => cli::schema().await,
        Some(Command::Init {
            name: Some(name),
            framework: Some(framework),
            dir,
            extensions,
            recipes,
        }) => {
            let extensions = scaffold::parse_extensions(extensions.as_deref().unwrap_or(""))?;
            wizard::create_scripted(&name, &framework, dir, &extensions, recipes.as_deref()).await
        }
        Some(Command::Init {
            name: None,
            framework: None,
            dir: None,
            extensions: None,
            recipes: None,
        }) => wizard::run().await,
        Some(Command::Init { .. }) => {
            bail!("non-interactive `init` needs both --name and --framework")
        }
        Some(Command::Dev { tool }) => cli::dev(tool.as_deref()).await,
        Some(Command::Skills { path, tool }) => cli::skills_install(path, tool.as_deref()),
        Some(Command::Status { remote, json }) => cli::list(&remote, json).await,
        Some(Command::Start { remote }) => cli::server_action("start", &remote).await,
        Some(Command::Stop { remote }) => cli::server_action("stop", &remote).await,
        Some(Command::Logs { follow, tail, remote, browser }) => {
            if browser.enabled() {
                log_browser::run(tail, &remote, browser).await
            } else {
                browser.validate_plain()?;
                cli::logs(follow, tail, &remote).await
            }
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
