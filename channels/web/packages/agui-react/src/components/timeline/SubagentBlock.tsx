/**
 * A sub-agent run (`SubagentItem`): a compact card in the timeline, and the detail that shows what
 * happened inside it — its input, its own run rendered as a conversation, its output.
 *
 * The card opens the run in the host's view when the host gives one (`onOpenSubagent` on
 * `AguiProvider`: the chat's panel); a read-only render without one (the launcher console, the
 * event browser) opens it in place, below the card. Either way the detail is `SubagentDetail`, and
 * a sub-agent the run called shows inside it as a card of its own.
 */
import { useId, useState } from 'react'
import type { SubagentItem, SubagentStatus } from '@ragbits/agui'
import { useOpenSubagent } from '../../registry'
import { Icon, type IconName } from '../Icon'
import { JsonView } from '../JsonView'
import { ConversationView } from './ConversationView'

const SUBAGENT_GLYPH: Record<SubagentStatus, IconName> = {
    running: 'circle-running',
    completed: 'circle-done',
    failed: 'circle-failed',
    cancelled: 'circle-pending',
}

/** How a sub-agent's status reads, in lower case to sit in a facts line. */
export const SUBAGENT_STATUS_LABEL: Record<SubagentStatus, string> = {
    running: 'running',
    completed: 'done',
    failed: 'failed',
    cancelled: 'cancelled',
}

/** The status mark of a sub-agent run; the same family as a tool call's and a plan task's. */
export function SubagentStatusGlyph({ status }: { status: SubagentStatus }) {
    return (
        <span aria-hidden className="agui-subagent-run-glyph" data-status={status}>
            <Icon name={SUBAGENT_GLYPH[status]} />
        </span>
    )
}

/** What a sub-agent run is called: its label, else its registered name. */
export function subagentTitle(item: SubagentItem): string {
    return item.label ?? item.name
}

/** What the run was asked, in a line: its input when that is text, else the input's first text
 *  field (a `task`, a `query`). Tells apart two runs of the same sub-agent. Null when none is. */
export function subagentBrief(item: SubagentItem): string | null {
    const { input } = item
    if (typeof input === 'string') return input.trim() || null
    if (isRecord(input)) {
        for (const value of Object.values(input)) {
            if (typeof value === 'string' && value.trim() !== '') return value
        }
    }
    return null
}

const plural = (count: number, one: string) => `${count} ${one}${count === 1 ? '' : 's'}`

/** What the run did, counted: "2 tool calls", "1 sub-agent". Empty while it has done nothing. */
export function subagentFacts(item: SubagentItem): string[] {
    let tools = 0
    let subagents = 0
    for (const inner of item.conversation.items) {
        if (inner.kind === 'tool') tools += 1
        else if (inner.kind === 'subagent') subagents += 1
    }
    const facts: string[] = []
    if (tools > 0) facts.push(plural(tools, 'tool call'))
    if (subagents > 0) facts.push(plural(subagents, 'sub-agent'))
    return facts
}

function isRecord(value: unknown): value is Record<string, unknown> {
    return typeof value === 'object' && value !== null && !Array.isArray(value)
}

/** One line of a structured output: itself when it is text, else its first text field (a
 *  headline, a summary), else its JSON. */
function outputPreview(output: unknown): string | null {
    if (output === undefined || output === null) return null
    if (typeof output === 'string') return output.trim() || null
    if (isRecord(output)) {
        for (const value of Object.values(output)) {
            if (typeof value === 'string' && value.trim() !== '') return value
        }
    }
    return JSON.stringify(output)
}

/**
 * The timeline card of a sub-agent run: its status, its name, what it did, and one line of what it
 * returned (or why it failed). Open shows the whole run.
 */
export function SubagentBlock({ item }: { item: SubagentItem }) {
    const open = useOpenSubagent()
    const [expanded, setExpanded] = useState(false)
    const detailId = useId()
    const title = subagentTitle(item)
    const facts = [SUBAGENT_STATUS_LABEL[item.status], ...subagentFacts(item)]
    const preview =
        item.status === 'completed'
            ? outputPreview(item.output)
            : item.status === 'failed'
              ? item.error
              : null
    const inline = open === undefined
    const brief = subagentBrief(item)
    return (
        <div
            className="agui-subagent-run agui-card"
            data-status={item.status}
            data-live={item.status === 'running' || undefined}
        >
            <div className="agui-subagent-run-head">
                <SubagentStatusGlyph status={item.status} />
                <span className="agui-subagent-run-title">{title}</span>
                <span className="agui-subagent-run-facts">{facts.join(' · ')}</span>
                {brief && (
                    <span className="agui-subagent-run-brief" title={brief}>
                        {brief}
                    </span>
                )}
                <button
                    type="button"
                    className="agui-button agui-subagent-run-open"
                    data-variant="light"
                    data-size="sm"
                    aria-label={`${inline && expanded ? 'Hide' : 'Open'} ${title}`}
                    aria-haspopup={inline ? undefined : 'dialog'}
                    aria-expanded={inline ? expanded : undefined}
                    aria-controls={inline && expanded ? detailId : undefined}
                    onClick={() => (inline ? setExpanded(!expanded) : open(item.runId))}
                >
                    {inline && expanded ? 'Hide' : 'Open'}
                    <Icon name={inline && expanded ? 'chevron-down' : 'chevron-right'} />
                </button>
            </div>
            {preview && (
                <p
                    className="agui-subagent-run-preview"
                    data-tone={item.status === 'failed' ? 'failed' : undefined}
                    title={preview}
                >
                    {preview}
                </p>
            )}
            {inline && expanded && (
                <div id={detailId} className="agui-subagent-run-inline">
                    <SubagentDetail item={item} />
                </div>
            )}
        </div>
    )
}

/** One value of a structured output: text as text, a list of plain values as a list, the rest as
 *  JSON. */
function OutputValue({ value }: { value: unknown }) {
    if (typeof value === 'string' || typeof value === 'number' || typeof value === 'boolean') {
        return <span className="agui-subagent-output-text">{String(value)}</span>
    }
    if (
        Array.isArray(value) &&
        value.length > 0 &&
        value.every((entry) => typeof entry === 'string' || typeof entry === 'number')
    ) {
        return (
            <ul className="agui-subagent-output-list">
                {value.map((entry, index) => (
                    <li key={index}>{String(entry)}</li>
                ))}
            </ul>
        )
    }
    return <JsonView value={value} />
}

/** A structured output: an object as its fields, key by key; anything else as JSON. */
export function SubagentOutput({ value }: { value: unknown }) {
    if (!isRecord(value)) return <JsonView value={value ?? null} />
    const entries = Object.entries(value)
    if (entries.length === 0) return <JsonView value={value} />
    return (
        <dl className="agui-subagent-output">
            {entries.map(([key, field]) => (
                <div key={key} className="agui-subagent-output-field">
                    <dt>{key}</dt>
                    <dd>
                        <OutputValue value={field} />
                    </dd>
                </div>
            ))}
        </dl>
    )
}

/**
 * Everything about one sub-agent run: who it is and who called it, what it was given, what it did
 * (its own run, rendered as a conversation — sub-agents it called show there as cards), and what it
 * returned or why it failed. Live: it re-renders as the run's item changes.
 */
export function SubagentDetail({ item }: { item: SubagentItem }) {
    const meta = [item.framework, SUBAGENT_STATUS_LABEL[item.status]].filter(
        (part): part is string => part !== null
    )
    const activity = item.conversation.items
    return (
        <div className="agui-subagent-detail" data-status={item.status}>
            <header className="agui-subagent-detail-head">
                <SubagentStatusGlyph status={item.status} />
                <div className="agui-subagent-detail-title">
                    <span className="agui-subagent-detail-name">{subagentTitle(item)}</span>
                    <span className="agui-subagent-detail-meta">
                        {item.label !== null && item.label !== item.name && (
                            <code className="agui-mono">{item.name}</code>
                        )}
                        {meta.join(' · ')}
                        {item.parentToolCallId !== null && (
                            <>
                                {' · called by tool call '}
                                <code className="agui-mono">{item.parentToolCallId}</code>
                            </>
                        )}
                    </span>
                </div>
            </header>

            <section className="agui-subagent-detail-section">
                <h4 className="agui-subagent-detail-label">Input</h4>
                {item.input === null || item.input === undefined ? (
                    <p className="agui-subagent-detail-empty">No input recorded.</p>
                ) : (
                    <JsonView value={item.input} />
                )}
            </section>

            <section className="agui-subagent-detail-section">
                <h4 className="agui-subagent-detail-label">Activity</h4>
                {activity.length > 0 ? (
                    <div className="agui-subagent-detail-activity">
                        <ConversationView items={activity} />
                    </div>
                ) : (
                    <p className="agui-subagent-detail-empty">
                        {item.status === 'running' ? 'Starting…' : 'Nothing happened in this run.'}
                    </p>
                )}
            </section>

            {item.status === 'completed' && (
                <section className="agui-subagent-detail-section">
                    <h4 className="agui-subagent-detail-label">Output</h4>
                    <SubagentOutput value={item.output} />
                </section>
            )}
            {/* The inner run's own RUN_ERROR already shows in its activity; say it here only when
                it does not (a run that failed before it folded one). */}
            {item.status === 'failed' && !activity.some((inner) => inner.kind === 'error') && (
                <section className="agui-subagent-detail-section">
                    <h4 className="agui-subagent-detail-label">Error</h4>
                    <p className="agui-subagent-detail-error">{item.error}</p>
                </section>
            )}
            {item.status === 'cancelled' && (
                <p className="agui-subagent-detail-empty">
                    Stopped before it finished: the turn ended first.
                </p>
            )}
        </div>
    )
}
