import type { PetFrame } from "./petSprites";

/** Fourteen by eighteen pixels, the same stage as rabbit, with fins, flukes and a waterspout. */
function whale(
  eyes = "oeo",
  fin = "down",
  spout = false,
  goggles = false,
): string[] {
  return [
    "..............",
    spout ? "...g..g......." : "..............",
    spout ? "....gg........" : "..............",
    "....g.........",
    "....g.........",
    "...oooooo.....",
    "..obbbbbbo....",
    ".obbbbbbbbo...",
    goggles ? ".obbggggbbo..." : `.obb${eyes}bbbo...`,
    ".obbbbbbbbo.oo",
    ".obbbbbbbboobo",
    ".obwwwwwbbbbo.",
    "..owwwwbbbbo..",
    "...oowwooo....",
    fin === "up" ? "..obo..obo...." : "....obbo......",
    fin === "up" ? "...o....o....." : ".....oo.......",
    "..............",
    "..............",
  ];
}
export const WHALE_FRAMES: Record<PetFrame, readonly string[]> = {
  sit: whale(),
  blink: whale("ooo"),
  hop: whale("oeo", "up", true),
  happy: whale("ooo", "up", true),
  sad: whale("oeo"),
  dazed: whale("ooo", "up"),
  look: whale("obo"),
  lookTap: whale("obo", "up"),
  gogglesSit: whale("oeo", "down", false, true),
  gogglesBlink: whale("ooo", "down", false, true),
  gogglesHop: whale("oeo", "up", true, true),
  gogglesHappy: whale("ooo", "up", true, true),
};
export const WHALE_DRIVER = {
  wind: WHALE_FRAMES.hop.slice(3, 15),
  happy: WHALE_FRAMES.happy.slice(3, 15),
};
