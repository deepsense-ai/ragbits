/**
 * The one notice for every way a turn can fail to leave a trace.
 *
 * Three outcomes look identical to a writer, and each needs different words and a different action:
 *
 * - **diverged** — a transport error killed the run mid-stream. The client kept every delta it
 *   folded, but the server only persisted the frames it delivered before the disconnect
 *   (cancel-on-disconnect, ADR 0013). The two sides now disagree about how long the conversation is
 *   and nothing else says so; the next open from the sidebar silently comes back shorter.
 * - **refused** — `conversation_busy`: someone else was replying, so this turn never started and
 *   nothing was stored. The message is retracted from the timeline and the text handed back.
 * - **dropped** — `turn_not_saved`: the turn ran, the reply is on screen and was read, and then the
 *   persist was refused because the conversation was erased or the write grant revoked mid-run
 *   (ADR 0056).
 *
 * A fourth notice is not a failure of the turn on screen: **unsaved** — `ragbits.turn_not_saved` — is
 * the server saying, at the start of this turn, that the *previous* one was dropped at commit after
 * its reader had already moved on. The turn it arrives in runs normally, so it is informational and
 * yields to any of the three above.
 *
 * They are mutually exclusive, and **the branch order in `useTurnNotice` is what makes them so**.
 * The divergence rule fires on any transition into `status: 'error'` — which is exactly the shape a
 * dropped turn produces (a finished run, then an error) — so the code is matched first and the
 * divergence branch is reachable only when the code is not one the notice owns. Nothing else
 * enforces this; reorder the branches and every drop presents as a transport error.
 *
 * The reload is user-triggered, never automatic. A silent refetch would yank partial text out from
 * under someone still reading it, and for `diverged` the divergence is not urgent — it is a stale
 * view, not a wrong write. So the notice states what happened and waits for a click.
 *
 * Split in two on purpose: `useTurnNotice` watches the store and is called by the always-mounted
 * chat shell, so the signal survives the compact variant swapping the timeline out for the history
 * panel; `TurnNotice` is the banner, rendered down beside the error it explains.
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import type { ReactNode } from 'react'
import type { ChatStore } from '@ragbits/agui'
import { INPUT_REFUSAL_CODES, NOTICE_OWNED_ERROR_CODES } from '@ragbits/agui'
import { useChatSelector } from '@ragbits/agui-react'

/** What happened to the turn, or null when there is nothing to say. */
export type Notice =
    | { kind: 'diverged'; conversationId: string }
    | { kind: 'dropped'; conversationId: string }
    /** The previous turn was not saved; `message` is the server's wording. */
    | { kind: 'unsaved'; message: string }
    /** `taken`: the composer has the text. `hasDraft`: there was any text to give back. */
    | { kind: 'refused'; taken: boolean; hasDraft: boolean; reason?: string }

/**
 * The notice this conversation should be showing, if any.
 *
 * A **pure read** — it derives from store state and mutates nothing, including `errorCode`, which is
 * folded from the log and must keep deriving from it.
 *
 * Returns the notice plus the `dismiss` that retires it. Dismissal lives here rather than in the
 * banner because its lifetime is the hook's: it must clear when the conversation moves on
 * (`status` leaves `'error'`), when a fresh notice-owned error arrives (`errorCode` set anew), or
 * when the store is swapped — all of which are already tracked below.
 *
 * @param conversationId the open conversation's server id; null before the server has named one.
 */
export function useTurnNotice(
    store: ChatStore,
    conversationId: string | null
): { notice: Notice | null; dismiss: () => void } {
    const status = useChatSelector(store, (s) => s.conversation.status)
    const errorCode = useChatSelector(store, (s) => s.conversation.errorCode)
    const error = useChatSelector(store, (s) => s.conversation.error)
    const refusedDraft = useChatSelector(store, (s) => s.refusedDraft)
    const turnNotSaved = useChatSelector(store, (s) => s.conversation.turnNotSaved)
    const [divergedFor, setDivergedFor] = useState<string | null>(null)
    const [dismissed, setDismissed] = useState(false)
    const [unsaved, setUnsaved] = useState<string | null>(null)

    // Only an error that happened *here* is a divergence. A store rebuilt from a server log whose
    // last turn already ended in an error opens with status 'error' and is by definition in sync —
    // tracking the store identity separates "the run just died" from "this is how it loaded".
    const seenStoreRef = useRef<ChatStore | null>(null)
    const previousStatusRef = useRef(status)
    const previousErrorCodeRef = useRef(errorCode)

    useEffect(() => {
        if (seenStoreRef.current !== store) {
            seenStoreRef.current = store
            previousStatusRef.current = status
            previousErrorCodeRef.current = errorCode
            setDivergedFor(null)
            setDismissed(false)
            return
        }
        const previous = previousStatusRef.current
        previousStatusRef.current = status
        const previousCode = previousErrorCodeRef.current
        previousErrorCodeRef.current = errorCode
        // A dismissal retires the notice it was aimed at, not the next one. A refusal → dismiss →
        // re-send → second refusal never leaves `status: 'error'` (the optimistic send clears the
        // code, not the status), so without this the second retraction would render no notice at
        // all — the silent vanish this component exists to prevent.
        if (errorCode !== null && errorCode !== previousCode) setDismissed(false)
        if (status !== 'error') {
            // Sending again (or resolving a confirmation) moves the conversation on; the stale view
            // is about to be replaced by the user's own action, so stop nagging about it.
            setDivergedFor(null)
            setDismissed(false)
            return
        }
        // The server names the conversation on RUN_STARTED. Without an id there is nothing persisted
        // to reload — a run that died before its first frame left no server-side turn to diverge from.
        if (previous === 'error' || conversationId === null) return
        setDivergedFor(conversationId)
    }, [store, status, conversationId, errorCode])

    // `ragbits.turn_not_saved` speaks only when it arrives here, by the same store-identity rule as
    // divergence: a turn this browser kept carries the event, and a reopen that folds it again
    // must not repeat a notice the writer already read. Tracked apart from `dismissed`, whose
    // lifetime follows `status: 'error'` — a status this notice never involves.
    const seenUnsavedStoreRef = useRef<ChatStore | null>(null)
    const previousNotSavedRef = useRef(turnNotSaved)
    useEffect(() => {
        const previous = previousNotSavedRef.current
        previousNotSavedRef.current = turnNotSaved
        if (seenUnsavedStoreRef.current !== store) {
            seenUnsavedStoreRef.current = store
            setUnsaved(null)
            return
        }
        if (turnNotSaved === null) setUnsaved(null)
        else if (turnNotSaved !== previous) setUnsaved(turnNotSaved)
    }, [store, turnNotSaved])

    const dismiss = useCallback(() => {
        setDismissed(true)
        setUnsaved(null)
    }, [])

    // --- the ordering that keeps the three apart. Codes first, always. ---
    const failure = ((): Notice | null => {
        if (dismissed) return null
        if (errorCode === 'turn_not_saved') {
            // Reloading is worth offering even though the turn is gone: on a revoked grant the
            // conversation may still be readable, and on an erase or hard revoke the failed open
            // surfaces its own reason. Either way what is on screen is not what the server holds.
            return conversationId === null
                ? null
                : { kind: 'dropped', conversationId }
        }
        if (errorCode === 'conversation_busy' || (errorCode !== null && INPUT_REFUSAL_CODES.has(errorCode))) {
            return {
                kind: 'refused',
                ...(errorCode === 'conversation_busy' ? {} : { reason: error ?? 'The server rejected this message. Check its attachments.' }),
                taken: refusedDraft?.taken ?? false,
                hasDraft: refusedDraft !== null,
            }
        }
        // A notice-owned code with no branch above must not fall through to the divergence banner.
        // The reducer has already suppressed its timeline block, so falling through would leave the
        // writer reading "the connection dropped mid-reply" about something else entirely. This is
        // the seam where the reducer's set and this hook's branches could drift apart; closing it
        // costs one lookup and turns a silent wrong-message bug into a silent no-message one.
        if (errorCode !== null && NOTICE_OWNED_ERROR_CODES.has(errorCode)) return null
        // A conversation over its context limit is the server's verdict on a turn it saved, error
        // and all (ADR 0157), not a stream cut short — the error block in the timeline says what
        // to do, and "the connection dropped" would be the wrong story.
        if (errorCode === 'context_limit') return null
        return divergedFor === null
            ? null
            : { kind: 'diverged', conversationId: divergedFor }
    })()
    const notice: Notice | null =
        failure ?? (unsaved === null ? null : { kind: 'unsaved', message: unsaved })

    return { notice, dismiss }
}

export interface TurnNoticeProps {
    /** What `useTurnNotice` returned. */
    notice: Notice | null
    /**
     * Refetch the conversation and rebuild the store from the server's log. Resolves `true` when the
     * conversation was actually replaced; on `false` the notice stays up, the caller having surfaced
     * the reason elsewhere (the auth banner for a 401, the dismissible notice otherwise).
     */
    onReload: (conversationId: string) => Promise<boolean>
    /** Put a held refused draft back in the composer, at the writer's request. */
    onRestore?: () => void
    /** Retire the notice — `useTurnNotice`'s `dismiss`. */
    onDismiss?: () => void
    /**
     * Render nothing because a rejected token already owns the failure — a 401 records a RUN_ERROR
     * too, but reloading cannot succeed until the host re-mints auth, so the auth banner speaks
     * instead of offering an action that would just fail again.
     */
    suppressed?: boolean
}

export function TurnNotice({
    notice,
    onReload,
    onRestore,
    onDismiss,
    suppressed = false,
}: TurnNoticeProps) {
    const [reloading, setReloading] = useState(false)

    const conversationId =
        notice !== null && (notice.kind === 'diverged' || notice.kind === 'dropped')
            ? notice.conversationId
            : null

    const reload = useCallback(async () => {
        if (conversationId === null || reloading) return
        setReloading(true)
        try {
            await onReload(conversationId)
        } finally {
            // On success the store swaps and `useTurnNotice` clears the notice; on failure it
            // stays up (the reason is surfaced by the caller) so the click can be retried.
            setReloading(false)
        }
    }, [conversationId, reloading, onReload])

    if (notice === null || suppressed) return null

    const reloadButton = (
        <button
            type="button"
            onClick={() => void reload()}
            disabled={reloading}
            className="agui-button shrink-0"
            data-variant="bordered"
            data-size="sm"
        >
            {reloading ? 'Reloading…' : 'Reload conversation'}
        </button>
    )

    // Every variant whose only action can fail needs a way out that is not the action. `errorCode`
    // clears only when the writer sends again or a run starts, so a notice whose button does not
    // resolve it has no other exit —
    // and the writer it strands is the one with the fewest options (a revoked grantee can neither
    // reload nor send). Deliberately not offered on `diverged`: the reload there always has a
    // conversation to go back to, and dismissing a stale view silently is the outcome the banner
    // exists to prevent.
    const dismissButton = (
        <button
            type="button"
            aria-label="Dismiss"
            onClick={onDismiss}
            className="text-ink-muted hover:text-ink"
        >
            ✕
        </button>
    )

    if (notice.kind === 'diverged') {
        return (
            <Banner>
                <span>
                    The connection dropped mid-reply — what's on screen may not match what
                    was saved.
                </span>
                {reloadButton}
            </Banner>
        )
    }

    if (notice.kind === 'dropped') {
        // `alert`, not `status`: the reply completed and is being read, and a passive role would let
        // a screen-reader user finish a transcript the server no longer holds.
        return (
            <Banner role="alert">
                <span>
                    This turn wasn't saved — the conversation changed while the agent was
                    replying.
                </span>
                <span className="flex shrink-0 items-center gap-2">
                    {reloadButton}
                    {/* The reload is offered, not guaranteed: on a hard revoke or an erase it comes
                        back 403/404 and the notice stays up. Without this the alert would outlive
                        every action available to the person reading it. */}
                    {dismissButton}
                </span>
            </Banner>
        )
    }

    if (notice.kind === 'unsaved') {
        // No reload: what the server lost is already gone, and this turn is running fine. The
        // writer needs to know, then needs it out of the way.
        return (
            <Banner>
                <span>{notice.message}</span>
                {dismissButton}
            </Banner>
        )
    }

    return (
        <Banner>
            <span>
                {notice.reason ?? "Someone else is replying in this conversation — your message wasn't sent."}
                {notice.taken ? " It's back in the composer." : ''}
            </span>
            <span className="flex shrink-0 items-center gap-2">
                {/* Offered only while the text is somewhere to be offered from, and only while the
                    composer has not already taken it. Not a re-send: the writer decides whether the
                    message still makes sense once the other reply lands. */}
                {notice.hasDraft && !notice.taken && (
                    <button
                        type="button"
                        onClick={onRestore}
                        className="agui-button"
                        data-variant="bordered"
                        data-size="sm"
                    >
                        Restore it
                    </button>
                )}
                {/* The refusal's only exit: `errorCode` clears when the writer sends again, so one
                    who takes their text and then sends nothing would keep this banner forever. */}
                {dismissButton}
            </span>
        </Banner>
    )
}

function Banner({
    children,
    role = 'status',
}: {
    children: ReactNode
    role?: 'status' | 'alert'
}) {
    return (
        <div
            role={role}
            className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-line bg-surface px-3 py-2 text-xs text-ink-muted"
        >
            {children}
        </div>
    )
}
