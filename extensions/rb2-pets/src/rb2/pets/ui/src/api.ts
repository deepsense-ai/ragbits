import { requireApiSuccess } from "@ragbits/agui";

export interface CollectionPet {
  id: string;
  name: string;
  description: string;
  completed_turns: number;
  /** Days with a successful chat that earn the pet; 0 when days do not. */
  active_days?: number;
  unlocked: boolean;
  earned: boolean;
  access: "automatic" | "grant" | "revoke";
  /** How this application lets a person earn the pet; `null` when turns or an admin unlock it. */
  unlock_hint?: string | null;
}
export interface Collection {
  selected: string;
  enabled: boolean;
  completed_turns: number;
  /** Days on which the person had a successful chat. */
  active_days?: number;
  pets: CollectionPet[];
}
export type PetRequest = (
  path: string,
  init?: RequestInit,
) => Promise<Response>;
export async function readCollection(request: PetRequest): Promise<Collection> {
  const response = await request("/api/pets");
  await requireApiSuccess(response, "Could not load your pets. Please try again.");
  return response.json();
}
/** Saves a selection and visibility; the server refuses a pet the person has not unlocked. */
export async function saveCollection(
  request: PetRequest,
  selected: string,
  enabled: boolean,
): Promise<Collection> {
  const response = await request("/api/pets", {
    method: "PUT",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ selected, enabled }),
  });
  await requireApiSuccess(
    response,
    response.status === 403
      ? "This pet is locked. Refresh your collection and try again."
      : "Could not save your pet. Please try again.",
  );
  return response.json();
}
