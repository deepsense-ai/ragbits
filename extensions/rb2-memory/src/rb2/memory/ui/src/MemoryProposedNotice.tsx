/**
 * The `memory.proposed` CUSTOM event's face: a memory the turn found, waiting under the reply for
 * the user to save or dismiss it.
 *
 * The server never replays this event, but a widget that keeps its own transcripts restores it
 * with the turn. So a card offers an answer only while the user's waiting list still holds it,
 * from whichever conversation found it last — judged only by a list loaded after the card
 * appeared, because a fresh card's proposal cannot be in a list read before its turn.
 */
import { useState, useSyncExternalStore } from 'react'
import type { CustomItem } from '@ragbits/agui'
import type { MemoryClient } from './api'
import { MemoryProposalCard } from './MemoryProposalCard'
import type { ProposalStore } from './pending'
import { useMemoryWidget } from './widget'

export function MemoryProposedNotice({
    item,
    client: suppliedClient,
    pending: suppliedPending,
}: {
    item: CustomItem
    client?: MemoryClient
    /** A host composing the card itself may share its own store. */
    pending?: ProposalStore
}) {
    const widget = useMemoryWidget(suppliedClient)
    const pending = suppliedPending ?? widget.pending
    const [appearedAt] = useState(() => pending.sequence())
    const snapshot = useSyncExternalStore(pending.subscribe, pending.getSnapshot, pending.getSnapshot)
    const value = (item.data ?? {}) as {
        proposal_id?: unknown
        summary?: unknown
        action?: unknown
        previous?: unknown
    }
    if (typeof value.proposal_id !== 'string' || typeof value.summary !== 'string') return null
    const proposalId = value.proposal_id
    const judged =
        snapshot.waiting !== null &&
        snapshot.loadedSequence > appearedAt &&
        (suppliedPending !== undefined || snapshot.conversationId === widget.conversationId)
    const stale = judged && !snapshot.waiting?.some((proposal) => proposal.id === proposalId)

    return (
        <MemoryProposalCard
            pending={pending}
            proposalId={proposalId}
            summary={value.summary}
            action={typeof value.action === 'string' ? value.action : 'create'}
            previous={typeof value.previous === 'string' ? value.previous : null}
            stale={stale}
        />
    )
}
