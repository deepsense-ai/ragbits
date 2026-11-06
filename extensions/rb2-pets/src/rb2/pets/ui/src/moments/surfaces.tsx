import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { ClockPet, HatPet, HeraldPet, PartyMoment } from "./moments";
import { useDomValue } from "./hooks";
import { ClosestHost } from "./scene";
import { firstTime, petStage, usePetStage } from "./stage";

/** A task card younger than this was just made in front of the user. */
const JUST_MADE_MS = 2 * 60_000;
/** Matches the CSS that hides the party where the chat column leaves no room beside the card. */
const NARROW = "(max-width: 900px)";
const SIGN_IN_HEADING = "Sign in to start chatting";
const findSignInHeading = () =>
  Array.from(document.querySelectorAll("h1")).find(
    (title) => title.textContent?.trim() === SIGN_IN_HEADING,
  ) ?? null;

/** Scheduled tasks: on the panel floor, watching the clock; rings when a task starts running. */
export function ScheduledPet({ running }: { running: number }) {
  const { enabled } = usePetStage();
  const before = useRef(running);
  const [ring, setRing] = useState(0);
  useEffect(() => {
    if (running > before.current) setRing((count) => count + 1);
    before.current = running;
  }, [running]);
  if (!enabled) return null;
  return (
    <ClosestHost selector="[role='dialog']">
      <ClockPet ring={ring} />
    </ClosestHost>
  );
}

/** The first task someone schedules: a confetti hop beside its card, once per user. */
export function FirstTaskParty({ createdAt }: { createdAt: string | null }) {
  const [playing, setPlaying] = useState(false);
  useEffect(() => {
    const made = createdAt ? Date.parse(createdAt) : Number.NaN;
    if (!(Date.now() - made < JUST_MADE_MS) || !firstTime.is("first-task"))
      return;
    // Too narrow to stand beside the card (globals.css hides it): keep the first time for later.
    if (window.matchMedia?.(NARROW).matches) return;
    if (!petStage.claim("party")) return;
    firstTime.mark("first-task");
    setPlaying(true);
    // The card can leave the screen mid-party (another conversation opens): free the stage.
    return () => petStage.release("party");
  }, [createdAt]);
  if (!playing) return null;
  return (
    <PartyMoment
      onDone={() => {
        petStage.release("party");
        setPlaying(false);
      }}
    />
  );
}

/**
 * The signed-out screen: a top hat above "Sign in to start chatting", the rabbit popping out.
 * The screen is the chat widget's own, so the hat is put in front of its heading from outside.
 */
export function SignInPet() {
  const heading = useDomValue(findSignInHeading);
  const [slot, setSlot] = useState<HTMLElement | null>(null);
  useLayoutEffect(() => {
    if (!heading) return;
    const element = document.createElement("div");
    heading.before(element);
    setSlot(element);
    return () => {
      element.remove();
      setSlot(null);
    };
  }, [heading]);
  return slot && createPortal(<HatPet />, slot);
}

/** What's new: the town crier stands on top of the notes. */
export function NewsPet() {
  const { enabled } = usePetStage();
  return enabled ? <HeraldPet /> : null;
}
