//! What the app asks the ragbits server — blocking calls, each run on a worker thread:
//! `GET /api/desktop/config`, `POST /api/desktop/agui` (an AG-UI stream), and the `voice`
//! extension's `POST /api/voice/transcriptions` / `POST /api/voice/speech`.

use std::io::{BufRead, BufReader, Read};
use std::time::Duration;

use reqwest::blocking::{Client, RequestBuilder, Response};
use serde::Deserialize;
use serde_json::{json, Value};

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
}

/// Why `GET /api/desktop/config` gave no config.
#[derive(Debug, Clone, PartialEq)]
pub enum BootError {
    /// Nothing answered — the server is not up yet, or not at that address. Worth asking again.
    Unreachable(String),
    /// The server answered and said no (sign-in, no desktop channel, a bad body).
    Refused(String),
}

pub struct Server {
    base: String,
    token: Option<String>,
    http: Client,
}

impl Server {
    pub fn new(base: &str, token: Option<String>) -> Result<Self, String> {
        let http = Client::builder()
            .connect_timeout(Duration::from_secs(10))
            // A turn streams for as long as the agent works; the short calls set their own.
            .timeout(None::<Duration>)
            .user_agent(concat!("ragbits-desktop/", env!("CARGO_PKG_VERSION")))
            .build()
            .map_err(|e| format!("could not start the HTTP client: {e}"))?;
        Ok(Self { base: base.trim_end_matches('/').to_string(), token, http })
    }

    pub fn base(&self) -> &str {
        &self.base
    }

    fn authorized(&self, request: RequestBuilder) -> RequestBuilder {
        match &self.token {
            Some(token) => request.bearer_auth(token),
            None => request,
        }
    }

    fn check(&self, response: Response, what: &str) -> Result<Response, String> {
        let status = response.status();
        if status.is_success() {
            return Ok(response);
        }
        let detail = response
            .json::<Value>()
            .ok()
            .and_then(|body| body.get("detail").and_then(Value::as_str).map(str::to_string));
        Err(match status.as_u16() {
            401 => "The server did not recognise you — set `token` in config.toml.".to_string(),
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
        })
    }

    fn unreachable(&self, error: reqwest::Error) -> String {
        format!("Could not reach {}: {error}", self.base)
    }

    pub fn boot_config(&self) -> Result<BootConfig, BootError> {
        let request = self
            .http
            .get(format!("{}/api/desktop/config", self.base))
            .timeout(Duration::from_secs(15));
        let response = self
            .authorized(request)
            .send()
            .map_err(|e| BootError::Unreachable(self.unreachable(e)))?;
        self.check(response, "config")
            .and_then(|r| r.json::<BootConfig>().map_err(|e| format!("config: {e}")))
            .map_err(BootError::Refused)
    }

    /// Run one turn of `thread_id` with `text` as the person's message, calling `on` for each event
    /// the figure shows. Returns once the stream ends.
    pub fn run_turn(
        &self,
        thread_id: &str,
        text: &str,
        agent: Option<&str>,
        mut on: impl FnMut(TurnEvent),
    ) -> Result<(), String> {
        let new_id = || uuid::Uuid::new_v4().to_string();
        let mut forwarded = json!({});
        if let Some(agent) = agent {
            forwarded["agent"] = json!(agent);
        }
        let body = json!({
            "threadId": thread_id,
            "runId": new_id(),
            "state": {},
            "messages": [{"id": new_id(), "role": "user", "content": text}],
            "tools": [],
            "context": [],
            "forwardedProps": forwarded,
        });
        let request = self
            .http
            .post(format!("{}/api/desktop/agui", self.base))
            .header("Accept", "text/event-stream")
            .json(&body);
        let response = self.authorized(request).send().map_err(|e| self.unreachable(e))?;
        let response = self.check(response, "turn")?;
        read_stream(response, &mut on)
    }

    /// The pet the person chose in the `pets` extension, or `None` when they hid it.
    pub fn my_pet(&self) -> Result<Option<String>, String> {
        let request =
            self.http.get(format!("{}/api/pets", self.base)).timeout(Duration::from_secs(15));
        let response = self.authorized(request).send().map_err(|e| self.unreachable(e))?;
        let answer: Value =
            self.check(response, "pets")?.json().map_err(|e| format!("pets: {e}"))?;
        Ok(pet_shown(&answer))
    }

    /// What was said in a WAV recording.
    #[cfg_attr(not(feature = "voice"), allow(dead_code))]
    pub fn transcribe(&self, wav: Vec<u8>) -> Result<String, String> {
        let request = self
            .http
            .post(format!("{}/api/voice/transcriptions", self.base))
            .header("Content-Type", "audio/wav")
            .timeout(Duration::from_secs(90))
            .body(wav);
        let response = self.authorized(request).send().map_err(|e| self.unreachable(e))?;
        let answer: Value = self
            .check(response, "transcription")?
            .json()
            .map_err(|e| format!("transcription: {e}"))?;
        Ok(answer.get("text").and_then(Value::as_str).unwrap_or_default().trim().to_string())
    }

    /// `text` spoken aloud, as the provider's audio bytes.
    #[cfg_attr(not(feature = "voice"), allow(dead_code))]
    pub fn speak(&self, text: &str) -> Result<Vec<u8>, String> {
        let request = self
            .http
            .post(format!("{}/api/voice/speech", self.base))
            .timeout(Duration::from_secs(90))
            .json(&json!({ "text": text }));
        let response = self.authorized(request).send().map_err(|e| self.unreachable(e))?;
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

/// The pet `GET /api/pets` says the person shows: `selected`, unless they switched it off.
fn pet_shown(collection: &Value) -> Option<String> {
    if collection.get("enabled").and_then(Value::as_bool) == Some(false) {
        return None;
    }
    Some(collection.get("selected").and_then(Value::as_str).unwrap_or("rabbit").to_string())
}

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
        "CUSTOM" if text("name").as_deref() == Some("ragbits.turn_waiting") => {
            Some(TurnEvent::Waiting)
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
        let server = Server::new(&format!("http://127.0.0.1:{port}"), None).unwrap();
        assert!(matches!(server.boot_config(), Err(BootError::Unreachable(_))));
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
        let server = Server::new(&format!("http://127.0.0.1:{port}"), None).unwrap();
        assert!(matches!(server.boot_config(), Err(BootError::Refused(_))));
    }

    fn events(stream: &str) -> Vec<TurnEvent> {
        let mut seen = Vec::new();
        read_stream(stream.as_bytes(), &mut |e| seen.push(e)).unwrap();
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
    fn a_hidden_pet_is_no_pet() {
        assert_eq!(
            pet_shown(&json!({"selected": "whale", "enabled": true})).as_deref(),
            Some("whale")
        );
        assert_eq!(pet_shown(&json!({"selected": "whale", "enabled": false})), None);
    }
}
