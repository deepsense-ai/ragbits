/**
 * Presence — keeps an overlay on screen for its exit.
 *
 * Every overlay (a panel, a drawer, a dialog, the search palette) mounts while it is open and
 * enters with the stylesheet's `.agui-scrim` / `.agui-sheet` / `.agui-pop` animations. Closing
 * would unmount it on the spot, so `Presence` holds the last children it was given while `show`
 * was true for `EXIT_MS` more, marked `data-agui-leaving` (the stylesheet plays the exit) and inert
 * (nothing in it can be clicked, focused or read while it goes). The last children, not the
 * current ones: an owner usually clears what the overlay showed in the same update that closes it.
 *
 * The overlay is closed the moment `show` goes false, only still painted: anything it does on
 * close — giving focus back to its opener — belongs there, read through `useLeaving()`, not in an
 * unmount that comes `EXIT_MS` later. Each opening is a fresh mount, as it was without the exit:
 * reopening while the last one still leaves starts over rather than reviving its state.
 *
 * The wrapper (`.agui-presence`, `display: contents`, so it takes no part in layout) stays the same
 * element for one opening: swapping it in at close would remount the overlay and replay its
 * entrance.
 */
import { createContext, useContext, useLayoutEffect, useRef, useState, type ReactNode } from 'react'

/** How long an overlay's exit plays — `agui-scrim-out` and its siblings in base.css. */
export const EXIT_MS = 100

const Leaving = createContext(false)

/** Whether the overlay this renders in has closed and is only playing its exit. */
export function useLeaving(): boolean {
    return useContext(Leaving)
}

export function Presence({ show, children }: { show: boolean; children: ReactNode }) {
    const last = useRef(children)
    if (show) last.current = children
    const [shown, setShown] = useState(show)
    const [leaving, setLeaving] = useState(false)
    const [opening, setOpening] = useState(0)
    if (show !== shown) {
        setShown(show)
        setLeaving(!show)
        if (show) setOpening(opening + 1)
    }
    const wrapper = useRef<HTMLDivElement>(null)

    // Before paint, so no frame shows a leaving overlay that still takes keys.
    useLayoutEffect(() => {
        if (wrapper.current) wrapper.current.inert = leaving
        if (!leaving) return
        const timer = setTimeout(() => setLeaving(false), EXIT_MS)
        return () => clearTimeout(timer)
    }, [leaving])

    if (!show && !leaving) return null
    return (
        <div
            key={opening}
            ref={wrapper}
            className="agui-presence"
            data-agui-leaving={leaving ? '' : undefined}
            aria-hidden={leaving || undefined}
        >
            <Leaving.Provider value={leaving}>{show ? children : last.current}</Leaving.Provider>
        </div>
    )
}
