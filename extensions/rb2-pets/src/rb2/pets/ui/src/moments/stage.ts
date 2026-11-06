import { useSyncExternalStore } from "react";

/**
 * Who has the rabbit right now. A one-off moment (a fall, a drive, a bug hunt, a celebration)
 * claims the stage; the home-page visitor and the other one-off moments stay away while it is
 * held. The rabbits that live in a panel (Skills, Scheduled tasks, Memory, What's new) do not
 * claim it. `enabled` is the user's "Show the rabbit" preference.
 */
export interface PetStage {
  enabled: boolean;
  active: string | null;
  selected: string;
}

let stage: PetStage = { enabled: false, active: null, selected: "rabbit" };
const listeners = new Set<() => void>();

function update(next: PetStage) {
  stage = next;
  listeners.forEach((listener) => listener());
}

export const petStage = {
  get: (): PetStage => stage,
  apply(collection: { selected: string; enabled: boolean }) {
    update({
      selected: collection.selected,
      enabled: collection.enabled,
      active:
        collection.selected === stage.selected && collection.enabled
          ? stage.active
          : null,
    });
  },
  reset() {
    update({ enabled: false, active: null, selected: "rabbit" });
  },
  subscribe(listener: () => void): () => void {
    listeners.add(listener);
    return () => listeners.delete(listener);
  },
  setEnabled(enabled: boolean) {
    if (stage.enabled !== enabled)
      update({ ...stage, enabled, active: enabled ? stage.active : null });
  },
  /** Takes the stage for a one-off moment; false when the rabbit is off or already busy. */
  claim(moment: string): boolean {
    if (!stage.enabled || (stage.active && stage.active !== moment))
      return false;
    if (stage.active !== moment) update({ ...stage, active: moment });
    return true;
  },
  release(moment: string) {
    if (stage.active === moment) update({ ...stage, active: null });
  },
};

/** Load the server-validated selection. An unreadable collection stays hidden. */
export async function loadPetPreference(
  response: Promise<Response>,
): Promise<void> {
  try {
    const result = await response;
    if (!result.ok) {
      petStage.reset();
      return;
    }
    const value = (await result.json()) as {
      selected: string;
      enabled: boolean;
    };
    petStage.apply({ selected: value.selected, enabled: value.enabled });
  } catch {
    petStage.reset();
  }
}

export function usePetStage(): PetStage {
  return useSyncExternalStore(petStage.subscribe, petStage.get);
}

/** Moments that play once per user: the flag lives in this browser's storage. */
export const firstTime = {
  is(key: string): boolean {
    try {
      return window.localStorage.getItem(`ragbits.pets.${key}`) === null;
    } catch {
      return false;
    }
  },
  mark(key: string) {
    try {
      window.localStorage.setItem(`ragbits.pets.${key}`, "1");
    } catch {
      // Storage refused: the moment may play again, which is harmless.
    }
  },
};
