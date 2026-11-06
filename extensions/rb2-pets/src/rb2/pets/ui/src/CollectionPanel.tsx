import { useState } from "react";
import { PetPicker } from "./PetPicker";
import { petStage } from "./moments/stage";
import { saveCollection, type Collection, type PetRequest } from "./api";

/** The Pets dialog's body: the show switch and the picker, each change saved at once. */
export function CollectionPanel({
  collection,
  request,
  onSaved,
}: {
  collection: Collection;
  request: PetRequest;
  onSaved: (value: Collection) => void;
}) {
  const [pending, setPending] = useState(false);
  const [error, setError] = useState("");
  const save = async (selected: string, enabled: boolean) => {
    setPending(true);
    setError("");
    try {
      const value = await saveCollection(request, selected, enabled);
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
      <label className="ragbits-pets-switch">
        <span>
          <strong>Show a pet</strong>
          <small>A small companion visits new chats and reacts to what happens. It never changes answers.</small>
        </span>
        <input
          type="checkbox"
          role="switch"
          checked={collection.enabled}
          disabled={pending}
          onChange={(event) => void save(collection.selected, event.target.checked)}
        />
      </label>
      {error && <p role="alert">{error}</p>}
      {collection.enabled && (
        <PetPicker
          collection={collection}
          selected={collection.selected}
          disabled={pending}
          onSelect={(id) => void save(id, collection.enabled)}
        />
      )}
    </section>
  );
}
