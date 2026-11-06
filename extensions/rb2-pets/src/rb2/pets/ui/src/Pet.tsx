import { Sprite } from "./Sprite";
import { usePetDefinition } from "./catalog";
import { useEffect, useState } from "react";
import { useChatSelector } from "@ragbits/agui-react";
import type { ChatPluginUiContext } from "@ragbits/chat";
import { HEART_FRAME, type PetFrame } from "./petSprites";
import {
  DEFAULT_PET_SCHEDULE,
  reducedMotion,
  type PetSchedule,
} from "./petSchedule";
import { usePetStage } from "./moments/stage";

type Phase = "hidden" | "arriving" | "staying" | "leaving";
type Mood = "idle" | "blink" | "happy";

const HOP_FRAME_MS = 220;
const BLINK_MS = 140;
const HAPPY_MS = 1600;

const between = ([min, max]: [number, number]) =>
  min + Math.random() * (max - min);

/**
 * The Ragbits rabbit: a pixel-art pet that occasionally hops into the corner of the home page,
 * sits for a while, blinks, and leaves. It only visits a fresh chat; the first message sends it
 * off. Clicking it makes it happy and keeps it around a little longer.
 */
export function Pet({
  ctx,
  schedule = DEFAULT_PET_SCHEDULE,
}: {
  ctx: ChatPluginUiContext;
  schedule?: PetSchedule;
}) {
  const fresh = useChatSelector(
    ctx.store,
    (state) => state.conversation.items.length === 0,
  );
  // Another moment has the rabbit, or the user turned it off: the visitor stays away.
  const stage = usePetStage();
  const home = fresh && stage.enabled && stage.active === null;
  if (ctx.variant !== "full") return null;
  return <PetVisitor home={home} schedule={schedule} />;
}

/** The visitor's actual timeline, also used in the console preview. */
export function PetVisitor({ home, schedule = DEFAULT_PET_SCHEDULE }: {
  home: boolean; schedule?: PetSchedule;
}) {
  const pet = usePetDefinition();
  const [phase, setPhase] = useState<Phase>("hidden");
  const [mood, setMood] = useState<Mood>("idle");
  const [visits, setVisits] = useState(0);
  // Bumped by a greeting so the stay timer starts over.
  const [stayKey, setStayKey] = useState(0);
  const [hopTick, setHopTick] = useState(0);
  const travelling = phase === "arriving" || phase === "leaving";

  // One timer drives the visit: hidden → arriving → staying → leaving → hidden.
  useEffect(() => {
    if (!home) {
      if (phase !== "hidden") setPhase("hidden");
      return;
    }
    let delay: number;
    let next: () => void;
    switch (phase) {
      case "hidden":
        delay = between(
          visits === 0 ? schedule.firstVisit : schedule.nextVisit,
        );
        next = () => setPhase("arriving");
        break;
      case "arriving":
        delay = schedule.travel;
        next = () => setPhase("staying");
        break;
      case "staying":
        delay = between(schedule.stay);
        next = () => setPhase("leaving");
        break;
      case "leaving":
        delay = schedule.travel;
        next = () => {
          setPhase("hidden");
          setVisits((count) => count + 1);
        };
        break;
    }
    const timer = setTimeout(next, delay);
    return () => clearTimeout(timer);
  }, [home, phase, visits, stayKey, schedule]);

  // Hopping alternates two frames while the rabbit travels.
  useEffect(() => {
    if (!travelling || reducedMotion()) return;
    const timer = setInterval(
      () => setHopTick((tick) => tick + 1),
      HOP_FRAME_MS,
    );
    return () => clearInterval(timer);
  }, [travelling]);

  // Blink now and then while sitting; a greeting keeps the eyes shut for a moment instead.
  useEffect(() => {
    if (phase !== "staying") {
      if (mood !== "idle") setMood("idle");
      return;
    }
    if (mood === "happy") {
      const timer = setTimeout(() => setMood("idle"), HAPPY_MS);
      return () => clearTimeout(timer);
    }
    const timer = setTimeout(
      () => setMood(mood === "blink" ? "idle" : "blink"),
      mood === "blink" ? BLINK_MS : between([1800, 4200]),
    );
    return () => clearTimeout(timer);
  }, [phase, mood]);

  const frame: PetFrame = travelling
    ? hopTick % 2
      ? "hop"
      : "sit"
    : mood === "idle"
      ? "sit"
      : mood;
  const hidden = phase === "hidden";
  const greet = () => {
    if (phase !== "staying") return;
    setMood("happy");
    setStayKey((key) => key + 1);
  };
  return (
    <button
      type="button"
      className="ragbits-pet"
      data-testid="ragbits-pet"
      data-phase={phase}
      data-mood={mood}
      aria-hidden={hidden}
      tabIndex={hidden ? -1 : 0}
      aria-label={`The ${pet.name}`}
      title={`The ${pet.name} — click to say hi`}
      onClick={greet}
    >
      {mood === "happy" && (
        <Sprite rows={HEART_FRAME} className="ragbits-pet-heart" />
      )}
      <Sprite
        rows={pet.frames[frame]}
        className="ragbits-pet-body"
        frame={frame}
      />
    </button>
  );
}
