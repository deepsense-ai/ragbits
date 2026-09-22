/**
 * The two behaviours a native `<details>` popover lacks and a menu needs: a pointer press outside
 * it or Escape closes it. Shared by the header's overflow menu and the composer's pickers, so a
 * fix to one (focus handling, say) is a fix to both.
 */
import { useEffect, type RefObject } from 'react'

export function useDismissableDetails(ref: RefObject<HTMLDetailsElement | null>): void {
    useEffect(() => {
        const close = (event: MouseEvent | KeyboardEvent) => {
            const el = ref.current
            if (!el?.open) return
            if (event instanceof KeyboardEvent) {
                if (event.key === 'Escape') el.open = false
                return
            }
            if (!el.contains(event.target as Node)) el.open = false
        }
        document.addEventListener('pointerdown', close)
        document.addEventListener('keydown', close)
        return () => {
            document.removeEventListener('pointerdown', close)
            document.removeEventListener('keydown', close)
        }
    }, [ref])
}
