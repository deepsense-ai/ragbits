/**
 * Make an `aria-modal` dialog behave like one for the keyboard.
 *
 * `role="dialog" aria-modal="true"` is a promise to assistive technology: focus is inside this thing
 * and the rest of the page is inert. Marking it up without moving focus breaks that promise in the
 * way that matters most — a keyboard user tabs from the trigger straight into the page *behind* the
 * backdrop, operating controls they cannot see, and a screen reader announces a dialog whose content
 * it never enters.
 *
 * Three obligations, which is the whole of this hook: move focus in when it opens, keep Tab inside
 * while it is open, and put focus back where it came from when it closes — because the element that
 * opened the dialog is where the user's attention was, and dropping focus to `<body>` restarts their
 * traversal from the top of the page.
 *
 * Escape and backdrop dismissal stay with the caller: those decide *whether* to close, which is the
 * caller's state, not this hook's.
 */
import { useEffect, useRef, type RefObject } from 'react'

/** Tabbable descendants, in document order, skipping anything currently unavailable. */
const FOCUSABLE = [
    'a[href]',
    'button:not([disabled])',
    'input:not([disabled])',
    'select:not([disabled])',
    'textarea:not([disabled])',
    '[tabindex]:not([tabindex="-1"])',
].join(',')

/**
 * Deliberately not an `offsetParent` check: that reads as "is laid out", which is always false under
 * jsdom, so a trap built on it would pass review and do nothing in tests. `hidden` and the two
 * computed properties that actually remove an element from the tab order are checked instead — true
 * in a browser and in a test.
 */
function tabbable(container: HTMLElement): HTMLElement[] {
    return Array.from(container.querySelectorAll<HTMLElement>(FOCUSABLE)).filter((element) => {
        if (element.closest('[hidden]')) return false
        const style = getComputedStyle(element)
        return style.display !== 'none' && style.visibility !== 'hidden'
    })
}

/**
 * Attach to the dialog element. Pass `open` so the hook runs its open/close transitions; the returned
 * ref goes on the dialog container.
 */
export function useDialogFocus(open: boolean): RefObject<HTMLElement | null> {
    const container = useRef<HTMLElement | null>(null)
    const returnTo = useRef<HTMLElement | null>(null)

    useEffect(() => {
        if (!open) return
        // Captured before focus moves, so it is genuinely the element that opened this.
        returnTo.current = document.activeElement as HTMLElement | null
        const node = container.current
        if (node) {
            // The first control, else the dialog itself — a container with tabIndex={-1} is
            // focusable programmatically, so a dialog with no controls yet still receives focus
            // rather than leaving it behind the backdrop.
            const [first] = tabbable(node)
            ;(first ?? node).focus()
        }

        const onKeyDown = (event: KeyboardEvent) => {
            if (event.key !== 'Tab' || !container.current) return
            const stops = tabbable(container.current)
            if (!stops.length) {
                event.preventDefault()
                return
            }
            const [first] = stops
            const last = stops[stops.length - 1]
            const active = document.activeElement
            // Wrap at both ends, and pull focus back in if it escaped the dialog by any other route.
            if (event.shiftKey && (active === first || !container.current.contains(active))) {
                event.preventDefault()
                last.focus()
            } else if (!event.shiftKey && (active === last || !container.current.contains(active))) {
                event.preventDefault()
                first.focus()
            }
        }
        addEventListener('keydown', onKeyDown)
        return () => {
            removeEventListener('keydown', onKeyDown)
            // Only if the page did not already move focus somewhere deliberate (a navigation away
            // from the dialog, say) — stealing it back would fight the caller.
            const active = document.activeElement
            if (returnTo.current?.isConnected && (!active || active === document.body)) {
                returnTo.current.focus()
            }
        }
    }, [open])

    return container
}
