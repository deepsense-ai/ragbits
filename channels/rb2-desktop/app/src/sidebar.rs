//! Native reply sidebar. Authentication and interactive web content use the person's browser.
use eframe::egui;

pub fn needs_sidebar(text: &str) -> bool {
    text.chars().count() > 420 || text.lines().count() > 7 || text.contains("```")
}

pub fn markdown(ui: &mut egui::Ui, cache: &mut egui_commonmark::CommonMarkCache, text: &str) {
    // No file or HTTP image loaders are installed. Server-owned image artifacts use scoped auth.
    egui_commonmark::CommonMarkViewer::new().show(ui, cache, text);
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
    fn short_replies_stay_by_the_pet() {
        assert!(!needs_sidebar("The lights are off."));
        assert!(needs_sidebar(&"a".repeat(421)));
        assert!(needs_sidebar("```python\nprint('hello')\n```"));
        assert!(needs_sidebar(&"line\n".repeat(8)));
    }
}
