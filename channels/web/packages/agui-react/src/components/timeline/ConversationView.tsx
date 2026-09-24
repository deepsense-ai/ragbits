/**
 * ConversationView — renders a folded event log.
 *
 * `<ConversationView items={foldLog(log).items} />` is the whole contract:
 * feed it the items of any conversation (live store, fixture, replay slice)
 * and it renders the same thing every time. Each row is memoized, so during
 * streaming only the item whose identity changed re-renders.
 *
 * Extensibility: renderers registered via <AguiProvider> take precedence —
 * per item kind (`blocks`), and per CUSTOM event name (`custom`), the latter
 * covering both plugin-produced `custom` items and unknown CUSTOM events that
 * folded into plain `event` items.
 *
 * The left rail is the event spine: every block carries a small icon in the
 * hue of the event category it came from — the protocol stays visible at the
 * margin.
 */
import { memo } from 'react'
import type {
    CustomEvent,
    CustomItem,
    MessageFeedback,
    TimelineItem,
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
    ConfirmationBlock,
    CustomBlock,
    ErrorBlock,
    EscalationBlock,
    ImageBlock,
    PlanBlock,
    ReasoningBlock,
    ReferenceBlock,
    StepBlock,
    SubagentsBlock,
    TextBlock,
    ToolCallBlock,
    UserBlock,
} from './blocks'
import { SpineIcon } from './icons'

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

function PendingRow({ phase }: { phase: TurnPhase }) {
    const label = PENDING_LABEL[phase]
    if (label === undefined) return null
    return (
        <li className="agui-row">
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
        (item.kind === 'tool' && item.phase !== 'complete')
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
            return <ToolCallBlock item={item} />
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
        case 'reference':
            return <ReferenceBlock item={item} />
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
        case 'custom':
            return <CustomBlock item={item} />
        case 'event':
            return <EventCard event={item.event} />
    }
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
        <li
            className={`agui-row ${item.kind === 'user' ? 'agui-row-user' : ''}`.trim()}
        >
            <span aria-hidden className="agui-spine">
                <SpineIcon category={categoryOf(item)} live={isLive(item)} />
            </span>
            <div className="agui-row-body">
                <ItemBody
                    item={item}
                    onRespondToConfirmation={onRespondToConfirmation}
                />
                {showRating && (
                    <MessageActions
                        messageId={item.messageId}
                        feedback={feedback}
                        rating={rating}
                        pending={ratingPending}
                    />
                )}
            </div>
        </li>
    )
})

export function ConversationView({
    items,
    onRespondToConfirmation,
    feedback,
    ratings,
    pendingRatings,
    phase,
}: ConversationViewProps) {
    return (
        <ol className="agui-timeline">
            {items.map((item) => {
                // Index the maps HERE, not inside the row: a memoized row that received the whole
                // map would re-render every time any message anywhere got rated.
                const messageId = item.kind === 'text' ? item.messageId : undefined
                return (
                    <Row
                        key={item.key}
                        item={item}
                        onRespondToConfirmation={onRespondToConfirmation}
                        feedback={feedback}
                        rating={
                            messageId ? ratings?.get(messageId) : undefined
                        }
                        ratingPending={
                            messageId ? pendingRatings?.has(messageId) : false
                        }
                    />
                )
            })}
            {phase !== undefined && <PendingRow phase={phase} />}
        </ol>
    )
}
