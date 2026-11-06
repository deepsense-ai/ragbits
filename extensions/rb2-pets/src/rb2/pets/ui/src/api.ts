export interface CollectionPet {
  id: string;
  name: string;
  description: string;
  completed_turns: number;
  unlocked: boolean;
  earned: boolean;
  access: "automatic" | "grant" | "revoke";
}
export interface Collection {
  selected: string;
  enabled: boolean;
  completed_turns: number;
  pets: CollectionPet[];
}
export type PetRequest = (
  path: string,
  init?: RequestInit,
) => Promise<Response>;
export async function readCollection(request: PetRequest): Promise<Collection> {
  const response = await request("/api/pets");
  if (!response.ok)
    throw new Error("Could not load your pets. Please try again.");
  return response.json();
}
