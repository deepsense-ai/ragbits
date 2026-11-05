/**
 * Typewriter reveal for streamed assistant text — a render-time smoothing that decouples the
 * *display* rate from the token *arrival* rate.
 *
 * The store delivers text in batches (one fold per flush), and some SDKs even deliver a whole
 * message as a single delta (the Claude non-streaming path). Either way the raw text jumps in
 * chunks. This hook reveals a growing prefix of that text at a steady, self-pacing rate — so the
 * reply appears token-by-token like ChatGPT regardless of which adapter produced it, and regardless
 * of how coarse its deltas were.
 *
 * It reveals fast when far behind (keeping up with a fast model, bounded lag) and eases as it
 * catches up, then idles with no animation frame scheduled. A finished/replayed message (not
 * streaming) shows in full immediately, and `prefers-reduced-motion` disables the animation.
 */
import { useEffect, useState } from 'react'

// How quickly the visible text catches up to the received text: each frame reveals a fraction of the
// outstanding characters sized so the backlog clears in roughly this many ms — smoothing sub-window
// bursts while keeping the visible text at most ~this far behind a fast stream.
const CATCH_UP_MS = 220

/** Whether the reader asked for reduced motion; false where there is no `matchMedia` (jsdom). */
export function prefersReducedMotion(): boolean {
    // `matchMedia` is absent in some non-browser environments (jsdom) — default to animating there.
    if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') {
        return false
    }
    return window.matchMedia('(prefers-reduced-motion: reduce)').matches
}

export function useSmoothText(text: string, streaming: boolean): string {
    const reduced = prefersReducedMotion()
    const animate = streaming && !reduced
    // Not animating (a finished/replayed message, or reduced motion) shows the full text at once;
    // an actively streaming message reveals from the start.
    const [count, setCount] = useState(() => (animate ? 0 : text.length))

    useEffect(() => {
        if (reduced) {
            setCount(text.length)
            return
        }
        // The effect re-runs whenever `text` grows (or `streaming` flips), so `text.length` is the
        // fixed target for this run; the loop reveals up to it and then stops scheduling frames.
        // `count` is only read to seed the local mirror (intentionally not a dependency — depending
        // on it would rebuild the loop every frame).
        let current = count
        if (current >= text.length) return

        let raf = 0
        let last = performance.now()
        const step = (now: number) => {
            const dt = Math.max(0, now - last)
            last = now
            const remaining = text.length - current
            const reveal = Math.max(1, Math.ceil((remaining * dt) / CATCH_UP_MS))
            current = Math.min(text.length, current + reveal)
            // Monotonic: never let the visible count go backwards if the effect re-seeds `current`
            // from a slightly-stale `count` across a flush.
            setCount((shown) => Math.max(shown, current))
            // Keep going until caught up — even after the stream ends, so the final chunk reveals
            // smoothly rather than snapping. Idle (no frame scheduled) once there's nothing left.
            if (current < text.length) raf = requestAnimationFrame(step)
        }
        raf = requestAnimationFrame(step)
        return () => cancelAnimationFrame(raf)
        // eslint-disable-next-line react-hooks/exhaustive-deps -- `count` seeds only; see comment
    }, [text, streaming, reduced])

    // A message only grows; clamp against a shorter replacement (e.g. a reset) leaving count past end.
    return text.slice(0, Math.min(count, text.length))
}
