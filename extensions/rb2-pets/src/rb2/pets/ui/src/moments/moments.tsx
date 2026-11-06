import { petVars, usePetDefinition } from "../catalog";
import { useEffect, useRef, useState, type CSSProperties } from "react";
import { Sprite } from "../Sprite";
import { reducedMotion } from "../petSchedule";
import { PET_FRAMES, PROP_FRAMES } from "../petSprites";
import { useBeats, type Beat } from "./hooks";
import { Body, Burst, Heart } from "./scene";

/*
 * The rabbit's moments. Each is a small timeline of beats; CSS in globals.css plays each beat's
 * pose (`.ragbits-pet-scene-*[data-pose=…]`). Where a moment stands is the caller's: these render
 * absolutely inside a host the caller made the positioning context.
 */

const HOP = ["hop", "sit"] as const;

const FALL: Beat[] = [
  { pose: "in", frames: HOP, ms: 1200 },
  { pose: "sit", frames: ["sit"], ms: 450 },
  { pose: "sit", frames: ["blink"], ms: 140 },
  { pose: "sit", frames: ["sit"], ms: 400 },
  { pose: "trip", frames: ["hop"], ms: 750 },
  { pose: "dazed", frames: ["dazed"], ms: 1900 },
  { pose: "getup", frames: ["sad"], ms: 600 },
  { pose: "shake", frames: ["sad"], ms: 700 },
  { pose: "blush", frames: ["happy"], ms: 1100 },
  { pose: "out", frames: HOP, ms: 1200 },
];

/** A run failed: the rabbit hops along the error, trips, lies dazed, gets up and leaves. */
export function FallMoment({ onDone }: { onDone: () => void }) {
  const { pose, frame } = useBeats(FALL, { onDone });
  return (
    <div className="ragbits-pet-scene ragbits-pet-scene-fall" data-pose={pose}>
      <div className="ragbits-pet-scene-actor">
        <Body frame={frame} />
      </div>
      {pose === "dazed" && (
        <>
          <span className="ragbits-pet-scene-stars">
            {[0, 1, 2].map((star) => (
              <Sprite
                key={star}
                rows={PROP_FRAMES.star}
                className="ragbits-pet-scene-star"
              />
            ))}
          </span>
          <Burst kind="dust" count={8} spread={44} rise={18} />
        </>
      )}
    </div>
  );
}

const DAZED: Beat[] = [
  { pose: "dazed", frames: ["dazed"], ms: 2400 },
  { pose: "getup", frames: ["sad"], ms: 600 },
  { pose: "shake", frames: ["sad"], ms: 700 },
  { pose: "shake", frames: ["blink"], ms: 140 },
  { pose: "shake", frames: ["sad"], ms: 500 },
  { pose: "flop", frames: ["hop"], ms: 600 },
];
const DAZED_STILL: Beat[] = [{ pose: "dazed", frames: ["dazed"], ms: 60_000 }];

/**
 * Something did not go through, and the page stays open to say so: the rabbit lies dazed under
 * its stars, gets up, shakes it off and flops over again. Still, lying down, under reduced motion.
 */
export function DazedPet() {
  const [still] = useState(reducedMotion);
  const { pose, frame } = useBeats(still ? DAZED_STILL : DAZED, {
    loop: true,
  });
  return (
    <div
      className="ragbits-pet-scene ragbits-pet-scene-fall ragbits-pet-scene-dazed"
      data-pose={pose}
      aria-hidden="true"
    >
      <div className="ragbits-pet-scene-actor">
        <Body frame={frame} />
      </div>
      {pose === "dazed" && (
        <span className="ragbits-pet-scene-stars">
          {[0, 1, 2].map((star) => (
            <Sprite
              key={star}
              rows={PROP_FRAMES.star}
              className="ragbits-pet-scene-star"
            />
          ))}
        </span>
      )}
    </div>
  );
}

const LAB_IDLE: Beat[] = [
  { pose: "idle", frames: ["gogglesSit"], ms: 2400 },
  { pose: "idle", frames: ["gogglesBlink"], ms: 140 },
  { pose: "idle", frames: ["gogglesSit"], ms: 1900 },
];
const LAB_POOF: Beat[] = [
  { pose: "jiggle", frames: ["gogglesSit"], ms: 900 },
  { pose: "poof", frames: ["gogglesHop"], ms: 1000 },
  { pose: "done", frames: ["gogglesHappy"], ms: 1500 },
];
const LIQUIDS = [
  "var(--ragbits-pet-liquid-1)",
  "var(--ragbits-pet-liquid-2)",
  "var(--ragbits-pet-liquid-3)",
  "var(--ragbits-pet-liquid-4)",
];

/** The skills scientist: bubbles away while the panel is open; each new `poof` mixes a new skill. */
export function ScientistPet({ poof }: { poof: number }) {
  const [mixing, setMixing] = useState(false);
  const mixed = useRef(poof);
  useEffect(() => {
    if (poof === mixed.current) return;
    mixed.current = poof;
    setMixing(true);
  }, [poof]);
  const { pose, frame } = useBeats(mixing ? LAB_POOF : LAB_IDLE, {
    loop: !mixing,
    onDone: () => setMixing(false),
  });
  return (
    <div
      className="ragbits-pet-scene ragbits-pet-scene-floor ragbits-pet-scene-lab"
      data-pose={pose}
      style={
        {
          "--ragbits-pet-liquid": LIQUIDS[poof % LIQUIDS.length],
        } as CSSProperties
      }
    >
      <div className="ragbits-pet-scene-actor">
        <Body frame={frame} />
      </div>
      <div className="ragbits-pet-scene-beaker">
        <Sprite rows={PROP_FRAMES.beaker} className="ragbits-pet-scene-prop" />
        <span className="ragbits-pet-scene-bubbles">
          <i />
          <i />
          <i />
        </span>
      </div>
      {pose === "poof" && (
        <span className="ragbits-pet-scene-smoke">
          <i />
          <i />
          <i />
          <i />
          <i />
        </span>
      )}
      {pose === "done" && <Heart />}
    </div>
  );
}

const NAP: Beat[] = [{ pose: "sleep", frames: ["dazed"], ms: 60_000 }];
const WAKE: Beat[] = [
  { pose: "wake", frames: ["blink"], ms: 220 },
  { pose: "wake", frames: ["sit"], ms: 500 },
  { pose: "cheer", frames: ["happy"], ms: 1700 },
  { pose: "wake", frames: ["blink"], ms: 600 },
];

/** Asleep where a list is empty. A real button: clicking it wakes the rabbit for a heart. */
export function NapPet() {
  const [awake, setAwake] = useState(false);
  const { pose, frame } = useBeats(awake ? WAKE : NAP, {
    loop: !awake,
    onDone: () => setAwake(false),
  });
  return (
    <button
      type="button"
      className="ragbits-pet-scene-nap"
      data-pose={pose}
      aria-label="Wake the pet"
      title="Your pet is napping. Click to wake it."
      onClick={() => setAwake(true)}
    >
      <span className="ragbits-pet-scene-actor">
        <Body frame={frame} />
      </span>
      {pose === "sleep" && (
        <span className="ragbits-pet-scene-zzz" aria-hidden="true">
          <i>z</i>
          <i>z</i>
          <i>z</i>
        </span>
      )}
      {pose === "cheer" && <Heart />}
    </button>
  );
}

const WAITING: Beat[] = [
  { pose: "wait", frames: ["look", "lookTap"], ms: 60_000 },
];
const RINGING: Beat[] = [
  { pose: "ring", frames: ["hop"], ms: 900 },
  { pose: "cheer", frames: ["happy"], ms: 1400 },
];

/** Scheduled tasks: watches the clock, and jumps when a task starts running (`ring` changes). */
export function ClockPet({ ring }: { ring: number }) {
  const [ringing, setRinging] = useState(false);
  const rung = useRef(ring);
  useEffect(() => {
    if (ring === rung.current) return;
    rung.current = ring;
    setRinging(true);
  }, [ring]);
  const { pose, frame } = useBeats(ringing ? RINGING : WAITING, {
    loop: !ringing,
    onDone: () => setRinging(false),
  });
  const pet = usePetDefinition();
  return (
    <div
      className="ragbits-pet-scene ragbits-pet-scene-floor ragbits-pet-scene-clock"
      data-pose={pose}
    >
      <div className="ragbits-pet-scene-actor" style={petVars(pet)}>
        <Body frame={frame} />
      </div>
      <div className="ragbits-pet-scene-watch">
        <Sprite rows={PROP_FRAMES.watch} className="ragbits-pet-scene-prop" />
        <i className="ragbits-pet-scene-hand" />
      </div>
      {pose === "ring" && <span className="ragbits-pet-scene-bang">!</span>}
      {pose === "cheer" && <Heart />}
    </div>
  );
}

const DRIVE: Beat[] = [
  { pose: "in", frames: ["hop"], ms: 750 },
  { pose: "skid", frames: ["hop"], ms: 300 },
  { pose: "park", frames: ["happy"], ms: 1700 },
  { pose: "rev", frames: ["hop"], ms: 500 },
  { pose: "out", frames: ["hop"], ms: 700 },
];

/** Connect via MCP: races along the drawer floor, parks for a moment, then zooms off. */
export function CarMoment({ onDone }: { onDone: () => void }) {
  const pet = usePetDefinition();
  const { pose } = useBeats(DRIVE, { onDone });
  const moving = pose === "in" || pose === "rev" || pose === "out";
  const [roll, setRoll] = useState(false);
  useEffect(() => {
    if (!moving || reducedMotion()) return;
    const timer = setInterval(() => setRoll((value) => !value), 70);
    return () => clearInterval(timer);
  }, [moving]);
  return (
    <div
      className="ragbits-pet-scene ragbits-pet-scene-floor ragbits-pet-scene-drive"
      data-pose={pose}
    >
      <div className="ragbits-pet-scene-actor">
        <Sprite
          rows={pose === "park" ? pet.driver.happy : pet.driver.wind}
          className="ragbits-pet-scene-driver"
        />
        <Sprite
          rows={roll ? PROP_FRAMES.carRolling : PROP_FRAMES.car}
          className="ragbits-pet-scene-car"
        />
        <span className="ragbits-pet-scene-lines">
          <i />
          <i />
          <i />
        </span>
      </div>
      {(pose === "skid" || pose === "out") && (
        <Burst key={pose} kind="dust" count={7} spread={36} rise={16} />
      )}
      {pose === "park" && <Heart />}
    </div>
  );
}

const PARTY: Beat[] = [
  { pose: "in", frames: HOP, ms: 900 },
  { pose: "jump", frames: ["happy", "hop"], ms: 1100 },
  { pose: "sit", frames: ["happy"], ms: 900 },
  { pose: "out", frames: HOP, ms: 900 },
];

/** A first milestone: hops in beside the card, jumps under confetti, hops off. */
export function PartyMoment({ onDone }: { onDone: () => void }) {
  const { pose, frame } = useBeats(PARTY, { onDone });
  return (
    <div className="ragbits-pet-scene ragbits-pet-scene-party" data-pose={pose}>
      <div className="ragbits-pet-scene-actor">
        <Body frame={frame} />
      </div>
      {pose === "jump" && (
        <>
          <Burst kind="confetti" count={26} spread={120} rise={70} />
          <Heart />
        </>
      )}
    </div>
  );
}

const HAT_TRICK: Beat[] = [
  { pose: "down", frames: ["sit"], ms: 1400 },
  { pose: "peek", frames: ["sit"], ms: 900 },
  { pose: "twitch", frames: ["sit"], ms: 500 },
  { pose: "up", frames: ["hop"], ms: 350 },
  { pose: "up", frames: ["sit"], ms: 700 },
  { pose: "up", frames: ["blink"], ms: 140 },
  { pose: "up", frames: ["sit"], ms: 600 },
  { pose: "up", frames: ["happy"], ms: 900 },
  { pose: "down", frames: ["sit"], ms: 600 },
];

/** The sign-in screen: the rabbit keeps popping out of a top hat. */
export function HatPet() {
  const { pose, frame } = useBeats(HAT_TRICK, { loop: true });
  const pet = usePetDefinition();
  return (
    <div className="ragbits-pet-scene-hat" data-pose={pose} aria-hidden="true">
      <div className="ragbits-pet-scene-clip">
        <div className="ragbits-pet-scene-actor" style={petVars(pet)}>
          <Body frame={frame} />
        </div>
      </div>
      <Sprite rows={PROP_FRAMES.hat} className="ragbits-pet-scene-tophat" />
      {pose === "up" && (
        <>
          <i className="ragbits-pet-scene-sparkle" />
          <i className="ragbits-pet-scene-sparkle" />
          <i className="ragbits-pet-scene-sparkle" />
        </>
      )}
    </div>
  );
}

const BUG_HUNT: Beat[] = [
  { pose: "chase", frames: HOP, ms: 1400 },
  { pose: "swoop", frames: ["hop"], ms: 500 },
  { pose: "caught", frames: ["happy"], ms: 1300 },
  { pose: "inspect", frames: ["look"], ms: 700 },
  { pose: "escape", frames: ["look"], ms: 900 },
  { pose: "sigh", frames: ["sad"], ms: 1000 },
  { pose: "after", frames: HOP, ms: 1200 },
];

/** Reporting a bug: the rabbit nets the bug along the bar, the bug wriggles free, the hunt goes on. */
export function BugHuntMoment({ onDone }: { onDone: () => void }) {
  const { pose, frame } = useBeats(BUG_HUNT, { onDone });
  const [scurry, setScurry] = useState(false);
  useEffect(() => {
    if (reducedMotion()) return;
    const timer = setInterval(() => setScurry((value) => !value), 110);
    return () => clearInterval(timer);
  }, []);
  const bug = (
    <Sprite
      rows={scurry ? PROP_FRAMES.bugScurrying : PROP_FRAMES.bug}
      className="ragbits-pet-scene-bug"
    />
  );
  const netted = pose === "caught" || pose === "inspect";
  return (
    <div className="ragbits-pet-scene ragbits-pet-scene-hunt" data-pose={pose}>
      {!netted && bug}
      <div className="ragbits-pet-scene-hunter">
        <div className="ragbits-pet-scene-actor">
          <Body frame={frame} />
        </div>
        <div className="ragbits-pet-scene-net">
          <Sprite rows={PROP_FRAMES.net} className="ragbits-pet-scene-prop" />
          {netted && <span className="ragbits-pet-scene-netted">{bug}</span>}
        </div>
      </div>
    </div>
  );
}

const HERALD: Beat[] = [
  { pose: "hold", frames: ["sit"], ms: 1300 },
  { pose: "shout", frames: ["hop"], ms: 550 },
  { pose: "hold", frames: ["sit"], ms: 700 },
  { pose: "shout", frames: ["hop"], ms: 550 },
  { pose: "hold", frames: ["blink"], ms: 140 },
  { pose: "hold", frames: ["happy"], ms: 1200 },
];

const PIXEL = 4;
/** Holds the megaphone's mouthpiece (its middle rows, left edge) against the pet's mouth pixel. */
function megaphoneAt(mouth: { x: number; y: number }): CSSProperties {
  const rows = PET_FRAMES.sit.length;
  const width = PET_FRAMES.sit[0].length;
  const half = (PROP_FRAMES.megaphone.length * PIXEL) / 2;
  return {
    marginLeft: (mouth.x - width) * PIXEL,
    marginBottom: (rows - mouth.y - 0.5) * PIXEL - half,
  };
}

/** What's new: a town crier on top of the notes, shouting the news through a megaphone. */
export function HeraldPet() {
  const pet = usePetDefinition();
  const { pose, frame } = useBeats(HERALD, { loop: true });
  return (
    <div className="ragbits-pet-scene-herald" data-pose={pose} aria-hidden="true">
      {/* One actor: the megaphone jumps with the pet and stays at its mouth. */}
      <div className="ragbits-pet-scene-actor">
        <Body frame={frame} />
        <div className="ragbits-pet-scene-megaphone" style={megaphoneAt(pet.mouth)}>
          <Sprite rows={PROP_FRAMES.megaphone} className="ragbits-pet-scene-prop" />
          {pose === "shout" && (
            <span className="ragbits-pet-scene-waves">
              <i />
              <i />
              <i />
            </span>
          )}
        </div>
      </div>
    </div>
  );
}

const READING: Beat[] = [
  { pose: "read", frames: ["look"], ms: 1600 },
  { pose: "turn", frames: ["look"], ms: 450 },
  { pose: "read", frames: ["look"], ms: 1300 },
  { pose: "read", frames: ["blink"], ms: 140 },
  { pose: "read", frames: ["look"], ms: 1100 },
  { pose: "turn", frames: ["look"], ms: 450 },
];
const CAUGHT_READING: Beat[] = [
  { pose: "notice", frames: ["sit"], ms: 450 },
  { pose: "startle", frames: ["hop"], ms: 650 },
  { pose: "grab", frames: ["sit"], ms: 250 },
  { pose: "run", frames: HOP, ms: 900 },
];

/**
 * Memory: the rabbit reads its book of memories until it `notices` the user, then startles,
 * snaps the book shut and runs off with it.
 */
export function BookwormPet({
  noticed,
  onDone,
}: {
  noticed: boolean;
  onDone: () => void;
}) {
  const { pose, frame } = useBeats(noticed ? CAUGHT_READING : READING, {
    loop: !noticed,
    onDone: noticed ? onDone : undefined,
  });
  const open = pose === "read" || pose === "turn" || pose === "notice";
  const pet = usePetDefinition();
  return (
    <div
      className="ragbits-pet-scene ragbits-pet-scene-floor ragbits-pet-scene-bookworm"
      data-pose={pose}
    >
      <div className="ragbits-pet-scene-reader" style={petVars(pet)}>
        <div className="ragbits-pet-scene-actor">
          <Body frame={frame} />
        </div>
        <Sprite
          rows={
            !open
              ? PROP_FRAMES.bookClosed
              : pose === "turn"
                ? PROP_FRAMES.bookTurning
                : PROP_FRAMES.book
          }
          className={
            open ? "ragbits-pet-scene-book" : "ragbits-pet-scene-book is-shut"
          }
        />
        {pose === "startle" && <span className="ragbits-pet-scene-bang">!</span>}
      </div>
    </div>
  );
}
