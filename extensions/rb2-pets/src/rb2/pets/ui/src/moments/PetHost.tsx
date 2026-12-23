import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { useChatSelector } from "@ragbits/agui-react";
import type { ChatPluginUiContext } from "@ragbits/chat";
import {
  BookwormPet,
  BugHuntMoment,
  FallMoment,
  NapPet,
  ScientistPet,
} from "./moments";
import { useDomValue } from "./hooks";
import { HostPortal } from "./scene";
import { petStage, usePetStage } from "./stage";

/** The bookworm reads at least this long before the user can catch it at it... */
const READ_AT_LEAST_MS = 2000;
/** ...and looks up by itself after this long. */
const READ_AT_MOST_MS = 7000;
/** An error that shows this long after the turn went quiet is an old one, read back. */
const FRESH_ERROR_MS = 4000;

const SKILLS_PANEL = '[data-testid="skills-panel"]';

const findError = (): Element | null => {
  const errors = document.querySelectorAll(".agui-error");
  if (errors.length) return errors[errors.length - 1];
  return (
    Array.from(document.querySelectorAll("footer [role='status']")).find(
      (notice) => notice.textContent?.includes("Reload conversation"),
    ) ?? null
  );
};
const findReportBar = () =>
  document.querySelector('[data-testid="bugreports-selection-bar"]');
const findMemoryPanel = () =>
  document.querySelector('[data-testid="memory-panel"]');
const findSkillsPanel = () => document.querySelector(SKILLS_PANEL);
/** The empty "Your skills" box's glyph, which the napping rabbit stands in for. */
const findEmptySkillsGlyph = () =>
  Array.from(document.querySelectorAll(`${SKILLS_PANEL} .border-dashed`))
    .find((box) => box.textContent?.includes("No skills of your own yet"))
    ?.querySelector(":scope > span:not(.ragbits-pet-scene-nap-slot)") ?? null;
const PERSONAL_TAB = `${SKILLS_PANEL} [role="tab"][data-testid="tab-personal"][aria-selected="true"]`;
/** The personal rows, or null while another tab is open: each visit to the tab starts a new baseline. */
const readPersonalSkills = (): string | null =>
  document.querySelector(PERSONAL_TAB)
    ? Array.from(
        document.querySelectorAll(
          `${SKILLS_PANEL} li[data-testid^="skill-personal-"]`,
        ),
      )
        .map((row) => row.getAttribute("data-testid"))
        .join("|")
    : null;

/** Errors already looked at, and the conversations the rabbit already fell in. */

/**
 * The rabbit's moments on surfaces other packages render: the run error card, the Skills and
 * Memory panels, and the bar that picks the messages for a bug report. It reads the "Show the rabbit" preference for every moment.
 */
export function PetHost({ ctx }: { ctx: ChatPluginUiContext }) {
  const { enabled } = usePetStage();
  if (!enabled || ctx.variant !== "full") return null;
  return (
    <>
      <ErrorFall ctx={ctx} />
      <SkillsLab />
      <BugHunt />
      <MemoryReader />
    </>
  );
}

function ErrorFall({ ctx }: { ctx: ChatPluginUiContext }) {
  const seenErrors = useRef(new WeakSet<Element>()).current;
  const fellIn = useRef(new Set<string>()).current;
  const busy = useChatSelector(ctx.store, (state) => state.phase !== "idle");
  // When the last turn ended: never, until one runs while the page is open.
  const quietSince = useRef(0);
  useEffect(() => {
    if (busy) quietSince.current = Number.POSITIVE_INFINITY;
    else if (quietSince.current === Number.POSITIVE_INFINITY)
      quietSince.current = Date.now();
  }, [busy]);
  const error = useDomValue(findError);
  const [host, setHost] = useState<Element | null>(null);
  useEffect(() => {
    if (!error || seenErrors.has(error)) return;
    seenErrors.add(error);
    const fresh =
      quietSince.current === Number.POSITIVE_INFINITY ||
      Date.now() - quietSince.current < FRESH_ERROR_MS;
    const where = window.location.pathname;
    if (!fresh || fellIn.has(where) || !petStage.claim("fall")) return;
    fellIn.add(where);
    setHost(error);
  }, [error, seenErrors, fellIn]);
  useEffect(() => () => petStage.release("fall"), []);
  if (!host) return null;
  return (
    <HostPortal host={host}>
      <FallMoment
        onDone={() => {
          petStage.release("fall");
          setHost(null);
        }}
      />
    </HostPortal>
  );
}

function SkillsLab() {
  const panel = useDomValue(findSkillsPanel);
  const glyph = useDomValue(findEmptySkillsGlyph);
  const skills = useDomValue(readPersonalSkills);
  const known = useRef<string | null>(null);
  const [poof, setPoof] = useState(0);
  useEffect(() => {
    if (!panel || skills === null) {
      known.current = null;
      return;
    }
    const before = known.current?.split("|").filter(Boolean) ?? null;
    known.current = skills;
    if (!before) return;
    const added = skills.split("|").filter((id) => id && !before.includes(id));
    if (!added.length) return;
    setPoof((count) => count + 1);
    const row = panel.querySelector(`[data-testid="${added[0]}"]`);
    row?.classList.add("ragbits-pet-scene-fresh");
    setTimeout(() => row?.classList.remove("ragbits-pet-scene-fresh"), 2400);
  }, [panel, skills]);
  if (!panel) return null;
  if (glyph) return <NapInPlaceOf glyph={glyph} />;
  return (
    <HostPortal host={panel}>
      <ScientistPet poof={poof} />
    </HostPortal>
  );
}

/** Puts the napping rabbit where `glyph` was, hiding the glyph while it sleeps there. */
function NapInPlaceOf({ glyph }: { glyph: Element }) {
  const [slot, setSlot] = useState<HTMLElement | null>(null);
  useLayoutEffect(() => {
    const element = document.createElement("span");
    element.className = "ragbits-pet-scene-nap-slot";
    glyph.before(element);
    glyph.setAttribute("data-ragbits-pet-scene-replaced", "");
    setSlot(element);
    return () => {
      element.remove();
      glyph.removeAttribute("data-ragbits-pet-scene-replaced");
    };
  }, [glyph]);
  return slot && createPortal(<NapPet />, slot);
}

/** Each time the report bar opens, the rabbit hunts the bug along its top edge, once. */
function BugHunt() {
  useEffect(() => () => petStage.release("bug-hunt"), []);
  const bar = useDomValue(findReportBar);
  const [host, setHost] = useState<Element | null>(null);
  useEffect(() => {
    if (bar && petStage.claim("bug-hunt")) setHost(bar);
  }, [bar]);
  useEffect(() => {
    if (!bar && host) {
      petStage.release("bug-hunt");
      setHost(null);
    }
  }, [bar, host]);
  if (!host) return null;
  return (
    <HostPortal host={host}>
      <BugHuntMoment
        onDone={() => {
          petStage.release("bug-hunt");
          setHost(null);
        }}
      />
    </HostPortal>
  );
}

/**
 * Each time the Memory panel opens, the rabbit sits in it reading its book of memories. Once the
 * user moves, scrolls or types in the panel (or after a while), it notices and runs off with it.
 */
function MemoryReader() {
  const panel = useDomValue(findMemoryPanel);
  const [reading, setReading] = useState<{
    panel: Element;
    noticed: boolean;
  } | null>(null);
  useEffect(() => {
    setReading(panel ? { panel, noticed: false } : null);
  }, [panel]);
  const open = reading?.panel;
  const noticed = reading?.noticed ?? true;
  useEffect(() => {
    if (!open || noticed) return;
    const notice = () =>
      setReading((current) =>
        current && current.panel === open
          ? { ...current, noticed: true }
          : current,
      );
    const events = ["pointermove", "wheel", "keydown"] as const;
    const listen = setTimeout(
      () => events.forEach((name) => open.addEventListener(name, notice)),
      READ_AT_LEAST_MS,
    );
    const giveUp = setTimeout(notice, READ_AT_MOST_MS);
    return () => {
      clearTimeout(listen);
      clearTimeout(giveUp);
      events.forEach((name) => open.removeEventListener(name, notice));
    };
  }, [open, noticed]);
  if (!reading) return null;
  // The panel's footer holds Add memory: the rabbit stands on top of it, not over it.
  const footer = reading.panel.querySelector(
    ":scope > .border-t:not(.overflow-y-auto)",
  );
  return (
    <HostPortal host={footer ?? reading.panel}>
      <BookwormPet noticed={reading.noticed} onDone={() => setReading(null)} />
    </HostPortal>
  );
}
