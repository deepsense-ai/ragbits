/**
 * ConversationView — renders a folded event log.
 *
 * `<ConversationView items={foldLog(log).items} />` is the whole contract:
 * feed it the items of any conversation (live store, fixture, replay slice)
 * and it renders the same thing every time. Each row, tool group and Sources
 * node is memoized on the items it shows, so during streaming only the node
 * whose items changed re-renders.
 *
 * Extensibility: renderers registered via <AguiProvider> take precedence —
 * per item kind (`blocks`), and per CUSTOM event name (`custom`), the latter
 * covering both plugin-produced `custom` items and unknown CUSTOM events that
 * folded into plain `event` items.
 *
 * The agent's work for a turn is one run (`./runs`): a line of
 * nodes, each a small icon in the hue of the event category it came from,
 * centred on the first line of its block. Consecutive tool calls are one node
 * and the run's references one Sources node, so a busy turn stays short.
 */
import { memo, useMemo, type ReactNode } from 'react'
import type {
    ConfirmationDecision,
    CustomEvent,
    CustomItem,
    MessageFeedback,
    TimelineItem,
    ReferenceItem,
    ToolItem,
    TurnPhase,
} from '@ragbits/agui'
import { categoryOfEvent } from '@ragbits/agui'
import type { FeedbackApi } from '../../feedback'
import { useAguiRenderers } from '../../registry'
import { EventCard } from '../events/EventCard'
import { MessageActions } from './MessageActions'
import {
    ActivityBlock,
    AnnotationsBlock,
    ArtifactBlock,
    CompactionBlock,
    ConfirmationBlock,
    CustomBlock,
    ErrorBlock,
    EscalationBlock,
    ImageBlock,
    PlanBlock,
    ReasoningBlock,
    SourcesBlock,
    StepBlock,
    SubagentsBlock,
    TextBlock,
    ToolGroupBlock,
    UserBlock,
} from './blocks'
import { SpineIcon } from './icons'
import { emptyRun, runKeyAfter, segmentsOf, toolStatus, type Run, type Segment } from './runs'

export interface ConversationViewProps {
    items: readonly TimelineItem[]
    /** Wire up pending confirmations; omit for read-only renders. */
    onRespondToConfirmation?: (confirmationId: string, confirmed: boolean) => void
    /** Wire up the thumbs on assistant messages; omit for read-only renders. */
    feedback?: FeedbackApi
    /** What the server currently holds, keyed by message id — lights the thumbs on replay. */
    ratings?: ReadonlyMap<string, MessageFeedback>
    /** Message ids whose rating is mid-flight; their thumbs are disabled against double-clicks. */
    pendingRatings?: ReadonlySet<string>
    /**
     * How far the turn in flight has got, which decides whether a pending row trails the
     * timeline. Omitted — every read-only render: replay, fixtures, the event browser — shows
     * none, because a conversation nobody is adding to is never waiting for anything.
     */
    phase?: TurnPhase
    /** Why a waiting turn has not started (`Conversation.waitingReason`); words the wait for it. */
    waitingReason?: string | null
}

/**
 * What the timeline shows while the agent has produced nothing to show.
 *
 * Only the two silent phases get a row. `responding` deliberately gets none: the output is
 * itself the feedback, and a spinner beside streaming text is noise. The wording separates the
 * two waits because they mean different things to someone deciding whether to keep waiting —
 * one is the answer being worked out, the other is an answer already on screen being filed.
 */
const PENDING_LABEL: Partial<Record<TurnPhase, string>> = {
    waiting: 'Working on it…',
    finishing: 'Finishing up…',
}

/** The waiting row's words when the server said why the turn has not started; unknown reasons
 *  keep the generic label. */
const WAITING_REASON_LABEL: Record<string, string> = {
    previous_turn_saving: 'Saving previous reply…',
}

function PendingRow({ phase, waitingReason }: { phase: TurnPhase; waitingReason?: string | null }) {
    const label =
        (phase === 'waiting' && waitingReason ? WAITING_REASON_LABEL[waitingReason] : undefined) ??
        PENDING_LABEL[phase]
    if (label === undefined) return null
    return (
        <li className="agui-row" data-kind="pending">
            <span aria-hidden className="agui-spine">
                <SpineIcon category="lifecycle" live />
            </span>
            <div className="agui-row-body">
                {/* `polite`, not `assertive`: this is reassurance, and it must not cut across a
                    screen reader announcing the reply the moment it starts arriving. */}
                <p className="agui-pending" role="status" aria-live="polite" data-phase={phase}>
                    <span aria-hidden className="agui-pending-dots">
                        <span />
                        <span />
                        <span />
                    </span>
                    {label}
                </p>
            </div>
        </li>
    )
}

const KIND_CATEGORY: Partial<Record<TimelineItem['kind'], string>> = {
    user: 'user',
    error: 'error',
    text: 'text',
    reasoning: 'reasoning',
    tool: 'tool',
    plan: 'state',
    subagents: 'state',
    activity: 'state',
    step: 'lifecycle',
    compaction: 'lifecycle',
    image: 'custom',
    artifact: 'custom',
    reference: 'custom',
    confirmation: 'custom',
    escalation: 'custom',
    custom: 'custom',
}

function categoryOf(item: TimelineItem): string | undefined {
    return item.kind === 'event'
        ? categoryOfEvent(item.event)
        : KIND_CATEGORY[item.kind]
}

function isLive(item: TimelineItem): boolean {
    return (
        ((item.kind === 'text' || item.kind === 'reasoning') &&
            item.streaming) ||
        (item.kind === 'tool' && item.phase !== 'complete') ||
        (item.kind === 'compaction' && item.phase === 'running')
    )
}

/** The CUSTOM name an item answers to in the renderer registry, if any. */
function customNameOf(item: TimelineItem): string | undefined {
    if (item.kind === 'custom') return item.name
    if (item.kind === 'event' && item.event.type === 'CUSTOM') {
        return (item.event as CustomEvent).name
    }
    return undefined
}

/** View a registry-matched item as a CustomItem for the custom renderer. */
function asCustomItem(item: TimelineItem, name: string): CustomItem {
    if (item.kind === 'custom') return item
    return {
        kind: 'custom',
        key: item.key,
        name,
        data: item.kind === 'event' ? (item.event as CustomEvent).value : item,
    }
}

function ItemBody({
    item,
    onRespondToConfirmation,
}: {
    item: TimelineItem
    onRespondToConfirmation?: (id: string, confirmed: boolean) => void
}) {
    const renderers = useAguiRenderers()

    const Block = renderers.blocks?.[item.kind]
    if (Block) {
        return (
            <Block
                item={item}
                onRespondToConfirmation={onRespondToConfirmation}
            />
        )
    }

    const customName = customNameOf(item)
    const Custom =
        customName !== undefined ? renderers.custom?.[customName] : undefined
    if (Custom && customName !== undefined) {
        return <Custom item={asCustomItem(item, customName)} />
    }

    switch (item.kind) {
        case 'user':
            return <UserBlock item={item} />
        case 'text':
            return <TextBlock item={item} />
        case 'reasoning':
            return <ReasoningBlock item={item} />
        case 'tool':
        case 'reference':
            // Shown grouped (ToolGroupBlock, SourcesBlock); with a host renderer for the kind,
            // that renderer drew it above.
            return null
        case 'plan':
            return <PlanBlock item={item} />
        case 'subagents':
            return <SubagentsBlock item={item} />
        case 'activity':
            return <ActivityBlock item={item} />
        case 'step':
            return <StepBlock item={item} />
        case 'image':
            return <ImageBlock item={item} />
        case 'artifact':
            return <ArtifactBlock item={item} />
        case 'annotations':
            return <AnnotationsBlock item={item} />
        case 'confirmation':
            return (
                <ConfirmationBlock
                    item={item}
                    onRespond={onRespondToConfirmation}
                />
            )
        case 'escalation':
            return <EscalationBlock item={item} />
        case 'error':
            return <ErrorBlock item={item} />
        case 'compaction':
            return <CompactionBlock item={item} />
        case 'custom':
            return <CustomBlock item={item} />
        case 'event':
            return <EventCard event={item.event} />
    }
}

/** A node: its spine icon and its block, aligned by `data-kind`. */
function Node({
    kind,
    category,
    live,
    className,
    children,
}: {
    kind: string
    category: string | undefined
    live: boolean
    className?: string
    children: ReactNode
}) {
    return (
        <li className={className ? `agui-row ${className}` : 'agui-row'} data-kind={kind}>
            <span aria-hidden className="agui-spine">
                <SpineIcon category={category} live={live} />
            </span>
            <div className="agui-row-body">{children}</div>
        </li>
    )
}

/**
 * Feedback hangs off the ROW, not off TextBlock: block renderers are overridable through the
 * registry, and an app that ships its own text renderer must not silently lose the thumbs. A
 * message can only be rated once it is finished — a half-streamed reply is not a thing anyone has
 * an opinion about yet.
 *
 * A failed run gets no thumbs — an error has no answer quality to rate. Reporting a crash goes
 * through the widget's header Report button, not an inline affordance here.
 */
const Row = memo(function Row({
    item,
    onRespondToConfirmation,
    feedback,
    rating,
    ratingPending,
}: {
    item: TimelineItem
    onRespondToConfirmation?: (id: string, confirmed: boolean) => void
    feedback?: FeedbackApi
    rating?: MessageFeedback
    ratingPending?: boolean
}) {
    const showRating =
        feedback !== undefined && item.kind === 'text' && !item.streaming
    return (
        <Node
            kind={item.kind}
            category={categoryOf(item)}
            live={isLive(item)}
            className={item.kind === 'user' ? 'agui-row-user' : undefined}
        >
            <ItemBody item={item} onRespondToConfirmation={onRespondToConfirmation} />
            {showRating && (
                <MessageActions
                    messageId={item.messageId}
                    feedback={feedback}
                    rating={rating}
                    pending={ratingPending}
                />
            )}
        </Node>
    )
})

/** Same items in the same order: the grouping builds new arrays on every render, the items in
 *  them are the fold's own and change identity only when they change. */
function sameItems<T>(a: readonly T[], b: readonly T[]): boolean {
    return a.length === b.length && a.every((item, index) => item === b[index])
}

interface ToolsNodeProps {
    tools: readonly ToolItem[]
    confirmations: Readonly<Record<string, ConfirmationDecision>>
}

const ToolsNode = memo(
    function ToolsNode({ tools, confirmations }: ToolsNodeProps) {
        const live = tools.some(
            (tool) => toolStatus(tool, confirmations[tool.toolCallId]) === 'running'
        )
        return (
            <Node kind="tools" category="tool" live={live}>
                <ToolGroupBlock tools={tools} confirmations={confirmations} />
            </Node>
        )
    },
    (before, after) =>
        sameItems(before.tools, after.tools) &&
        after.tools.every(
            (tool) =>
                before.confirmations[tool.toolCallId] ===
                after.confirmations[tool.toolCallId]
        )
)

const SourcesNode = memo(
    function SourcesNode({ sources }: { sources: readonly ReferenceItem[] }) {
        return (
            <Node kind="sources" category="custom" live={false}>
                <SourcesBlock items={sources} />
            </Node>
        )
    },
    (before, after) => sameItems(before.sources, after.sources)
)

interface RowProps {
    onRespondToConfirmation?: (confirmationId: string, confirmed: boolean) => void
    feedback?: FeedbackApi
    ratings?: ReadonlyMap<string, MessageFeedback>
    pendingRatings?: ReadonlySet<string>
}

function ItemRow({ item, rowProps }: { item: TimelineItem; rowProps: RowProps }) {
    // Index the maps HERE, not inside the row: a memoized row that received the whole map would
    // re-render every time any message anywhere got rated.
    const messageId = item.kind === 'text' ? item.messageId : undefined
    return (
        <Row
            item={item}
            onRespondToConfirmation={rowProps.onRespondToConfirmation}
            feedback={rowProps.feedback}
            rating={messageId ? rowProps.ratings?.get(messageId) : undefined}
            ratingPending={messageId ? rowProps.pendingRatings?.has(messageId) : false}
        />
    )
}

/** What the pending row says for the turn in flight: a run that has shown nothing yet is still
 *  waiting, even once events that draw nothing (state, a display for no call) have arrived. */
function pendingOf(run: Run, phase: TurnPhase | undefined): TurnPhase | undefined {
    const empty = run.steps.length === 0 && run.sources.length === 0
    return phase === 'responding' && empty ? 'waiting' : phase
}

/** A run: its nodes on one line, the Sources node last. */
function RunView({
    run,
    pending,
    waitingReason,
    rowProps,
}: {
    run: Run
    pending?: TurnPhase
    waitingReason?: string | null
    rowProps: RowProps
}) {
    return (
        <li className="agui-run">
            <ol className="agui-run-steps">
                {run.steps.map((step) =>
                    step.kind === 'tools' ? (
                        <ToolsNode
                            key={step.key}
                            tools={step.tools}
                            confirmations={run.confirmations}
                        />
                    ) : (
                        <ItemRow key={step.item.key} item={step.item} rowProps={rowProps} />
                    )
                )}
                {run.sources.length > 0 && <SourcesNode sources={run.sources} />}
                {pending !== undefined && <PendingRow phase={pending} waitingReason={waitingReason} />}
            </ol>
        </li>
    )
}

export function ConversationView({
    items,
    onRespondToConfirmation,
    feedback,
    ratings,
    pendingRatings,
    phase,
    waitingReason,
}: ConversationViewProps) {
    const renderers = useAguiRenderers()
    const groupTools = renderers.blocks?.tool === undefined
    const groupReferences = renderers.blocks?.reference === undefined
    const segments = useMemo(
        () => segmentsOf(items, { groupTools, groupReferences }),
        [items, groupTools, groupReferences]
    )
    const rowProps: RowProps = { onRespondToConfirmation, feedback, ratings, pendingRatings }
    const busy = phase !== undefined && phase !== 'idle'
    // A turn waiting on its first event still gets its run, keyed as its events' run will be and
    // in the same list, so the run the events fill is this one rather than a new mount.
    const lastSegment = segments[segments.length - 1]
    const shown: Segment[] =
        busy && lastSegment?.kind !== 'run'
            ? [...segments, emptyRun(runKeyAfter(lastSegment?.item))]
            : segments
    const last = shown[shown.length - 1]
    return (
        <ol className="agui-timeline">
            {shown.map((segment) =>
                segment.kind === 'run' ? (
                    <RunView
                        key={segment.key}
                        run={segment}
                        pending={busy && segment === last ? pendingOf(segment, phase) : undefined}
                        waitingReason={waitingReason}
                        rowProps={rowProps}
                    />
                ) : (
                    <ItemRow key={segment.item.key} item={segment.item} rowProps={rowProps} />
                )
            )}
        </ol>
    )
}
