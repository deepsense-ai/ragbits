import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  PETS,
  PET_ANIMATIONS,
  PET_PALETTE,
  PetPicker,
  PetPreview,
  petStage,
  type Collection,
} from "../src/index";
import { CollectionPanel } from "../src/CollectionPanel";

const collection: Collection = {
  selected: "rabbit",
  enabled: true,
  completed_turns: 3,
  pets: [
    {
      id: "rabbit",
      name: "Rabbit",
      description: "",
      completed_turns: 0,
      unlocked: true,
      earned: false,
      access: "automatic",
    },
    {
      id: "whale",
      name: "Whale",
      description: "",
      completed_turns: 10,
      unlocked: false,
      earned: false,
      access: "automatic",
    },
  ],
};
beforeEach(() => petStage.apply(collection));
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

it("does not submit a locked pet and preserves selection when saving is refused", async () => {
  const request = vi.fn(async () => new Response("{}", { status: 403 }));
  const saved = vi.fn();
  const available = {
    ...collection,
    pets: collection.pets.map((pet) => ({ ...pet, unlocked: true })),
  };
  const { rerender } = render(
    <CollectionPanel collection={collection} request={request} onSaved={saved} />,
  );
  const whale = screen.getByRole("radio", { name: /Whale, locked/ });
  expect(whale).toHaveAttribute("aria-disabled", "true");
  fireEvent.click(whale);
  expect(request).not.toHaveBeenCalled();
  rerender(
    <CollectionPanel collection={available} request={request} onSaved={saved} />,
  );
  fireEvent.click(screen.getByRole("radio", { name: "Whale" }));
  await screen.findByRole("alert");
  expect(saved).not.toHaveBeenCalled();
  expect(petStage.get().selected).toBe("rabbit");
});

it("applies only the selection returned by the server", async () => {
  const value = {
    ...collection,
    selected: "whale",
    pets: collection.pets.map((pet) => ({ ...pet, unlocked: true })),
  };
  const request = vi.fn(async () => new Response(JSON.stringify(value)));
  const saved = vi.fn();
  render(
    <CollectionPanel
      collection={{ ...value, selected: "rabbit" }}
      request={request}
      onSaved={saved}
    />,
  );
  fireEvent.click(screen.getByRole("radio", { name: "Whale" }));
  await waitFor(() => expect(saved).toHaveBeenCalledWith(value));
  expect(petStage.get().selected).toBe("whale");
});

it("keeps catalog order and folds a long collection behind Show all", () => {
  const many: Collection = {
    ...collection,
    selected: "whale",
    pets: Array.from({ length: 10 }, (_, index) => ({
      ...collection.pets[0],
      id: index === 0 ? "rabbit" : index === 9 ? "whale" : `pet-${index}`,
      name: index === 9 ? "Whale" : `Pet ${index}`,
    })),
  };
  render(<PetPicker collection={many} selected="whale" onSelect={vi.fn()} />);
  const radios = screen.getAllByRole("radio");
  expect(radios).toHaveLength(8);
  expect(radios[0]).toHaveAttribute("aria-checked", "false");
  fireEvent.click(screen.getByRole("button", { name: "Show all 10 pets" }));
  expect(screen.getAllByRole("radio")).toHaveLength(10);
});

it.each(PETS)("$id implements every frame on the shared stage", (pet) => {
  for (const rows of Object.values(pet.frames)) {
    expect(rows).toHaveLength(18);
    expect(rows.every((row) => row.length === 14)).toBe(true);
    expect(
      rows
        .join("")
        .split("")
        .every((pixel) => pixel === "." || pixel in PET_PALETTE),
    ).toBe(true);
  }
});

it.each(
  PETS.flatMap((pet) =>
    PET_ANIMATIONS.map(([animation]) => ({ pet: pet.id, animation })),
  ),
)(
  "$pet previews $animation without changing the active collection",
  ({ pet, animation }) => {
    vi.useFakeTimers();
    const { container } = render(
      <PetPreview petId={pet} animation={animation} />,
    );
    expect(container.querySelector("svg")).not.toBeNull();
    act(() => vi.advanceTimersByTime(300));
    expect(petStage.get().selected).toBe("rabbit");
    expect(petStage.get().active).toBeNull();
  },
);
