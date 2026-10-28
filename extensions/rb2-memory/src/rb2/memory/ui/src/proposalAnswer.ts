import { useState, useSyncExternalStore } from 'react'
import type { Memory } from './api'
import { COPY } from './copy'
import type { ProposalOutcome, ProposalStore } from './pending'

export type ProposalBusy = 'idle' | 'saving' | 'dismissing'

export interface ProposalAnswer {
    /** How the proposal ended, here or on another card of the same one; `null` while it waits. */
    outcome: ProposalOutcome | null
    /** Why a closed proposal can never be answered, as the server put it. */
    closedMessage: string | null
    busy: ProposalBusy
    error: string | null
    answer: (kind: 'saved' | 'dismissed') => Promise<void>
}

const message = (error: unknown, fallback: string): string =>
    error instanceof Error && error.message ? error.message : fallback

/**
 * One proposal's answer, through the widget's pending-proposals store, so every card showing the
 * same proposal settles together: under a reply, above the composer and in the panel.
 */
export function useProposalAnswer(
    pending: ProposalStore,
    proposalId: string,
    stale: boolean,
    onAnswered: ((answer: 'saved' | 'dismissed', saved: Memory | null) => void) | undefined
): ProposalAnswer {
    const snapshot = useSyncExternalStore(pending.subscribe, pending.getSnapshot, pending.getSnapshot)
    const [busy, setBusy] = useState<ProposalBusy>('idle')
    const [error, setError] = useState<string | null>(null)
    const settled = snapshot.outcomes.get(proposalId)
    const outcome = settled?.outcome ?? (stale ? 'closed' : null)

    const answer = async (kind: 'saved' | 'dismissed') => {
        setBusy(kind === 'saved' ? 'saving' : 'dismissing')
        try {
            let saved: Memory | null = null
            if (kind === 'saved') saved = await pending.accept(proposalId)
            else await pending.dismiss(proposalId)
            setError(null)
            onAnswered?.(kind, saved)
        } catch (failure) {
            setError(message(failure, COPY.proposal.failed))
        } finally {
            setBusy('idle')
        }
    }

    return {
        outcome,
        closedMessage: outcome === 'closed' ? (settled?.message ?? COPY.proposal.closedDetail) : null,
        busy,
        error,
        answer,
    }
}
