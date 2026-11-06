import { paint, type PetFrame } from "./petSprites";

/** Fourteen by eighteen pixels, the rabbit's stage: in profile facing right, toward what it holds. */
const BODY = [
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
const EYE_ROW = 11;
const EYE_COL = 10;
type Eye = "open" | "closed" | "look" | "sad";
type Cell = readonly [number, number, string];

const EYES: Record<Eye, string> = { open: "we", closed: "oo", look: "be", sad: "bo" };
const MOUTHS: Record<"smile" | "open" | "frown", Cell[]> = {
  smile: [[13, 12, "o"], [13, 11, "o"], [14, 10, "o"]],
  open: [[13, 12, "o"], [13, 11, "o"], [14, 11, "o"], [14, 12, "o"]],
  frown: [[14, 12, "o"], [13, 11, "o"], [13, 10, "o"]],
};
/** The flipper lies along the flank, or waves up from it: never under the body like a leg. */
const FINS: Record<"down" | "up", Cell[]> = {
  down: [[14, 6, "k"], [15, 5, "k"], [15, 6, "k"], [16, 5, "k"]],
  up: [[13, 6, "k"], [12, 5, "k"], [12, 6, "k"], [11, 4, "k"]],
};
const SPOUT: Cell[] = [[4, 6, "g"], [4, 10, "g"], [5, 7, "g"], [5, 9, "g"], [6, 8, "g"], [7, 8, "g"]];

function whale({
  eye = "open",
  fin = "down",
  spout = false,
  goggles = false,
  mouth = "smile",
}: {
  eye?: Eye;
  fin?: "down" | "up";
  spout?: boolean;
  goggles?: boolean;
  mouth?: keyof typeof MOUTHS;
} = {}): string[] {
  const lens = eye === "closed" ? "o" : "g";
  const face: Cell[] = goggles
    ? [
        [EYE_ROW - 1, EYE_COL - 2, "m"],
        [EYE_ROW, EYE_COL - 1, "m"],
        [EYE_ROW, EYE_COL, lens],
        [EYE_ROW, EYE_COL + 1, lens],
        [EYE_ROW, EYE_COL + 2, "m"],
      ]
    : [
        [EYE_ROW, EYE_COL, EYES[eye][0]],
        [EYE_ROW, EYE_COL + 1, EYES[eye][1]],
      ];
  // A sad whale has a tear under its eye.
  const tear: Cell[] = eye === "sad" ? [[EYE_ROW + 1, EYE_COL, "g"]] : [];
  return paint(BODY, [...face, ...tear, ...MOUTHS[mouth], ...FINS[fin], ...(spout ? SPOUT : [])]);
}

export const WHALE_FRAMES: Record<PetFrame, readonly string[]> = {
  sit: whale(),
  blink: whale({ eye: "closed" }),
  hop: whale({ fin: "up", spout: true, mouth: "open" }),
  happy: whale({ eye: "closed", fin: "up", spout: true }),
  sad: whale({ eye: "sad", mouth: "frown" }),
  dazed: whale({ eye: "closed", mouth: "open" }),
  look: whale({ eye: "look" }),
  lookTap: whale({ eye: "look", fin: "up" }),
  gogglesSit: whale({ goggles: true }),
  gogglesBlink: whale({ goggles: true, eye: "closed" }),
  gogglesHop: whale({ goggles: true, fin: "up", spout: true, mouth: "open" }),
  gogglesHappy: whale({ goggles: true, eye: "closed", fin: "up", spout: true }),
};
/** From the spout down to the flipper: the rest sits in the car. */
export const WHALE_DRIVER = {
  wind: WHALE_FRAMES.hop.slice(4, 17),
  happy: WHALE_FRAMES.happy.slice(4, 17),
};
/** The snout's edge at the mouth: where a held megaphone meets the face. */
export const WHALE_MOUTH = { x: 13, y: 13 };
