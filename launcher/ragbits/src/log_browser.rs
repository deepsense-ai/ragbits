//! A placeholder for the log browser `main.rs` declares but this tree does not have.
//!
//! `e8e15872` turned `ragbits logs` into "browse logs in a terminal, or print them when piped":
//! it added `mod log_browser`, flattened `log_browser::Options` into the `Logs` subcommand, and
//! added `ratatui`/`crossterm` to `Cargo.toml` — but the module file itself was never committed.
//! The crate does not compile without it (`E0583`), which fails `cargo build`, `cargo clippy` and
//! every job that builds the launcher, on main and on every branch taken from it.
//!
//! So this stands in, and deliberately implements *nothing*: no flags, so the `logs` command keeps
//! exactly the surface it had before that commit, and `enabled()` is always false, so the plain
//! printing path in `main.rs` is the only one that runs. A reader who asks for the terminal browser
//! is told there is no such argument, which is true, rather than being handed a window that draws
//! nothing.
//!
//! Whoever holds the real module replaces this file; the dependencies it needs are already in
//! `Cargo.toml`, and the two call sites in `main.rs` are the interface it has to satisfy.

use anyhow::Result;
use clap::Args;

use crate::cli::RemoteArg;

/// The browser's own arguments — none, until the module that defines them arrives.
#[derive(Args, Debug, Clone)]
pub struct Options {}

impl Options {
    /// Whether the reader asked for the terminal browser. Never, here.
    pub fn enabled(&self) -> bool {
        false
    }

    /// Refuse a browser-only argument passed to the plain path. There are none to refuse.
    pub fn validate_plain(&self) -> Result<()> {
        Ok(())
    }
}

/// Unreachable while [`Options::enabled`] is false; present so `main.rs` compiles against the
/// interface the real module owes.
pub async fn run(_name: &str, _tail: usize, _remote: &RemoteArg, _options: Options) -> Result<()> {
    anyhow::bail!(
        "the terminal log browser is not built into this binary — `{} logs <name>` prints instead",
        crate::brand::BRAND
    )
}
