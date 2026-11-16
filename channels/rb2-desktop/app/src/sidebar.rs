//! Native reply sidebar — the conversation panel. Authentication and interactive web content use
//! the person's browser.
use eframe::egui::{self, Color32, Margin, Rounding, Vec2};

use crate::theme::{self, stroke, Weight};

/// A reply too long or too structured for the pad: it opens in the conversation panel and the pad
/// says what it holds (see [`summary`]).
pub fn needs_sidebar(text: &str) -> bool {
    text.chars().count() > 420
        || text.lines().count() > 7
        || blocks(text).iter().any(|block| !matches!(block, Block::Markdown(_)))
}

/// A reply in the light reading weight. Tables and fenced code get the design's own chrome; the rest
/// is CommonMark.
pub fn markdown(ui: &mut egui::Ui, cache: &mut egui_commonmark::CommonMarkCache, text: &str) {
    ui.scope(|ui| {
        let style = ui.style_mut();
        style.text_styles.insert(egui::TextStyle::Body, theme::font(Weight::Light, 14.0));
        style.visuals.override_text_color = Some(theme::READ);
        style.spacing.item_spacing.y = 6.0;
        for block in blocks(text) {
            match block {
                // No file or HTTP image loaders are installed. Server-owned image artifacts use
                // scoped auth.
                Block::Markdown(text) => {
                    egui_commonmark::CommonMarkViewer::new().show(ui, cache, &text);
                }
                Block::Table { header, rows } => table(ui, &header, &rows),
                Block::Code { lang, code } => code_block(ui, &lang, &code),
            }
        }
    });
}

/// A part of a reply, as the panel draws it.
#[derive(Debug, PartialEq)]
pub enum Block {
    Markdown(String),
    Table { header: Vec<String>, rows: Vec<Vec<String>> },
    Code { lang: String, code: String },
}

/// Split a reply into its fenced code blocks, its pipe tables and the Markdown between them.
pub fn blocks(text: &str) -> Vec<Block> {
    let lines: Vec<&str> = text.lines().collect();
    let mut out = Vec::new();
    let mut prose: Vec<&str> = Vec::new();
    let flush = |prose: &mut Vec<&str>, out: &mut Vec<Block>| {
        let joined = prose.join("\n");
        if !joined.trim().is_empty() {
            out.push(Block::Markdown(joined.trim_matches('\n').to_string()));
        }
        prose.clear();
    };
    let mut i = 0;
    while i < lines.len() {
        let line = lines[i].trim_start();
        if let Some(fence) = ["```", "~~~"].into_iter().find(|f| line.starts_with(f)) {
            flush(&mut prose, &mut out);
            let lang = line[fence.len()..].trim().to_string();
            let mut code = Vec::new();
            i += 1;
            while i < lines.len() && !lines[i].trim_start().starts_with(fence) {
                code.push(lines[i]);
                i += 1;
            }
            out.push(Block::Code { lang, code: code.join("\n") });
            i += 1;
            continue;
        }
        if line.starts_with('|') && lines.get(i + 1).is_some_and(|next| is_separator(next)) {
            flush(&mut prose, &mut out);
            let header = cells(line);
            let mut rows = Vec::new();
            i += 2;
            while i < lines.len() && lines[i].trim_start().starts_with('|') {
                rows.push(cells(lines[i]));
                i += 1;
            }
            out.push(Block::Table { header, rows });
            continue;
        }
        prose.push(lines[i]);
        i += 1;
    }
    flush(&mut prose, &mut out);
    out
}

fn is_separator(line: &str) -> bool {
    let line = line.trim();
    line.starts_with('|')
        && line.contains('-')
        && line.chars().all(|c| matches!(c, '|' | '-' | ':' | ' '))
}

fn cells(line: &str) -> Vec<String> {
    let line = line.trim().trim_start_matches('|').trim_end_matches('|');
    line.split('|').map(|cell| cell.trim().replace("**", "").replace('`', "")).collect()
}

/// What the pad says about a reply it leaves to the panel: "Table with 4 rows and a Python
/// example."
pub fn summary(text: &str) -> String {
    let mut parts = Vec::new();
    for block in blocks(text) {
        match block {
            Block::Table { rows, .. } => parts.push(match rows.len() {
                1 => "a table with 1 row".to_string(),
                n => format!("a table with {n} rows"),
            }),
            Block::Code { lang, .. } => parts.push(match language_name(&lang) {
                Some(name) => format!("a {name} example"),
                None => "a code example".to_string(),
            }),
            Block::Markdown(_) => {}
        }
    }
    let Some(first) = parts.first_mut() else {
        return "A longer reply.".to_string();
    };
    *first = capitalise(first.strip_prefix("a ").unwrap_or(first));
    let sentence = match parts.len() {
        1 => parts[0].clone(),
        n => format!("{} and {}", parts[..n - 1].join(", "), parts[n - 1]),
    };
    format!("{sentence}.")
}

fn capitalise(text: &str) -> String {
    let mut chars = text.chars();
    chars.next().map(|c| c.to_uppercase().chain(chars).collect()).unwrap_or_default()
}

fn language_name(lang: &str) -> Option<&'static str> {
    Some(match lang.to_ascii_lowercase().as_str() {
        "py" | "python" => "Python",
        "js" | "javascript" => "JavaScript",
        "ts" | "typescript" => "TypeScript",
        "rs" | "rust" => "Rust",
        "go" => "Go",
        "sh" | "bash" | "shell" | "zsh" => "shell",
        "sql" => "SQL",
        "json" => "JSON",
        "java" => "Java",
        "c" => "C",
        "cpp" | "c++" => "C++",
        "html" => "HTML",
        "css" => "CSS",
        "yaml" | "yml" => "YAML",
        "toml" => "TOML",
        _ => return None,
    })
}

const TOP: Rounding = Rounding { nw: 8.0, ne: 8.0, sw: 0.0, se: 0.0 };

fn table(ui: &mut egui::Ui, header: &[String], rows: &[Vec<String>]) {
    let columns = header.len().max(1);
    egui::Frame::none().stroke(stroke(1.0, theme::SURFACE)).rounding(8.0).show(ui, |ui| {
        ui.spacing_mut().item_spacing = Vec2::ZERO;
        let width = ui.available_width();
        let column = width / columns as f32;
        let row = |ui: &mut egui::Ui, cells: &[String], head: bool| {
            ui.horizontal_top(|ui| {
                for index in 0..columns {
                    let cell = cells.get(index).map(String::as_str).unwrap_or("");
                    let text = if head {
                        theme::text(cell, Weight::SemiBold, 12.0, theme::MUTED)
                    } else if index == 0 {
                        theme::text(cell, Weight::Medium, 13.0, theme::TEXT)
                    } else {
                        theme::text(cell, Weight::Light, 13.0, theme::READ)
                    };
                    ui.allocate_ui_with_layout(
                        Vec2::new(column, 0.0),
                        egui::Layout::top_down(egui::Align::Min),
                        |ui| {
                            egui::Frame::none().inner_margin(Margin::symmetric(10.0, 8.0)).show(
                                ui,
                                |ui| {
                                    ui.set_width((column - 20.0).max(0.0));
                                    ui.add(egui::Label::new(text).wrap());
                                },
                            );
                        },
                    );
                }
            })
            .response
            .rect
        };
        egui::Frame::none().fill(theme::SURFACE).rounding(TOP).show(ui, |ui| {
            ui.set_width(width);
            row(ui, header, true);
        });
        for cells in rows {
            let rect = row(ui, cells, false);
            ui.painter().hline(rect.x_range(), rect.top(), stroke(1.0, theme::SURFACE));
        }
    });
}

fn code_block(ui: &mut egui::Ui, lang: &str, code: &str) {
    egui::Frame::none().stroke(stroke(1.0, theme::SURFACE)).rounding(8.0).show(ui, |ui| {
        ui.spacing_mut().item_spacing = Vec2::ZERO;
        let width = ui.available_width();
        egui::Frame::none()
            .fill(theme::SURFACE)
            .rounding(TOP)
            .inner_margin(Margin { left: 12.0, right: 6.0, top: 4.0, bottom: 4.0 })
            .show(ui, |ui| {
                ui.set_width((width - 18.0).max(0.0));
                ui.horizontal(|ui| {
                    let name = if lang.is_empty() { "code" } else { lang };
                    ui.label(theme::text(name, Weight::Regular, 12.0, theme::MUTED));
                    ui.with_layout(egui::Layout::right_to_left(egui::Align::Center), |ui| {
                        let look = theme::Look {
                            height: 24.0,
                            pad: 8.0,
                            size: 12.0,
                            rounding: 6.0,
                            ..theme::Look::ghost()
                        };
                        let copy = format!("{} Copy", theme::icon::COPY);
                        if theme::button(ui, &copy, look, true).clicked() {
                            ui.ctx().copy_text(code.to_string());
                        }
                    });
                });
            });
        egui::ScrollArea::horizontal().id_salt(code).show(ui, |ui| {
            egui::Frame::none().inner_margin(12.0).show(ui, |ui| {
                ui.add(egui::Label::new(highlight(code)).extend());
            });
        });
    });
}

const KEYWORDS: &[&str] = &[
    "and",
    "as",
    "async",
    "await",
    "break",
    "class",
    "const",
    "continue",
    "def",
    "del",
    "elif",
    "else",
    "enum",
    "except",
    "export",
    "fn",
    "for",
    "from",
    "func",
    "function",
    "if",
    "impl",
    "import",
    "in",
    "interface",
    "is",
    "lambda",
    "let",
    "loop",
    "match",
    "mod",
    "mut",
    "not",
    "or",
    "package",
    "pub",
    "raise",
    "return",
    "select",
    "struct",
    "trait",
    "try",
    "type",
    "use",
    "var",
    "where",
    "while",
    "with",
    "yield",
    "None",
    "True",
    "False",
    "null",
    "true",
    "false",
    "self",
];

/// A light highlight in the design's colours: keywords, calls, numbers and strings, comments.
pub fn highlight(code: &str) -> egui::text::LayoutJob {
    let mut job = egui::text::LayoutJob::default();
    let font = theme::font(Weight::Mono, 12.5);
    let mut push = |text: &str, color: Color32| {
        let format = egui::TextFormat {
            font_id: font.clone(),
            color,
            line_height: Some(20.0),
            ..Default::default()
        };
        job.append(text, 0.0, format);
    };
    for (n, line) in code.split('\n').enumerate() {
        if n > 0 {
            push("\n", theme::TEXT);
        }
        let chars: Vec<(usize, char)> = line.char_indices().collect();
        let end_of = |j: usize| chars.get(j).map_or(line.len(), |(at, _)| *at);
        let mut i = 0;
        while i < chars.len() {
            let (start, c) = chars[i];
            let rest = &line[start..];
            if rest.starts_with('#') || rest.starts_with("//") || rest.starts_with("--") {
                push(rest, theme::COMMENT);
                break;
            }
            let mut j = i + 1;
            let color = if c == '"' || c == '\'' {
                while j < chars.len() && chars[j].1 != c {
                    j += if chars[j].1 == '\\' { 2 } else { 1 };
                }
                j = (j + 1).min(chars.len());
                theme::YELLOW
            } else if c.is_ascii_digit() {
                while j < chars.len()
                    && (chars[j].1.is_alphanumeric() || ".:_".contains(chars[j].1))
                {
                    j += 1;
                }
                theme::YELLOW
            } else if c.is_alphabetic() || c == '_' {
                while j < chars.len() && (chars[j].1.is_alphanumeric() || chars[j].1 == '_') {
                    j += 1;
                }
                if KEYWORDS.contains(&&line[start..end_of(j)]) {
                    theme::WARN
                } else if line[end_of(j)..].starts_with('(') {
                    theme::OK
                } else {
                    theme::TEXT
                }
            } else {
                while j < chars.len()
                    && !chars[j].1.is_alphanumeric()
                    && !"_\"'#/-".contains(chars[j].1)
                {
                    j += 1;
                }
                theme::TEXT
            };
            push(&line[start..end_of(j)], color);
            i = j;
        }
    }
    job
}

pub fn blob_id(value: &serde_json::Value) -> Option<String> {
    let id = value.get("url")?.as_str()?.strip_prefix("/blobs/")?;
    (id.len() == 64 && id.bytes().all(|b| b.is_ascii_hexdigit() && !b.is_ascii_uppercase()))
        .then(|| id.to_string())
}

pub enum Preview {
    Loading,
    Image(egui::TextureHandle),
    Text(String),
    Download,
    Failed(String),
}

impl Preview {
    pub fn from_bytes(
        ctx: &egui::Context,
        id: &str,
        bytes: &[u8],
        mime: &str,
    ) -> Result<Self, String> {
        if mime.starts_with("image/") {
            let reader = image::ImageReader::new(std::io::Cursor::new(bytes))
                .with_guessed_format()
                .map_err(|e| e.to_string())?;
            let (width, height) = reader.into_dimensions().map_err(|e| e.to_string())?;
            if width as u64 * height as u64 > 16_777_216 {
                return Err("Image is too large to preview".into());
            }
            let image = image::load_from_memory(bytes).map_err(|e| e.to_string())?.to_rgba8();
            let size = [image.width() as usize, image.height() as usize];
            let color = egui::ColorImage::from_rgba_unmultiplied(size, image.as_raw());
            return Ok(Self::Image(ctx.load_texture(id, color, egui::TextureOptions::LINEAR)));
        }
        if mime.starts_with("text/")
            || matches!(mime, "application/json" | "application/xml" | "application/yaml")
        {
            let text = String::from_utf8_lossy(&bytes[..bytes.len().min(65_536)]).into_owned();
            return Ok(Self::Text(text));
        }
        Ok(Self::Download)
    }

    pub fn show(&self, ui: &mut egui::Ui) {
        match self {
            Self::Loading => {
                ui.spinner();
            }
            Self::Image(texture) => {
                let size = texture.size_vec2();
                let scale = (ui.available_width() / size.x).min(400.0 / size.y).min(1.0);
                ui.image((texture.id(), size * scale));
            }
            Self::Text(text) => {
                egui::ScrollArea::vertical().max_height(240.0).show(ui, |ui| {
                    ui.add(
                        egui::Label::new(egui::RichText::new(text).monospace())
                            .wrap()
                            .selectable(true),
                    );
                });
            }
            Self::Download => {}
            Self::Failed(error) => {
                ui.label(error);
            }
        }
    }
}

pub fn save_file(name: &str, id: &str, bytes: &[u8]) -> Result<std::path::PathBuf, String> {
    use std::io::Write;
    let dirs = directories::UserDirs::new().ok_or("No user directory is available")?;
    let destination = dirs
        .download_dir()
        .map(std::path::Path::to_path_buf)
        .unwrap_or_else(|| dirs.home_dir().join("Downloads"));
    std::fs::create_dir_all(&destination).map_err(|e| e.to_string())?;
    let name: String = name
        .chars()
        .filter(|c| !c.is_control() && !r#"<>:"/\|?*"#.contains(*c))
        .take(160)
        .collect();
    let name = if name.trim().is_empty() { "artifact" } else { name.trim() };
    for index in 0..100 {
        let prefix = if index == 0 {
            format!("ragbits-{}", &id[..8])
        } else {
            format!("ragbits-{}-{index}", &id[..8])
        };
        let path = destination.join(format!("{prefix}-{name}"));
        match std::fs::OpenOptions::new().write(true).create_new(true).open(&path) {
            Ok(mut file) => {
                if let Err(error) = file.write_all(bytes) {
                    let _ = std::fs::remove_file(&path);
                    return Err(error.to_string());
                }
                return Ok(path);
            }
            Err(error) if error.kind() == std::io::ErrorKind::AlreadyExists => continue,
            Err(error) => return Err(error.to_string()),
        }
    }
    Err("Could not choose a new download filename".into())
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn previews_use_only_server_blob_references() {
        let id = "a".repeat(64);
        assert_eq!(blob_id(&serde_json::json!({"url":format!("/blobs/{id}")})), Some(id));
        for url in [
            "https://other.example/blobs/a",
            "file:///etc/passwd",
            "/blobs/../other",
            "/blobs/abcd",
        ] {
            assert!(blob_id(&serde_json::json!({"url":url})).is_none());
        }
    }

    #[test]
    fn image_and_text_are_rendered_without_a_browser() {
        let ctx = egui::Context::default();
        let mut png = std::io::Cursor::new(Vec::new());
        image::DynamicImage::new_rgb8(3, 2).write_to(&mut png, image::ImageFormat::Png).unwrap();
        assert!(matches!(
            Preview::from_bytes(&ctx, "image", &png.into_inner(), "image/png").unwrap(),
            Preview::Image(_)
        ));
        assert!(
            matches!(Preview::from_bytes(&ctx, "text", b"hello", "text/plain").unwrap(), Preview::Text(text) if text=="hello")
        );
        assert!(Preview::from_bytes(&ctx, "invalid", b"not an image", "image/png").is_err());
    }

    #[test]
    fn a_reply_splits_into_prose_tables_and_code() {
        let reply = "Here:\n\n| Language | Typing |\n|---|:--:|\n| **Python** | Dynamic |\n\
                     | Go | Static |\n\nAnd:\n```python\nprint(1)\n```\nDone.";
        assert_eq!(
            blocks(reply),
            vec![
                Block::Markdown("Here:".into()),
                Block::Table {
                    header: vec!["Language".into(), "Typing".into()],
                    rows: vec![
                        vec!["Python".into(), "Dynamic".into()],
                        vec!["Go".into(), "Static".into()]
                    ],
                },
                Block::Markdown("And:".into()),
                Block::Code { lang: "python".into(), code: "print(1)".into() },
                Block::Markdown("Done.".into()),
            ]
        );
        assert_eq!(summary(reply), "Table with 2 rows and a Python example.");
        assert_eq!(summary(&"word ".repeat(100)), "A longer reply.");
        assert_eq!(summary("```\nx\n```"), "Code example.");
        assert!(needs_sidebar("| a | b |\n|---|---|\n| 1 | 2 |"));
    }

    #[test]
    fn highlighting_keeps_every_character() {
        let code = "for n in range(5):  # squares\n    print(n * 2, 'a\\'b', \"ü\")";
        assert_eq!(highlight(code).text, code);
    }

    #[test]
    fn short_replies_stay_by_the_pet() {
        assert!(!needs_sidebar("The lights are off."));
        assert!(needs_sidebar(&"a".repeat(421)));
        assert!(needs_sidebar("```python\nprint('hello')\n```"));
        assert!(needs_sidebar(&"line\n".repeat(8)));
    }
}
