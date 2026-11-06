import { usePetDefinition } from "./catalog";
import { useEffect, useState } from "react";
import { HEART_FRAME, type PetFrame } from "./petSprites";
import { Sprite } from "./Sprite";
import { reducedMotion } from "./petSchedule";

/** One hop across the card: the `.ragbits-tour-pet` left transition in tour.css is this long. */
const HOP_MS = 900;
const FRAME_MS = 150;
const CHEER_MS = 1600;

/**
 * The Ragbits rabbit riding along on the tour. It sits on top of the tour card or dialog, so it
 * never covers the app: it hops to the other end whenever `cue` changes, blinks now and then, shows
 * a heart when clicked and keeps jumping while `celebrate` is set.
 */
export function TourPet({
  cue,
  celebrate = false,
}: {
  cue: string;
  celebrate?: boolean;
}) {
  const pet = usePetDefinition();
  const [side, setSide] = useState<"start" | "end">("start");
  const [hopping, setHopping] = useState(false);
  const [tick, setTick] = useState(0);
  const [blink, setBlink] = useState(false);
  const [cheers, setCheers] = useState(0);
  const [cheering, setCheering] = useState(false);

  useEffect(() => {
    if (reducedMotion()) return;
    setSide((current) => (current === "start" ? "end" : "start"));
    setHopping(true);
    const timer = setTimeout(() => setHopping(false), HOP_MS);
    return () => clearTimeout(timer);
  }, [cue]);

  useEffect(() => {
    if ((!hopping && !celebrate) || reducedMotion()) return;
    const timer = setInterval(() => setTick((value) => value + 1), FRAME_MS);
    return () => clearInterval(timer);
  }, [hopping, celebrate]);

  useEffect(() => {
    if (hopping) return;
    const timer = setTimeout(
      () => setBlink((closed) => !closed),
      blink ? 140 : 1800 + Math.random() * 2600,
    );
    return () => clearTimeout(timer);
  }, [blink, hopping]);

  useEffect(() => {
    if (!cheering) return;
    const timer = setTimeout(() => setCheering(false), CHEER_MS);
    return () => clearTimeout(timer);
  }, [cheering, cheers]);

  const frame: PetFrame = hopping
    ? tick % 2
      ? "hop"
      : "sit"
    : celebrate
      ? tick % 2
        ? "happy"
        : "hop"
      : cheering
        ? "happy"
        : blink
          ? "blink"
          : "sit";
  return (
    <button
      type="button"
      className="ragbits-tour-pet"
      data-side={side}
      data-hopping={hopping || undefined}
      data-celebrate={celebrate || undefined}
      aria-label={`The ${pet.name}`}
      title={`The ${pet.name} — click to say hi`}
      onClick={() => {
        setCheering(true);
        setCheers((count) => count + 1);
      }}
    >
      {(cheering || celebrate) && (
        <Sprite
          key={cheers}
          rows={HEART_FRAME}
          className="ragbits-tour-pet-heart"
        />
      )}
      <Sprite
        rows={pet.frames[frame]}
        className="ragbits-tour-pet-body"
        frame={frame}
      />
    </button>
  );
}
