import { useEffect, useRef, useState } from "react";
import type { PetFrame } from "../petSprites";
import { reducedMotion } from "../petSchedule";

const FRAME_MS = 150;

/** One step of a moment: the pose CSS plays (`data-pose`), the frames it shows, and for how long. */
export interface Beat {
  pose: string;
  frames: readonly PetFrame[];
  ms: number;
}

/**
 * Walks a moment's beats: each one shows its frames (alternating every 150 ms when it has two)
 * for `ms`, then the next. A looping list starts over; otherwise `onDone` runs after the last.
 * Passing a different list restarts from its first beat.
 */
export function useBeats(
  beats: readonly Beat[],
  { loop = false, onDone }: { loop?: boolean; onDone?: () => void } = {},
): { pose: string; frame: PetFrame; step: number } {
  const [cursor, setCursor] = useState({ beats, index: 0 });
  const [tick, setTick] = useState(0);
  const done = useRef(onDone);
  done.current = onDone;
  const index = cursor.beats === beats ? cursor.index : 0;
  if (cursor.beats !== beats) setCursor({ beats, index: 0 });
  const beat = beats[index];

  useEffect(() => {
    const timer = setTimeout(() => {
      if (index + 1 < beats.length) setCursor({ beats, index: index + 1 });
      else if (loop) setCursor({ beats, index: 0 });
      else done.current?.();
    }, beat.ms);
    return () => clearTimeout(timer);
  }, [beats, index, beat.ms, loop]);

  useEffect(() => {
    if (beat.frames.length < 2 || reducedMotion()) return;
    const timer = setInterval(() => setTick((value) => value + 1), FRAME_MS);
    return () => clearInterval(timer);
  }, [beat]);

  return {
    pose: beat.pose,
    frame: beat.frames[tick % beat.frames.length],
    step: index,
  };
}

/** Everything that reads other packages' DOM: re-read once per frame after the page changes. */
const domReaders = new Set<() => void>();
let domObserver: MutationObserver | null = null;
let domFrame = 0;

function watchDom(reader: () => void): () => void {
  domReaders.add(reader);
  domObserver ??= new MutationObserver(() => {
    domFrame ||= requestAnimationFrame(() => {
      domFrame = 0;
      domReaders.forEach((read) => read());
    });
  });
  if (domReaders.size === 1)
    domObserver.observe(document.body, { childList: true, subtree: true });
  return () => {
    domReaders.delete(reader);
    if (domReaders.size) return;
    domObserver?.disconnect();
    if (domFrame) cancelAnimationFrame(domFrame);
    domFrame = 0;
  };
}

/**
 * What `read` returns from the page right now, read again whenever the DOM changes. For
 * surfaces another package renders, which offer no hook to be told about. All readers share one
 * observer and read at most once per frame.
 */
export function useDomValue<T>(read: () => T): T {
  const [value, setValue] = useState(read);
  useEffect(() => {
    const check = () => setValue(read());
    check();
    return watchDom(check);
  }, [read]);
  return value;
}
