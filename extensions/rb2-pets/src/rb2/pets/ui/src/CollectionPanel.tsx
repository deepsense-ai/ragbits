import { useState } from "react";
import { PETS, PetAppearance } from "./catalog";
import { Body } from "./moments/scene";
import { petStage } from "./moments/stage";
import type { Collection, PetRequest } from "./api";

export function CollectionPanel({
  collection,
  request,
  onSaved,
  onClose,
}: {
  collection: Collection;
  request: PetRequest;
  onSaved: (value: Collection) => void;
  onClose: () => void;
}) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const save = async (selected: string, enabled: boolean) => {
    setPending(true);
    setError("");
    try {
      const response = await request("/api/pets", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ selected, enabled }),
      });
      if (!response.ok)
        throw new Error(
          response.status === 403
            ? "This pet is locked. Refresh your collection and try again."
            : "Could not save your pet. Please try again.",
        );
      const value: Collection = await response.json();
      petStage.apply(value);
      onSaved(value);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : String(cause));
    } finally {
      setPending(false);
    }
  };
  return (
    <section className="ragbits-pets-collection" aria-label="Your pets">
      <header>
        <h2>Your pets</h2>
        <button type="button" onClick={onClose}>
          Close
        </button>
      </header>
      <label>
        <input
          type="checkbox"
          checked={collection.enabled}
          disabled={pending}
          onChange={(event) =>
            void save(collection.selected, event.target.checked)
          }
        />{" "}
        Show my pet
      </label>
      <p>{collection.completed_turns} successful turns</p>
      {error && <p role="alert">{error}</p>}
      <div className="ragbits-pets-grid">
        {collection.pets.map((pet) => {
          const appearance = PETS.find((item) => item.id === pet.id);
          return (
            <article key={pet.id}>
              {appearance && (
                <div className="ragbits-pets-portrait">
                  <PetAppearance pet={appearance}>
                    <Body frame="sit" />
                  </PetAppearance>
                </div>
              )}
              <h3>{pet.name}</h3>
              <p>{pet.description}</p>
              {!pet.unlocked && (
                <p>
                  {pet.access === "revoke"
                    ? "Locked by an administrator"
                    : `Progress: ${Math.min(collection.completed_turns, pet.completed_turns)} / ${pet.completed_turns}`}
                </p>
              )}
              <button
                type="button"
                disabled={
                  pending || !pet.unlocked || collection.selected === pet.id
                }
                onClick={() => void save(pet.id, collection.enabled)}
              >
                {collection.selected === pet.id
                  ? "Selected"
                  : pet.unlocked
                    ? "Choose"
                    : "Locked"}
              </button>
            </article>
          );
        })}
      </div>
    </section>
  );
}
