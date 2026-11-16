//! The app's settings: `config.toml` in the config directory, then `RAGBITS_DESKTOP_<KEY>`, then
//! `--<key>` flags — each later source wins. A setting left unset takes the server's suggestion
//! (`GET /api/desktop/config`) where it has one. The setup screen writes `config.toml`; a sign-in is
//! kept apart from it, in `credentials.json` (see `auth`).
//!
//! A download from a server's desktop channel (ADR 0275) carries `ragbits-desktop.toml` beside the
//! binary: until `config.toml` exists, it stands in for it — the setup screen opens on its server,
//! and saving writes `config.toml` in the config directory as usual.

use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

pub const DEFAULT_SERVER: &str = "http://localhost:8000";

/// The settings a server's download puts beside the binary (ADR 0275).
pub const DOWNLOAD_FILE: &str = "ragbits-desktop.toml";

/// `config.toml` as written; every key optional.
#[derive(Debug, Default, Deserialize, Serialize)]
#[serde(default, deny_unknown_fields)]
struct FileSettings {
    server: Option<String>,
    token: Option<String>,
    hotkey: Option<String>,
    symbol_image: Option<PathBuf>,
    voice: Option<bool>,
    transcriber: Option<String>,
    local_tools: Option<bool>,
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
    pub transcriber: String,
    pub local_tools: bool,
    /// `None`: the server's suggestion.
    pub speak_replies: Option<bool>,
    /// Where the settings were read from, and where the setup screen saves them.
    pub path: Option<PathBuf>,
    /// Open the setup screen first: there is no settings file and nothing named a server, or the
    /// person asked (`--setup`).
    pub setup: bool,
    /// First-run sign-in is limited to the server supplied by this download.
    pub first_sign_in_server: Option<String>,
}

/// What the setup screen chose, saved over `config.toml`.
#[derive(Debug, Clone, PartialEq)]
pub struct Choices {
    pub server: String,
    /// Kept as it was when the person signed in instead of pasting one.
    pub token: Option<String>,
    pub hotkey: String,
    pub voice: bool,
    pub transcriber: String,
    pub local_tools: bool,
    pub speak_replies: bool,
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
    --transcriber <NAME>   server or voxtype (local transcription)
    --setup                open the setup screen (it opens by itself on the first start)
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
        let beside_binary = std::env::current_exe()
            .ok()
            .and_then(|exe| exe.parent().map(|dir| dir.join(DOWNLOAD_FILE)));
        Self::load_from(args, |name| std::env::var(name).ok(), beside_binary)
    }

    fn load_from(
        args: impl IntoIterator<Item = String>,
        env: impl Fn(&str) -> Option<String>,
        beside_binary: Option<PathBuf>,
    ) -> Result<Loaded, String> {
        let args: Vec<String> = args.into_iter().collect();
        let mut flags: Vec<(String, Option<String>)> = Vec::new();
        let mut iter = args.into_iter();
        while let Some(arg) = iter.next() {
            match arg.as_str() {
                "-h" | "--help" => return Ok(Loaded::Help),
                "--voice" | "--no-voice" | "--speak" | "--quiet" | "--setup" => {
                    flags.push((arg, None))
                }
                "--config" | "--server" | "--token" | "--hotkey" | "--symbol-image"
                | "--transcriber" => {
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
        let file_exists = path.as_ref().is_some_and(|path| path.exists());
        // Only on the first start, and never under an explicit `--config`: once the setup screen
        // has saved, `config.toml` is the person's and the download's file is not read again.
        let seed =
            beside_binary.filter(|seed| explicit_path.is_none() && !file_exists && seed.exists());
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
            _ => match &seed {
                Some(seed) => {
                    let text = std::fs::read_to_string(seed)
                        .map_err(|e| format!("{}: {e}", seed.display()))?;
                    toml::from_str::<FileSettings>(&text)
                        .map_err(|e| format!("{}: {e}", seed.display()))?
                }
                None => FileSettings::default(),
            },
        };

        let seed_server = seed.as_ref().and(file.server.clone());
        let server_named = file.server.is_some()
            || env("RAGBITS_DESKTOP_SERVER").is_some()
            || flags.iter().any(|(name, _)| name == "--server");
        let mut settings = Settings {
            server: file.server.unwrap_or_else(|| DEFAULT_SERVER.to_string()),
            token: non_empty(file.token),
            hotkey: non_empty(file.hotkey),
            symbol_image: file.symbol_image,
            voice: file.voice.unwrap_or(true),
            transcriber: file.transcriber.unwrap_or_else(|| "server".into()),
            local_tools: file.local_tools.unwrap_or(false),
            speak_replies: file.speak_replies,
            path,
            setup: false,
            first_sign_in_server: None,
        };
        // A download names its server, and the person still signs in and picks a hotkey first.
        settings.setup = !file_exists && (seed.is_some() || !server_named);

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

        if let Some(v) = env("RAGBITS_DESKTOP_TRANSCRIBER") {
            settings.transcriber = v;
        }
        if let Some(v) = env("RAGBITS_DESKTOP_LOCAL_TOOLS") {
            settings.local_tools = parse_bool("RAGBITS_DESKTOP_LOCAL_TOOLS", &v)?;
        }

        for (name, value) in flags {
            match (name.as_str(), value) {
                ("--transcriber", Some(v)) => settings.transcriber = v,
                ("--server", Some(v)) => settings.server = v,
                ("--token", Some(v)) => settings.token = non_empty(Some(v)),
                ("--hotkey", Some(v)) => settings.hotkey = non_empty(Some(v)),
                ("--symbol-image", Some(v)) => settings.symbol_image = Some(PathBuf::from(v)),
                ("--voice", None) => settings.voice = true,
                ("--no-voice", None) => settings.voice = false,
                ("--speak", None) => settings.speak_replies = Some(true),
                ("--quiet", None) => settings.speak_replies = Some(false),
                ("--setup", None) => settings.setup = true,
                _ => {}
            }
        }

        if !matches!(settings.transcriber.as_str(), "server" | "voxtype") {
            return Err("transcriber must be server or voxtype".into());
        }
        settings.server = checked_server(&settings.server, settings.token.as_deref())?;
        settings.first_sign_in_server =
            seed_server.and_then(|server| checked_server(&server, None).ok()).filter(|server| {
                settings.setup && settings.token.is_none() && *server == settings.server
            });
        if let Some(hotkey) = &settings.hotkey {
            crate::hotkey::parse(hotkey)?;
        }
        Ok(Loaded::Run(settings))
    }
}

/// Check a server URL the way the settings are checked, answering it without a trailing slash.
pub fn checked_server(raw: &str, token: Option<&str>) -> Result<String, String> {
    let server = raw.trim().trim_end_matches('/').to_string();
    if !(server.starts_with("https://") || server.starts_with("http://")) {
        return Err(format!("server must be an http(s) URL, got {server:?}"));
    }
    if token.is_some() && server.starts_with("http://") && !is_local(&server) {
        return Err("refusing to send a token to a plaintext http:// server that is not localhost"
            .to_string());
    }
    Ok(server)
}

/// Write the setup screen's `choices` over the settings file at `path`, keeping the keys it does
/// not choose (`symbol_image`).
pub fn save(path: &Path, choices: &Choices) -> Result<(), String> {
    let mut file = match std::fs::read_to_string(path) {
        Ok(text) => toml::from_str::<FileSettings>(&text).unwrap_or_default(),
        Err(_) => FileSettings::default(),
    };
    file.server = Some(choices.server.clone());
    file.token = choices.token.clone().filter(|t| !t.trim().is_empty());
    file.hotkey = Some(choices.hotkey.clone());
    file.voice = Some(choices.voice);
    file.transcriber = Some(choices.transcriber.clone());
    file.local_tools = Some(choices.local_tools);
    file.speak_replies = Some(choices.speak_replies);
    let text = format!(
        "# ragbits desktop — written by the setup screen (ragbits-desktop --setup opens it again).\n{}",
        toml::to_string(&file).map_err(|e| e.to_string())?
    );
    if let Some(dir) = path.parent() {
        std::fs::create_dir_all(dir).map_err(|e| format!("{}: {e}", dir.display()))?;
    }
    std::fs::write(path, text).map_err(|e| format!("{}: {e}", path.display()))?;
    #[cfg(unix)]
    if file.token.is_some() {
        use std::os::unix::fs::PermissionsExt;
        let _ = std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600));
    }
    Ok(())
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
        match Settings::load_from(all, lookup, None) {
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
        let Ok(Loaded::Run(settings)) = Settings::load_from(args, lookup, None) else {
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
        let loaded = Settings::load_from(all, |_| None, None);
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
    fn the_setup_screen_opens_when_asked_and_not_once_set_up() {
        let Ok(Loaded::Run(named)) = with_empty_file(&["--setup"]) else { panic!("settings") };
        assert!(named.setup, "--setup opens it");
        let Ok(Loaded::Run(configured)) = with_empty_file(&[]) else { panic!("settings") };
        assert!(!configured.setup, "a settings file means set up already");
        assert!(configured.first_sign_in_server.is_none());
    }

    #[test]
    fn the_setup_screen_saves_over_the_file_and_keeps_the_rest() {
        let dir = std::env::temp_dir().join(format!("ragbits-desktop-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("config.toml");
        std::fs::write(&path, "symbol_image = \"/logo.png\"\nhotkey = \"Alt+K\"\n").unwrap();
        let choices = Choices {
            server: "https://desk.example".into(),
            token: None,
            hotkey: "Ctrl+Alt+Space".into(),
            voice: false,
            transcriber: "voxtype".into(),
            local_tools: false,
            speak_replies: true,
        };
        save(&path, &choices).unwrap();
        let args = ["--config", path.to_str().unwrap()].map(String::from);
        let Ok(Loaded::Run(settings)) = Settings::load_from(args, |_| None, None) else {
            panic!("settings")
        };
        assert_eq!(settings.server, "https://desk.example");
        assert_eq!(settings.hotkey.as_deref(), Some("Ctrl+Alt+Space"));
        assert_eq!(settings.symbol_image, Some(PathBuf::from("/logo.png")));
        assert!(!settings.voice && settings.speak_replies == Some(true) && !settings.setup);
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_bad_hotkey_is_refused_at_start() {
        assert!(with_empty_file(&["--hotkey", "Hyper+K"]).is_err());
        assert!(with_empty_file(&["--symbol-image"]).is_err());
    }

    #[test]
    fn a_downloads_settings_seed_the_first_start_and_open_the_setup_screen() {
        let dir = std::env::temp_dir().join(format!("ragbits-desktop-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let seed = dir.join(DOWNLOAD_FILE);
        std::fs::write(&seed, "server = \"https://desk.example/\"\nhotkey = \"Alt+K\"\n").unwrap();
        let first_start = ["--config", dir.join("absent.toml").to_str().unwrap()].map(String::from);
        // An explicit --config never falls back to the download's file.
        assert!(Settings::load_from(first_start, |_| None, Some(seed.clone()))
            .err()
            .unwrap()
            .contains("no such settings file"));
        // The default config.toml is the machine's own; where a developer has one, it wins and the
        // seed is rightly ignored, so there is nothing more to check here.
        if !config_dir().is_some_and(|d| d.join("config.toml").exists()) {
            let Ok(Loaded::Run(settings)) =
                Settings::load_from(Vec::<String>::new(), |_| None, Some(seed.clone()))
            else {
                panic!("settings")
            };
            assert_eq!(settings.server, "https://desk.example");
            assert_eq!(settings.hotkey.as_deref(), Some("Alt+K"));
            assert!(settings.setup, "the person still signs in");
            assert_eq!(settings.first_sign_in_server.as_deref(), Some("https://desk.example"));
            for (key, value) in [
                ("RAGBITS_DESKTOP_SERVER", "https://other.example"),
                ("RAGBITS_DESKTOP_TOKEN", "explicit-token"),
            ] {
                let Ok(Loaded::Run(overridden)) = Settings::load_from(
                    Vec::<String>::new(),
                    |name| (name == key).then(|| value.to_string()),
                    Some(seed.clone()),
                ) else {
                    panic!("settings")
                };
                assert!(overridden.first_sign_in_server.is_none());
            }
        }
        std::fs::remove_dir_all(dir).unwrap();
    }
}
