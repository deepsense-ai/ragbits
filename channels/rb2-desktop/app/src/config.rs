//! The app's settings: `config.toml` in the config directory, then `RAGBITS_DESKTOP_<KEY>`, then
//! `--<key>` flags — each later source wins. A setting left unset takes the server's suggestion
//! (`GET /api/desktop/config`) where it has one.

use std::path::PathBuf;

use serde::Deserialize;

pub const DEFAULT_SERVER: &str = "http://localhost:8000";

/// `config.toml` as written; every key optional.
#[derive(Debug, Default, Deserialize)]
#[serde(default, deny_unknown_fields)]
struct FileSettings {
    server: Option<String>,
    token: Option<String>,
    hotkey: Option<String>,
    symbol_image: Option<PathBuf>,
    voice: Option<bool>,
    speak_replies: Option<bool>,
}

#[derive(Debug, Clone)]
pub struct Settings {
    /// The ragbits server's origin, without a trailing slash.
    pub server: String,
    /// Sent as `Authorization: Bearer <token>`; `None` for a deployment without sign-in.
    pub token: Option<String>,
    /// `None`: the server's suggestion.
    pub hotkey: Option<String>,
    /// The symbol shown where there is no pet (the server runs no `pets`, or the person hid theirs);
    /// `None`: a plain badge.
    pub symbol_image: Option<PathBuf>,
    /// Use voice where the server offers it.
    pub voice: bool,
    /// `None`: the server's suggestion.
    pub speak_replies: Option<bool>,
    /// Where the settings were read from, for the help text.
    pub path: Option<PathBuf>,
}

pub const USAGE: &str = "\
ragbits-desktop — a ragbits agent one hotkey away

USAGE:
    ragbits-desktop [OPTIONS]

OPTIONS:
    --config <PATH>        settings file (default: config.toml in the app's config directory)
    --server <URL>         the ragbits server (default: http://localhost:8000)
    --token <TOKEN>        bearer token for a deployment with sign-in (prefer RAGBITS_DESKTOP_TOKEN)
    --hotkey <KEYS>        e.g. Ctrl+Shift+Space (default: the server's suggestion)
    --symbol-image <PATH>  the PNG shown where there is no pet (default: a plain badge)
    --voice / --no-voice   use voice where the server offers it (default: on)
    --speak / --quiet      read replies aloud (default: the server's suggestion)
    -h, --help             print this and exit

Every option is also RAGBITS_DESKTOP_<NAME> in the environment (RAGBITS_DESKTOP_SYMBOL_IMAGE, …).
";

pub enum Loaded {
    Run(Settings),
    Help,
}

/// The app's config directory: `~/.config/ragbits-desktop` on Linux,
/// `~/Library/Application Support/ai.ragbits.ragbits-desktop` on macOS,
/// `%APPDATA%\ragbits\ragbits-desktop\config` on Windows.
pub fn config_dir() -> Option<PathBuf> {
    directories::ProjectDirs::from("ai", "ragbits", "ragbits-desktop")
        .map(|dirs| dirs.config_dir().to_path_buf())
}

fn parse_bool(name: &str, raw: &str) -> Result<bool, String> {
    match raw.trim().to_ascii_lowercase().as_str() {
        "1" | "true" | "yes" | "on" => Ok(true),
        "0" | "false" | "no" | "off" => Ok(false),
        other => Err(format!("{name}: expected true or false, got {other:?}")),
    }
}

fn non_empty(value: Option<String>) -> Option<String> {
    value.map(|v| v.trim().to_string()).filter(|v| !v.is_empty())
}

impl Settings {
    /// Read the settings from the file, the environment and `args` (without the program name).
    pub fn load(args: impl IntoIterator<Item = String>) -> Result<Loaded, String> {
        Self::load_from(args, |name| std::env::var(name).ok())
    }

    fn load_from(
        args: impl IntoIterator<Item = String>,
        env: impl Fn(&str) -> Option<String>,
    ) -> Result<Loaded, String> {
        let args: Vec<String> = args.into_iter().collect();
        let mut flags: Vec<(String, Option<String>)> = Vec::new();
        let mut iter = args.into_iter();
        while let Some(arg) = iter.next() {
            match arg.as_str() {
                "-h" | "--help" => return Ok(Loaded::Help),
                "--voice" | "--no-voice" | "--speak" | "--quiet" => flags.push((arg, None)),
                "--config" | "--server" | "--token" | "--hotkey" | "--symbol-image" => {
                    let value =
                        iter.next().ok_or_else(|| format!("{arg} needs a value\n\n{USAGE}"))?;
                    flags.push((arg, Some(value)));
                }
                other => return Err(format!("unknown option {other:?}\n\n{USAGE}")),
            }
        }

        let explicit_path = flags
            .iter()
            .find(|(name, _)| name == "--config")
            .and_then(|(_, value)| value.clone())
            .or_else(|| env("RAGBITS_DESKTOP_CONFIG"))
            .map(PathBuf::from);
        let path =
            explicit_path.clone().or_else(|| config_dir().map(|dir| dir.join("config.toml")));
        let file = match &path {
            Some(path) if path.exists() => {
                let text = std::fs::read_to_string(path)
                    .map_err(|e| format!("{}: {e}", path.display()))?;
                toml::from_str::<FileSettings>(&text)
                    .map_err(|e| format!("{}: {e}", path.display()))?
            }
            Some(path) if explicit_path.is_some() => {
                return Err(format!("{}: no such settings file", path.display()))
            }
            _ => FileSettings::default(),
        };

        let mut settings = Settings {
            server: file.server.unwrap_or_else(|| DEFAULT_SERVER.to_string()),
            token: non_empty(file.token),
            hotkey: non_empty(file.hotkey),
            symbol_image: file.symbol_image,
            voice: file.voice.unwrap_or(true),
            speak_replies: file.speak_replies,
            path,
        };

        if let Some(v) = env("RAGBITS_DESKTOP_SERVER") {
            settings.server = v;
        }
        if let Some(v) = env("RAGBITS_DESKTOP_TOKEN") {
            settings.token = non_empty(Some(v));
        }
        if let Some(v) = env("RAGBITS_DESKTOP_HOTKEY") {
            settings.hotkey = non_empty(Some(v));
        }
        if let Some(v) = env("RAGBITS_DESKTOP_SYMBOL_IMAGE") {
            settings.symbol_image = Some(PathBuf::from(v));
        }
        if let Some(v) = env("RAGBITS_DESKTOP_VOICE") {
            settings.voice = parse_bool("RAGBITS_DESKTOP_VOICE", &v)?;
        }
        if let Some(v) = env("RAGBITS_DESKTOP_SPEAK_REPLIES") {
            settings.speak_replies = Some(parse_bool("RAGBITS_DESKTOP_SPEAK_REPLIES", &v)?);
        }

        for (name, value) in flags {
            match (name.as_str(), value) {
                ("--server", Some(v)) => settings.server = v,
                ("--token", Some(v)) => settings.token = non_empty(Some(v)),
                ("--hotkey", Some(v)) => settings.hotkey = non_empty(Some(v)),
                ("--symbol-image", Some(v)) => settings.symbol_image = Some(PathBuf::from(v)),
                ("--voice", None) => settings.voice = true,
                ("--no-voice", None) => settings.voice = false,
                ("--speak", None) => settings.speak_replies = Some(true),
                ("--quiet", None) => settings.speak_replies = Some(false),
                _ => {}
            }
        }

        settings.server = settings.server.trim().trim_end_matches('/').to_string();
        if !(settings.server.starts_with("https://") || settings.server.starts_with("http://")) {
            return Err(format!("server must be an http(s) URL, got {:?}", settings.server));
        }
        if settings.token.is_some()
            && settings.server.starts_with("http://")
            && !is_local(&settings.server)
        {
            return Err(
                "refusing to send a token to a plaintext http:// server that is not localhost"
                    .to_string(),
            );
        }
        if let Some(hotkey) = &settings.hotkey {
            crate::hotkey::parse(hotkey)?;
        }
        Ok(Loaded::Run(settings))
    }
}

fn is_local(url: &str) -> bool {
    let rest = url.trim_start_matches("http://");
    let host = rest.split(['/', ':']).next().unwrap_or("");
    matches!(host, "localhost" | "127.0.0.1" | "[::1]")
}

#[cfg(test)]
mod tests {
    use super::*;

    fn load(args: &[&str], env: &[(&str, &str)]) -> Result<Settings, String> {
        let env: Vec<(String, String)> =
            env.iter().map(|(k, v)| (k.to_string(), v.to_string())).collect();
        let lookup = move |name: &str| env.iter().find(|(k, _)| k == name).map(|(_, v)| v.clone());
        let missing = std::env::temp_dir().join("ragbits-desktop-test-absent.toml");
        let mut all = vec!["--config".to_string(), missing.display().to_string()];
        all.extend(args.iter().map(|a| a.to_string()));
        match Settings::load_from(all, lookup) {
            Ok(Loaded::Run(settings)) => Ok(settings),
            Ok(Loaded::Help) => Err("help".into()),
            Err(e) => Err(e),
        }
    }

    #[test]
    fn a_named_settings_file_that_is_missing_is_an_error() {
        assert!(load(&[], &[]).unwrap_err().contains("no such settings file"));
    }

    #[test]
    fn flags_win_over_the_environment() {
        let dir = std::env::temp_dir().join(format!("ragbits-desktop-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("config.toml");
        std::fs::write(
            &path,
            "server = \"https://file.example\"\nhotkey = \"Alt+K\"\nvoice = false\n",
        )
        .unwrap();
        let lookup = |name: &str| {
            (name == "RAGBITS_DESKTOP_SERVER").then(|| "https://env.example/".to_string())
        };
        let args =
            ["--config", path.to_str().unwrap(), "--hotkey", "Ctrl+J", "--voice"].map(String::from);
        let Ok(Loaded::Run(settings)) = Settings::load_from(args, lookup) else {
            panic!("settings")
        };
        assert_eq!(settings.server, "https://env.example");
        assert_eq!(settings.hotkey.as_deref(), Some("Ctrl+J"));
        assert!(settings.voice);
        std::fs::remove_dir_all(dir).unwrap();
    }

    /// `args` over an empty settings file, so a developer's own config.toml never leaks in.
    fn with_empty_file(args: &[&str]) -> Result<Loaded, String> {
        let path =
            std::env::temp_dir().join(format!("ragbits-desktop-{}.toml", uuid::Uuid::new_v4()));
        std::fs::write(&path, "").unwrap();
        let mut all = vec!["--config".to_string(), path.display().to_string()];
        all.extend(args.iter().map(|a| a.to_string()));
        let loaded = Settings::load_from(all, |_| None);
        std::fs::remove_file(path).unwrap();
        loaded
    }

    #[test]
    fn a_token_is_never_sent_in_plaintext_off_this_machine() {
        let ok = with_empty_file(&["--server", "http://localhost:8000", "--token", "t"]);
        assert!(matches!(ok, Ok(Loaded::Run(_))));
        let refused =
            with_empty_file(&["--server", "http://assistant.example.com", "--token", "t"]);
        assert!(refused.err().unwrap().contains("plaintext"));
    }

    #[test]
    fn a_bad_hotkey_is_refused_at_start() {
        assert!(with_empty_file(&["--hotkey", "Hyper+K"]).is_err());
        assert!(with_empty_file(&["--symbol-image"]).is_err());
    }
}
