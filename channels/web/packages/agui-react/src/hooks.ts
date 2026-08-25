import { useEffect, useState, useSyncExternalStore } from 'react'
import type { ChatState, ChatStore } from '@ragbits/agui'

/**
 * Subscribe to a slice of the chat store. The store snapshot changes identity
 * only on flush (~10/s while streaming), and React re-renders the caller only
 * when the *selected* value changes (Object.is), so components that select
 * `state.connection` are untouched by streaming text.
 *
 * Selectors must read fields off the state (stable references), not build new
 * objects, or the component re-renders on every flush.
 */
export function useChatSelector<T>(
    store: ChatStore,
    selector: (state: ChatState) => T
): T {
    return useSyncExternalStore(
        store.subscribe,
        () => selector(store.getState()),
        () => selector(store.getState())
    )
}

/** The whole state snapshot; re-renders on every flush. */
export function useChatState(store: ChatStore): ChatState {
    return useChatSelector(store, (state) => state)
}

/**
 * Track a CSS media query from JS, so a layout decision can be made *before* rendering rather
 * than hidden after the fact.
 *
 * The sidebar rail is the reason this exists. Hiding it with `display: none` still mounts it,
 * which mounts the plugin sections inside it — and a connections panel that mounts fetches
 * `/api/connections`. On a phone that is an authenticated round-trip for a column nobody can
 * see. Gating the *mount* on the same breakpoint the CSS used means the DOM and the layout
 * agree, and the breakpoint has one definition instead of two.
 *
 * Reads synchronously on first render (no post-mount flash) and degrades to `false` where
 * `matchMedia` is missing, which is the conservative answer for "is there room for this".
 */
export function useMediaQuery(query: string): boolean {
    const [matches, setMatches] = useState(
        () => typeof window !== 'undefined' && window.matchMedia?.(query).matches === true
    )

    useEffect(() => {
        if (typeof window === 'undefined' || !window.matchMedia) return
        const list = window.matchMedia(query)
        // Re-read on (re)subscribe: the viewport can change between the initial render and this
        // effect, and that change fires no event we would have been listening for.
        setMatches(list.matches)
        const onChange = (event: MediaQueryListEvent) => setMatches(event.matches)
        list.addEventListener('change', onChange)
        return () => list.removeEventListener('change', onChange)
    }, [query])

    return matches
}
