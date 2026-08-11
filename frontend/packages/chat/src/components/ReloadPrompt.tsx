/**
 * The recovery affordance for a run that died mid-stream.
 *
 * When a transport error kills a run, the client keeps every delta it already folded, but the server
 * only persisted the frames it actually delivered before the disconnect (cancel-on-disconnect,
 * @nb/adr/0013). The two sides now disagree about how long the conversation is, and nothing else in
 * the UI says so — the next time this conversation is opened from the sidebar it silently comes back
 * shorter. This offers the one action that reconciles them: re-read the conversation from the server.
 *
 * The reload is user-triggered, never automatic. A silent refetch would yank partial text out from
 * under someone still reading it, and the divergence is not urgent — it is a stale view, not a wrong
 * write. So the prompt states what happened and waits for a click.
 *
 * Split in two on purpose: `useReloadPrompt` watches the store and is called by the always-mounted
 * chat shell, so the signal survives the compact variant swapping the timeline out for the history
 * panel; `ReloadPrompt` is the banner, rendered down beside the error it explains.
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import type { ChatStore } from '@ragbits/agui'
import { useChatSelector } from '@ragbits/agui-react'

/**
 * The conversation whose on-screen view may have outrun what the server stored, or null when there
 * is nothing to say.
 *
 * @param conversationId the open conversation's server id; null before the server has named one.
 */
export function useReloadPrompt(
    store: ChatStore,
    conversationId: string | null
): string | null {
    const status = useChatSelector(store, (s) => s.conversation.status)
    const [promptFor, setPromptFor] = useState<string | null>(null)

    // Only an error that happened *here* is a divergence. A store rebuilt from a server log whose
    // last turn already ended in an error opens with status 'error' and is by definition in sync —
    // tracking the store identity separates "the run just died" from "this is how it loaded".
    const seenStoreRef = useRef<ChatStore | null>(null)
    const previousStatusRef = useRef(status)

    useEffect(() => {
        if (seenStoreRef.current !== store) {
            seenStoreRef.current = store
            previousStatusRef.current = status
            setPromptFor(null)
            return
        }
        const previous = previousStatusRef.current
        previousStatusRef.current = status
        if (status !== 'error') {
            // Sending again (or resolving a confirmation) moves the conversation on; the stale view
            // is about to be replaced by the user's own action, so stop nagging about it.
            setPromptFor(null)
            return
        }
        // The server names the conversation on RUN_STARTED. Without an id there is nothing persisted
        // to reload — a run that died before its first frame left no server-side turn to diverge from.
        if (previous === 'error' || conversationId === null) return
        setPromptFor(conversationId)
    }, [store, status, conversationId])

    return promptFor
}

export interface ReloadPromptProps {
    /** What `useReloadPrompt` returned: the conversation to offer a reload for, or null for none. */
    conversationId: string | null
    /**
     * Refetch `conversationId` and rebuild the store from the server's log. Resolves `true` when the
     * conversation was actually replaced; on `false` the prompt stays up, the caller having surfaced
     * the reason elsewhere (the auth banner for a 401, the dismissible notice otherwise).
     */
    onReload: (conversationId: string) => Promise<boolean>
    /**
     * Render nothing because a rejected token already owns the failure — a 401 records a RUN_ERROR
     * too, but reloading cannot succeed until the host re-mints auth, so the auth banner speaks
     * instead of offering an action that would just fail again.
     */
    suppressed?: boolean
}

export function ReloadPrompt({
    conversationId,
    onReload,
    suppressed = false,
}: ReloadPromptProps) {
    const [reloading, setReloading] = useState(false)

    const reload = useCallback(async () => {
        if (conversationId === null || reloading) return
        setReloading(true)
        try {
            await onReload(conversationId)
        } finally {
            // On success the store swaps and `useReloadPrompt` clears the prompt; on failure it
            // stays up (the reason is surfaced by the caller) so the click can be retried.
            setReloading(false)
        }
    }, [conversationId, reloading, onReload])

    if (conversationId === null || suppressed) return null

    return (
        <div
            role="status"
            className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-line bg-surface px-3 py-2 text-xs text-ink-muted"
        >
            <span>
                The connection dropped mid-reply — what's on screen may not match what was
                saved.
            </span>
            <button
                type="button"
                onClick={() => void reload()}
                disabled={reloading}
                className="shrink-0 rounded-md border border-line px-2.5 py-1 font-medium text-ink hover:border-accent hover:text-accent focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent disabled:opacity-60"
            >
                {reloading ? 'Reloading…' : 'Reload conversation'}
            </button>
        </div>
    )
}
