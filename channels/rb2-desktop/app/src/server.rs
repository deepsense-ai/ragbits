//! What the app asks the ragbits server — blocking calls, each run on a worker thread:
//! `GET /api/desktop/config`, `POST /api/desktop/agui` (an AG-UI stream), the `pets` extension's
//! `/api/pets`, the `voice` extension's `POST /api/voice/transcriptions` / `POST /api/voice/speech`,
//! and whether the web channel is there to show a conversation in the sidebar (`GET /api/config`).

use std::io::{BufRead, BufReader, Read};
use std::sync::Mutex;
use std::time::Duration;

use reqwest::blocking::{Client, RequestBuilder, Response};
use serde::Deserialize;
use serde_json::{json, Value};

use crate::auth::{self, Credentials, RefreshError};

/// The voice capability as the server's `voice` extension announces it.
#[derive(Debug, Clone, Default, Deserialize)]
#[cfg_attr(not(feature = "voice"), allow(dead_code))]
pub struct VoiceCapability {
    #[serde(default)]
    pub enabled: bool,
    #[serde(default)]
    pub transcribe: bool,
    #[serde(default)]
    pub speak: bool,
    #[serde(default)]
    pub max_text_chars: Option<usize>,
}

/// What the app boots on: `GET /api/desktop/config`.
#[derive(Debug, Clone, Deserialize)]
pub struct BootConfig {
    pub title: String,
    pub hotkey: String,
    /// Whether the server runs the `pets` extension: the figure is then the person's pet.
    #[serde(default)]
    pub pets: bool,
    #[serde(default)]
    pub agent: Option<String>,
    #[serde(default = "yes")]
    pub speak_replies: bool,
    #[serde(default)]
    pub voice: VoiceCapability,
    /// Who the server takes the app to be — their email — for the settings' account row.
    #[serde(default)]
    pub account: Option<String>,
}

fn yes() -> bool {
    true
}

/// One thing a turn's stream said that the figure shows.
#[derive(Debug, Clone, PartialEq)]
pub enum TurnEvent {
    /// The reply grew by this much text.
    Delta(String),
    /// A new assistant message started (after a tool, say).
    MessageStart,
    /// The agent is using a tool.
    Tool(String),
    /// The previous turn of this conversation is still saving.
    Waiting,
    /// The turn failed; the server's sentence.
    Error(String),
    /// Something the card cannot show — an image, an artifact, a source, a plan, a confirmation
    /// waiting for a click, an extension's turn event: the sidebar opens on the conversation.
    Rich,
    Session(String),
    Content(Value),
}

/// How the app proves who the person is.
pub enum Credential {
    /// A server without sign-in.
    None,
    /// A token from `config.toml` (an embed token, a service account key).
    Token(String),
    /// What signing in from the setup screen left; refreshed as it runs out.
    OAuth(Mutex<Credentials>),
}

/// A call that got no useful answer.
#[derive(Debug, Clone, PartialEq)]
pub enum CallError {
    /// Nothing answered.
    Unreachable(String),
    /// The server answered no, or the answer could not be read.
    Refused(String),
}

impl From<CallError> for String {
    fn from(error: CallError) -> String {
        match error {
            CallError::Unreachable(e) | CallError::Refused(e) => e,
        }
    }
}

/// A pet in the person's collection, as `GET /api/pets` lists it.
#[derive(Debug, Clone, Deserialize)]
pub struct PetEntry {
    pub id: String,
    pub name: String,
    #[serde(default)]
    pub unlocked: bool,
}

/// `GET /api/pets`: the pet the person shows, whether they show one, and the collection.
#[derive(Debug, Clone, Deserialize)]
pub struct PetCollection {
    #[serde(default = "rabbit")]
    pub selected: String,
    #[serde(default = "yes")]
    pub enabled: bool,
    #[serde(default)]
    pub pets: Vec<PetEntry>,
}

fn rabbit() -> String {
    "rabbit".to_string()
}

pub struct Server {
    base: String,
    credential: Credential,
    http: Client,
}

pub fn http_client() -> Result<Client, String> {
    Client::builder()
        .connect_timeout(Duration::from_secs(10))
        // A turn streams for as long as the agent works; the short calls set their own.
        .timeout(None::<Duration>)
        .user_agent(concat!("ragbits-desktop/", env!("CARGO_PKG_VERSION")))
        .build()
        .map_err(|e| format!("could not start the HTTP client: {e}"))
}

impl Server {
    pub fn new(base: &str, credential: Credential) -> Result<Self, String> {
        Ok(Self { base: base.trim_end_matches('/').to_string(), credential, http: http_client()? })
    }

    pub fn base(&self) -> &str {
        &self.base
    }

    pub fn signed_in(&self) -> bool {
        matches!(self.credential, Credential::OAuth(_))
    }

    /// The bearer to present now — for signed-in credentials, refreshed first when it is running
    /// out. The lock is held across the refresh: a refresh token is single-use.
    fn bearer(&self) -> Result<Option<String>, CallError> {
        match &self.credential {
            Credential::None => Ok(None),
            Credential::Token(token) => Ok(Some(token.clone())),
            Credential::OAuth(creds) => {
                let mut creds = creds.lock().expect("credentials");
                if creds.expiring() {
                    self.refresh_locked(&mut creds)?;
                }
                Ok(Some(creds.access_token.clone()))
            }
        }
    }

    fn refresh_locked(&self, creds: &mut Credentials) -> Result<(), CallError> {
        match auth::refresh(&self.http, creds) {
            Ok(()) => {
                if let Err(e) = auth::save(creds) {
                    eprintln!("ragbits-desktop: could not save the refreshed sign-in: {e}");
                }
                Ok(())
            }
            Err(RefreshError::SignInAgain(e)) => {
                auth::forget();
                Err(CallError::Refused(e))
            }
            Err(RefreshError::Failed(e)) => Err(CallError::Unreachable(e)),
        }
    }

    /// Send what `build` makes, with the bearer. A signed-in call the server answers `401` is sent
    /// once more after a refresh — unless another call refreshed meanwhile, which is then reused.
    fn send(&self, build: impl Fn(&Client) -> RequestBuilder) -> Result<Response, CallError> {
        let attempt = |bearer: &Option<String>| {
            let request = build(&self.http);
            let request = match bearer {
                Some(token) => request.bearer_auth(token),
                None => request,
            };
            request.send().map_err(|e| CallError::Unreachable(self.unreachable(e)))
        };
        let bearer = self.bearer()?;
        let response = attempt(&bearer)?;
        let Credential::OAuth(creds) = &self.credential else { return Ok(response) };
        if response.status().as_u16() != 401 {
            return Ok(response);
        }
        {
            let mut creds = creds.lock().expect("credentials");
            if Some(&creds.access_token) == bearer.as_ref() {
                self.refresh_locked(&mut creds)?;
            }
        }
        attempt(&self.bearer()?)
    }

    fn check(&self, response: Response, what: &str) -> Result<Response, CallError> {
        let status = response.status();
        if status.is_success() {
            return Ok(response);
        }
        let detail = response
            .json::<Value>()
            .ok()
            .and_then(|body| body.get("detail").and_then(Value::as_str).map(str::to_string));
        Err(CallError::Refused(match status.as_u16() {
            401 if self.signed_in() => {
                "Your sign-in has ended — sign in again in the settings.".to_string()
            }
            401 => "This server needs you to sign in — open the settings.".to_string(),
            403 => "The server refused this account.".to_string(),
            404 if what == "config" => {
                "This server has no desktop channel — add it with app.add_channel(desktop(...))."
                    .to_string()
            }
            429 => "Too many requests for now — try again in a little while.".to_string(),
            _ => match detail {
                Some(detail) => format!("{what}: {detail}"),
                None => format!("{what}: the server answered {status}"),
            },
        }))
    }

    fn unreachable(&self, error: reqwest::Error) -> String {
        format!("Could not reach {}: {error}", self.base)
    }

    pub fn boot_config(&self) -> Result<BootConfig, CallError> {
        let url = format!("{}/api/desktop/config", self.base);
        let response = self.send(|http| http.get(&url).timeout(Duration::from_secs(15)))?;
        self.check(response, "config")?
            .json::<BootConfig>()
            .map_err(|e| CallError::Refused(format!("config: {e}")))
    }

    /// Whether the server runs the web channel, which the sidebar shows a conversation through.
    pub fn has_web_channel(&self) -> bool {
        let url = format!("{}/api/config", self.base);
        self.send(|http| http.get(&url).timeout(Duration::from_secs(15)))
            .is_ok_and(|response| response.status().is_success())
    }

    /// Where the web channel shows `thread_id`.
    pub fn conversation_url(&self, thread_id: &str) -> String {
        format!("{}/conversation/{thread_id}", self.base)
    }

    /// Run one turn of `thread_id` with `text` as the person's message, calling `on` for each event
    /// the figure shows. Returns once the stream ends.
    pub fn run_turn(
        &self,
        thread_id: &str,
        text: &str,
        agent: Option<&str>,
        local_tools: bool,
        mut on: impl FnMut(TurnEvent),
    ) -> Result<(), String> {
        let new_id = || uuid::Uuid::new_v4().to_string();
        let mut forwarded = json!({});
        if let Some(agent) = agent {
            forwarded["agent"] = json!(agent);
        }
        forwarded["desktop_capabilities"] =
            if local_tools { json!(["screenshot", "run_command"]) } else { json!([]) };
        let body = json!({
            "threadId": thread_id,
            "runId": new_id(),
            "state": {},
            "messages": [{"id": new_id(), "role": "user", "content": text}],
            "tools": [],
            "context": [],
            "forwardedProps": forwarded,
        });
        let url = format!("{}/api/desktop/agui", self.base);
        let response =
            self.send(|http| http.post(&url).header("Accept", "text/event-stream").json(&body))?;
        let response = self.check(response, "turn")?;
        read_stream(response, &mut on)
    }

    pub fn blob(&self, id: &str) -> Result<(Vec<u8>, String), String> {
        let response = self.send(|http| {
            http.get(format!("{}/api/desktop/blobs/{id}", self.base))
                .timeout(Duration::from_secs(30))
        })?;
        let response = self.check(response, "artifact")?;
        let mime = response
            .headers()
            .get(reqwest::header::CONTENT_TYPE)
            .and_then(|h| h.to_str().ok())
            .unwrap_or("application/octet-stream")
            .split(';')
            .next()
            .unwrap_or_default()
            .to_string();
        let mut bytes = Vec::new();
        response.take(10 * 1024 * 1024 + 1).read_to_end(&mut bytes).map_err(|e| e.to_string())?;
        if bytes.len() > 10 * 1024 * 1024 {
            return Err("Artifact exceeds the desktop's 10 MB limit".into());
        }
        Ok((bytes, mime))
    }

    pub fn cancel_session(&self, session: &str) -> Result<(), String> {
        let response = self.send(|http| {
            http.post(format!("{}/api/desktop/sessions/{session}/cancel", self.base))
                .timeout(Duration::from_secs(15))
        })?;
        self.check(response, "stop")?;
        Ok(())
    }

    pub fn local_request(&self, session: &str) -> Result<Value, String> {
        let response = self.send(|http| {
            http.get(format!("{}/api/desktop/sessions/{session}/request", self.base))
                .timeout(Duration::from_secs(15))
        })?;
        self.check(response, "desktop request")?.json().map_err(|e| e.to_string())
    }

    pub fn local_result(&self, session: &str, id: &str, result: &Value) -> Result<(), String> {
        let response = self.send(|http| {
            http.post(format!("{}/api/desktop/sessions/{session}/results/{id}", self.base))
                .timeout(Duration::from_secs(15))
                .json(&json!({"result":result}))
        })?;
        self.check(response, "desktop result")?;
        Ok(())
    }

    /// The person's pets: which one they show and the collection to choose from.
    pub fn pets(&self) -> Result<PetCollection, String> {
        let url = format!("{}/api/pets", self.base);
        let response = self.send(|http| http.get(&url).timeout(Duration::from_secs(15)))?;
        self.check(response, "pets")?.json().map_err(|e| format!("pets: {e}"))
    }

    /// Show `selected` (or no pet, `enabled` false) — the same choice the web widget makes.
    pub fn select_pet(&self, selected: &str, enabled: bool) -> Result<PetCollection, String> {
        let url = format!("{}/api/pets", self.base);
        let body = json!({ "selected": selected, "enabled": enabled });
        let response =
            self.send(|http| http.put(&url).timeout(Duration::from_secs(15)).json(&body))?;
        self.check(response, "pets")?.json().map_err(|e| format!("pets: {e}"))
    }

    /// The pet the person chose in the `pets` extension, or `None` when they hid it.
    pub fn my_pet(&self) -> Result<Option<String>, String> {
        let collection = self.pets()?;
        Ok(collection.enabled.then_some(collection.selected))
    }

    /// What was said in a WAV recording.
    #[cfg_attr(not(feature = "voice"), allow(dead_code))]
    pub fn transcribe(&self, wav: Vec<u8>) -> Result<String, String> {
        let url = format!("{}/api/voice/transcriptions", self.base);
        let response = self.send(|http| {
            http.post(&url)
                .header("Content-Type", "audio/wav")
                .timeout(Duration::from_secs(90))
                .body(wav.clone())
        })?;
        let answer: Value = self
            .check(response, "transcription")?
            .json()
            .map_err(|e| format!("transcription: {e}"))?;
        Ok(answer.get("text").and_then(Value::as_str).unwrap_or_default().trim().to_string())
    }

    /// `text` spoken aloud, as the provider's audio bytes.
    #[cfg_attr(not(feature = "voice"), allow(dead_code))]
    pub fn speak(&self, text: &str) -> Result<Vec<u8>, String> {
        let url = format!("{}/api/voice/speech", self.base);
        let body = json!({ "text": text });
        let response =
            self.send(|http| http.post(&url).timeout(Duration::from_secs(90)).json(&body))?;
        let mut bytes = Vec::new();
        self.check(response, "speech")?
            .read_to_end(&mut bytes)
            .map_err(|e| format!("speech: {e}"))?;
        Ok(bytes)
    }
}

/// Read an SSE body: `data:` lines up to a blank line are one event. A `:` comment (the server's
/// keep-alive) is skipped.
fn read_stream(body: impl Read, on: &mut impl FnMut(TurnEvent)) -> Result<(), String> {
    let mut data = String::new();
    for line in BufReader::new(body).lines() {
        let line = line.map_err(|e| format!("the reply stream broke off: {e}"))?;
        if line.is_empty() {
            if !data.is_empty() {
                if let Some(event) = interpret(&data) {
                    on(event);
                }
                data.clear();
            }
            continue;
        }
        if let Some(rest) = line.strip_prefix("data:") {
            if !data.is_empty() {
                data.push('\n');
            }
            data.push_str(rest.strip_prefix(' ').unwrap_or(rest));
        }
    }
    if !data.is_empty() {
        if let Some(event) = interpret(&data) {
            on(event);
        }
    }
    Ok(())
}

/// The reserved custom events (ADR 0244) that are something to look at rather than bookkeeping.
const RICH_CUSTOM: [&str; 5] = [
    "ragbits.image",
    "ragbits.artifact",
    "ragbits.reference",
    "ragbits.document_source",
    "ragbits.subagent",
];

fn interpret(data: &str) -> Option<TurnEvent> {
    let event: Value = serde_json::from_str(data).ok()?;
    let text = |key: &str| event.get(key).and_then(Value::as_str).map(str::to_string);
    match event.get("type")?.as_str()? {
        "TEXT_MESSAGE_CONTENT" | "TEXT_MESSAGE_CHUNK" => text("delta").map(TurnEvent::Delta),
        "TEXT_MESSAGE_START" => Some(TurnEvent::MessageStart),
        "TOOL_CALL_START" => {
            Some(TurnEvent::Tool(text("toolCallName").unwrap_or_else(|| "a tool".into())))
        }
        "RUN_ERROR" => {
            Some(TurnEvent::Error(text("message").unwrap_or_else(|| "the turn failed".into())))
        }
        "CUSTOM" => {
            let name = text("name")?;
            if name == "ragbits.desktop_session" {
                event
                    .pointer("/value/id")
                    .and_then(Value::as_str)
                    .map(|id| TurnEvent::Session(id.to_string()))
            } else if name == "ragbits.turn_waiting" {
                Some(TurnEvent::Waiting)
            } else if RICH_CUSTOM.contains(&name.as_str())
                || !(name.starts_with("ragbits.") || name.starts_with("ragbits."))
            {
                // A reserved custom event the card cannot draw, or an extension's turn event
                // (`connections.required`, …) that asks for the web channel's rendering.
                Some(TurnEvent::Content(event.get("value").cloned().unwrap_or(Value::Null)))
            } else {
                None
            }
        }
        "ACTIVITY_SNAPSHOT" => Some(TurnEvent::Rich),
        "RUN_FINISHED"
            if event.pointer("/outcome/type").and_then(Value::as_str) == Some("interrupt") =>
        {
            Some(TurnEvent::Rich)
        }
        _ => None,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn a_server_not_up_yet_is_unreachable_not_refused() {
        // Bind then drop a listener: the port is free, so nothing answers there.
        let port = std::net::TcpListener::bind("127.0.0.1:0").unwrap().local_addr().unwrap().port();
        let server = Server::new(&format!("http://127.0.0.1:{port}"), Credential::None).unwrap();
        assert!(matches!(server.boot_config(), Err(CallError::Unreachable(_))));
    }

    #[test]
    fn a_server_that_answers_no_is_refused() {
        let listener = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        std::thread::spawn(move || {
            use std::io::Write;
            let (mut stream, _) = listener.accept().unwrap();
            let mut request = [0u8; 1024];
            let _ = std::io::Read::read(&mut stream, &mut request);
            let _ = stream.write_all(
                b"HTTP/1.1 404 Not Found\r\ncontent-length: 0\r\nconnection: close\r\n\r\n",
            );
        });
        let server = Server::new(&format!("http://127.0.0.1:{port}"), Credential::None).unwrap();
        assert!(matches!(server.boot_config(), Err(CallError::Refused(_))));
    }

    fn events(stream: &str) -> Vec<TurnEvent> {
        let mut seen = Vec::new();
        read_stream(stream.as_bytes(), &mut |e| {
            seen.push(if matches!(e, TurnEvent::Content(_)) { TurnEvent::Rich } else { e })
        })
        .unwrap();
        seen
    }

    #[test]
    fn a_stream_becomes_the_events_the_figure_shows() {
        let stream = concat!(
            "data: {\"type\":\"RUN_STARTED\",\"threadId\":\"t\",\"runId\":\"r\"}\n\n",
            ": keep-alive\n\n",
            "data: {\"type\":\"TEXT_MESSAGE_START\",\"messageId\":\"m\",\"role\":\"assistant\"}\n\n",
            "data: {\"type\":\"TEXT_MESSAGE_CONTENT\",\"messageId\":\"m\",\"delta\":\"Hel\"}\n\n",
            "data: {\"type\":\"TEXT_MESSAGE_CONTENT\",\"messageId\":\"m\",\"delta\":\"lo\"}\n\n",
            "data: {\"type\":\"TOOL_CALL_START\",\"toolCallId\":\"c\",\"toolCallName\":\"search\"}\n\n",
            "data: {\"type\":\"CUSTOM\",\"name\":\"ragbits.turn_waiting\",\"value\":{}}\n\n",
            "data: {\"type\":\"RUN_ERROR\",\"message\":\"busy\",\"code\":\"conversation_busy\"}\n",
        );
        assert_eq!(
            events(stream),
            vec![
                TurnEvent::MessageStart,
                TurnEvent::Delta("Hel".into()),
                TurnEvent::Delta("lo".into()),
                TurnEvent::Tool("search".into()),
                TurnEvent::Waiting,
                TurnEvent::Error("busy".into()),
            ]
        );
    }

    #[test]
    fn the_boot_config_reads_with_voice_off() {
        let config: BootConfig = serde_json::from_str(
            r#"{"channel":"desktop","title":"Desk","hotkey":"Ctrl+Shift+Space","pets":false,"agent":null,
                "speak_replies":true,"voice":{"enabled":false}}"#,
        )
        .unwrap();
        assert!(!config.voice.enabled && !config.voice.speak && !config.pets);
        assert_eq!(config.title, "Desk");
    }

    #[test]
    fn what_the_card_cannot_show_opens_the_sidebar() {
        let stream = concat!(
            "data: {\"type\":\"CUSTOM\",\"name\":\"ragbits.usage\",\"value\":{}}\n\n",
            "data: {\"type\":\"CUSTOM\",\"name\":\"ragbits.image\",\"value\":{}}\n\n",
            "data: {\"type\":\"CUSTOM\",\"name\":\"connections.required\",\"value\":{}}\n\n",
            "data: {\"type\":\"ACTIVITY_SNAPSHOT\",\"messageId\":\"a\",\"content\":{}}\n\n",
            "data: {\"type\":\"RUN_FINISHED\",\"outcome\":{\"type\":\"success\"}}\n\n",
            "data: {\"type\":\"RUN_FINISHED\",\"outcome\":{\"type\":\"interrupt\",\"interrupts\":[]}}\n\n",
        );
        assert_eq!(events(stream), vec![TurnEvent::Rich; 4]);
    }

    #[test]
    fn a_pet_collection_reads() {
        let pets: PetCollection = serde_json::from_str(
            r#"{"selected":"whale","enabled":false,"completed_turns":3,"active_days":1,
                "pets":[{"id":"rabbit","name":"Rabbit","description":"","unlocked":true,"earned":false}]}"#,
        )
        .unwrap();
        assert!(!pets.enabled && pets.selected == "whale" && pets.pets[0].unlocked);
    }
}
