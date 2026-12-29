import { cleanup, render, waitFor } from "@testing-library/react";
import { ChatStore } from "@ragbits/agui";
import type { ChatPluginUiContext } from "@ragbits/chat";
import { afterEach, beforeEach, expect, it } from "vitest";
import { PetHost } from "../src/moments/PetHost";
import { petStage } from "../src/index";

const FRESH = "ragbits-pet-scene-fresh";

/** The parts of the skills panel the rabbit reads: its tabs and the personal rows. */
function skillsPanel() {
  const panel = document.createElement("div");
  panel.dataset.testid = "skills-panel";
  const personalTab = document.createElement("button");
  personalTab.setAttribute("role", "tab");
  personalTab.dataset.testid = "tab-personal";
  personalTab.setAttribute("aria-selected", "false");
  const list = document.createElement("ul");
  panel.append(personalTab, list);
  document.body.append(panel);
  const row = (name: string) => {
    const item = document.createElement("li");
    item.dataset.testid = `skill-personal-${name}`;
    list.append(item);
    return item;
  };
  const showPersonal = (names: string[]) => {
    personalTab.setAttribute("aria-selected", "true");
    return names.map(row);
  };
  const leavePersonal = () => {
    personalTab.setAttribute("aria-selected", "false");
    list.replaceChildren();
  };
  return { panel, row, showPersonal, leavePersonal };
}

const context = () =>
  ({ variant: "full", store: new ChatStore({ url: "/agui" }) }) as unknown as ChatPluginUiContext;

beforeEach(() => {
  petStage.setEnabled(true);
});

afterEach(() => {
  cleanup();
  document.body.replaceChildren();
});

it("marks only a skill added while Personal is open, not the rows already there each time the tab opens", async () => {
  const { panel, row, showPersonal, leavePersonal } = skillsPanel();
  render(<PetHost ctx={context()} />);
  await waitFor(() => expect(panel.querySelector(".ragbits-pet-scene-lab")).not.toBeNull());

  const shown = showPersonal(["alpha", "beta"]);
  await new Promise((done) => setTimeout(done, 50));
  expect(shown.some((item) => item.classList.contains(FRESH))).toBe(false);

  const added = row("gamma");
  await waitFor(() => expect(added).toHaveClass(FRESH));

  leavePersonal();
  await new Promise((done) => setTimeout(done, 50));
  const again = showPersonal(["alpha", "beta", "gamma"]);
  await new Promise((done) => setTimeout(done, 50));
  expect(again.some((item) => item.classList.contains(FRESH))).toBe(false);
});
