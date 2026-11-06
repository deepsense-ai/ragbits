import { useEffect, useState, type FormEvent } from "react";
import {
  PET_ANIMATIONS,
  PetPreview,
  type Collection,
  type PetAnimation,
} from "@ragbits-ext/pets";
import "@ragbits-ext/pets/style.css";
import {
  allows,
  PETS_READ,
  PETS_MANAGE,
  type Permissions,
} from "../permissions";
import "./pets.css";

type Pet = {
  id: string;
  name: string;
  description: string;
  completed_turns: number;
};

export function PetsPage({
  project,
  permissions,
}: {
  project: string;
  permissions?: Permissions;
}) {
  const read = allows(permissions, PETS_READ, project);
  const manage = allows(permissions, PETS_MANAGE, project);
  const base = `/api/agents/${encodeURIComponent(project)}/pets`;
  const [pets, setPets] = useState<Pet[]>([]);
  const [animation, setAnimation] = useState<PetAnimation>("visitor");
  const [account, setAccount] = useState("");
  const [loadedAccount, setLoadedAccount] = useState("");
  const [collection, setCollection] = useState<Collection | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    if (!read) return;
    const controller = new AbortController();
    setLoading(true);
    void fetch(base, { signal: controller.signal })
      .then(async (response) => {
        if (!response.ok)
          throw new Error(
            response.status === 404
              ? "This project has not enabled pets."
              : "Could not load pets.",
          );
        const value = (await response.json()) as { pets: Pet[] };
        setPets(value.pets);
        setError("");
      })
      .catch((cause) => {
        if (!controller.signal.aborted) setError(String(cause));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [base, read]);
  const inspect = async (event: FormEvent) => {
    event.preventDefault();
    setBusy(true);
    setError("");
    setCollection(null);
    setLoadedAccount("");
    const user = account.trim();
    try {
      const response = await fetch(`${base}/users/${encodeURIComponent(user)}`);
      if (!response.ok)
        throw new Error(
          response.status === 404
            ? "No signed-in person found for this account."
            : "Could not load this collection.",
        );
      setCollection((await response.json()) as Collection);
      setLoadedAccount(user);
    } catch (cause) {
      setError(String(cause));
    } finally {
      setBusy(false);
    }
  };
  const access = async (
    petId: string,
    value: "grant" | "revoke" | "automatic",
  ) => {
    setBusy(true);
    setError("");
    try {
      const response = await fetch(`${base}/access`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          user_id: loadedAccount,
          pet_id: petId,
          access: value,
        }),
      });
      if (!response.ok)
        throw new Error(
          "Could not change pet access. Check your permissions and try again.",
        );
      setCollection((await response.json()) as Collection);
    } catch (cause) {
      setError(String(cause));
    } finally {
      setBusy(false);
    }
  };
  if (!read)
    return (
      <p role="alert">
        You do not have permission to read pets for this project.
      </p>
    );
  return (
    <section className="pets-page">
      <header>
        <h1>Pets</h1>
        <p>
          Explore every companion and animation. Unlock pets for people, or let
          them earn them.
        </p>
      </header>
      {error && <p role="alert">{error}</p>}
      {loading ? (
        <p role="status">Loading pets…</p>
      ) : (
        pets.length > 0 && (
          <>
            <label>
              Animation{" "}
              <select
                value={animation}
                onChange={(event) =>
                  setAnimation(event.target.value as PetAnimation)
                }
              >
                {PET_ANIMATIONS.map(([id, title]) => (
                  <option key={id} value={id}>
                    {title}
                  </option>
                ))}
              </select>
            </label>
            <div className="pets-gallery">
              {pets.map((pet) => (
                <article key={pet.id}>
                  <h2>{pet.name}</h2>
                  <p>{pet.description}</p>
                  <PetPreview
                    key={`${pet.id}-${animation}`}
                    petId={pet.id}
                    animation={animation}
                  />
                </article>
              ))}
            </div>
            <section className="pets-access">
              <h2>A person's collection</h2>
              <form onSubmit={(event) => void inspect(event)}>
                <label>
                  Account ID or email{" "}
                  <input
                    required
                    value={account}
                    disabled={busy}
                    onChange={(event) => {
                      setAccount(event.target.value);
                      setCollection(null);
                      setLoadedAccount("");
                    }}
                  />
                </label>
                <button type="submit" disabled={busy}>
                  View collection
                </button>
              </form>
              {collection && (
                <>
                  <p>
                    {loadedAccount} · {collection.completed_turns} successful
                    turns · Selected: {collection.selected}
                  </p>
                  <div className="pets-grants">
                    {collection.pets.map((pet) => (
                      <div key={pet.id}>
                        <strong>{pet.name}</strong>
                        <span>
                          {pet.unlocked ? "Unlocked" : "Locked"}
                          {pet.earned ? " · Achievement earned" : ""}
                        </span>
                        {pet.id !== "rabbit" && (
                          <label>
                            Access{" "}
                            <select
                              disabled={!manage || busy}
                              value={pet.access}
                              onChange={(event) =>
                                void access(
                                  pet.id,
                                  event.target.value as
                                    | "grant"
                                    | "revoke"
                                    | "automatic",
                                )
                              }
                            >
                              <option value="automatic">
                                Automatic achievements
                              </option>
                              <option value="grant">Admin unlock</option>
                              <option value="revoke">Locked by admin</option>
                            </select>
                          </label>
                        )}
                      </div>
                    ))}
                  </div>
                </>
              )}
            </section>
          </>
        )
      )}
    </section>
  );
}
