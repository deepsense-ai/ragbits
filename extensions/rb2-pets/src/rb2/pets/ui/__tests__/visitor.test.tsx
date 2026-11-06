import { petStage } from "../src/index";
import { ShellSurfaces } from "@ragbits/chat";
import {
  cleanup,
  act,
  render,
  screen,
  fireEvent,
} from "@testing-library/react";
import { ChatStore, EMPTY_UI_CONFIG } from "@ragbits/agui";
import type { ChatPluginUiContext } from "@ragbits/chat";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { Pet } from "../src/index";
import type { PetSchedule } from "../src/index";
import {
  HEART_FRAME,
  PET_FRAMES,
  PET_PALETTE,
  framePixels,
} from "../src/index";

const schedule: PetSchedule = {
  firstVisit: [100, 100],
  nextVisit: [500, 500],
  stay: [300, 300],
  travel: 50,
};

function context(
  store: ChatStore,
  variant: ChatPluginUiContext["variant"] = "full",
): ChatPluginUiContext {
  return {
    scopes: null,
    apiUrl: "https://pet.test",
    variant,
    store,
    uiConfig: EMPTY_UI_CONFIG,
    featureConfig: undefined,
    readOnly: false,
    sharedWithMe: false,
    openedConversation: null,
    shell: new ShellSurfaces(),
    openConversation: vi.fn(async () => true),
    slots: {
      headerActions: null,
      headerCenter: null,
      sidebar: null,
      menu: null,
      composerAbove: null,
      dock: null,
    },
    setFeedback: vi.fn(),
    setSlashCommands: vi.fn(),
    onAuthError: vi.fn(),
    setSelection: vi.fn(),
    setMessageActions: vi.fn(),
    renderers: undefined,
  };
}

const advance = (ms: number) => act(() => vi.advanceTimersByTime(ms));

beforeEach(() => {
  vi.useFakeTimers();
  petStage.apply({ selected: "rabbit", enabled: true });
  vi.spyOn(Math, "random").mockReturnValue(0.5);
});
afterEach(() => {
  cleanup();
  vi.useRealTimers();
  vi.restoreAllMocks();
});

it("visits a fresh chat, sits, leaves and comes back later", () => {
  render(
    <Pet ctx={context(new ChatStore({ url: "/agui" }))} schedule={schedule} />,
  );
  const pet = screen.getByTestId("ragbits-pet");
  expect(pet).toHaveAttribute("data-phase", "hidden");
  expect(pet).toHaveAttribute("aria-hidden", "true");
  advance(100);
  expect(pet).toHaveAttribute("data-phase", "arriving");
  advance(50);
  expect(pet).toHaveAttribute("data-phase", "staying");
  expect(pet).not.toHaveAttribute("aria-hidden", "true");
  advance(300);
  expect(pet).toHaveAttribute("data-phase", "leaving");
  advance(50);
  expect(pet).toHaveAttribute("data-phase", "hidden");
  advance(100);
  expect(pet).toHaveAttribute("data-phase", "hidden");
  advance(400);
  expect(pet).toHaveAttribute("data-phase", "arriving");
});

it("hops off as soon as the conversation has a turn and stays away", () => {
  const store = new ChatStore({ url: "/agui" });
  render(<Pet ctx={context(store)} schedule={schedule} />);
  advance(100);
  advance(50);
  const pet = screen.getByTestId("ragbits-pet");
  expect(pet).toHaveAttribute("data-phase", "staying");
  act(() =>
    store.append([{ type: "USER_MESSAGE", id: "one", content: "Hello" }]),
  );
  expect(pet).toHaveAttribute("data-phase", "hidden");
  advance(10000);
  expect(pet).toHaveAttribute("data-phase", "hidden");
});

it("gets happy when greeted and stays a little longer", () => {
  render(
    <Pet ctx={context(new ChatStore({ url: "/agui" }))} schedule={schedule} />,
  );
  advance(100);
  advance(50);
  const pet = screen.getByTestId("ragbits-pet");
  advance(200);
  fireEvent.click(pet);
  expect(pet).toHaveAttribute("data-mood", "happy");
  expect(pet.querySelector(".ragbits-pet-heart")).not.toBeNull();
  expect(pet.querySelector(".ragbits-pet-body")).toHaveAttribute(
    "data-frame",
    "happy",
  );
  advance(200);
  expect(pet).toHaveAttribute("data-phase", "staying");
  advance(100);
  expect(pet).toHaveAttribute("data-phase", "leaving");
  expect(pet.querySelector(".ragbits-pet-heart")).toBeNull();
});

it("alternates hop frames while travelling", () => {
  render(
    <Pet
      ctx={context(new ChatStore({ url: "/agui" }))}
      schedule={{ ...schedule, travel: 1000 }}
    />,
  );
  advance(100);
  const body = () =>
    screen.getByTestId("ragbits-pet").querySelector(".ragbits-pet-body");
  expect(body()).toHaveAttribute("data-frame", "sit");
  advance(220);
  expect(body()).toHaveAttribute("data-frame", "hop");
  advance(220);
  expect(body()).toHaveAttribute("data-frame", "sit");
});

it("stays out of the embedded variant", () => {
  render(
    <Pet
      ctx={context(new ChatStore({ url: "/agui" }), "embedded")}
      schedule={schedule}
    />,
  );
  advance(1000);
  expect(screen.queryByTestId("ragbits-pet")).toBeNull();
});

it.each(Object.entries({ ...PET_FRAMES, heart: HEART_FRAME }))(
  "keeps the %s sprite rectangular and within the palette",
  (_name, rows) => {
    expect(new Set(rows.map((row) => row.length)).size).toBe(1);
    for (const [x, y, fill] of framePixels(rows)) {
      expect(rows[y][x]).not.toBe(".");
      expect(Object.values(PET_PALETTE)).toContain(fill);
    }
  },
);
