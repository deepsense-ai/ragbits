import { useEffect, useRef, useState } from 'react'
import type { ChatStore } from '@ragbits/agui'
import { useChatSelector } from '@ragbits/agui-react'

/** The host's route: `undefined` when it does not route, `null` for the root page, else an id. */
type Request = string | null | undefined

/** What was last reported to the host — the store matters too, see the observation effect. */
type Observed = { store: ChatStore; id: string | null }

/**
 * The binding is always in exactly one phase:
 *
 * - `unbound` — mounted, no route examined yet. Only the first request sees this phase.
 * - `following` — the store is the source of truth; every change of the opened conversation
 *   is reported to the host. `request` is the last host route acted on, so an unchanged route
 *   is a no-op.
 * - `resolving` — the host asked for a conversation and `open()` is in flight. Reporting pauses
 *   so the host never hears an intermediate id, and a resolution that was superseded, cancelled
 *   or unmounted is recognised by its `ticket` and ignored when it settles.
 */
type Phase =
    | { kind: 'unbound' }
    | { kind: 'following'; request: Request; observed: Observed }
    | { kind: 'resolving'; request: string; ticket: number; observed: Observed }

/** Mounted behind the sign-in gate. Routing requests use the same authorized controller as history. */
export function ConversationRouteBinding({
    store, openedId, requestedId, onChange, open, newConversation,
}: {
    store: ChatStore
    openedId: string | null
    requestedId?: Request
    onChange?: (id: string | null) => void
    open: (id: string) => Promise<boolean>
    newConversation: () => void
}) {
    const threadId = useChatSelector(store, (state) => state.conversation.threadId)
    const id = threadId ?? openedId
    const latest = useRef({ store, id, onChange })
    latest.current = { store, id, onChange }
    const phase = useRef<Phase>({ kind: 'unbound' })
    const tickets = useRef(0)
    const [settled, setSettled] = useState(0)

    // Host route -> store. One transition per request change.
    useEffect(() => {
        const { store, id, onChange } = latest.current
        const before = phase.current
        const observed = before.kind === 'unbound' ? { store, id } : before.observed
        const follow = () => { phase.current = { kind: 'following', request: requestedId, observed } }

        if (before.kind === 'unbound') {
            // A root-page mount must not cancel a share link that is already being resolved, and a
            // host that mounts onto an open conversation is told about it once.
            if (requestedId === undefined || requestedId === null) {
                follow()
                if (id !== null) onChange?.(id)
                return
            }
        } else if (requestedId === undefined || (requestedId === null && before.request === null)) {
            follow()
            return
        }
        if (requestedId === null) {
            follow()
            newConversation()
            return
        }
        if (requestedId === id) {
            follow()
            return
        }

        const ticket = ++tickets.current
        const mine = (): boolean => phase.current.kind === 'resolving' && phase.current.ticket === ticket
        phase.current = { kind: 'resolving', request: requestedId, ticket, observed }
        void open(requestedId).finally(() => {
            if (!mine()) return
            follow()
            setSettled((value) => value + 1)
        })
        return () => { if (mine()) follow() }
    }, [requestedId, open, newConversation])

    // Store -> host. Paused while resolving; `settled` re-runs it once the resolution lands.
    useEffect(() => {
        const current = phase.current
        if (current.kind !== 'following') return
        // Store replacement also matters: New chat can clear a failed URL while already empty.
        if (current.observed.store === store && current.observed.id === id) return
        phase.current = { ...current, observed: { store, id } }
        latest.current.onChange?.(id)
    }, [store, id, settled])

    return null
}
