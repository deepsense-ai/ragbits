import { useState } from "react";
import { PETS, PetAppearance } from "./catalog";
import { PetVisitor } from "./Pet";
import { TourPet } from "./TourPet";
import {
  FallMoment,
  DazedPet,
  ScientistPet,
  NapPet,
  ClockPet,
  CarMoment,
  PartyMoment,
  HatPet,
  BugHuntMoment,
  HeraldPet,
  BookwormPet,
} from "./moments/moments";

export const PET_ANIMATIONS = [
  ["visitor", "Home visitor"],
  ["fall", "Run failure"],
  ["dazed", "Connection failure"],
  ["scientist", "Skills scientist"],
  ["poof", "New skill"],
  ["nap", "Empty list"],
  ["clock", "Scheduled task"],
  ["car", "MCP setup"],
  ["party", "First task"],
  ["hat", "Sign-in"],
  ["bug-hunt", "Bug report"],
  ["herald", "What's new"],
  ["bookworm", "Memory"],
  ["tour", "Tour"],
] as const;
export type PetAnimation = (typeof PET_ANIMATIONS)[number][0];
const PREVIEW_SCHEDULE = { firstVisit: [0, 0] as [number, number], nextVisit: [700, 700] as [number, number], stay: [3000, 3000] as [number, number], travel: 2200 };

/** All previews use production components; replay only remounts their local timelines. */
export function PetPreview({
  petId,
  animation,
}: {
  petId: string;
  animation: PetAnimation;
}) {
  const [replay, setReplay] = useState(0);
  const [interact, setInteract] = useState(false);
  const pet = PETS.find((item) => item.id === petId);
  if (!pet) return <p>Preview unavailable for {petId}.</p>;
  const done = () => undefined;
  return (
    <PetAppearance pet={pet}>
      <div className="ragbits-pets-preview">
        <div
          className="ragbits-pets-stage"
          key={`${petId}-${animation}-${replay}`}
        >
          {animation === "visitor" && <PetVisitor home schedule={PREVIEW_SCHEDULE} />}
          {animation === "fall" && <FallMoment onDone={done} />}
          {animation === "dazed" && <DazedPet />}
          {(animation === "scientist" || animation === "poof") && (
            <ScientistPet poof={animation === "poof" && interact ? 1 : 0} />
          )}
          {animation === "nap" && <NapPet />}
          {animation === "clock" && <ClockPet ring={interact ? 1 : 0} />}
          {animation === "car" && <CarMoment onDone={done} />}
          {animation === "party" && <PartyMoment onDone={done} />}
          {animation === "hat" && <HatPet />}
          {animation === "bug-hunt" && <BugHuntMoment onDone={done} />}
          {animation === "herald" && <HeraldPet />}
          {animation === "bookworm" && (
            <BookwormPet noticed={interact} onDone={done} />
          )}
          {animation === "tour" && (
            <TourPet cue={String(interact)} celebrate={interact} />
          )}
        </div>
        <button
          type="button"
          onClick={() => {
            setInteract(false);
            setReplay((value) => value + 1);
          }}
        >
          Replay
        </button>
        {["poof", "clock", "bookworm", "tour"].includes(animation) && (
          <button type="button" onClick={() => setInteract((value) => !value)}>
            Trigger reaction
          </button>
        )}
      </div>
    </PetAppearance>
  );
}
