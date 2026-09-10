//! A hub stores server addresses and delegates authenticated management to the ragbits client.
//! It never opens a project's registry or starts project processes itself.
use anyhow::{bail, Context, Result};
use clap::{Parser, Subcommand};
use redb::{ReadableTable, TableDefinition};
use serde::{Deserialize, Serialize};
use std::{path::PathBuf, process::Command as Process};

const SERVERS: TableDefinition<&str, &str> = TableDefinition::new("hub/servers");

#[derive(Parser)]
#[command(about = "Register and centrally manage independent ragbits servers", version)]
struct Cli {
    /// Hub state directory (default: $RAGBITS_HUB_HOME or the ragbits-hub user config directory).
    #[arg(long, global = true)]
    home: Option<PathBuf>,
    /// ragbits client executable used for authenticated server operations.
    #[arg(long, global = true, default_value = "ragbits")]
    ragbits: PathBuf,
    #[command(subcommand)]
    command: Command,
}

#[derive(Subcommand)]
enum Command {
    /// Register an existing server; does not deploy or start a project.
    Register {
        name: String,
        url: String,
        #[arg(long)]
        insecure: bool,
    },
    /// Forget a server and its locally cached credentials; the server keeps running.
    Unregister {
        name: String,
    },
    /// List registered server addresses without contacting them.
    Servers,
    /// Show live project status on one server, or on every registered server.
    Status {
        server: Option<String>,
    },
    Login {
        server: String,
    },
    Logout {
        server: String,
    },
    Start {
        server: String,
        project: String,
    },
    Stop {
        server: String,
        project: String,
    },
    Logs {
        server: String,
        project: String,
        #[arg(short, long)]
        follow: bool,
    },
}

#[derive(Serialize, Deserialize)]
struct Server {
    url: String,
    insecure: bool,
}

fn validate(name: &str, url: &str, insecure: bool) -> Result<()> {
    if name.is_empty() || !name.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'-' || c == b'_')
    {
        bail!("server name must contain only letters, digits, dashes, and underscores");
    }
    let url = reqwest::Url::parse(url).context("invalid server URL")?;
    if url.host_str().is_none()
        || !url.username().is_empty()
        || url.password().is_some()
        || url.query().is_some()
        || url.fragment().is_some()
        || url.path() != "/"
        || !(url.scheme() == "https" || (url.scheme() == "http" && insecure))
    {
        bail!("use an https:// server origin without credentials, path, query, or fragment; HTTP requires --insecure");
    }
    Ok(())
}

fn private_dir(path: &std::path::Path) -> Result<()> {
    #[cfg(unix)]
    {
        use std::os::unix::fs::{DirBuilderExt, PermissionsExt};
        std::fs::DirBuilder::new().recursive(true).mode(0o700).create(path)?;
        std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o700))?;
    }
    #[cfg(not(unix))]
    std::fs::create_dir_all(path)?;
    Ok(())
}

fn main() -> Result<()> {
    let cli = Cli::parse();
    let home = match cli.home.or_else(|| std::env::var_os("RAGBITS_HUB_HOME").map(PathBuf::from)) {
        Some(home) => home,
        None => directories::ProjectDirs::from("", "", "ragbits-hub")
            .context("cannot resolve hub home")?
            .config_dir()
            .to_path_buf(),
    };
    private_dir(&home)?;
    let home = home.canonicalize()?;
    let db = redb::Database::create(home.join("servers.redb"))?;
    match cli.command {
        Command::Register { name, url, insecure } => {
            validate(&name, &url, insecure)?;
            let txn = db.begin_write()?;
            {
                let mut table = txn.open_table(SERVERS)?;
                if table.get(name.as_str())?.is_some() {
                    bail!("server {name:?} already exists; unregister it before replacing its address");
                }
                let server = Server { url: url.trim_end_matches('/').to_owned(), insecure };
                table.insert(name.as_str(), serde_json::to_string(&server)?.as_str())?;
            }
            txn.commit()?;
            println!("registered {name}");
            return Ok(());
        }
        Command::Unregister { name } => {
            // Validate before using the name as a directory component.
            validate(&name, "https://example.invalid", false)?;
            let txn = db.begin_write()?;
            {
                let mut table = txn.open_table(SERVERS)?;
                if table.remove(name.as_str())?.is_none() {
                    bail!("unknown server {name:?}");
                }
                let credentials = home.join("clients").join(&name);
                if credentials.exists() {
                    std::fs::remove_dir_all(credentials)?;
                }
            }
            txn.commit()?;
            println!("unregistered {name}");
            return Ok(());
        }
        _ => {}
    }
    let txn = db.begin_read()?;
    let servers: std::collections::BTreeMap<String, Server> = match txn.open_table(SERVERS) {
        Ok(table) => table
            .iter()?
            .map(|row| {
                let (name, value) = row?;
                Ok((name.value().to_owned(), serde_json::from_str(value.value())?))
            })
            .collect::<Result<_>>()?,
        Err(redb::TableError::TableDoesNotExist(_)) => Default::default(),
        Err(err) => return Err(err.into()),
    };
    drop(txn);
    // Keep the registry lock while a command uses credentials: unregister cannot race a login.
    let invoke = |name: &str, args: &[&str]| -> Result<()> {
        let server = servers.get(name).with_context(|| format!("unknown server {name:?}"))?;
        validate(name, &server.url, server.insecure)?;
        let client_home = home.join("clients").join(name);
        private_dir(&client_home)?;
        let config = toml::to_string(&serde_json::json!({"remotes": {name: server}}))?;
        std::fs::write(client_home.join("config.toml"), config)?;
        let status = Process::new(&cli.ragbits)
            .env("RAGBITS_HOME", client_home)
            .env_remove("RAGBITS_REMOTE")
            .args(args)
            .status()
            .context("running the ragbits client (install ragbits or pass --ragbits)")?;
        if !status.success() {
            bail!("{name}: rb2 exited with {status}");
        }
        Ok(())
    };
    match cli.command {
        Command::Servers => {
            for (name, server) in servers {
                println!("{name}\t{}", server.url);
            }
        }
        Command::Status { server: Some(name) } => invoke(&name, &["list", "--remote", &name])?,
        Command::Status { server: None } => {
            let mut failed = false;
            for name in servers.keys() {
                println!("{name}:");
                if let Err(err) = invoke(name, &["list", "--remote", name]) {
                    eprintln!("{err:#}");
                    failed = true;
                }
            }
            if failed {
                bail!("one or more servers could not be queried");
            }
        }
        Command::Login { server } => invoke(&server, &["login", &server])?,
        Command::Logout { server } => invoke(&server, &["logout", &server])?,
        Command::Start { server, project } => {
            invoke(&server, &["start", &project, "--remote", &server])?
        }
        Command::Stop { server, project } => {
            invoke(&server, &["stop", &project, "--remote", &server])?
        }
        Command::Logs { server, project, follow } => {
            let mut args = vec!["logs", &project, "--remote", &server];
            if follow {
                args.push("--follow");
            }
            invoke(&server, &args)?;
        }
        Command::Register { .. } | Command::Unregister { .. } => unreachable!(),
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn server_registration_rejects_ambiguous_origins_and_unsafe_names() {
        assert!(validate("prod", "https://ragbits.example", false).is_ok());
        assert!(validate("dev", "http://127.0.0.1:8000", true).is_ok());
        for (name, url) in [
            ("../project", "https://example.com"),
            ("", "https://example.com"),
            ("prod", "https://user:password@example.com"),
            ("prod", "https://example.com/project"),
            ("prod", "https://example.com?remote=x"),
            ("prod", "http://example.com"),
        ] {
            assert!(validate(name, url, false).is_err(), "{name}: {url}");
        }
    }
}
