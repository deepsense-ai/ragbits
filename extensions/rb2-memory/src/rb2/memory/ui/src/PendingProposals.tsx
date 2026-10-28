/**
 * The proposals the open conversation still waits on that have no card in it, shown above the
 * composer — a conversation reopened from the server's record carries none of its `memory.proposed`
 * cards, while one restored from a kept transcript shows them in place and needs no second copy.
 */
import { useSyncExternalStore } from 'react'
import { MemoryProposalCard } from './MemoryProposalCard'
import type { ProposalStore } from './pending'

export function PendingProposals({
    pending,
    conversationId,
    shownIds,
}: {
    pending: ProposalStore
    conversationId: string
    /** The proposals the conversation already shows as cards. */
    shownIds: ReadonlySet<string>
}) {
    const snapshot = useSyncExternalStore(pending.subscribe, pending.getSnapshot, pending.getSnapshot)
    if (snapshot.conversationId !== conversationId || snapshot.waiting === null) return null
    const proposals = snapshot.waiting.filter(
        (proposal) => proposal.conversation_id === conversationId && !shownIds.has(proposal.id)
    )
    if (proposals.length === 0) return null
    return (
        <div data-testid="memory-pending-proposals" className="w-full">
            {proposals.map((proposal) => (
                <MemoryProposalCard
                    key={proposal.id}
                    pending={pending}
                    proposalId={proposal.id}
                    summary={proposal.content}
                    action={proposal.action}
                    previous={proposal.previous ?? null}
                />
            ))}
        </div>
    )
}
