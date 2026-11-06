import { createContext, useContext, type ReactNode } from "react";
import { DRIVER_FRAMES, PET_FRAMES, type PetFrame } from "./petSprites";
import { WHALE_DRIVER, WHALE_FRAMES } from "./whale";
import { usePetStage } from "./moments/stage";

export interface PetDefinition {
  id: string;
  name: string;
  frames: Record<PetFrame, readonly string[]>;
  driver: { wind: readonly string[]; happy: readonly string[] };
}
export const PETS: readonly PetDefinition[] = [
  { id: "rabbit", name: "Rabbit", frames: PET_FRAMES, driver: DRIVER_FRAMES },
  { id: "whale", name: "Whale", frames: WHALE_FRAMES, driver: WHALE_DRIVER },
];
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
