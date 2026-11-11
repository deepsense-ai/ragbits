//! The figure in the corner: the person's **pet** where the server runs the `pets` extension and
//! they have not hidden it, else a **symbol** — the project's logo (`symbol_image`) or a plain badge.
//!
//! The pets are the `pets` extension's own pixel art, the same frames the web widget draws
//! (`extensions/rb2-pets/src/rb2/pets/ui/src/petSprites.ts` and `whale.ts`): one character
//! per pixel, `.` transparent, the other letters indexing the palette. A pet the application added
//! to its collection has no frames here and shows as the symbol.

use eframe::egui::{self, Color32, Pos2, Rect, Rounding, Shape, Stroke, TextureHandle, Vec2};

/// What the app is doing, which is how the figure moves.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Mood {
    Idle,
    Listening,
    Thinking,
    Speaking,
    Troubled,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Pet {
    Rabbit,
    Whale,
}

impl Pet {
    /// The pet the `pets` extension names, when the app has its frames.
    pub fn from_id(id: &str) -> Option<Self> {
        match id {
            "rabbit" => Some(Self::Rabbit),
            "whale" => Some(Self::Whale),
            _ => None,
        }
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Figure {
    Pet(Pet),
    Symbol,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum Frame {
    Sit,
    Blink,
    Hop,
    Happy,
    Sad,
    Look,
    LookTap,
}

/// The pets' light palette (`styles/themes/pets.css`); the accent is the widget's default.
fn colour(pixel: char) -> Option<Color32> {
    Some(match pixel {
        'o' | 'e' => Color32::from_rgb(0x17, 0x17, 0x1e),
        'f' => Color32::from_rgb(0xf7, 0xf4, 0xff),
        's' => Color32::from_rgb(0xdd, 0xd5, 0xf8),
        'p' | 'n' => ACCENT,
        'm' => Color32::from_rgb(0xa3, 0xab, 0xbd),
        'd' => Color32::from_rgb(0x5b, 0x64, 0x75),
        'g' => Color32::from_rgb(0xbf, 0xe6, 0xff),
        'w' => Color32::WHITE,
        'b' => Color32::from_rgb(0x27, 0x8d, 0xa8),
        'k' => Color32::from_rgb(0x1a, 0x68, 0x80),
        _ => return None,
    })
}

const ACCENT: Color32 = Color32::from_rgb(0x1b, 0x54, 0xff);

// ---- the rabbit (petSprites.ts) ----

const EARS_UP: [&str; 7] = [
    "...oo....oo...",
    "..ofpo..ofpo..",
    "..ofpo..ofpo..",
    "..ofpo..ofpo..",
    "..ofpo..ofpo..",
    "..offo..offo..",
    "...offooffo...",
];
const EARS_FLARED: [&str; 7] = [
    ".oo........oo.",
    ".ofpo....ofpo.",
    "..ofpo..ofpo..",
    "..ofpo..ofpo..",
    "..ofpo..ofpo..",
    "..offo..offo..",
    "...offooffo...",
];
const EARS_DROOPED: [&str; 7] = [
    "..............",
    "..............",
    "..............",
    "ooo........ooo",
    "ofpoo....oopfo",
    ".ooffo..offoo.",
    "...offooffo...",
];
const HEAD_TOP: &str = "..offffffffo..";
const HEAD: &str = ".offffffffffo.";
const EYES_OPEN: &str = ".offeffffeffo.";
const EYES_CLOSED: &str = ".offoffffoffo.";
const NOSE: &str = ".offffnnffffo.";
const NOSE_BLUSH: &str = ".osfffnnfffso.";
const NOSE_LOOKING_DOWN: &str = ".offefnnfeffo.";
const CHIN: &str = "..offffffffo..";
const BODY: [&str; 3] = [".offffffffffo.", "offsffffffsffo", "offffffffffffo"];
const FEET_SITTING: [&str; 2] = [".ofoofffffoofo", "..oo.ooooo.oo."];
const FEET_TUCKED: [&str; 2] = ["..ooffffffoo..", "....oooooo...."];
const FEET_TAPPING: [&str; 2] = [".ofoofffffoofo", "..oo.ooooo...."];

fn rabbit(ears: &[&str; 7], brow: &str, eyes: &str, nose: &str, feet: &[&str; 2]) -> Vec<String> {
    let mut rows: Vec<&str> = ears.to_vec();
    rows.extend([HEAD_TOP, brow, eyes, nose, CHIN, CHIN]);
    rows.extend(BODY);
    rows.extend(feet);
    rows.into_iter().map(str::to_string).collect()
}

fn rabbit_frame(frame: Frame) -> Vec<String> {
    match frame {
        Frame::Sit => rabbit(&EARS_UP, HEAD, EYES_OPEN, NOSE, &FEET_SITTING),
        Frame::Blink => rabbit(&EARS_UP, HEAD, EYES_CLOSED, NOSE, &FEET_SITTING),
        Frame::Hop => rabbit(&EARS_FLARED, HEAD, EYES_OPEN, NOSE, &FEET_TUCKED),
        Frame::Happy => rabbit(&EARS_FLARED, HEAD, EYES_CLOSED, NOSE_BLUSH, &FEET_SITTING),
        Frame::Sad => rabbit(&EARS_DROOPED, HEAD, EYES_OPEN, NOSE, &FEET_SITTING),
        Frame::Look => rabbit(&EARS_UP, HEAD, HEAD, NOSE_LOOKING_DOWN, &FEET_SITTING),
        Frame::LookTap => rabbit(&EARS_UP, HEAD, HEAD, NOSE_LOOKING_DOWN, &FEET_TAPPING),
    }
}

// ---- the whale (whale.ts) ----

const WHALE_BODY: [&str; 18] = [
    "..............",
    "..............",
    "..............",
    "..............",
    "..............",
    "..............",
    "..............",
    "..............",
    "oo....ooooo...",
    "obo.oobbbbboo.",
    ".obobbbbbbbbo.",
    "..oobbbbbbbbbo",
    "...obbbbbbbbbo",
    "...obbbbbbbbbo",
    "...obbbbbwwwwo",
    "...obbbbwwwwwo",
    "....obbwwwwwo.",
    ".....ooooooo..",
];
const EYE_ROW: usize = 11;
const EYE_COL: usize = 10;
type Cell = (usize, usize, char);
const SMILE: [Cell; 3] = [(13, 12, 'o'), (13, 11, 'o'), (14, 10, 'o')];
const OPEN: [Cell; 4] = [(13, 12, 'o'), (13, 11, 'o'), (14, 11, 'o'), (14, 12, 'o')];
const FROWN: [Cell; 3] = [(14, 12, 'o'), (13, 11, 'o'), (13, 10, 'o')];
const FIN_DOWN: [Cell; 4] = [(14, 6, 'k'), (15, 5, 'k'), (15, 6, 'k'), (16, 5, 'k')];
const FIN_UP: [Cell; 4] = [(13, 6, 'k'), (12, 5, 'k'), (12, 6, 'k'), (11, 4, 'k')];
const SPOUT: [Cell; 6] =
    [(4, 6, 'g'), (4, 10, 'g'), (5, 7, 'g'), (5, 9, 'g'), (6, 8, 'g'), (7, 8, 'g')];

fn whale(eye: &str, fin_up: bool, spout: bool, mouth: &[Cell]) -> Vec<String> {
    let eyes: Vec<char> = match eye {
        "closed" => "oo",
        "look" => "be",
        "sad" => "bo",
        _ => "we",
    }
    .chars()
    .collect();
    let mut cells: Vec<Cell> = vec![(EYE_ROW, EYE_COL, eyes[0]), (EYE_ROW, EYE_COL + 1, eyes[1])];
    if eye == "sad" {
        cells.push((EYE_ROW + 1, EYE_COL, 'g'));
    }
    cells.extend_from_slice(mouth);
    cells.extend_from_slice(if fin_up { &FIN_UP } else { &FIN_DOWN });
    if spout {
        cells.extend_from_slice(&SPOUT);
    }
    paint(&WHALE_BODY, &cells)
}

fn whale_frame(frame: Frame) -> Vec<String> {
    match frame {
        Frame::Sit => whale("open", false, false, &SMILE),
        Frame::Blink => whale("closed", false, false, &SMILE),
        Frame::Hop => whale("open", true, true, &OPEN),
        Frame::Happy => whale("closed", true, true, &SMILE),
        Frame::Sad => whale("sad", false, false, &FROWN),
        Frame::Look => whale("look", false, false, &SMILE),
        Frame::LookTap => whale("look", true, false, &SMILE),
    }
}

/// `rows` with each `(row, col, pixel)` written over it — `paint` in petSprites.ts.
fn paint(rows: &[&str], cells: &[Cell]) -> Vec<String> {
    let mut grid: Vec<Vec<char>> = rows.iter().map(|row| row.chars().collect()).collect();
    for &(y, x, pixel) in cells {
        grid[y][x] = pixel;
    }
    grid.into_iter().map(|row| row.into_iter().collect()).collect()
}

fn frame_for(mood: Mood, t: f32) -> Frame {
    let alternate = |period: f32, a: Frame, b: Frame| {
        if ((t / period) as u32).is_multiple_of(2) {
            a
        } else {
            b
        }
    };
    match mood {
        // Blink for a moment every four seconds.
        Mood::Idle if t % 4.0 < 0.15 => Frame::Blink,
        Mood::Idle | Mood::Listening => Frame::Sit,
        Mood::Thinking => alternate(0.45, Frame::Look, Frame::LookTap),
        Mood::Speaking => alternate(0.3, Frame::Hop, Frame::Happy),
        Mood::Troubled => Frame::Sad,
    }
}

/// Paint the figure into `rect` at `t` seconds since the app started.
pub fn paint_figure(
    painter: &egui::Painter,
    rect: Rect,
    figure: Figure,
    mood: Mood,
    t: f32,
    symbol: Option<&TextureHandle>,
) {
    let center = rect.center();
    let size = rect.width().min(rect.height());
    match figure {
        Figure::Pet(pet) => {
            let frame = frame_for(mood, t);
            let rows = match pet {
                Pet::Rabbit => rabbit_frame(frame),
                Pet::Whale => whale_frame(frame),
            };
            pixels(painter, rect.shrink(size * 0.08), &rows);
        }
        Figure::Symbol => match symbol {
            Some(texture) => {
                let bob = (t * 2.4).sin() * 1.5;
                let area =
                    Rect::from_center_size(center + Vec2::new(0.0, bob), Vec2::splat(size * 0.78));
                let uv = Rect::from_min_max(Pos2::ZERO, Pos2::new(1.0, 1.0));
                painter.image(texture.id(), area, uv, Color32::WHITE);
            }
            None => badge(painter, center, size * 0.34, mood, t),
        },
    }
    mood_marks(painter, center, size * 0.42, mood, t);
}

/// A pixel frame scaled to whole pixels, centred on the bottom of `rect`.
fn pixels(painter: &egui::Painter, rect: Rect, rows: &[String]) {
    let height = rows.len() as f32;
    let width = rows.iter().map(|r| r.chars().count()).max().unwrap_or(1) as f32;
    let px = (rect.width() / width).min(rect.height() / height).floor().max(1.0);
    let origin = Pos2::new(rect.center().x - width * px / 2.0, rect.bottom() - height * px).round();
    for (y, row) in rows.iter().enumerate() {
        for (x, pixel) in row.chars().enumerate() {
            if let Some(fill) = colour(pixel) {
                let min = origin + Vec2::new(x as f32 * px, y as f32 * px);
                painter.rect_filled(Rect::from_min_size(min, Vec2::splat(px)), 0.0, fill);
            }
        }
    }
}

/// The symbol with no logo: a round badge holding a speech bubble.
fn badge(painter: &egui::Painter, center: Pos2, r: f32, mood: Mood, t: f32) {
    let breathe =
        if mood == Mood::Speaking { (t * 8.0).sin() * 0.04 } else { (t * 2.0).sin() * 0.02 };
    let r = r * (1.0 + breathe);
    painter.circle_filled(center + Vec2::new(0.0, r * 0.08), r, Color32::from_black_alpha(45));
    painter.circle_filled(center, r, ACCENT);
    let bubble =
        Rect::from_center_size(center - Vec2::new(0.0, r * 0.08), Vec2::new(r * 1.1, r * 0.78));
    painter.rect_filled(bubble, Rounding::same(r * 0.22), Color32::WHITE);
    let tail = bubble.left_bottom() + Vec2::new(r * 0.22, -1.0);
    painter.add(Shape::convex_polygon(
        vec![tail, tail + Vec2::new(r * 0.28, 0.0), tail + Vec2::new(-r * 0.04, r * 0.26)],
        Color32::WHITE,
        Stroke::NONE,
    ));
    for i in 0..3 {
        let lift = if mood == Mood::Thinking {
            ((t * 4.0 - i as f32 * 0.6).sin() * 0.5 + 0.5) * r * 0.08
        } else {
            0.0
        };
        let dot =
            Pos2::new(bubble.center().x + (i as f32 - 1.0) * r * 0.3, bubble.center().y - lift);
        painter.circle_filled(dot, r * 0.08, ACCENT);
    }
}

fn mood_marks(painter: &egui::Painter, center: Pos2, r: f32, mood: Mood, t: f32) {
    match mood {
        Mood::Listening => {
            let pulse = (t * 4.0).sin() * 0.5 + 0.5;
            let alpha = (120.0 + pulse * 120.0) as u8;
            painter.circle_stroke(
                center,
                r * (1.05 + pulse * 0.1),
                Stroke::new(2.0_f32, Color32::from_rgba_unmultiplied(230, 70, 70, alpha)),
            );
        }
        Mood::Troubled => {
            let mark = center + Vec2::new(r * 0.85, -r * 0.85);
            painter.circle_filled(mark, 7.0, Color32::from_rgb(230, 90, 60));
            let font = egui::FontId::proportional(11.0);
            painter.text(mark, egui::Align2::CENTER_CENTER, "!", font, Color32::WHITE);
        }
        Mood::Idle | Mood::Thinking | Mood::Speaking => {}
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const FRAMES: [Frame; 7] = [
        Frame::Sit,
        Frame::Blink,
        Frame::Hop,
        Frame::Happy,
        Frame::Sad,
        Frame::Look,
        Frame::LookTap,
    ];

    #[test]
    fn every_frame_is_the_pets_fourteen_by_eighteen_stage() {
        for frame in FRAMES {
            for rows in [rabbit_frame(frame), whale_frame(frame)] {
                assert_eq!(rows.len(), 18, "{frame:?}");
                assert!(rows.iter().all(|row| row.chars().count() == 14), "{frame:?}");
                assert!(rows
                    .iter()
                    .flat_map(|r| r.chars())
                    .all(|c| c == '.' || colour(c).is_some()));
            }
        }
    }

    #[test]
    fn the_extensions_pets_are_drawn_and_an_applications_own_is_a_symbol() {
        assert_eq!(Pet::from_id("rabbit"), Some(Pet::Rabbit));
        assert_eq!(Pet::from_id("whale"), Some(Pet::Whale));
        assert_eq!(Pet::from_id("pear"), None);
    }

    #[test]
    fn the_whale_blinks_and_sheds_a_tear_where_the_web_one_does() {
        assert_eq!(&whale_frame(Frame::Blink)[EYE_ROW][EYE_COL..EYE_COL + 2], "oo");
        assert_eq!(whale_frame(Frame::Sad)[EYE_ROW + 1].chars().nth(EYE_COL), Some('g'));
    }
}
