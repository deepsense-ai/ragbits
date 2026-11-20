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
import { memo, useMemo, useRef, type MouseEvent, type ReactNode } from 'react'
import type {
    ConfirmationDecision,
    CustomEvent,
    CustomItem,
    DocumentSourceItem,
    MessageFeedback,
    TimelineItem,
    ReferenceItem,
    ToolItem,
    TurnPhase,
    UserItem,
} from '@ragbits/agui'
import { categoryOfEvent } from '@ragbits/agui'
import type { FeedbackApi } from '../../feedback'
import type { MessageActionItem } from '../../messageActions'
import type { TurnSelectionApi } from '../../selection'
import { useAguiRenderers, type RespondToConfirmation } from '../../registry'
import { EventCard } from '../events/EventCard'
import { MessageActions } from './MessageActions'
import { DocumentSourceBlock } from './DocumentSourceBlock'
import { SubagentBlock } from './SubagentBlock'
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
    TrailBlock,
    UserBlock,
} from './blocks'
import { SpineIcon } from './icons'
import {
    emptyRun,
    runKeyAfter,
    segmentsOf,
    toolStatus,
    type Run,
    type Segment,
    type TrailStep,
    type WorkStep,
} from './runs'

export interface ConversationViewProps {
    items: readonly TimelineItem[]
    /** Wire up pending confirmations; omit for read-only renders. */
    onRespondToConfirmation?: RespondToConfirmation
    /** Wire up the thumbs on assistant messages; omit for read-only renders. */
    feedback?: FeedbackApi
    /** What the server currently holds, keyed by message id — lights the thumbs on replay. */
    ratings?: ReadonlyMap<string, MessageFeedback>
    /** Message ids whose rating is mid-flight; their thumbs are disabled against double-clicks. */
    pendingRatings?: ReadonlySet<string>
    /**
     * Further actions beside the thumbs under every finished assistant answer; they render with or
     * without `feedback`. Keep each action's identity stable: a row re-renders when the actions
     * visible on its answer change (`isVisible`, called per finished answer per render, so keep it
     * O(1)), not for the others'; the array itself may be rebuilt.
     */
    messageActions?: readonly MessageActionItem[]
    /**
     * Let the reader pick turns: while `selection.active`, every user turn gets a checkbox in the
     * gutter. Omit for the plain timeline, which renders exactly as without the seam.
     */
    selection?: TurnSelectionApi
    /** The selected turns, by user item id. A selected turn is marked with the run that answers it. */
    selected?: ReadonlySet<string>
    /**
     * How far the turn in flight has got, which decides whether a pending row trails the
     * timeline. Omitted — every read-only render: replay, fixtures, the event browser — shows
     * none, because a conversation nobody is adding to is never waiting for anything.
     */
    phase?: TurnPhase
    /** Why a waiting turn has not started (`Conversation.waitingReason`); words the wait for it. */
    waitingReason?: string | null
    /**
     * Fold each run's earlier work — reasoning, tool calls, in-between text — into an "Earlier
     * steps" node, keeping the latest work and every card, plan and error in view (ADR 0285). On by
     * default; `false` shows every step, as an event browser wants.
     */
    foldWork?: boolean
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
                    <span className="agui-pending-label">{label}</span>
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
    subagent: 'custom',
    activity: 'state',
    step: 'lifecycle',
    compaction: 'lifecycle',
    image: 'custom',
    artifact: 'custom',
    reference: 'custom',
    document_source: 'custom',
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
        (item.kind === 'compaction' && item.phase === 'running') ||
        (item.kind === 'subagent' && item.status === 'running')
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
    onRespondToConfirmation?: RespondToConfirmation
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
        case 'subagent':
            return <SubagentBlock item={item} />
        case 'activity':
            return <ActivityBlock item={item} />
        case 'step':
            return <StepBlock item={item} />
        case 'image':
            return <ImageBlock item={item} />
        case 'artifact':
            return <ArtifactBlock item={item} />
        case 'document_source':
            return <DocumentSourceBlock item={item} />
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
    gutter,
    selected,
    turn,
    messageId,
    children,
}: {
    kind: string
    category: string | undefined
    live: boolean
    className?: string
    /** The message this row shows — what a host scrolls to when it opens a conversation at one. */
    messageId?: string
    /** The selection checkbox, at the head of the turn. */
    gutter?: ReactNode
    selected?: boolean
    /** The selectable turn this row opens: a click anywhere in it toggles the turn. */
    turn?: string
    children: ReactNode
}) {
    return (
        <li
            className={className ? `agui-row ${className}` : 'agui-row'}
            data-kind={kind}
            data-selecting={gutter ? 'true' : undefined}
            data-selected={gutter && selected ? 'true' : undefined}
            data-turn={turn}
            data-message-id={messageId}
        >
            {gutter}
            <span aria-hidden className="agui-spine">
                <SpineIcon category={category} live={live} />
            </span>
            <div className="agui-row-body">{children}</div>
        </li>
    )
}

/** Longest stretch of the turn's own words an unnamed checkbox is labelled with. */
const SELECT_LABEL_WORDS = 60

/** A turn the reader may pick: one the server stores and the host can address. */
function isSelectable(item: UserItem, selection: TurnSelectionApi): boolean {
    return item.stored !== false && (selection.isSelectable?.(item.id) ?? true)
}

/** The controls a turn may hold (links, tool details, message actions, its own checkbox): a click
 *  on one keeps its own meaning and picks nothing. */
const TURN_CONTROLS =
    'a[href], button, input, label, select, summary, textarea, [contenteditable], [role="button"], [role="link"], [role="checkbox"], [role="menuitem"], [role="tab"]'

/** The selectable turn a click in the transcript landed in, outside any control in it. */
function turnOfClick(event: MouseEvent): string | undefined {
    const target = event.target
    if (!(target instanceof Element) || target.closest(TURN_CONTROLS)) return undefined
    return target.closest<HTMLElement>('[data-turn]')?.dataset.turn
}

/**
 * The checkbox in a user row's free left column. It lives here, not in `UserBlock`, so an app that
 * overrides the `user` block keeps it. A click carries Shift for a range; Space on the focused
 * checkbox is a click, so the keyboard gets the same two gestures. The tick is the selected state
 * on its own: the highlight around the turn is a second cue, never the only one.
 */
function TurnCheckbox({
    item,
    selection,
    selected,
}: {
    item: UserItem
    selection: TurnSelectionApi
    selected: boolean
}) {
    const selectable = isSelectable(item, selection)
    const label =
        selection.describe?.(item.id) ??
        `Select turn: ${item.text.slice(0, SELECT_LABEL_WORDS)}`
    return (
        <span className="agui-select">
            <input
                type="checkbox"
                className="agui-select-box"
                checked={selected}
                disabled={!selectable}
                aria-label={label}
                onChange={noop}
                onClick={(event) => selection.onToggle(item.id, { range: event.shiftKey })}
            />
        </span>
    )
}

function noop(): void {}

/**
 * Feedback and message actions hang off the ROW, not off TextBlock: block renderers are
 * overridable through the registry, and an app that ships its own text renderer must not silently
 * lose the thumbs. A message can only be rated or acted on once it is finished — a half-streamed
 * reply is not a thing anyone has an opinion about yet.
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
    actions,
    documents,
    selection,
    selected,
}: {
    item: TimelineItem
    onRespondToConfirmation?: RespondToConfirmation
    feedback?: FeedbackApi
    rating?: MessageFeedback
    ratingPending?: boolean
    /** The actions visible on this message, already filtered; absent when there are none. */
    actions?: readonly MessageActionItem[]
    documents?: readonly DocumentSourceItem[]
    selection?: TurnSelectionApi
    selected?: boolean
}) {
    const showActions =
        item.kind === 'text' && !item.streaming && (feedback !== undefined || actions !== undefined)
    const turn =
        item.kind === 'user' && selection !== undefined && isSelectable(item, selection)
            ? item.id
            : undefined
    return (
        <Node
            kind={item.kind}
            category={categoryOf(item)}
            live={isLive(item)}
            className={item.kind === 'user' ? 'agui-row-user' : undefined}
            gutter={
                item.kind === 'user' && selection !== undefined ? (
                    <TurnCheckbox item={item} selection={selection} selected={selected === true} />
                ) : undefined
            }
            selected={selected}
            turn={turn}
            messageId={item.kind === 'user' ? item.id : item.kind === 'text' ? item.messageId : undefined}
        >
            <ItemBody item={item} onRespondToConfirmation={onRespondToConfirmation} />
            {documents && (
                <ul className="agui-document-sources" aria-label="Document sources">
                    {documents.map((source) => (
                        <li key={source.key}><ItemBody item={source} /></li>
                    ))}
                </ul>
            )}
            {showActions && item.kind === 'text' && (
                <MessageActions
                    messageId={item.messageId}
                    feedback={feedback}
                    rating={rating}
                    pending={ratingPending}
                    actions={actions}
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

/** What a trail's header counts: its thoughts and calls, and the calls that went wrong. */
function trailFacts(
    steps: readonly WorkStep[],
    confirmations: Readonly<Record<string, ConfirmationDecision>>
): { facts: Array<[tone: string, fact: string]>; live: boolean } {
    const tools = steps.flatMap((step) =>
        step.kind === 'tools' ? step.tools : step.item.kind === 'tool' ? [step.item] : []
    )
    const thoughts = steps.filter((step) => step.kind === 'item' && step.item.kind === 'reasoning').length
    const statuses = tools.map((tool) => toolStatus(tool, confirmations[tool.toolCallId]))
    const count = (wanted: string) => statuses.filter((status) => status === wanted).length
    const facts: Array<[tone: string, fact: string]> = []
    if (thoughts > 0) facts.push(['thoughts', `${thoughts} thought${thoughts === 1 ? '' : 's'}`])
    if (tools.length > 0) facts.push(['count', `${tools.length} call${tools.length === 1 ? '' : 's'}`])
    if (facts.length === 0) facts.push(['steps', `${steps.length} steps`])
    const failed = count('failed')
    const declined = count('declined')
    if (failed > 0) facts.push(['failed', `${failed} failed`])
    if (declined > 0) facts.push(['declined', `${declined} declined`])
    // Calls are live by their status, as in a tool group: one waiting for approval is not running.
    const live =
        count('running') > 0 ||
        steps.some((step) => step.kind === 'item' && step.item.kind !== 'tool' && isLive(step.item))
    return { facts, live }
}

/** A run's earlier work, folded into one node: the same rows as before, behind its header. */
function TrailNode({
    trail,
    confirmations,
    rowProps,
}: {
    trail: TrailStep
    confirmations: Readonly<Record<string, ConfirmationDecision>>
    rowProps: RowProps
}) {
    const { facts, live } = trailFacts(trail.steps, confirmations)
    return (
        <Node kind="trail" category="lifecycle" live={live}>
            <TrailBlock facts={facts}>
                <ol className="agui-run-steps agui-trail-steps">
                    <WorkSteps steps={trail.steps} confirmations={confirmations} rowProps={rowProps} />
                </ol>
            </TrailBlock>
        </Node>
    )
}

function WorkSteps({
    steps,
    confirmations,
    rowProps,
}: {
    steps: readonly WorkStep[]
    confirmations: Readonly<Record<string, ConfirmationDecision>>
    rowProps: RowProps
}) {
    return steps.map((step) =>
        step.kind === 'tools' ? (
            <ToolsNode key={step.key} tools={step.tools} confirmations={confirmations} />
        ) : (
            <ItemRow key={step.item.key} item={step.item} rowProps={rowProps} />
        )
    )
}

interface RowProps {
    documents: ReadonlyMap<string, readonly DocumentSourceItem[]>
    onRespondToConfirmation?: RespondToConfirmation
    feedback?: FeedbackApi
    ratings?: ReadonlyMap<string, MessageFeedback>
    pendingRatings?: ReadonlySet<string>
    messageActions?: readonly MessageActionItem[]
    /** Only while the selection seam is active: inactive reads as absent all the way down. */
    selection?: TurnSelectionApi
    selected?: ReadonlySet<string>
}

/** `list`, or the list this hook returned last time when that one holds the same items: a row
 *  handed it re-renders only when what it shows changes. Writing the ref while rendering is safe
 *  here — the value it settles on is a pure function of `list` and the previous value. */
function useSameList<T>(list: readonly T[] | undefined): readonly T[] | undefined {
    const held = useRef(list)
    const previous = held.current
    if (list !== previous && !(list && previous && sameItems(list, previous))) held.current = list
    return held.current
}

function ItemRow({ item, rowProps }: { item: TimelineItem; rowProps: RowProps }) {
    // Index the maps HERE, not inside the row: a memoized row that received the whole map would
    // re-render every time any message anywhere got rated.
    const messageId = item.kind === 'text' ? item.messageId : undefined
    const selectable = item.kind === 'user' && rowProps.selection ? item : undefined
    // The same for the actions: ask `isVisible` HERE and hand the row only the actions visible on
    // ITS message, kept as the same list while they are the same objects — so a change that
    // touches one message (or a rebuilt array around unchanged actions) re-renders that row, not
    // every row. `isVisible` runs for every finished message on every render of the view: keep it
    // O(1).
    const visible =
        item.kind === 'text' && !item.streaming
            ? rowProps.messageActions?.filter((action) => action.isVisible?.(item.messageId) ?? true)
            : undefined
    const actions = useSameList(visible?.length ? visible : undefined)
    const documents = useSameList(messageId ? rowProps.documents.get(messageId) : undefined)
    return (
        <Row
            item={item}
            onRespondToConfirmation={rowProps.onRespondToConfirmation}
            feedback={rowProps.feedback}
            rating={messageId ? rowProps.ratings?.get(messageId) : undefined}
            ratingPending={messageId ? rowProps.pendingRatings?.has(messageId) : false}
            actions={actions}
            documents={documents}
            selection={selectable ? rowProps.selection : undefined}
            selected={selectable ? rowProps.selected?.has(selectable.id) === true : undefined}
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
    selected,
    turn,
    waitingReason,
    rowProps,
}: {
    run: Run
    pending?: TurnPhase
    /** The turn this run answers is selected. */
    selected?: boolean
    /** The selectable turn this run answers: a click anywhere in it toggles the turn. */
    turn?: string
    waitingReason?: string | null
    rowProps: RowProps
}) {
    return (
        <li className="agui-run" data-selected={selected ? 'true' : undefined} data-turn={turn}>
            <ol className="agui-run-steps">
                {run.steps.map((step) =>
                    step.kind === 'trail' ? (
                        <TrailNode
                            key={step.key}
                            trail={step}
                            confirmations={run.confirmations}
                            rowProps={rowProps}
                        />
                    ) : step.kind === 'tools' ? (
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
    messageActions,
    selection,
    selected,
    phase,
    waitingReason,
    foldWork = true,
}: ConversationViewProps) {
    const renderers = useAguiRenderers()
    const groupTools = renderers.blocks?.tool === undefined
    const groupReferences = renderers.blocks?.reference === undefined
    const { documents, timeline } = useMemo(() => {
        const messageIds = new Set(items.filter((item) => item.kind === 'text').map((item) => item.messageId))
        const documents = new Map<string, DocumentSourceItem[]>()
        const timeline = items.filter((item) => {
            if (item.kind !== 'document_source' || !messageIds.has(item.messageId)) return true
            const sources = documents.get(item.messageId) ?? []
            sources.push(item)
            documents.set(item.messageId, sources)
            return false
        })
        return { documents, timeline }
    }, [items])
    const busy = phase !== undefined && phase !== 'idle'
    const segments = useMemo(
        () => segmentsOf(timeline, { groupTools, groupReferences, foldWork, busy }),
        [timeline, groupTools, groupReferences, foldWork, busy]
    )
    // An inactive seam is an absent one: no prop below ever sees it, so rows stay as they were.
    const selecting = selection?.active ? selection : undefined
    const rowProps: RowProps = {
        documents,
        onRespondToConfirmation,
        feedback,
        ratings,
        pendingRatings,
        messageActions,
        selection: selecting,
        selected,
    }
    // The whole turn is the target: a click anywhere in the question or the run that answers it
    // toggles the turn as its checkbox would. A click that ends a drag over text is a copy, not a
    // pick; and a Shift-press keeps the browser from extending a text selection, so Shift-click
    // stays the range gesture it is on the checkbox.
    const pickTurn = selecting
        ? (event: MouseEvent) => {
              const turn = turnOfClick(event)
              if (turn === undefined || window.getSelection()?.isCollapsed === false) return
              selecting.onToggle(turn, { range: event.shiftKey })
          }
        : undefined
    const keepShiftForRange = selecting
        ? (event: MouseEvent) => {
              if (event.shiftKey && turnOfClick(event) !== undefined) event.preventDefault()
          }
        : undefined
    // A turn waiting on its first event still gets its run, keyed as its events' run will be and
    // in the same list, so the run the events fill is this one rather than a new mount.
    const lastSegment = segments[segments.length - 1]
    const shown: Segment[] =
        busy && lastSegment?.kind !== 'run'
            ? [...segments, emptyRun(runKeyAfter(lastSegment?.item))]
            : segments
    const last = shown[shown.length - 1]
    // A run belongs to the turn whose user item came last before it (a compaction between them
    // does not end the turn); a run before any user item answers no turn.
    let turnId: string | undefined
    let turnSelectable = false
    return (
        // `data-busy` marks a turn in flight: the message that started it is the last user row, which
        // the stylesheet lets rise into place — a transcript opened at rest does not move.
        <ol
            className="agui-timeline"
            data-busy={busy || undefined}
            onClick={pickTurn}
            onMouseDown={keepShiftForRange}
        >
            {shown.map((segment) => {
                if (segment.kind === 'item') {
                    if (segment.item.kind === 'user') {
                        turnId = segment.item.id
                        turnSelectable = selecting !== undefined && isSelectable(segment.item, selecting)
                    }
                    return <ItemRow key={segment.item.key} item={segment.item} rowProps={rowProps} />
                }
                return (
                    <RunView
                        key={segment.key}
                        run={segment}
                        pending={busy && segment === last ? pendingOf(segment, phase) : undefined}
                        selected={
                            selecting !== undefined && turnId !== undefined && selected?.has(turnId)
                        }
                        turn={turnSelectable ? turnId : undefined}
                        waitingReason={waitingReason}
                        rowProps={rowProps}
                    />
                )
            })}
        </ol>
    )
}
