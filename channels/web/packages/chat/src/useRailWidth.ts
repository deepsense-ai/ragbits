/**
 * useRailWidth — user-draggable width for the sidebar rail.
 *
 * The rail (conversation list + the plugin sections pinned under it) is a fixed 16rem in CSS;
 * this hook lets the reader drag its right edge and remembers the result. Two things it is
 * deliberate about:
 *
 *  - The width is *clamped* on every path (stored value, drag, keyboard), so a stale or
 *    hand-edited preference can never leave the rail 4px wide or wider than the conversation.
 *  - The drag runs on pointer capture rather than window listeners: the handle keeps receiving
 *    moves when the cursor outruns it, and a pointer lost to an alert or a tab switch fires
 *    `pointercancel`, which ends the drag like a normal release. Window listeners are still bound
 *    *while dragging*, as the backstop for the one release capture cannot deliver: the handle
 *    unmounting mid-drag (see `stopDrag`).
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import { safeStorage } from './safeStorage'

const RAIL_WIDTH_KEY = 'agui.railWidth'

/** Narrow enough that a conversation title still reads; wide enough not to be a sliver. */
export const RAIL_MIN_PX = 200
/** The cap the ask calls for: past this the rail starts competing with the conversation. */
export const RAIL_MAX_PX = 480
/** 16rem — the width `.agui-rail` uses when nothing is stored. */
export const RAIL_DEFAULT_PX = 256
/** Arrow-key step, so the handle is usable without a pointer. */
const RAIL_KEY_STEP = 16

const clamp = (px: number): number =>
    Math.min(RAIL_MAX_PX, Math.max(RAIL_MIN_PX, Math.round(px)))

interface Drag {
    pointerId: number
    startX: number
    startWidth: number
}

export interface RailWidth {
    /** Current width in px — feed it to the rail as an inline `width`. */
    width: number
    /** True while a drag is in flight (the handle paints itself active). */
    resizing: boolean
    /** Spread onto the handle element. */
    handleProps: {
        onPointerDown: (e: React.PointerEvent<HTMLElement>) => void
        onPointerMove: (e: React.PointerEvent<HTMLElement>) => void
        onPointerUp: (e: React.PointerEvent<HTMLElement>) => void
        onPointerCancel: (e: React.PointerEvent<HTMLElement>) => void
        onKeyDown: (e: React.KeyboardEvent<HTMLElement>) => void
        onDoubleClick: () => void
    }
}

export function useRailWidth(): RailWidth {
    const [width, setWidth] = useState<number>(() => {
        const stored = Number(safeStorage.get(RAIL_WIDTH_KEY))
        // Number('') and Number(null) are 0, so the `> 0` test covers "nothing stored" too.
        return Number.isFinite(stored) && stored > 0 ? clamp(stored) : RAIL_DEFAULT_PX
    })
    const [resizing, setResizing] = useState(false)
    const dragRef = useRef<Drag | null>(null)
    // Whether this hook has been asked to change the width at all. Without it the effect below
    // writes on every *mount* — so opening the widget where the rail cannot be dragged (an
    // embedded popup, a narrow window: the handle renders only above `RAIL_MIN_WIDTH`) would
    // persist the seeded width over one the reader dragged in the full app.
    const changedRef = useRef(false)
    const change = useCallback((next: number) => {
        changedRef.current = true
        setWidth(clamp(next))
    }, [])

    // Written once the width settles: persisting mid-drag would hammer storage on every frame
    // for values the reader is only passing through.
    useEffect(() => {
        if (!resizing && changedRef.current) safeStorage.set(RAIL_WIDTH_KEY, String(width))
    }, [width, resizing])

    // The cursor belongs to the whole document while dragging — the pointer routinely leaves the
    // 7px handle — and text must not select under it.
    useEffect(() => {
        if (!resizing) return
        const { style } = document.body
        const previous = { cursor: style.cursor, userSelect: style.userSelect }
        style.cursor = 'col-resize'
        style.userSelect = 'none'
        return () => {
            style.cursor = previous.cursor
            style.userSelect = previous.userSelect
        }
    }, [resizing])

    /** End the drag, whoever noticed it ended: the handle, or the window backstop below. */
    const stopDrag = useCallback((pointerId: number, target?: Element) => {
        if (dragRef.current?.pointerId !== pointerId) return
        dragRef.current = null
        setResizing(false)
        if (target?.hasPointerCapture(pointerId)) {
            target.releasePointerCapture(pointerId)
        }
    }, [])

    const endDrag = useCallback(
        (e: React.PointerEvent<HTMLElement>) => stopDrag(e.pointerId, e.currentTarget),
        [stopDrag]
    )

    // The backstop for a release the handle cannot report, because it is no longer there. The
    // handle renders behind `showHistory && !compact && wideEnoughForRail` while this hook lives in
    // the always-mounted widget, so a window resize across the rail breakpoint, a tiling shortcut
    // or a host closing the sidebar can unmount it mid-drag. Pointer capture dies with the element
    // and no React handler ever fires again, leaving `resizing` true forever — and with it the
    // whole document stuck on `col-resize` and refusing to select text, since the cursor effect
    // above only undoes that in its cleanup.
    useEffect(() => {
        if (!resizing) return
        const release = (e: PointerEvent) => stopDrag(e.pointerId)
        window.addEventListener('pointerup', release)
        window.addEventListener('pointercancel', release)
        return () => {
            window.removeEventListener('pointerup', release)
            window.removeEventListener('pointercancel', release)
        }
    }, [resizing, stopDrag])

    const handleProps: RailWidth['handleProps'] = {
        onPointerDown: (e) => {
            if (e.button !== 0) return
            e.preventDefault() // no text selection / drag-start from the mousedown
            e.currentTarget.setPointerCapture(e.pointerId)
            dragRef.current = {
                pointerId: e.pointerId,
                startX: e.clientX,
                startWidth: width,
            }
            setResizing(true)
        },
        onPointerMove: (e) => {
            const drag = dragRef.current
            if (drag?.pointerId !== e.pointerId) return
            change(drag.startWidth + (e.clientX - drag.startX))
        },
        onPointerUp: endDrag,
        onPointerCancel: endDrag,
        onKeyDown: (e) => {
            const next =
                e.key === 'ArrowLeft'
                    ? width - RAIL_KEY_STEP
                    : e.key === 'ArrowRight'
                      ? width + RAIL_KEY_STEP
                      : e.key === 'Home'
                        ? RAIL_MIN_PX
                        : e.key === 'End'
                          ? RAIL_MAX_PX
                          : null
            if (next === null) return
            e.preventDefault()
            change(next)
        },
        onDoubleClick: () => change(RAIL_DEFAULT_PX),
    }

    return { width, resizing, handleProps }
}
