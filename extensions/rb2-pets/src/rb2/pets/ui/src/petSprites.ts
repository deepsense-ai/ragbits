/**
 * Pixel-art frames for the Ragbits rabbit and the props it carries. One character per pixel;
 * `.` is transparent and the other letters index `PET_PALETTE`, whose values are CSS custom
 * properties so the rabbit takes the widget theme's ink and accent.
 */
export const PET_PALETTE = {
  b: "var(--ragbits-pet-ocean)",
  o: "var(--ragbits-pet-outline)",
  f: "var(--ragbits-pet-fur)",
  s: "var(--ragbits-pet-shade)",
  p: "var(--ragbits-pet-accent)",
  e: "var(--ragbits-pet-eye)",
  n: "var(--ragbits-pet-accent)",
  m: "var(--ragbits-pet-metal)",
  d: "var(--ragbits-pet-metal-dark)",
  g: "var(--ragbits-pet-glass)",
  l: "var(--ragbits-pet-liquid)",
  y: "var(--ragbits-pet-gold)",
  w: "var(--ragbits-pet-white)",
  t: "var(--ragbits-pet-tyre)",
  r: "var(--ragbits-pet-bug)",
  k: "var(--ragbits-pet-ocean-deep)",
  v: "var(--ragbits-pet-pear)",
  c: "var(--ragbits-pet-pear-flesh)",
  j: "var(--ragbits-pet-leaf)",
  h: "var(--ragbits-pet-bark)",
  a: "var(--ragbits-pet-badger)",
  z: "var(--ragbits-pet-badger-dark)",
  u: "var(--ragbits-pet-skin)",
  x: "var(--ragbits-pet-robe)",
  i: "var(--ragbits-pet-robe-deep)",
} as const;

export type PetPixel = keyof typeof PET_PALETTE;
export type PetFrame =
  | "sit"
  | "blink"
  | "hop"
  | "happy"
  | "sad"
  | "dazed"
  | "look"
  | "lookTap"
  | "gogglesSit"
  | "gogglesBlink"
  | "gogglesHop"
  | "gogglesHappy";

const EARS_UP = [
  "...oo....oo...",
  "..ofpo..ofpo..",
  "..ofpo..ofpo..",
  "..ofpo..ofpo..",
  "..ofpo..ofpo..",
  "..offo..offo..",
  "...offooffo...",
];

const EARS_FLARED = [
  ".oo........oo.",
  ".ofpo....ofpo.",
  "..ofpo..ofpo..",
  "..ofpo..ofpo..",
  "..ofpo..ofpo..",
  "..offo..offo..",
  "...offooffo...",
];

const EARS_DROOPED = [
  "..............",
  "..............",
  "..............",
  "ooo........ooo",
  "ofpoo....oopfo",
  ".ooffo..offoo.",
  "...offooffo...",
];

const HEAD_TOP = "..offffffffo..";
const HEAD = ".offffffffffo.";
const EYES_OPEN = ".offeffffeffo.";
const EYES_CLOSED = ".offoffffoffo.";
const NOSE = ".offffnnffffo.";
const NOSE_BLUSH = ".osfffnnfffso.";
/** Eyes a row lower, beside the nose: looking down at something held. */
const NOSE_LOOKING_DOWN = ".offefnnfeffo.";
const CHIN = "..offffffffo..";
const GOGGLES_STRAP = ".ofmmmffmmmfo.";
const GOGGLES_OPEN = ".ofgegmmgegfo.";
const GOGGLES_CLOSED = ".ofgogmmgogfo.";

const BODY = [".offffffffffo.", "offsffffffsffo", "offffffffffffo"];
const FEET_SITTING = [".ofoofffffoofo", "..oo.ooooo.oo."];
const FEET_TUCKED = ["..ooffffffoo..", "....oooooo...."];
/** The right foot lifted off the ground. */
const FEET_TAPPING = [".ofoofffffoofo", "..oo.ooooo...."];

function rabbit(
  ears: string[],
  eyes: string,
  nose: string,
  feet: string[],
  brow = HEAD,
): string[] {
  return [...ears, HEAD_TOP, brow, eyes, nose, CHIN, CHIN, ...BODY, ...feet];
}

export const PET_FRAMES: Record<PetFrame, string[]> = {
  sit: rabbit(EARS_UP, EYES_OPEN, NOSE, FEET_SITTING),
  blink: rabbit(EARS_UP, EYES_CLOSED, NOSE, FEET_SITTING),
  hop: rabbit(EARS_FLARED, EYES_OPEN, NOSE, FEET_TUCKED),
  happy: rabbit(EARS_FLARED, EYES_CLOSED, NOSE_BLUSH, FEET_SITTING),
  sad: rabbit(EARS_DROOPED, EYES_OPEN, NOSE, FEET_SITTING),
  dazed: rabbit(EARS_DROOPED, EYES_CLOSED, NOSE, FEET_TUCKED),
  look: rabbit(EARS_UP, HEAD, NOSE_LOOKING_DOWN, FEET_SITTING),
  lookTap: rabbit(EARS_UP, HEAD, NOSE_LOOKING_DOWN, FEET_TAPPING),
  gogglesSit: rabbit(EARS_UP, GOGGLES_OPEN, NOSE, FEET_SITTING, GOGGLES_STRAP),
  gogglesBlink: rabbit(
    EARS_UP,
    GOGGLES_CLOSED,
    NOSE,
    FEET_SITTING,
    GOGGLES_STRAP,
  ),
  gogglesHop: rabbit(
    EARS_FLARED,
    GOGGLES_OPEN,
    NOSE,
    FEET_TUCKED,
    GOGGLES_STRAP,
  ),
  gogglesHappy: rabbit(
    EARS_FLARED,
    GOGGLES_CLOSED,
    NOSE_BLUSH,
    FEET_SITTING,
    GOGGLES_STRAP,
  ),
};

/** The rabbit from the chin up, for when the rest of it sits in the car. */
export const DRIVER_FRAMES = {
  wind: [...EARS_FLARED, HEAD_TOP, HEAD, EYES_OPEN, NOSE, CHIN, CHIN],
  happy: [...EARS_FLARED, HEAD_TOP, HEAD, EYES_CLOSED, NOSE_BLUSH, CHIN, CHIN],
};

export const HEART_FRAME = [
  ".pp.pp.",
  "ppppppp",
  "ppppppp",
  ".ppppp.",
  "..ppp..",
  "...p...",
];

/** The things the rabbit holds, rides and pops out of. */
export const PROP_FRAMES = {
  beaker: [
    "..oooo..",
    "..ogwo..",
    "..oggo..",
    ".oggggo.",
    ".ollllo.",
    "ollllllo",
    "ollwlllo",
    "ollllllo",
    ".oooooo.",
  ],
  watch: [
    "..ooo..",
    "..oyo..",
    ".ooooo.",
    "oywwwyo",
    "oywowyo",
    "oywwwyo",
    ".oyyyo.",
    "..ooo..",
  ],
  car: [
    "................og......",
    "...............ogo......",
    "..ooooooooooooooooooo...",
    ".opppppppppppppppppppoo.",
    "opppppppppppppppppppppyo",
    "opwwwwwwwwwwwwwwwwwwwwpo",
    "oppppppppppppppppppppppo",
    "oooottttooooooooottttooo",
    "...tmtmt.........tmtmt..",
    "...ttmtt.........ttmtt..",
    "....ttt...........ttt...",
  ],
  carRolling: [
    "................og......",
    "...............ogo......",
    "..ooooooooooooooooooo...",
    ".opppppppppppppppppppoo.",
    "opppppppppppppppppppppyo",
    "opwwwwwwwwwwwwwwwwwwwwpo",
    "oppppppppppppppppppppppo",
    "oooottttooooooooottttooo",
    "...ttmtt.........ttmtt..",
    "...tmtmt.........tmtmt..",
    "....ttt...........ttt...",
  ],
  book: [
    ".ooo....ooo.",
    "owwwoooowwwo",
    "owmmwoowmmwo",
    "owwwwoowwwwo",
    "owmmwoowmmwo",
    "owwwwoowwwwo",
    "oooooooooooo",
  ],
  bookTurning: [
    ".ooo..o.....",
    "owwwooowo...",
    "owmmwoowwo..",
    "owwwwoowwwo.",
    "owmmwoowmmwo",
    "owwwwoowwwwo",
    "oooooooooooo",
  ],
  bookClosed: [
    "ooooooo",
    "oppppwo",
    "oppppwo",
    "opyypwo",
    "oppppwo",
    "oppppwo",
    "ooooooo",
  ],
  hat: [
    "oooooooooooooooo",
    "otttttttttttttto",
    "oooooooooooooooo",
    "...otttttttto...",
    "...oppppppppo...",
    "...otttttttto...",
    "...otttttttto...",
    "...otttttttto...",
    "...oooooooooo...",
  ],
  star: ["..y..", "yyyyy", ".yyy.", ".y.y."],
  megaphone: [
    ".......oo",
    ".....oopo",
    "ooooopppo",
    "owwwwpppo",
    "owwwwpppo",
    "ooooopppo",
    ".....oopo",
    ".......oo",
  ],
  net: [
    "..oooo....",
    ".ow..wo...",
    "ow.ww.wo..",
    "ow.ww.wo..",
    ".ow..wo...",
    "..oooo....",
    "...od.....",
    "...od.....",
    "...od.....",
    "...od.....",
    "...od.....",
    "...oo.....",
  ],
  bug: [
    "o.....o",
    ".o...o.",
    "..ooo..",
    ".orrro.",
    "orrorro",
    ".orrro.",
    "o.o.o.o",
  ],
  bugScurrying: [
    "o.....o",
    ".o...o.",
    "..ooo..",
    ".orrro.",
    "orrorro",
    ".orrro.",
    ".o.o.o.",
  ],
} as const;

/** A copy of `rows` with each `[row, column, pixel]` painted over it. */
export function paint(
  rows: readonly string[],
  cells: ReadonlyArray<readonly [number, number, string]>,
): string[] {
  const grid = rows.map((row) => row.split(""));
  for (const [y, x, pixel] of cells) grid[y][x] = pixel;
  return grid.map((row) => row.join(""));
}

/** The frame's opaque pixels as `[x, y, colour]`, ready to draw. */
export function framePixels(
  rows: readonly string[],
): Array<[number, number, string]> {
  const pixels: Array<[number, number, string]> = [];
  rows.forEach((row, y) => {
    for (let x = 0; x < row.length; x += 1) {
      const key = row[x];
      if (key !== ".") pixels.push([x, y, PET_PALETTE[key as PetPixel]]);
    }
  });
  return pixels;
}
