import { createContext, useContext, type CSSProperties, type ReactNode } from "react";
import { DRIVER_FRAMES, PET_FRAMES, type PetFrame } from "./petSprites";
import { WHALE_DRIVER, WHALE_FRAMES, WHALE_MOUTH } from "./whale";
import { usePetStage } from "./moments/stage";

export interface PetDefinition {
  id: string;
  name: string;
  frames: Record<PetFrame, readonly string[]>;
  driver: { wind: readonly string[]; happy: readonly string[] };
  /** The pixel (column, row) at the edge of the face where a held megaphone meets the mouth. */
  mouth: { x: number; y: number };
  /** Columns to step back so a held clock or book sits beside the face, not over it. */
  hold: number;
}
export const PETS: PetDefinition[] = [
  { id: "rabbit", name: "Rabbit", frames: PET_FRAMES, driver: DRIVER_FRAMES, mouth: { x: 12, y: 10 }, hold: 0 },
  { id: "whale", name: "Whale", frames: WHALE_FRAMES, driver: WHALE_DRIVER, mouth: WHALE_MOUTH, hold: 12 },
];
/**
 * Adds an application's own pets (the server lists them through `extension(pets=...)`) once,
 * before the chat renders. A pet already in the catalog is left as it is.
 */
export function addPets(...pets: PetDefinition[]): void {
  for (const pet of pets) if (!PETS.some((known) => known.id === pet.id)) PETS.push(pet);
}
const Appearance = createContext<PetDefinition | null>(null);
/** Preview an appearance without changing anyone's selection, unlocks, or animation stage. */
export function PetAppearance({
  pet,
  children,
}: {
  pet: PetDefinition;
  children: ReactNode;
}) {
  return <Appearance.Provider value={pet}>{children}</Appearance.Provider>;
}
export function usePetDefinition(): PetDefinition {
  const preview = useContext(Appearance);
  const stage = usePetStage();
  return preview ?? PETS.find((pet) => pet.id === stage.selected) ?? PETS[0];
}

const PIXEL = 4;
/**
 * The pet's geometry for the scenes' CSS: `--ragbits-pet-top`, the empty space above its sprite (a
 * hat peek shows its head, not air), and `--ragbits-pet-hold`, how far it stands back from a held prop.
 */
export function petVars(pet: PetDefinition): CSSProperties {
  const top = pet.frames.sit.findIndex((row) => /[^.]/.test(row));
  return {
    "--ragbits-pet-top": `${Math.max(top, 0) * PIXEL}px`,
    "--ragbits-pet-hold": `${pet.hold * PIXEL}px`,
  } as CSSProperties;
}
