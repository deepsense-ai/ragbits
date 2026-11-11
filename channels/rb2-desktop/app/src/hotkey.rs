//! The hotkey's spelling — modifiers then one key, joined by `+` (`Ctrl+Shift+Space`) — the same
//! grammar `ragbits_desktop.validate_hotkey` checks on the server.

use eframe::egui;
use global_hotkey::hotkey::{Code, HotKey, Modifiers};

pub const DEFAULT_HOTKEY: &str = "Ctrl+Shift+Space";

pub fn parse(spec: &str) -> Result<HotKey, String> {
    let parts: Vec<&str> = spec.split('+').map(str::trim).collect();
    if parts.len() < 2 || parts.iter().any(|p| p.is_empty()) {
        return Err(format!(
            "hotkey {spec:?} must be modifiers and one key joined by '+', e.g. {DEFAULT_HOTKEY:?}"
        ));
    }
    let (key, modifiers) = parts.split_last().expect("at least two parts");
    let mut mods = Modifiers::empty();
    for modifier in modifiers {
        mods |= match modifier.to_ascii_lowercase().as_str() {
            "ctrl" | "control" => Modifiers::CONTROL,
            "shift" => Modifiers::SHIFT,
            "alt" | "option" => Modifiers::ALT,
            "super" | "cmd" | "command" | "meta" => Modifiers::SUPER,
            other => return Err(format!("hotkey {spec:?}: {other:?} is not a modifier")),
        };
    }
    Ok(HotKey::new(
        Some(mods),
        key_code(key).ok_or_else(|| format!("hotkey {spec:?}: {key:?} is not a key"))?,
    ))
}

/// The spelling of a key combination pressed on the setup screen, or `None` while it is not one the
/// app can bind — no modifier yet, or a key outside the grammar. `Escape` is never offered: it hides
/// the pad.
pub fn from_egui(modifiers: egui::Modifiers, key: egui::Key) -> Option<String> {
    let name = match key {
        egui::Key::Space => "Space".to_string(),
        egui::Key::Enter => "Enter".to_string(),
        egui::Key::Tab => "Tab".to_string(),
        egui::Key::Backtick => "Backquote".to_string(),
        egui::Key::Slash => "Slash".to_string(),
        egui::Key::Period => "Period".to_string(),
        egui::Key::Comma => "Comma".to_string(),
        other => {
            let name = other.name();
            let single = name.len() == 1 && name.chars().all(|c| c.is_ascii_alphanumeric());
            let function = name.strip_prefix('F').is_some_and(|n| n.parse::<u8>().is_ok());
            if !(single || function) {
                return None;
            }
            name.to_string()
        }
    };
    let mut parts = Vec::new();
    if modifiers.ctrl {
        parts.push("Ctrl");
    }
    if modifiers.alt {
        parts.push("Alt");
    }
    if modifiers.shift {
        parts.push("Shift");
    }
    // On macOS ⌘ is `mac_cmd`; elsewhere egui never sets it, and the Super key is not reported.
    if modifiers.mac_cmd {
        parts.push("Cmd");
    }
    if parts.is_empty() {
        return None;
    }
    let spec = format!("{}+{name}", parts.join("+"));
    parse(&spec).ok().map(|_| spec)
}

fn key_code(key: &str) -> Option<Code> {
    let key = key.to_ascii_lowercase();
    let code = match key.as_str() {
        "space" => Code::Space,
        "enter" => Code::Enter,
        "escape" => Code::Escape,
        "tab" => Code::Tab,
        "backquote" => Code::Backquote,
        "slash" => Code::Slash,
        "period" => Code::Period,
        "comma" => Code::Comma,
        _ => return single(&key).or_else(|| function(&key)),
    };
    Some(code)
}

fn single(key: &str) -> Option<Code> {
    let mut chars = key.chars();
    let (Some(c), None) = (chars.next(), chars.next()) else { return None };
    const LETTERS: [Code; 26] = [
        Code::KeyA,
        Code::KeyB,
        Code::KeyC,
        Code::KeyD,
        Code::KeyE,
        Code::KeyF,
        Code::KeyG,
        Code::KeyH,
        Code::KeyI,
        Code::KeyJ,
        Code::KeyK,
        Code::KeyL,
        Code::KeyM,
        Code::KeyN,
        Code::KeyO,
        Code::KeyP,
        Code::KeyQ,
        Code::KeyR,
        Code::KeyS,
        Code::KeyT,
        Code::KeyU,
        Code::KeyV,
        Code::KeyW,
        Code::KeyX,
        Code::KeyY,
        Code::KeyZ,
    ];
    const DIGITS: [Code; 10] = [
        Code::Digit0,
        Code::Digit1,
        Code::Digit2,
        Code::Digit3,
        Code::Digit4,
        Code::Digit5,
        Code::Digit6,
        Code::Digit7,
        Code::Digit8,
        Code::Digit9,
    ];
    match c {
        'a'..='z' => Some(LETTERS[(c as u8 - b'a') as usize]),
        '0'..='9' => Some(DIGITS[(c as u8 - b'0') as usize]),
        _ => None,
    }
}

fn function(key: &str) -> Option<Code> {
    const KEYS: [Code; 24] = [
        Code::F1,
        Code::F2,
        Code::F3,
        Code::F4,
        Code::F5,
        Code::F6,
        Code::F7,
        Code::F8,
        Code::F9,
        Code::F10,
        Code::F11,
        Code::F12,
        Code::F13,
        Code::F14,
        Code::F15,
        Code::F16,
        Code::F17,
        Code::F18,
        Code::F19,
        Code::F20,
        Code::F21,
        Code::F22,
        Code::F23,
        Code::F24,
    ];
    let n: usize = key.strip_prefix('f')?.parse().ok()?;
    (1..=24).contains(&n).then(|| KEYS[n - 1])
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_default_parses() {
        let hotkey = parse(DEFAULT_HOTKEY).unwrap();
        assert_eq!(hotkey, HotKey::new(Some(Modifiers::CONTROL | Modifiers::SHIFT), Code::Space));
    }

    #[test]
    fn keys_and_modifiers_are_case_insensitive() {
        assert_eq!(parse("super + f12").unwrap(), HotKey::new(Some(Modifiers::SUPER), Code::F12));
        assert_eq!(parse("Alt+K").unwrap(), HotKey::new(Some(Modifiers::ALT), Code::KeyK));
        assert_eq!(parse("Ctrl+7").unwrap(), HotKey::new(Some(Modifiers::CONTROL), Code::Digit7));
    }

    #[test]
    fn a_pressed_combination_is_spelled_as_the_server_spells_it() {
        let ctrl_shift = egui::Modifiers { ctrl: true, shift: true, ..Default::default() };
        assert_eq!(from_egui(ctrl_shift, egui::Key::Space).as_deref(), Some("Ctrl+Shift+Space"));
        let alt = egui::Modifiers { alt: true, ..Default::default() };
        assert_eq!(from_egui(alt, egui::Key::K).as_deref(), Some("Alt+K"));
        assert_eq!(from_egui(alt, egui::Key::F12).as_deref(), Some("Alt+F12"));
        assert_eq!(from_egui(egui::Modifiers::default(), egui::Key::K), None);
        assert_eq!(from_egui(alt, egui::Key::ArrowUp), None);
    }

    #[test]
    fn what_the_server_refuses_the_app_refuses() {
        for wrong in
            ["space", "Ctrl+", "Ctrl+Shift+Hyper", "Hyper+K", "Ctrl+PageUpDown", "Ctrl+F25"]
        {
            assert!(parse(wrong).is_err(), "{wrong}");
        }
    }
}
