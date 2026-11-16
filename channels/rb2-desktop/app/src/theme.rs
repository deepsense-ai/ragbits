//! The app's look, on the deepsense.ai design system: Outfit for text, JetBrains Mono for keys and
//! code, Phosphor Light for icons, dark neutral surfaces and one blue for primary actions.
//!
//! The fonts ship inside the binary (`assets/fonts`, SIL Open Font License); the icons come with
//! `egui-phosphor` and sit in every font family, so an icon constant can be written in any label.

use eframe::egui::{
    self, Color32, FontData, FontDefinitions, FontFamily, FontId, Margin, Response, Rounding,
    Sense, Shadow, Stroke, TextStyle, Ui, Vec2, WidgetText,
};

pub use egui_phosphor::light as icon;

/// Window and card surface.
pub const BG: Color32 = Color32::from_rgb(0x1a, 0x1a, 0x1a);
/// Separators, input fields, hovered ghost buttons.
pub const SURFACE: Color32 = Color32::from_rgb(0x33, 0x33, 0x33);
/// Field and outlined-button borders; the idle send button.
pub const LINE: Color32 = Color32::from_rgb(0x44, 0x44, 0x44);
pub const TEXT: Color32 = Color32::WHITE;
/// A reply's text.
pub const READ: Color32 = Color32::from_rgb(0xee, 0xee, 0xee);
pub const SOFT: Color32 = Color32::from_rgb(0xcc, 0xcc, 0xcc);
pub const MUTED: Color32 = Color32::from_rgb(0xaa, 0xaa, 0xaa);
pub const BLUE: Color32 = Color32::from_rgb(0x1b, 0x54, 0xff);
pub const BLUE_DARK: Color32 = Color32::from_rgb(0x00, 0x37, 0x81);
pub const OK: Color32 = Color32::from_rgb(0x4a, 0xb9, 0xa8);
pub const WARN: Color32 = Color32::from_rgb(0xff, 0x96, 0x01);
pub const YELLOW: Color32 = Color32::from_rgb(0xff, 0xc4, 0x24);
pub const COMMENT: Color32 = Color32::from_rgb(0xa0, 0xb3, 0xc0);

/// The blue at 12% over the window surface — a chosen card, the hotkey capture box. Mixed here
/// rather than blended: egui blends in gamma space, which makes a translucent blue far louder.
pub fn blue_tint() -> Color32 {
    Color32::from_rgb(0x1a, 0x21, 0x35)
}

/// A focused field's ring: the blue at 25% over the window surface.
pub fn blue_glow() -> Color32 {
    Color32::from_rgb(0x1a, 0x29, 0x53)
}

/// A line of `width` in `color`.
pub fn stroke(width: f32, color: Color32) -> Stroke {
    Stroke { width, color }
}

pub fn card_shadow() -> Shadow {
    Shadow {
        offset: Vec2::new(0.0, 8.0),
        blur: 24.0,
        spread: 0.0,
        color: Color32::from_black_alpha(110),
    }
}

/// Outfit's weights and the mono face, as font families.
#[derive(Debug, Clone, Copy)]
pub enum Weight {
    Light,
    Regular,
    Medium,
    SemiBold,
    Mono,
    MonoMedium,
}

impl Weight {
    fn family(self) -> FontFamily {
        match self {
            Self::Regular => FontFamily::Proportional,
            Self::Mono => FontFamily::Monospace,
            other => FontFamily::Name(other.name().into()),
        }
    }

    fn name(self) -> &'static str {
        match self {
            Self::Light => "outfit-light",
            Self::Regular => "outfit-regular",
            Self::Medium => "outfit-medium",
            Self::SemiBold => "outfit-semibold",
            Self::Mono => "mono-regular",
            Self::MonoMedium => "mono-medium",
        }
    }
}

pub fn font(weight: Weight, size: f32) -> FontId {
    FontId::new(size, weight.family())
}

/// Text in one weight, size and colour.
pub fn text(text: impl Into<String>, weight: Weight, size: f32, color: Color32) -> egui::RichText {
    egui::RichText::new(text).font(font(weight, size)).color(color)
}

/// Install the fonts and the visuals on `ctx`.
pub fn install(ctx: &egui::Context) {
    ctx.set_fonts(fonts());
    ctx.style_mut(|style| {
        style.text_styles = [
            (TextStyle::Small, font(Weight::Regular, 12.0)),
            (TextStyle::Body, font(Weight::Regular, 14.0)),
            (TextStyle::Button, font(Weight::Regular, 13.0)),
            (TextStyle::Heading, font(Weight::SemiBold, 18.0)),
            (TextStyle::Monospace, font(Weight::Mono, 12.5)),
        ]
        .into();
        style.spacing.item_spacing = Vec2::new(8.0, 8.0);
        style.spacing.button_padding = Vec2::new(10.0, 4.0);
        style.spacing.interact_size.y = 28.0;
        style.spacing.scroll = egui::style::ScrollStyle::floating();
        style.spacing.scroll.floating_allocated_width = 0.0;
        style.spacing.scroll.bar_width = 6.0;
        let v = &mut style.visuals;
        *v = egui::Visuals::dark();
        v.window_fill = BG;
        v.panel_fill = Color32::TRANSPARENT;
        v.window_stroke = stroke(1.0, SURFACE);
        v.window_rounding = Rounding::same(12.0);
        v.window_shadow = card_shadow();
        v.popup_shadow = card_shadow();
        v.extreme_bg_color = SURFACE;
        v.faint_bg_color = SURFACE;
        v.code_bg_color = SURFACE;
        v.hyperlink_color = Color32::from_rgb(0x6b, 0x8f, 0xff);
        v.warn_fg_color = WARN;
        v.error_fg_color = WARN;
        v.selection.bg_fill = Color32::from_rgba_unmultiplied(0x1b, 0x54, 0xff, 110);
        v.selection.stroke = stroke(1.0, TEXT);
        v.text_cursor.stroke = stroke(1.5, TEXT);
        let w = &mut v.widgets;
        w.noninteractive.bg_stroke = stroke(1.0, SURFACE);
        w.noninteractive.fg_stroke = stroke(1.0, READ);
        w.noninteractive.bg_fill = BG;
        for (state, fill, fg) in [
            (&mut w.inactive, Color32::TRANSPARENT, SOFT),
            (&mut w.hovered, SURFACE, TEXT),
            (&mut w.active, LINE, TEXT),
            (&mut w.open, SURFACE, TEXT),
        ] {
            state.bg_fill = fill;
            state.weak_bg_fill = fill;
            state.fg_stroke = stroke(1.0, fg);
            state.bg_stroke = Stroke::NONE;
            state.rounding = Rounding::same(8.0);
            state.expansion = 0.0;
        }
    });
}

fn fonts() -> FontDefinitions {
    let mut fonts = FontDefinitions::default();
    let faces: [(Weight, &'static [u8]); 6] = [
        (Weight::Light, include_bytes!("../assets/fonts/Outfit-Light.ttf")),
        (Weight::Regular, include_bytes!("../assets/fonts/Outfit-Regular.ttf")),
        (Weight::Medium, include_bytes!("../assets/fonts/Outfit-Medium.ttf")),
        (Weight::SemiBold, include_bytes!("../assets/fonts/Outfit-SemiBold.ttf")),
        (Weight::Mono, include_bytes!("../assets/fonts/JetBrainsMono-Regular.ttf")),
        (Weight::MonoMedium, include_bytes!("../assets/fonts/JetBrainsMono-Medium.ttf")),
    ];
    // egui's own fonts stay behind as fallbacks for what Outfit lacks (other scripts, emoji).
    let fallback_text = fonts.families[&FontFamily::Proportional].clone();
    let fallback_mono = fonts.families[&FontFamily::Monospace].clone();
    fonts.font_data.insert("phosphor".into(), egui_phosphor::Variant::Light.font_data());
    for (weight, bytes) in faces {
        fonts.font_data.insert(weight.name().into(), FontData::from_static(bytes));
        let mono = matches!(weight, Weight::Mono | Weight::MonoMedium);
        let mut chain = vec![weight.name().to_string(), "phosphor".to_string()];
        chain.extend(if mono { fallback_mono.clone() } else { fallback_text.clone() });
        fonts.families.insert(weight.family(), chain);
    }
    fonts
}

// ---- widgets ----

/// How a [`button`] looks.
#[derive(Clone, Copy)]
pub struct Look {
    pub fill: Color32,
    pub hover_fill: Color32,
    pub stroke: Color32,
    pub color: Color32,
    pub hover_color: Color32,
    pub height: f32,
    pub pad: f32,
    pub rounding: f32,
    pub font: Weight,
    pub size: f32,
    /// Extra room before the label, for a mark painted there.
    pub lead: f32,
}

impl Look {
    /// Borderless and muted, a surface on hover: Quit, Sign out, Change.
    pub fn ghost() -> Self {
        Self {
            fill: Color32::TRANSPARENT,
            hover_fill: SURFACE,
            stroke: Color32::TRANSPARENT,
            color: MUTED,
            hover_color: TEXT,
            height: 28.0,
            pad: 10.0,
            rounding: 8.0,
            font: Weight::Regular,
            size: 13.0,
            lead: 0.0,
        }
    }

    /// Outlined: Connect, Check.
    pub fn outline() -> Self {
        Self {
            stroke: LINE,
            color: TEXT,
            height: 36.0,
            pad: 14.0,
            font: Weight::Medium,
            ..Self::ghost()
        }
    }

    /// The one blue action of a view.
    pub fn primary() -> Self {
        Self {
            fill: BLUE,
            hover_fill: BLUE_DARK,
            color: TEXT,
            hover_color: TEXT,
            height: 32.0,
            pad: 14.0,
            font: Weight::SemiBold,
            ..Self::ghost()
        }
    }

    pub fn height(self, height: f32) -> Self {
        Self { height, ..self }
    }

    pub fn pill(self) -> Self {
        Self { rounding: self.height / 2.0, ..self }
    }

    pub fn sized(self, size: f32) -> Self {
        Self { size, ..self }
    }
}

/// A button painted to `look`; dimmed and inert when `enabled` is false.
pub fn button(ui: &mut Ui, label: &str, look: Look, enabled: bool) -> Response {
    let galley = WidgetText::from(text(label, look.font, look.size, look.color)).into_galley(
        ui,
        Some(egui::TextWrapMode::Extend),
        f32::INFINITY,
        TextStyle::Button,
    );
    let size = Vec2::new(galley.size().x + 2.0 * look.pad + look.lead, look.height);
    let sense = if enabled { Sense::click() } else { Sense::hover() };
    let (rect, response) = ui.allocate_exact_size(size, sense);
    if ui.is_rect_visible(rect) {
        let hovered = enabled && response.hovered();
        let fade = |c: Color32| if enabled { c } else { c.gamma_multiply(0.4) };
        let fill = if hovered { look.hover_fill } else { look.fill };
        ui.painter().rect(
            rect,
            look.rounding,
            fade(fill),
            stroke(if look.stroke.a() > 0 { 1.0 } else { 0.0 }, fade(look.stroke)),
        );
        let color = fade(if hovered { look.hover_color } else { look.color });
        let pos = rect.center() - galley.size() / 2.0 + Vec2::new(look.lead / 2.0, 0.0);
        ui.painter().galley(pos, galley, color);
    }
    if enabled {
        response.on_hover_cursor(egui::CursorIcon::PointingHand)
    } else {
        response
    }
}

/// A square icon button: muted, a surface and white on hover.
pub fn icon_button(ui: &mut Ui, glyph: &str, tooltip: &str) -> Response {
    let look = Look { pad: 0.0, size: 16.0, ..Look::ghost() };
    let (rect, response) = ui.allocate_exact_size(Vec2::splat(look.height), Sense::click());
    if ui.is_rect_visible(rect) {
        let hovered = response.hovered();
        if hovered {
            ui.painter().rect_filled(rect, look.rounding, SURFACE);
        }
        ui.painter().text(
            rect.center(),
            egui::Align2::CENTER_CENTER,
            glyph,
            font(Weight::Regular, look.size),
            if hovered { TEXT } else { MUTED },
        );
    }
    response.on_hover_cursor(egui::CursorIcon::PointingHand).on_hover_text(tooltip)
}

/// A single-line field on the surface, its border blue while it has focus.
pub fn field(ui: &mut Ui, edit: egui::TextEdit<'_>, id: egui::Id, height: f32) -> Response {
    let focused = ui.memory(|m| m.has_focus(id));
    let frame = egui::Frame::none()
        .fill(SURFACE)
        .stroke(stroke(1.0, if focused { BLUE } else { LINE }))
        .rounding(8.0)
        .inner_margin(Margin::symmetric(12.0, 0.0));
    let inner = frame.show(ui, |ui| {
        let edit = edit
            .id(id)
            .frame(false)
            .font(font(Weight::Regular, 13.0))
            .text_color(TEXT)
            .vertical_align(egui::Align::Center);
        ui.add_sized([ui.available_width(), height - 2.0], edit)
    });
    if focused {
        ui.painter().rect_stroke(inner.response.rect.expand(2.0), 10.0, stroke(3.0, blue_glow()));
    }
    inner.inner
}

/// A switch, blue when on.
pub fn toggle(ui: &mut Ui, on: &mut bool, enabled: bool) -> Response {
    let size = Vec2::new(34.0, 20.0);
    let sense = if enabled { Sense::click() } else { Sense::hover() };
    let (rect, mut response) = ui.allocate_exact_size(size, sense);
    if response.clicked() {
        *on = !*on;
        response.mark_changed();
    }
    let how_on = ui.ctx().animate_bool(response.id, *on);
    let fade = |c: Color32| if enabled { c } else { c.gamma_multiply(0.4) };
    let fill = lerp(LINE, BLUE, how_on);
    ui.painter().rect_filled(rect, 10.0, fade(fill));
    let knob = egui::pos2(rect.left() + 10.0 + how_on * 14.0, rect.center().y);
    ui.painter().circle_filled(knob, 8.0, fade(lerp(MUTED, TEXT, how_on)));
    if enabled {
        response.on_hover_cursor(egui::CursorIcon::PointingHand)
    } else {
        response
    }
}

fn lerp(a: Color32, b: Color32, t: f32) -> Color32 {
    let mix = |x: u8, y: u8| (x as f32 + (y as f32 - x as f32) * t).round() as u8;
    Color32::from_rgb(mix(a.r(), b.r()), mix(a.g(), b.g()), mix(a.b(), b.b()))
}

/// A segmented control over `options` (value, label).
pub fn segmented(ui: &mut Ui, value: &mut String, options: &[(&str, &str)]) {
    egui::Frame::none().fill(SURFACE).rounding(8.0).inner_margin(3.0).show(ui, |ui| {
        ui.horizontal(|ui| {
            ui.spacing_mut().item_spacing.x = 2.0;
            for (key, label) in options {
                let chosen = value == key;
                let look = Look {
                    fill: if chosen { BLUE } else { Color32::TRANSPARENT },
                    hover_fill: if chosen { BLUE } else { LINE },
                    color: if chosen { TEXT } else { SOFT },
                    hover_color: TEXT,
                    height: 28.0,
                    pad: 12.0,
                    rounding: 6.0,
                    font: if chosen { Weight::Medium } else { Weight::Regular },
                    ..Look::ghost()
                };
                if button(ui, label, look, true).clicked() {
                    *value = key.to_string();
                }
            }
        });
    });
}

/// One key of a shortcut, as a keycap.
pub fn keycap(ui: &mut Ui, key: &str) {
    let galley = WidgetText::from(text(key, Weight::MonoMedium, 12.0, TEXT)).into_galley(
        ui,
        Some(egui::TextWrapMode::Extend),
        f32::INFINITY,
        TextStyle::Monospace,
    );
    let size = galley.size() + Vec2::new(16.0, 11.0);
    let (rect, _) = ui.allocate_exact_size(size, Sense::hover());
    let painter = ui.painter();
    painter.rect(rect, 6.0, LINE, Stroke::NONE);
    painter.rect(
        egui::Rect::from_min_max(rect.min, rect.max - Vec2::new(0.0, 1.0)),
        6.0,
        SURFACE,
        stroke(1.0, LINE),
    );
    painter.galley(rect.center() - galley.size() / 2.0 - Vec2::new(0.0, 0.5), galley, TEXT);
}

/// A line with a leading icon: a status, a warning.
pub fn notice(ui: &mut Ui, glyph: &str, message: &str, color: Color32) -> Response {
    ui.horizontal_top(|ui| {
        ui.spacing_mut().item_spacing.x = 6.0;
        ui.label(text(glyph, Weight::Regular, 16.0, color));
        ui.add(egui::Label::new(text(message, Weight::Regular, 13.0, color)).wrap());
    })
    .response
}

/// Three dots that pulse while the agent works.
pub fn thinking_dots(ui: &mut Ui, t: f32) {
    let (rect, _) = ui.allocate_exact_size(Vec2::new(26.0, 16.0), Sense::hover());
    for i in 0..3 {
        let phase = (t * 4.0 - i as f32 * 0.7).sin() * 0.5 + 0.5;
        let alpha = 0.3 + 0.7 * phase;
        let center = egui::pos2(rect.left() + 3.0 + i as f32 * 10.0, rect.center().y);
        ui.painter().circle_filled(center, 3.0, BLUE.gamma_multiply(alpha));
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;

    #[test]
    fn every_weight_has_its_face_then_the_icons() {
        let fonts = fonts();
        for weight in [Weight::Light, Weight::Medium, Weight::SemiBold, Weight::MonoMedium] {
            let chain = &fonts.families[&FontFamily::Name(Arc::from(weight.name()))];
            assert_eq!(chain[0], weight.name());
            assert_eq!(chain[1], "phosphor");
        }
        assert_eq!(fonts.families[&FontFamily::Proportional][0], "outfit-regular");
        assert_eq!(fonts.families[&FontFamily::Monospace][0], "mono-regular");
    }
}
