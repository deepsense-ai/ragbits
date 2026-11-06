//! Interactive console-role management through the existing account policy.

use std::fmt;
use std::io::{self, IsTerminal};

use anyhow::{bail, Context, Result};
use hyper::Method;
use inquire::{Confirm, Select};
use serde::Deserialize;

use crate::admin_accounts::{self, Account, AccountUpdate, WriteOutcome};
use crate::admin_roles::{self, RoleRow};
use crate::config;
use crate::registry::Registry;

struct UserChoice(Account);

impl fmt::Display for UserChoice {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let account = &self.0;
        write!(
            f,
            "{} — {} [{}]{}",
            account.subject,
            account.display_name,
            account.role,
            if account.disabled { " (disabled)" } else { "" }
        )
    }
}

struct RoleChoice(RoleRow);

impl fmt::Display for RoleChoice {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(f, "{} — {}: {}", self.0.id, self.0.display_name, self.0.description)
    }
}

#[derive(Deserialize)]
struct UsersResponse {
    admins: Vec<Account>,
}

#[derive(Deserialize)]
struct RolesResponse {
    roles: Vec<RoleRow>,
}

fn checked_body(status: hyper::StatusCode, body: Vec<u8>) -> Result<Vec<u8>> {
    if !status.is_success() {
        bail!("the launcher answered {status}: {}", String::from_utf8_lossy(&body).trim());
    }
    Ok(body)
}

fn update_local(registry: &Registry, subject: &str, role: &str) -> Result<()> {
    match admin_accounts::update_account(
        registry, subject, AccountUpdate { role: Some(role.to_owned()), ..Default::default() },
    )? {
        WriteOutcome::Done(_) => Ok(()),
        WriteOutcome::Missing => bail!("no console account for {subject}"),
        WriteOutcome::NoSuchRole(role) => bail!("no console role {role:?}"),
        WriteOutcome::LastAdmin => bail!("refused: this would remove the last administrator able to manage console users and roles"),
    }
}

pub async fn run() -> Result<()> {
    if !io::stdin().is_terminal() || !io::stdout().is_terminal() {
        bail!("`ragbits users` requires an interactive terminal");
    }
    let cfg = config::load()?;
    let (accounts, roles, registry) =
        match super::admin_call(&cfg, Method::GET, "/api/users", None).await? {
            Some((status, body)) => {
                let users: UsersResponse = serde_json::from_slice(&checked_body(status, body)?)?;
                let (status, body) = super::admin_call(&cfg, Method::GET, "/api/roles", None)
                    .await?
                    .context("launcher stopped while loading roles; run the command again")?;
                let roles: RolesResponse = serde_json::from_slice(&checked_body(status, body)?)?;
                (users.admins, roles.roles, None)
            }
            None => {
                let registry = super::open_registry()?;
                println!(
                    "Launcher stopped; editing {}",
                    crate::registry::location(&crate::config::load()?.storage)?
                );
                (
                    admin_accounts::list_accounts(&registry)?,
                    admin_roles::list_roles(&registry)?,
                    Some(registry),
                )
            }
        };
    if accounts.is_empty() {
        println!("No console users found.");
        return Ok(());
    }
    if roles.is_empty() {
        bail!("no console roles are configured");
    }
    let Some(UserChoice(account)) =
        Select::new("User (type to fuzzy-search):", accounts.into_iter().map(UserChoice).collect())
            .prompt_skippable()?
    else {
        return Ok(());
    };
    println!("Current console role: {}", account.role);
    if !account.overrides.is_empty() {
        println!(
            "This user has permission overrides; changing their role preserves those overrides."
        );
    }
    let starting_cursor = roles.iter().position(|role| role.id == account.role).unwrap_or(0);
    let Some(RoleChoice(role)) =
        Select::new("New console role:", roles.into_iter().map(RoleChoice).collect())
            .with_starting_cursor(starting_cursor)
            .prompt_skippable()?
    else {
        return Ok(());
    };
    if role.id == account.role {
        println!("Role unchanged.");
        return Ok(());
    }
    let question = format!("Change {} from {} to {}?", account.subject, account.role, role.id);
    if Confirm::new(&question).with_default(false).prompt_skippable()? != Some(true) {
        return Ok(());
    }
    match registry {
        Some(registry) => update_local(&registry, &account.subject, &role.id)?,
        None => {
            let (status, body) = super::admin_call(
                &cfg,
                Method::PATCH,
                "/api/users",
                Some(serde_json::json!({ "subject": account.subject, "role": role.id })),
            )
            .await?
            .context("launcher stopped; no change was made — run the command again")?;
            checked_body(status, body)?;
        }
    }
    println!("{} now has console role {}.", account.subject, role.id);
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use clap::Parser;

    #[test]
    fn users_command_parses() {
        assert!(matches!(
            super::super::Cli::try_parse_from(["ragbits", "users"]).unwrap().command,
            Some(super::super::Command::Users)
        ));
    }

    #[test]
    fn role_changes_preserve_accounts_and_protect_the_last_admin() {
        let dir = tempfile::tempdir().unwrap();
        let registry = Registry::open_at(dir.path().join("registry.redb")).unwrap();
        admin_roles::seed_roles_if_empty(&registry).unwrap();
        for (subject, role) in [("owner@example.com", "admin"), ("user@example.com", "viewer")] {
            let account = Account {
                subject: subject.into(),
                display_name: subject.into(),
                role: role.into(),
                role_source: None,
                overrides: vec![],
                identities: vec![],
                claimed_at: None,
                disabled: false,
                created_at: admin_accounts::now_rfc3339(),
                updated_at: admin_accounts::now_rfc3339(),
            };
            admin_accounts::create_account(&registry, &account, None).unwrap();
        }
        assert!(update_local(&registry, "owner@example.com", "viewer").is_err());
        update_local(&registry, "user@example.com", "admin").unwrap();
        update_local(&registry, "owner@example.com", "viewer").unwrap();
        let account = admin_accounts::get_account(&registry, "user@example.com").unwrap().unwrap();
        assert_eq!(account.role, "admin");
        assert!(!account.disabled);
        assert!(update_local(&registry, "user@example.com", "missing-role").is_err());
        assert!(update_local(&registry, "missing@example.com", "admin").is_err());
    }

    #[test]
    fn refused_http_responses_are_errors() {
        for status in [
            hyper::StatusCode::FORBIDDEN,
            hyper::StatusCode::CONFLICT,
            hyper::StatusCode::NOT_FOUND,
        ] {
            assert!(checked_body(status, b"refused".to_vec()).is_err());
        }
    }
}
