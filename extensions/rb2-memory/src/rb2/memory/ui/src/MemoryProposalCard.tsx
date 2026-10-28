/**
 * One memory waiting for the user's answer, with Save and Dismiss (ADR 0191), under the reply that
 * produced it and above the composer; the panel lists the same proposals as rows. Answers go through
 * the widget's pending-proposals store (`useProposalAnswer`), so every card and row showing the same
 * proposal settles together; a proposal the server no longer holds settles as "no longer waiting",
 * with nothing left to press.
 */
import { COPY } from './copy'
import type { Memory } from './api'
import type { ProposalStore } from './pending'
import { useProposalAnswer } from './proposalAnswer'

export function MemoryProposalCard({
    pending,
    proposalId,
    summary,
    action,
    previous = null,
    stale = false,
    onAnswered,
}: {
    pending: ProposalStore
    proposalId: string
    summary: string
    action: string
    /** For an update, the text it would replace. */
    previous?: string | null
    /** The caller knows the server no longer holds this proposal. */
    stale?: boolean
    /** Called once the server took the answer; `saved` is the stored entry, if one was written. */
    onAnswered?: (answer: 'saved' | 'dismissed', saved: Memory | null) => void
}) {
    const { outcome, closedMessage, busy, error, answer } = useProposalAnswer(pending, proposalId, stale, onAnswered)

    const label =
        outcome === 'saved'
            ? COPY.proposal.saved
            : outcome === 'dismissed'
              ? COPY.proposal.dismissed
              : outcome === 'closed'
                ? COPY.proposal.closed
                : action === 'update'
                  ? COPY.proposal.askUpdate
                  : COPY.proposal.askCreate
    const note = closedMessage
    const state = outcome ?? (busy !== 'idle' ? busy : error ? 'failed' : 'waiting')

    return (
        <div
            data-testid="memory-proposal"
            data-state={state}
            className="my-1 w-full rounded-md border border-line px-2 py-1 text-xs text-ink-muted"
        >
            <div className="flex items-center gap-2">
                <span className="shrink-0 font-medium">{label}</span>
                <span className="min-w-0 flex-1 break-words">
                    {outcome === 'dismissed' || outcome === 'closed' ? (
                        <span className="line-through">{summary}</span>
                    ) : (
                        summary
                    )}
                </span>
                {outcome === null && (
                    <span className="flex shrink-0 gap-1">
                        <button
                            type="button"
                            className="agui-button"
                            data-variant="solid"
                            data-size="sm"
                            disabled={busy !== 'idle'}
                            onClick={() => void answer('saved')}
                        >
                            {COPY.proposal.save}
                        </button>
                        <button
                            type="button"
                            className="agui-button"
                            data-variant="light"
                            data-size="sm"
                            disabled={busy !== 'idle'}
                            onClick={() => void answer('dismissed')}
                        >
                            {COPY.proposal.dismiss}
                        </button>
                    </span>
                )}
            </div>
            {action === 'update' && previous && outcome === null && (
                <p className="mt-1 break-words" data-testid="memory-proposal-previous">
                    {COPY.proposal.replaces} <span className="line-through">{previous}</span>
                </p>
            )}
            {note && <p className="mt-1">{note}</p>}
            {error && outcome === null && (
                <p role="alert" className="mt-1 text-alert">
                    {error}
                </p>
            )}
        </div>
    )
}
