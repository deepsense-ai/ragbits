/**
 * The sub-agents of the latest turn, kept in sight above the composer.
 *
 * A turn that delegates shows each sub-agent run as a card in the timeline, and those cards scroll
 * away as the answer streams in under them. The tray keeps the turn's sub-agents where the writer's
 * eyes are — on the input — while they run and after: it stays until a new turn replaces it. A chip
 * opens that run in the panel. Read from the store, like the turn notice, so it needs no wiring
 * beyond the place it sits and what opening means; read-only renders get it too, since what a
 * conversation's sub-agents did is part of the transcript.
 */
import { useId, useMemo, useState } from 'react'
import type { ChatStore, SubagentItem, SubagentStatus } from '@ragbits/agui'
import { subagentsOfLatestTurn } from '@ragbits/agui'
import {
    Icon,
    SUBAGENT_STATUS_LABEL,
    SubagentStatusGlyph,
    subagentBrief,
    subagentTitle,
    useChatSelector,
} from '@ragbits/agui-react'

/** The order the summary counts statuses in: what still needs waiting for first. */
const SUMMARY_ORDER: readonly SubagentStatus[] = ['running', 'completed', 'failed', 'cancelled']

/** "2 running · 1 done · 1 failed". */
function summaryOf(subagents: readonly SubagentItem[]): Array<[SubagentStatus, string]> {
    return SUMMARY_ORDER.flatMap((status) => {
        const count = subagents.filter((item) => item.status === status).length
        return count > 0 ? [[status, `${count} ${SUBAGENT_STATUS_LABEL[status]}`] as [SubagentStatus, string]] : []
    })
}

export function SubagentTray({
    store,
    onOpen,
}: {
    store: ChatStore
    /** Open one run in the panel, by its run id. */
    onOpen: (runId: string) => void
}) {
    // The items, not the derived list: a selector that built a new array per read would never
    // settle, and the items keep their identity between flushes.
    const items = useChatSelector(store, (state) => state.conversation.items)
    const subagents = useMemo(() => subagentsOfLatestTurn(items), [items])
    const [collapsed, setCollapsed] = useState(false)
    const chipsId = useId()
    if (subagents.length === 0) return null
    const summary = summaryOf(subagents)
    return (
        <section className="agui-subagent-tray" aria-label="Sub-agents">
            <button
                type="button"
                className="agui-subagent-tray-head"
                aria-expanded={!collapsed}
                aria-controls={chipsId}
                onClick={() => setCollapsed(!collapsed)}
            >
                <span className="agui-subagent-tray-title">Sub-agents</span>
                <span className="agui-subagent-tray-summary">
                    {summary.map(([status, text], index) => (
                        <span key={status} data-tone={status === 'failed' ? 'failed' : undefined}>
                            {index > 0 && ' · '}
                            {text}
                        </span>
                    ))}
                </span>
                <span aria-hidden className="agui-subagent-tray-chevron" data-open={!collapsed || undefined}>
                    <Icon name="chevron-right" />
                </span>
            </button>
            <ul id={chipsId} className="agui-subagent-tray-chips" hidden={collapsed}>
                {subagents.map((item) => {
                    // Two runs of one sub-agent share a name: what each was asked tells them apart.
                    const brief = subagentBrief(item)
                    return (
                        <li key={item.key}>
                            <button
                                type="button"
                                className="agui-subagent-chip"
                                data-status={item.status}
                                aria-haspopup="dialog"
                                aria-label={[subagentTitle(item), brief, SUBAGENT_STATUS_LABEL[item.status]]
                                    .filter(Boolean)
                                    .join(', ')}
                                title={brief ? `${subagentTitle(item)}: ${brief}` : subagentTitle(item)}
                                onClick={() => onOpen(item.runId)}
                            >
                                <SubagentStatusGlyph status={item.status} />
                                <span className="agui-subagent-chip-label">{subagentTitle(item)}</span>
                                {brief && <span className="agui-subagent-chip-brief">{brief}</span>}
                            </button>
                        </li>
                    )
                })}
            </ul>
        </section>
    )
}
