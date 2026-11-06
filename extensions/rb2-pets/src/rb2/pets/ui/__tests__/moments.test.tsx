import {
  cleanup,
  act,
  fireEvent,
  render,
  screen,
} from "@testing-library/react";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import {
  DRIVER_FRAMES,
  PET_PALETTE,
  PROP_FRAMES,
  framePixels,
} from "../src/index";
import { useMcpPet } from "../src/index";
import {
  BookwormPet,
  BugHuntMoment,
  FallMoment,
  NapPet,
  ScientistPet,
} from "../src/index";
import { petStage } from "../src/index";
import { FirstTaskParty, ScheduledPet } from "../src/index";

/** Time in 50 ms steps, so each beat's effect schedules the next before time moves on. */
const advance = (ms: number) => {
  for (let elapsed = 0; elapsed < ms; elapsed += 50)
    act(() => vi.advanceTimersByTime(50));
};
const pose = (container: HTMLElement, selector: string) =>
  container.querySelector(selector)?.getAttribute("data-pose");

beforeEach(() => {
  vi.useFakeTimers();
  window.localStorage.clear();
  petStage.setEnabled(true);
  petStage.release(petStage.get().active ?? "");
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

it.each(Object.entries({ ...PROP_FRAMES, ...DRIVER_FRAMES }))(
  "keeps the %s sprite rectangular and within the palette",
  (_name, rows) => {
    expect(new Set(rows.map((row) => row.length)).size).toBe(1);
    for (const [x, y, fill] of framePixels(rows)) {
      expect(rows[y][x]).not.toBe(".");
      expect(Object.values(PET_PALETTE)).toContain(fill);
    }
  },
);

it("lets one moment hold the stage at a time, and none while the rabbit is off", () => {
  expect(petStage.claim("fall")).toBe(true);
  expect(petStage.claim("drive")).toBe(false);
  petStage.release("fall");
  expect(petStage.claim("drive")).toBe(true);

  petStage.setEnabled(false);

  expect(petStage.get().active).toBeNull();
  expect(petStage.claim("fall")).toBe(false);
});

it("walks the fall through to its end", () => {
  const onDone = vi.fn();
  const { container } = render(<FallMoment onDone={onDone} />);
  expect(pose(container, ".ragbits-pet-scene-fall")).toBe("in");

  advance(3100);
  expect(pose(container, ".ragbits-pet-scene-fall")).toBe("dazed");
  expect(container.querySelectorAll(".ragbits-pet-scene-star")).toHaveLength(3);

  advance(5800);
  expect(onDone).toHaveBeenCalledOnce();
});

it("wakes the napping rabbit when clicked, then lets it sleep again", () => {
  const { container } = render(<NapPet />);
  fireEvent.click(screen.getByRole("button", { name: "Wake the pet" }));
  expect(pose(container, ".ragbits-pet-scene-nap")).toBe("wake");

  advance(800);
  expect(pose(container, ".ragbits-pet-scene-nap")).toBe("cheer");

  advance(2400);
  expect(pose(container, ".ragbits-pet-scene-nap")).toBe("sleep");
});

it("rings the clock when a scheduled task starts running", () => {
  const view = (running: number) => (
    <div role="dialog">
      <ScheduledPet running={running} />
    </div>
  );
  const { container, rerender } = render(view(0));
  expect(pose(container, ".ragbits-pet-scene-clock")).toBe("wait");
  rerender(view(1));
  expect(pose(container, ".ragbits-pet-scene-clock")).toBe("ring");
});

it("throws the first-task party once per user", () => {
  const now = new Date().toISOString();
  const first = render(<FirstTaskParty createdAt={now} />);
  expect(
    first.container.querySelector(".ragbits-pet-scene-party"),
  ).not.toBeNull();
  advance(4000);
  first.unmount();

  const second = render(<FirstTaskParty createdAt={now} />);

  expect(second.container.querySelector(".ragbits-pet-scene-party")).toBeNull();
});

function McpDrawer({
  client,
  isOpen = true,
}: {
  client: string;
  isOpen?: boolean;
}) {
  const { drive, rabbit } = useMcpPet(isOpen);
  return (
    <div role="dialog">
      <button type="button" onClick={() => drive(client)}>
        Copy
      </button>
      {rabbit}
    </div>
  );
}

it("drives the MCP car once per assistant", () => {
  const { container } = render(<McpDrawer client="claude-code" />);
  fireEvent.click(screen.getByRole("button", { name: "Copy" }));
  expect(container.querySelector(".ragbits-pet-scene-drive")).not.toBeNull();

  advance(4000);
  expect(container.querySelector(".ragbits-pet-scene-drive")).toBeNull();
  fireEvent.click(screen.getByRole("button", { name: "Copy" }));

  expect(container.querySelector(".ragbits-pet-scene-drive")).toBeNull();
});

it("frees the stage when the MCP drawer closes mid-drive", () => {
  const { rerender } = render(<McpDrawer client="codex" />);
  fireEvent.click(screen.getByRole("button", { name: "Copy" }));
  expect(petStage.get().active).toBe("drive");

  rerender(<McpDrawer client="codex" isOpen={false} />);

  expect(petStage.get().active).toBeNull();
});

it("nets the bug, loses it, and hops off after it", () => {
  const onDone = vi.fn();
  const { container } = render(<BugHuntMoment onDone={onDone} />);

  advance(2000);
  expect(pose(container, ".ragbits-pet-scene-hunt")).toBe("caught");
  expect(container.querySelector(".ragbits-pet-scene-netted")).not.toBeNull();

  advance(2100);
  expect(pose(container, ".ragbits-pet-scene-hunt")).toBe("escape");
  expect(container.querySelector(".ragbits-pet-scene-netted")).toBeNull();

  advance(3400);
  expect(onDone).toHaveBeenCalledOnce();
});

it("reads until it notices the user, then runs off with the book shut", () => {
  const onDone = vi.fn();
  const view = (noticed: boolean) => (
    <BookwormPet noticed={noticed} onDone={onDone} />
  );
  const { container, rerender } = render(view(false));
  advance(6000);
  expect(pose(container, ".ragbits-pet-scene-bookworm")).toMatch(/read|turn/);
  expect(onDone).not.toHaveBeenCalled();

  rerender(view(true));
  advance(800);
  expect(pose(container, ".ragbits-pet-scene-bookworm")).toBe("startle");
  expect(
    container.querySelector(".ragbits-pet-scene-book.is-shut"),
  ).not.toBeNull();

  advance(1700);
  expect(onDone).toHaveBeenCalledOnce();
});

it("mixes a new skill once, not again each time the panel reopens", () => {
  const first = render(<ScientistPet poof={0} />);
  first.rerender(<ScientistPet poof={1} />);
  expect(pose(first.container, ".ragbits-pet-scene-lab")).toBe("jiggle");
  first.unmount();

  const reopened = render(<ScientistPet poof={1} />);

  expect(pose(reopened.container, ".ragbits-pet-scene-lab")).toBe("idle");
});
