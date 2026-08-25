/**
 * One card per AG-UI event type (requirement: every event type is visible,
 * never dropped). `EventCard` dispatches on `event.type`; unknown types get
 * the labeled-JSON fallback. Cards embed the corresponding timeline block
 * where one exists (a PLAN snapshot renders the plan, an image event renders
 * the image, …) — the same pure components the chat uses.
 */
import type { ReactNode } from 'react'
import type {
    ActivityDeltaEvent,
    ActivitySnapshotEvent,
    AguiEvent,
    CustomEvent,
    RunErrorEvent,
    RunFinishedEvent,
    RunStartedEvent,
    StateDeltaEvent,
    StateSnapshotEvent,
    StepStartedEvent,
    StepFinishedEvent,
    TextMessageChunkEvent,
    TextMessageContentEvent,
    TextMessageStartEvent,
    TextMessageEndEvent,
    ToolCallArgsEvent,
    ToolCallEndEvent,
    ToolCallResultEvent,
    ToolCallStartEvent,
    MessagesSnapshotEvent,
    RawEvent,
} from '@ragbits/agui'
import { CATEGORY_LABELS, categoryOfEvent } from '@ragbits/agui'
import { useCustomRenderer } from '../../registry'
import { JsonView } from '../JsonView'
import { CustomEventBody } from './customCards'

// ---------------------------------------------------------------------------
// Shell
// ---------------------------------------------------------------------------

export interface EventShellProps {
    event: AguiEvent
    /** Extra mono annotation next to the type (e.g. the CUSTOM name). */
    annotation?: string
    children?: ReactNode
}

export function EventShell({ event, annotation, children }: EventShellProps) {
    const category = categoryOfEvent(event)
    return (
        <article className="agui-event-card agui-card">
            <header className="agui-event-header">
                <span
                    aria-hidden
                    className="agui-tick"
                    data-category={category}
                />
                <code className="agui-event-type">{event.type}</code>
                {annotation && (
                    <code
                        className="agui-event-annotation"
                        data-category={category}
                    >
                        {annotation}
                    </code>
                )}
                <span className="agui-event-category">
                    {CATEGORY_LABELS[category]}
                </span>
            </header>
            {children && <div className="agui-event-body">{children}</div>}
            <details className="agui-event-payload">
                <summary className="agui-event-payload-summary">
                    payload
                </summary>
                <div className="agui-event-payload-body">
                    <JsonView value={event} />
                </div>
            </details>
        </article>
    )
}

/** One quiet line of card prose. */
export function Line({ children }: { children: ReactNode }) {
    return <p className="agui-line">{children}</p>
}

/** Inline mono token (ids, names, deltas). */
export function Mono({ children }: { children: ReactNode }) {
    return <code className="agui-mono">{children}</code>
}

/** A streamed delta, shown verbatim. */
export function Delta({ delta }: { delta?: string }) {
    return <Mono>{JSON.stringify(delta ?? '')}</Mono>
}

// ---------------------------------------------------------------------------
// Dispatcher
// ---------------------------------------------------------------------------

export function EventCard({ event }: { event: AguiEvent }) {
    switch (event.type) {
        case 'RUN_STARTED': {
            const e = event as RunStartedEvent
            return (
                <EventShell event={event}>
                    <Line>
                        Run <Mono>{e.runId ?? '?'}</Mono> started on thread{' '}
                        <Mono>{e.threadId ?? '?'}</Mono>. Everything until
                        RUN_FINISHED belongs to this run.
                    </Line>
                </EventShell>
            )
        }
        case 'RUN_FINISHED': {
            const e = event as RunFinishedEvent
            const interrupts = e.outcome?.interrupts ?? []
            return (
                <EventShell event={event}>
                    {e.outcome?.type === 'interrupt' ? (
                        <Line>
                            Run paused with {interrupts.length} interrupt
                            {interrupts.length === 1 ? '' : 's'}
                            {interrupts[0]?.reason && (
                                <>
                                    {' '}
                                    (<Mono>{interrupts[0].reason}</Mono>)
                                </>
                            )}
                            — the client answers and starts a follow-up run.
                        </Line>
                    ) : (
                        <Line>
                            Run <Mono>{e.runId ?? '?'}</Mono> completed
                            normally.
                        </Line>
                    )}
                </EventShell>
            )
        }
        case 'RUN_ERROR': {
            const e = event as RunErrorEvent
            return (
                <EventShell event={event}>
                    <Line>
                        The run failed: {e.message ?? 'unknown error'}
                        {e.code && (
                            <>
                                {' '}
                                (<Mono>{e.code}</Mono>)
                            </>
                        )}
                    </Line>
                </EventShell>
            )
        }
        case 'STEP_STARTED':
        case 'STEP_FINISHED': {
            const e = event as StepStartedEvent | StepFinishedEvent
            return (
                <EventShell event={event}>
                    <Line>
                        Step <Mono>{e.stepName ?? '?'}</Mono>{' '}
                        {event.type === 'STEP_STARTED' ? 'started' : 'finished'}
                        .
                    </Line>
                </EventShell>
            )
        }

        case 'TEXT_MESSAGE_START': {
            const e = event as TextMessageStartEvent
            return (
                <EventShell event={event}>
                    <Line>
                        Opens assistant message <Mono>{e.messageId ?? '?'}</Mono>;
                        CONTENT deltas with this id append to it.
                    </Line>
                </EventShell>
            )
        }
        case 'TEXT_MESSAGE_CONTENT': {
            const e = event as TextMessageContentEvent
            return (
                <EventShell event={event}>
                    <Line>
                        Appends <Delta delta={e.delta} /> to message{' '}
                        <Mono>{e.messageId ?? '?'}</Mono>.
                    </Line>
                </EventShell>
            )
        }
        case 'TEXT_MESSAGE_END': {
            const e = event as TextMessageEndEvent
            return (
                <EventShell event={event}>
                    <Line>
                        Closes message <Mono>{e.messageId ?? '?'}</Mono> — the
                        streaming caret stops.
                    </Line>
                </EventShell>
            )
        }
        case 'TEXT_MESSAGE_CHUNK': {
            const e = event as TextMessageChunkEvent
            return (
                <EventShell event={event}>
                    <Line>
                        Self-contained chunk <Delta delta={e.delta} /> — START /
                        CONTENT collapsed into one event.
                    </Line>
                </EventShell>
            )
        }

        case 'REASONING_START':
        case 'REASONING_MESSAGE_START':
        case 'THINKING_START':
        case 'THINKING_TEXT_MESSAGE_START':
            return (
                <EventShell event={event}>
                    <Line>
                        Opens a reasoning block — rendered in the collapsible
                        thinking panel, separate from the final answer.
                        {event.type.startsWith('THINKING') &&
                            ' (Legacy THINKING_* alias.)'}
                    </Line>
                </EventShell>
            )
        case 'REASONING_MESSAGE_CONTENT':
        case 'THINKING_TEXT_MESSAGE_CONTENT':
            return (
                <EventShell event={event}>
                    <Line>
                        Appends{' '}
                        <Delta
                            delta={
                                (event as { delta?: string }).delta
                            }
                        />{' '}
                        to the reasoning block.
                    </Line>
                </EventShell>
            )
        case 'REASONING_MESSAGE_END':
        case 'REASONING_END':
        case 'THINKING_END':
        case 'THINKING_TEXT_MESSAGE_END':
            return (
                <EventShell event={event}>
                    <Line>
                        Closes the reasoning block; the thinking panel folds
                        shut.
                    </Line>
                </EventShell>
            )

        case 'TOOL_CALL_START': {
            const e = event as ToolCallStartEvent
            return (
                <EventShell event={event}>
                    <Line>
                        The agent calls <Mono>{e.toolCallName ?? 'tool'}</Mono>{' '}
                        (call id <Mono>{e.toolCallId ?? '?'}</Mono>). ARGS
                        deltas accumulate on this id.
                    </Line>
                </EventShell>
            )
        }
        case 'TOOL_CALL_ARGS': {
            const e = event as ToolCallArgsEvent
            return (
                <EventShell event={event}>
                    <Line>
                        Appends <Delta delta={e.delta} /> to the JSON arguments
                        of call <Mono>{e.toolCallId ?? '?'}</Mono>.
                    </Line>
                </EventShell>
            )
        }
        case 'TOOL_CALL_END': {
            const e = event as ToolCallEndEvent
            return (
                <EventShell event={event}>
                    <Line>
                        Arguments complete for call{' '}
                        <Mono>{e.toolCallId ?? '?'}</Mono>; the tool is now
                        executing.
                    </Line>
                </EventShell>
            )
        }
        case 'TOOL_CALL_RESULT': {
            const e = event as ToolCallResultEvent
            return (
                <EventShell event={event}>
                    <Line>
                        Call <Mono>{e.toolCallId ?? '?'}</Mono> returned:{' '}
                        {e.content ?? '(empty)'}
                    </Line>
                </EventShell>
            )
        }

        case 'ACTIVITY_SNAPSHOT': {
            const e = event as ActivitySnapshotEvent
            return (
                <EventShell event={event} annotation={e.activityType}>
                    <Line>
                        Replaces the <Mono>{e.activityType ?? '?'}</Mono>{' '}
                        activity wholesale — snapshots are idempotent, not
                        appended.
                    </Line>
                    {e.activityType === 'PLAN' && e.content?.tasks && (
                        <PlanPreview event={e} />
                    )}
                </EventShell>
            )
        }
        case 'ACTIVITY_DELTA': {
            const e = event as ActivityDeltaEvent
            return (
                <EventShell event={event} annotation={e.activityType}>
                    <Line>
                        JSON Patch ({e.patch?.length ?? 0} op
                        {(e.patch?.length ?? 0) === 1 ? '' : 's'}) against the
                        current <Mono>{e.activityType ?? '?'}</Mono> activity.
                    </Line>
                </EventShell>
            )
        }
        case 'STATE_SNAPSHOT': {
            const e = event as StateSnapshotEvent
            return (
                <EventShell event={event}>
                    <Line>
                        Replaces the shared conversation state (
                        {Object.keys(e.snapshot ?? {}).length} key
                        {Object.keys(e.snapshot ?? {}).length === 1 ? '' : 's'}
                        ); echoed back in the next RunAgentInput.
                    </Line>
                </EventShell>
            )
        }
        case 'STATE_DELTA': {
            const e = event as StateDeltaEvent
            return (
                <EventShell event={event}>
                    <Line>
                        JSON Patch ({e.delta?.length ?? 0} op
                        {(e.delta?.length ?? 0) === 1 ? '' : 's'}) against the
                        shared state.
                    </Line>
                </EventShell>
            )
        }
        case 'MESSAGES_SNAPSHOT': {
            const e = event as MessagesSnapshotEvent
            return (
                <EventShell event={event}>
                    <Line>
                        Canonical chat history ({e.messages?.length ?? 0}{' '}
                        message{(e.messages?.length ?? 0) === 1 ? '' : 's'}) —
                        rebuilds the timeline; this is how persisted
                        conversations are restored.
                    </Line>
                </EventShell>
            )
        }
        case 'RAW': {
            const e = event as RawEvent
            return (
                <EventShell event={event} annotation={e.source}>
                    <Line>
                        A provider-native event passed through unmodified.
                    </Line>
                </EventShell>
            )
        }

        case 'CUSTOM': {
            const e = event as CustomEvent
            return <CustomEventCard event={e} />
        }

        default:
            return (
                <EventShell event={event}>
                    <Line>
                        Unknown event type — kept visible so nothing on the
                        wire is silently dropped.
                    </Line>
                </EventShell>
            )
    }
}

/** Registered custom renderers win over the built-in ragbits.* bodies. */
function CustomEventCard({ event }: { event: CustomEvent }) {
    const Custom = useCustomRenderer(event.name)
    return (
        <EventShell event={event} annotation={event.name}>
            {Custom ? (
                <Custom
                    item={{
                        kind: 'custom',
                        key: 'preview',
                        name: event.name ?? '',
                        data: event.value,
                    }}
                />
            ) : (
                <CustomEventBody event={event} />
            )}
        </EventShell>
    )
}

function PlanPreview({ event }: { event: ActivitySnapshotEvent }) {
    const tasks = event.content?.tasks ?? []
    return (
        <ol className="agui-plan-list">
            {tasks.map((task, index) => (
                <li key={task.id ?? index} className="agui-plan-task">
                    <span className="agui-plan-glyph">
                        {task.status ?? 'pending'}
                    </span>
                    <span className="agui-plan-desc">{task.description}</span>
                </li>
            ))}
        </ol>
    )
}
