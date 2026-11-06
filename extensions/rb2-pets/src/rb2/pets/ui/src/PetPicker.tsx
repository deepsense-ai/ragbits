import { useState } from "react";
import { PETS } from "./catalog";
import { Sprite } from "./Sprite";
import type { Collection, CollectionPet } from "./api";

/** Two rows of four: more pets than that fold behind "Show all". */
const FOLDED = 8;

/** How far the person is on the pet's turn or day count, or `null` when neither earns it. */
function progress(collection: Collection, pet: CollectionPet): { done: number; goal: number; unit: string } | null {
  if (pet.completed_turns > 0)
    return { done: collection.completed_turns, goal: pet.completed_turns, unit: "messages" };
  if (pet.active_days)
    return { done: collection.active_days ?? 0, goal: pet.active_days, unit: "days" };
  return null;
}

/** The pets you have, then locked ones, each in catalog order: a choice never moves a tile. */
function ordered(collection: Collection): CollectionPet[] {
  return [...collection.pets].sort((a, b) => Number(!a.unlocked) - Number(!b.unlocked));
}

/** How many of the collection's pets the person can choose. */
export function unlockedCount(collection: Collection): number {
  return collection.pets.filter((pet) => pet.unlocked).length;
}

function howToUnlock(pet: CollectionPet): string {
  if (pet.access === "revoke") return "Locked by an administrator";
  if (pet.unlock_hint) return pet.unlock_hint;
  if (pet.completed_turns > 0) return `Unlocks after ${pet.completed_turns} answered messages`;
  if (pet.active_days) return `Unlocks after ${pet.active_days} days of use`;
  return "An administrator can unlock it";
}

function Portrait({ id, size }: { id: string; size: "summary" | "tile" }) {
  const pet = PETS.find((item) => item.id === id);
  if (!pet) return null;
  return <Sprite rows={pet.frames.sit} className={`ragbits-pets-picker-sprite is-${size}`} frame="sit" />;
}

/**
 * The collection as a picker: the chosen pet described once, then every pet as a compact tile.
 * It only reports choices; the host decides when to save them (a settings form's Save, or at once).
 * `layout="row"` is one line of tiles that scrolls sideways, for a host short on height: no
 * description card or count (the host can show `unlockedCount`), and nothing folded away.
 */
export function PetPicker({
  collection,
  selected,
  onSelect,
  disabled = false,
  layout = "grid",
}: {
  collection: Collection;
  selected: string;
  onSelect: (id: string) => void;
  disabled?: boolean;
  layout?: "grid" | "row";
}) {
  const [all, setAll] = useState(false);
  const row = layout === "row";
  const pets = ordered(collection);
  const shown = all || row ? pets : pets.slice(0, FOLDED);
  const current = collection.pets.find((pet) => pet.id === selected) ?? collection.pets[0];
  const unlocked = unlockedCount(collection);
  return (
    <div className="ragbits-pets-picker" data-layout={layout}>
      {current && !row && (
        <div className="ragbits-pets-picker-current">
          <span className="ragbits-pets-picker-frame">
            <Portrait id={current.id} size="summary" />
          </span>
          <span className="ragbits-pets-picker-text">
            <span className="ragbits-pets-picker-eyebrow">Your pet</span>
            <strong>{current.name}</strong>
            <span>{current.description}</span>
          </span>
        </div>
      )}
      {!row && (
        <p className="ragbits-pets-picker-count">
          {unlocked} of {collection.pets.length} unlocked · {collection.completed_turns} answered messages
        </p>
      )}
      <div className="ragbits-pets-picker-grid" role="radiogroup" aria-label="Choose your pet">
        {shown.map((pet) => {
          const checked = pet.id === selected;
          const count = pet.access === "revoke" ? null : progress(collection, pet);
          return (
            <button
              key={pet.id}
              type="button"
              role="radio"
              aria-checked={checked}
              aria-disabled={!pet.unlocked || disabled}
              aria-label={pet.unlocked ? pet.name : `${pet.name}, locked. ${howToUnlock(pet)}`}
              title={pet.unlocked ? pet.description : howToUnlock(pet)}
              className="ragbits-pets-picker-tile"
              data-checked={checked || undefined}
              data-locked={!pet.unlocked || undefined}
              onClick={() => {
                if (pet.unlocked && !disabled) onSelect(pet.id);
              }}
            >
              <span className="ragbits-pets-picker-stage">
                <Portrait id={pet.id} size="tile" />
                {checked && <span className="ragbits-pets-picker-check" aria-hidden="true" />}
                {!pet.unlocked && <span className="ragbits-pets-picker-lock" aria-hidden="true" />}
              </span>
              <span className="ragbits-pets-picker-name">{pet.name}</span>
              {!pet.unlocked &&
                (count ? (
                  <span className="ragbits-pets-picker-progress">
                    <span className="ragbits-pets-picker-bar">
                      <span style={{ width: `${Math.min(100, (count.done / count.goal) * 100)}%` }} />
                    </span>
                    <span>
                      {Math.min(count.done, count.goal)} / {count.goal} {count.unit}
                    </span>
                  </span>
                ) : (
                  <span className="ragbits-pets-picker-hint">{howToUnlock(pet)}</span>
                ))}
            </button>
          );
        })}
      </div>
      {!row && pets.length > FOLDED && (
        <button type="button" className="ragbits-pets-picker-more" onClick={() => setAll((value) => !value)}>
          {all ? "Show fewer" : `Show all ${pets.length} pets`}
        </button>
      )}
    </div>
  );
}
