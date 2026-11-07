import { cleanup, render, screen } from "@testing-library/react";
import { ChatStore, EMPTY_UI_CONFIG } from "@ragbits/agui";
import { ShellSurfaces, type ChatPluginUiContext } from "@ragbits/chat";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { petsPlugin } from "../src/index";

function context(featureConfig: unknown): ChatPluginUiContext {
  return {
    scopes: null,
    apiUrl: "https://pet.test",
    variant: "full",
    store: new ChatStore({ url: "/agui" }),
    uiConfig: EMPTY_UI_CONFIG,
    featureConfig,
    readOnly: false,
    sharedWithMe: false,
    openedConversation: null,
    shell: new ShellSurfaces(),
    openConversation: vi.fn(async () => true),
    slots: {
      headerActions: null,
      headerCenter: null,
      sidebar: document.body,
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

beforeEach(() => {
  // The collection never arrives: the entry does not wait for it.
  vi.stubGlobal("fetch", vi.fn(() => new Promise(() => {})));
});
afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

it.each([
  ["the server leaves the option on", undefined, {}, true],
  ["the server turns the entry off", undefined, { workspace_entry: false }, false],
  ["the host asks for it whatever the server says", true, { workspace_entry: false }, true],
  ["the host leaves it out whatever the server says", false, {}, false],
])("offers the Pets entry when %s", (_case, entry, featureConfig, shown) => {
  const Ui = petsPlugin({ entry }).Ui!;
  render(<Ui ctx={context(featureConfig)} />);
  expect(screen.queryByTestId("pets-workspace-item") !== null).toBe(shown);
});
