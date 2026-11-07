import { useState } from 'react'
import { Markdown } from '@ragbits/agui-react'
import { STATUSES, STATUS_LABEL, type ConversationPlan, type Status, type Workstream } from './api'
import { PlanIcon } from './PlanCard'

export interface CanvasActions {
    /** Start a new conversation working the workstream. */
    start: (workstream: Workstream) => void
    /** Open a conversation from history (a workstream's, or the plan's home). */
    openConversation: (conversationId: string) => void
    setStatus: (workstream: Workstream, status: Status) => void
    close: () => void
}

/**
 * The plan canvas: the plan's goal and summary, then a card per workstream with its status, its
 * findings and the way into its conversation. Docked beside the transcript (an overlay when narrow).
 */
export function PlanCanvas({
    data,
    openConversationId,
    busy,
    readOnly,
    overlay,
    actions,
}: {
    data: ConversationPlan
    openConversationId: string | null
    busy: boolean
    readOnly: boolean
    overlay: boolean
    actions: CanvasActions
}) {
    const { plan, role, workstream_id } = data
    const done = plan.workstreams.filter((w) => w.status === 'done').length
    const total = plan.workstreams.length
    const current = role === 'workstream' ? plan.workstreams.find((w) => w.id === workstream_id) : undefined
    return (
        <aside className={`planner-canvas${overlay ? ' is-overlay' : ''}`} aria-label="Plan" data-testid="planner-canvas">
            <header className="planner-head">
                <span className="planner-head-mark" aria-hidden="true">
                    <PlanIcon />
                </span>
                <span className="planner-head-text">
                    <span className="planner-title">{plan.title}</span>
                    <span className="planner-muted">
                        {current ? `Working on ${current.title}` : 'Plan'} · {done}/{total} done
                    </span>
                </span>
                <span className="planner-spacer" />
                {role === 'workstream' && plan.home_conversation_id !== openConversationId && (
                    <button
                        type="button"
                        className="planner-button"
                        onClick={() => actions.openConversation(plan.home_conversation_id)}
                        title="Open the conversation this plan was made in"
                    >
                        Plan home
                    </button>
                )}
                <button type="button" className="planner-icon" onClick={actions.close} aria-label="Close the plan">
                    <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2">
                        <path d="M6 6l12 12M18 6L6 18" strokeLinecap="round" />
                    </svg>
                </button>
            </header>
            <div className="planner-progress" aria-hidden="true">
                <span style={{ width: total ? `${(100 * done) / total}%` : 0 }} />
            </div>
            <div className="planner-body">
                {plan.goal && <p className="planner-goal">{plan.goal}</p>}
                <section className="planner-section">
                    <h3 className="planner-section-title">Summary</h3>
                    {plan.summary ? (
                        <Markdown className="planner-md" text={plan.summary} />
                    ) : (
                        <p className="planner-muted">
                            Nothing summarized yet. Findings from each workstream land below; ask in the plan's
                            conversation to sum them up.
                        </p>
                    )}
                </section>
                <section className="planner-section">
                    <h3 className="planner-section-title">Workstreams</h3>
                    <ol className="planner-workstreams">
                        {plan.workstreams.map((workstream) => (
                            <WorkstreamCard
                                key={workstream.id}
                                workstream={workstream}
                                current={workstream.id === current?.id}
                                openConversationId={openConversationId}
                                busy={busy}
                                readOnly={readOnly}
                                actions={actions}
                            />
                        ))}
                    </ol>
                </section>
            </div>
        </aside>
    )
}

function WorkstreamCard({
    workstream,
    current,
    openConversationId,
    busy,
    readOnly,
    actions,
}: {
    workstream: Workstream
    current: boolean
    openConversationId: string | null
    busy: boolean
    readOnly: boolean
    actions: CanvasActions
}) {
    const [briefShown, setBriefShown] = useState(false)
    const latest = workstream.conversations[workstream.conversations.length - 1]
    const elsewhere = latest && latest !== openConversationId
    return (
        <li className={`planner-workstream${current ? ' is-current' : ''}`} data-status={workstream.status}>
            <div className="planner-workstream-head">
                <span className="planner-workstream-title">{workstream.title}</span>
                {workstream.specialist && (
                    <span className="planner-chip" title={workstream.specialist.description}>
                        {workstream.specialist.title}
                    </span>
                )}
                <span className="planner-spacer" />
                <select
                    className="planner-status"
                    data-status={workstream.status}
                    value={workstream.status}
                    disabled={readOnly}
                    aria-label={`Status of ${workstream.title}`}
                    onChange={(event) => actions.setStatus(workstream, event.target.value as Status)}
                >
                    {STATUSES.map((status) => (
                        <option key={status} value={status}>
                            {STATUS_LABEL[status]}
                        </option>
                    ))}
                </select>
            </div>
            {workstream.findings ? (
                <Markdown className="planner-md planner-findings" text={workstream.findings} />
            ) : (
                <p className="planner-muted">No findings yet.</p>
            )}
            {briefShown && <p className="planner-brief">{workstream.brief}</p>}
            <div className="planner-workstream-actions">
                <button type="button" className="planner-link" onClick={() => setBriefShown(!briefShown)}>
                    {briefShown ? 'Hide brief' : 'Brief'}
                </button>
                <span className="planner-spacer" />
                {current && <span className="planner-muted">This conversation</span>}
                {elsewhere && (
                    <button type="button" className="planner-button" onClick={() => actions.openConversation(latest)}>
                        Open conversation
                    </button>
                )}
                {!readOnly && (
                    <button
                        type="button"
                        className={`planner-button${latest ? '' : ' is-primary'}`}
                        disabled={busy}
                        onClick={() => actions.start(workstream)}
                        title="Start a new conversation working this workstream"
                    >
                        {latest ? 'New conversation' : 'Start'}
                    </button>
                )}
            </div>
        </li>
    )
}
