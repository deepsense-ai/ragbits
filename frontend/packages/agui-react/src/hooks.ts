import { useSyncExternalStore } from 'react'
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
