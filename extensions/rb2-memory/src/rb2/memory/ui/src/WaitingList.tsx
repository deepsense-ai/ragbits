import type { Memory, MemoryProposal } from './api'
import { SectionHeading } from './controls'
import { COPY } from './copy'
import { shortDate } from './dates'
import type { ProposalStore } from './pending'
import { useProposalAnswer } from './proposalAnswer'

/** One waiting proposal as a list row: Dismiss and Save keep their place, and once it is answered
    the same slot says how it ended. */
function WaitingRow({
    pending,
    proposal,
    onAnswered,
}: {
    pending: ProposalStore
    proposal: MemoryProposal
    onAnswered: (saved: Memory | null) => void
}) {
    const { outcome, closedMessage, busy, error, answer } = useProposalAnswer(pending, proposal.id, false, (_, saved) =>
        onAnswered(saved)
    )
    const detail =
        proposal.action === 'update' && proposal.previous
            ? COPY.panel.replaces(proposal.previous)
            : COPY.panel.waitsUntil(shortDate(proposal.expires_at))
    return (
        <div data-testid="memory-waiting-row" data-state={outcome ?? busy} className="px-4 py-3">
            <div className="flex items-start gap-3">
                <p
                    className={
                        'min-w-0 flex-1 break-words pt-1 text-[14.5px] leading-[22px] ' +
                        (outcome === null || outcome === 'saved' ? 'text-ink' : 'text-ink-muted line-through')
                    }
                >
                    {proposal.content}
                </p>
                <div className="flex w-[146px] shrink-0 justify-end gap-1.5">
                    {outcome === null ? (
                        <>
                            <button
                                type="button"
                                className="agui-button w-[76px]"
                                data-variant="bordered"
                                data-size="sm"
                                disabled={busy !== 'idle'}
                                onClick={() => void answer('dismissed')}
                            >
                                {COPY.proposal.dismiss}
                            </button>
                            <button
                                type="button"
                                className="agui-button w-16"
                                data-variant="solid"
                                data-size="sm"
                                disabled={busy !== 'idle'}
                                onClick={() => void answer('saved')}
                            >
                                {COPY.proposal.save}
                            </button>
                        </>
                    ) : (
                        <span className="flex h-[30px] items-center text-[13px] font-medium text-ink-muted">
                            {COPY.panel.answered[outcome]}
                        </span>
                    )}
                </div>
            </div>
            <p className="mt-1 text-[12.5px] text-ink-muted">{closedMessage ?? detail}</p>
            {error && outcome === null && (
                <p role="alert" className="mt-1.5 rounded-md border border-alert bg-alert-soft px-2.5 py-1.5 text-[13px] text-ink">
                    {error}
                </p>
            )}
        </div>
    )
}

/** The "Waiting for your answer" section: the user's proposals, answered here as anywhere else. */
export function WaitingList({
    pending,
    proposals,
    onAnswered,
}: {
    pending: ProposalStore
    proposals: MemoryProposal[]
    onAnswered: (saved: Memory | null) => void
}) {
    return (
        <section data-testid="memory-waiting">
            <SectionHeading title={COPY.panel.waiting} count={proposals.length} />
            <div className="divide-y divide-line overflow-hidden rounded-lg border border-line bg-surface">
                {proposals.map((proposal) => (
                    <WaitingRow key={proposal.id} pending={pending} proposal={proposal} onAnswered={onAnswered} />
                ))}
            </div>
        </section>
    )
}
