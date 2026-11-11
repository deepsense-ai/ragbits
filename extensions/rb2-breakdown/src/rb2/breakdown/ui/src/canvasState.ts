/**
 * The canvas's state, shared by the transcript cards (renderers, which get no plugin context) and
 * the panel. A tiny external store read through `useSyncExternalStore`, so the plugin brings no
 * state library of its own.
 */
import { useSyncExternalStore } from 'react'

interface CanvasState {
    /** Whether the canvas is showing beside the open conversation. */
    open: boolean
    /** The conversation the reader closed the canvas in: it stays closed there until reopened. */
    closedIn: string | null
    /** A deep dive waiting for the child conversation it was started in (`index.tsx`): its first message. */
    pendingLaunch: string | null
    /** Bumped by a transcript card to ask the panel to read the breakdown again. */
    tick: number
}

let state: CanvasState = { open: false, closedIn: null, pendingLaunch: null, tick: 0 }
const listeners = new Set<() => void>()

export function getCanvasState(): CanvasState {
    return state
}

export function setCanvasState(patch: Partial<CanvasState>): void {
    state = { ...state, ...patch }
    listeners.forEach((listener) => listener())
}

function subscribe(listener: () => void): () => void {
    listeners.add(listener)
    return () => listeners.delete(listener)
}

export function useCanvasState<T>(select: (state: CanvasState) => T): T {
    return useSyncExternalStore(subscribe, () => select(state), () => select(state))
}

/** Show the canvas (from a card, the header action or a live change). */
export function openCanvas(): void {
    setCanvasState({ open: true, closedIn: null, tick: state.tick + 1 })
}
