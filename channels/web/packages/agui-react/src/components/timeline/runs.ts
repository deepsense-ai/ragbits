/**
 * The timeline as the connected rail shows it: the user's turns, and between them the agent's
 * runs. A run is everything the agent produced for one turn — reasoning, plan, tool calls,
 * cards, the answer — drawn as one line of nodes.
 *
 * Inside a run, consecutive tool calls are one node, and every reference of the run is one
 * Sources node at its end, so neither grows a card per event. A call that names its parent
 * (`parentToolCallId`) joins the node of that parent even when other items came between them.
 * A host that registered its own renderer for `tool` or `reference` keeps one row per item:
 * grouping would bypass it, and nested calls show flat.
 */
import type {
    ConfirmationDecision,
    ReferenceItem,
    TimelineItem,
    ToolItem,
} from '@ragbits/agui'

/** A node of a run: one item, or a run of tool calls. */
export type RunStep = { kind: 'item'; item: TimelineItem } | ToolsStep

/** Consecutive tool calls, and the later calls that run under one of them. */
export interface ToolsStep {
    kind: 'tools'
    key: string
    tools: ToolItem[]
}

export interface Run {
    kind: 'run'
    key: string
    steps: RunStep[]
    /** Every reference of the run, de-duplicated, for its one Sources node. */
    sources: ReferenceItem[]
    /** The decision on each confirmation card of the run, by the tool call it holds (when the
     *  interrupt names it: an adapter whose interrupts carry no `toolCallId` gets no entry). */
    confirmations: Record<string, ConfirmationDecision>
}

/** A top-level entry of the timeline: an item outside any run, or a run. */
export type Segment = { kind: 'item'; item: TimelineItem } | Run

export interface GroupOptions {
    /** One node per run of consecutive tool calls. */
    groupTools: boolean
    /** One Sources node per run instead of a card per reference. */
    groupReferences: boolean
}

/** Items that stand between runs rather than inside one. */
const OUTSIDE_RUNS = new Set<TimelineItem['kind']>(['user', 'compaction'])

/** The key of the run after `previous` (the item before it, if any): known before the run's first
 *  event arrives, so the run a turn shows while waiting is the same one its events fill. */
export function runKeyAfter(previous: TimelineItem | undefined): string {
    return `run:after:${previous?.key ?? 'start'}`
}

/** A run with nothing in it yet: the turn is waiting on its first event. */
export function emptyRun(key: string): Run {
    // No prototype: the keys are tool call ids, which come from the server.
    return { kind: 'run', key, steps: [], sources: [], confirmations: Object.create(null) }
}

export function segmentsOf(
    items: readonly TimelineItem[],
    options: GroupOptions
): Segment[] {
    const segments: Segment[] = []
    let run: Run | null = null
    let previous: TimelineItem | undefined
    for (const item of items) {
        if (OUTSIDE_RUNS.has(item.kind)) {
            run = null
            previous = item
            segments.push({ kind: 'item', item })
            continue
        }
        if (run === null) {
            run = emptyRun(runKeyAfter(previous))
            segments.push(run)
        }
        addToRun(run, item, options)
    }
    return segments
}

function addToRun(run: Run, item: TimelineItem, options: GroupOptions): void {
    if (item.kind === 'confirmation' && item.toolCallId) {
        run.confirmations[item.toolCallId] = item.decision
    }
    if (item.kind === 'reference' && options.groupReferences) {
        if (!run.sources.some((source) => sameSource(source, item))) {
            run.sources.push(item)
        }
        return
    }
    const last = run.steps[run.steps.length - 1]
    if (item.kind === 'tool' && options.groupTools) {
        // A nested call joins its parent's group, even when something came between them.
        const parentGroup = item.parentToolCallId
            ? run.steps.find(
                  (step): step is ToolsStep =>
                      step.kind === 'tools' && step.tools.some((tool) => tool.toolCallId === item.parentToolCallId)
              )
            : undefined
        if (parentGroup) {
            parentGroup.tools.push(item)
        } else if (last?.kind === 'tools') {
            last.tools.push(item)
        } else {
            run.steps.push({ kind: 'tools', key: `tools:${item.key}`, tools: [item] })
        }
        return
    }
    run.steps.push({ kind: 'item', item })
}

/** Two references are one source only when they link to the same place under the same title:
 *  without a URL there is nothing to tell two "Reference"s apart by. */
function sameSource(a: ReferenceItem, b: ReferenceItem): boolean {
    return a.url !== null && a.url === b.url && a.title === b.title
}

/** What a tool row shows of its call's state. */
export type ToolStatus =
    | 'running'
    | 'done'
    | 'failed'
    | 'awaiting'
    | 'declined'
    | 'skipped'

/** A call held by a confirmation card waits on the user, whatever phase the protocol left it in. */
export function toolStatus(
    tool: ToolItem,
    decision: ConfirmationDecision | undefined
): ToolStatus {
    if (decision === 'pending') return 'awaiting'
    if (decision === 'declined') return 'declined'
    if (decision === 'skipped') return 'skipped'
    if (tool.failed) return 'failed'
    return tool.phase === 'complete' ? 'done' : 'running'
}
