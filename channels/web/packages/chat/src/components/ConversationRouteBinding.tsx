import { useEffect, useRef, useState } from 'react'
import type { ChatStore } from '@ragbits/agui'
import { useChatSelector } from '@ragbits/agui-react'

/** Mounted behind the sign-in gate. Routing requests use the same authorized controller as history. */
export function ConversationRouteBinding({
    store, openedId, requestedId, onChange, open, newConversation,
}: {
    store: ChatStore
    openedId: string | null
    requestedId?: string | null
    onChange?: (id: string | null) => void
    open: (id: string) => Promise<boolean>
    newConversation: () => void
}) {
    const threadId = useChatSelector(store, (state) => state.conversation.threadId)
    const id = threadId ?? openedId
    const latest = useRef({ id, onChange })
    latest.current = { id, onChange }
    const previousRequest = useRef(requestedId)
    const initial = useRef(true)
    const observed = useRef({ store, id })
    const pending = useRef(false)
    const [settled, setSettled] = useState(0)

    useEffect(() => {
        const first = initial.current
        initial.current = false
        const changed = previousRequest.current !== requestedId
        previousRequest.current = requestedId
        // A root-page mount must not cancel a share link that is already being resolved.
        if (requestedId === undefined || (!changed && requestedId === null)) {
            if (first && latest.current.id !== null) latest.current.onChange?.(latest.current.id)
            return
        }
        if (requestedId === null) {
            newConversation()
            return
        }
        if (requestedId === latest.current.id) return
        let cancelled = false
        pending.current = true
        void open(requestedId).finally(() => {
            if (!cancelled) {
                pending.current = false
                setSettled((value) => value + 1)
            }
        })
        return () => { cancelled = true; pending.current = false }
    }, [requestedId, open, newConversation])

    useEffect(() => {
        if (pending.current) return
        const previous = observed.current
        observed.current = { store, id }
        // Store replacement also matters: New chat can clear a failed URL while already empty.
        if (previous.store !== store || previous.id !== id) latest.current.onChange?.(id)
    }, [store, id, settled])

    return null
}
