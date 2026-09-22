/**
 * HoverTip — the small explanation a rail row opens beside itself.
 *
 * One mechanism, two users: the connections panel writes a connection's description, and the
 * conversation sidebar writes who shared a conversation and whether it can be replied to. Both are
 * facts a reader wants occasionally about a row whose own name is what they read every time — so
 * neither needs a line of its own in a bar the reader can drag narrow.
 *
 * **A tip supplements what is on the row; it never carries it.** That is the load-bearing rule, and
 * the reason `open` refuses to do anything where hover does not exist. A tooltip is an affordance of
 * one input device, so anything a reader actually needs is in the DOM and painted wherever there is
 * room for it — `.agui-sidebar-item-subtitle` and `.agui-connections-item-desc` are that text, shown
 * by default and only *visually* hidden inside the narrow rail. The stylesheet already made this
 * argument for `.agui-sidebar-menu-button` under `@media (hover: none)`; this is the same argument,
 * and the compact history panel — which renders the same list full-width, on a touch device — is
 * where ignoring it lost the text altogether.
 *
 * Refusing to open where hover does not exist also retires a bug with no other clean fix: a tap
 * synthesises `mouseenter` and never sends `mouseleave`, so a tip opened by a finger stayed open
 * until something else happened to close it.
 *
 * Two decisions the shape depends on:
 *
 * - It opens to the *side* of the row, outside the rail. Anything opening inside the row either
 *   covers what it explains or moves it, and a control that moves as you reach for it is worse than
 *   no explanation at all. Right by default, flipping left when the right edge leaves no room — the
 *   same flip, in the other axis, that the sidebar's actions menu makes in `pinnedTo`.
 * - It renders in a portal on `document.body`, in viewport coordinates. The list it would otherwise
 *   live in is a scroll container, and a scroll container clips its descendants on both axes the
 *   moment either one stops being `visible` — which is exactly the direction this opens in.
 *
 * Being pinned in viewport coordinates, it is wrong the moment the page scrolls or resizes, so it
 * **closes** on either. Dismissing rather than following is the actions menu's decision too, for the
 * same reason — a hint stranded beside the wrong row is worse than no hint — and the two should keep
 * answering this the same way.
 */
import {
    useCallback,
    useEffect,
    useState,
    type FocusEvent,
    type MouseEvent,
} from 'react'
import { createPortal } from 'react-dom'

import { useMediaQuery } from '../hooks'

/** `.agui-hover-tip`'s `max-width`, in px. Only used to decide which side it opens on — a wrong
 *  guess costs a flip, never a tip off the edge of the screen. */
const TIP_MAX_WIDTH = 240
/** The gap between the row and the tip, and the least it keeps from a viewport edge. */
const TIP_GAP = 8

export interface HoverTipState {
    text: string
    /** Viewport coordinates: the row's vertical centre, clamped so the tip cannot ride off-screen. */
    top: number
    /** Set when the tip opens to the right of its row, `right` when it flips to the left. */
    left: number | null
    right: number | null
}

/** Handlers for the element that explains itself — spread onto the row's own control. */
export interface HoverTipBinding {
    onMouseEnter: (event: MouseEvent<HTMLElement>) => void
    onMouseLeave: () => void
    onFocus: (event: FocusEvent<HTMLElement>) => void
    onBlur: () => void
}

export interface HoverTipControls {
    /** The open tip, or null. Pass it to :func:`HoverTip`. */
    tip: HoverTipState | null
    /** Handlers for one row, carrying the text it explains itself with (null: no tip). */
    bind: (text: string | null) => HoverTipBinding
    /** Close it from outside a bound row — e.g. when the row is about to unmount. */
    close: () => void
}

/** Where a tip anchored to `rect` sits, kept inside the viewport on both axes. */
export function tipPosition(rect: {
    top: number
    bottom: number
    left: number
    right: number
}): Pick<HoverTipState, 'top' | 'left' | 'right'> {
    const flip = rect.right + TIP_GAP + TIP_MAX_WIDTH > window.innerWidth
    // The stylesheet centres the tip on this point (`translateY(-50%)`), so it is clamped to leave
    // the gap at either edge rather than to the edge itself.
    const centre = rect.top + (rect.bottom - rect.top) / 2
    const floor = TIP_GAP
    const ceiling = Math.max(floor, window.innerHeight - TIP_GAP)
    return {
        top: Math.min(Math.max(centre, floor), ceiling),
        left: flip ? null : rect.right + TIP_GAP,
        right: flip
            ? Math.max(TIP_GAP, window.innerWidth - rect.left + TIP_GAP)
            : null,
    }
}

export function useHoverTip(): HoverTipControls {
    // Held for the whole list rather than per row, so only one can ever be open and a row that
    // unmounts under the cursor cannot leave one behind.
    const [tip, setTip] = useState<HoverTipState | null>(null)
    // The same signal the stylesheet uses to un-hide what hover would otherwise have hidden.
    const canHover = !useMediaQuery('(hover: none)')

    const close = useCallback(() => setTip(null), [])

    const open = useCallback(
        (element: HTMLElement, text: string | null) => {
            if (!text || !canHover) return
            setTip({ text, ...tipPosition(element.getBoundingClientRect()) })
        },
        [canHover]
    )

    // Pinned in viewport coordinates, so any scroll or resize has already moved the row out from
    // under it. `capture` because the scroll happens on the list, and scroll does not bubble.
    useEffect(() => {
        if (tip === null) return
        window.addEventListener('scroll', close, true)
        window.addEventListener('resize', close)
        return () => {
            window.removeEventListener('scroll', close, true)
            window.removeEventListener('resize', close)
        }
    }, [tip, close])

    const bind = useCallback(
        (text: string | null): HoverTipBinding => ({
            onMouseEnter: (event) => open(event.currentTarget, text),
            onMouseLeave: close,
            onFocus: (event) => open(event.currentTarget, text),
            onBlur: close,
        }),
        [open, close]
    )

    return { tip, bind, close }
}

/** The tip itself. Renders nothing when none is open. */
export function HoverTip({ tip }: { tip: HoverTipState | null }) {
    if (tip === null || typeof document === 'undefined') return null
    // `pointer-events: none` in the stylesheet keeps it from ever standing between the cursor and
    // the row it explains.
    return createPortal(
        <div
            className="agui-hover-tip"
            role="tooltip"
            style={{
                top: tip.top,
                left: tip.left ?? undefined,
                right: tip.right ?? undefined,
            }}
        >
            {tip.text}
        </div>,
        document.body
    )
}
