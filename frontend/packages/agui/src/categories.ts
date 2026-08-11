/**
 * Event categories — the color/grouping system shared by the chat spine and the
 * event browser. A category encodes which family of the protocol an event
 * belongs to, so the same hue means the same thing everywhere in the UI.
 */
import type { AguiEvent } from './events'

export type EventCategory =
    | 'lifecycle'
    | 'text'
    | 'reasoning'
    | 'tool'
    | 'state'
    | 'custom'

export const EVENT_CATEGORIES: EventCategory[] = [
    'lifecycle',
    'text',
    'reasoning',
    'tool',
    'state',
    'custom',
]

const CATEGORY_BY_TYPE: Record<string, EventCategory> = {
    RUN_STARTED: 'lifecycle',
    RUN_FINISHED: 'lifecycle',
    RUN_ERROR: 'lifecycle',
    STEP_STARTED: 'lifecycle',
    STEP_FINISHED: 'lifecycle',
    TEXT_MESSAGE_START: 'text',
    TEXT_MESSAGE_CONTENT: 'text',
    TEXT_MESSAGE_END: 'text',
    TEXT_MESSAGE_CHUNK: 'text',
    REASONING_START: 'reasoning',
    REASONING_END: 'reasoning',
    REASONING_MESSAGE_START: 'reasoning',
    REASONING_MESSAGE_CONTENT: 'reasoning',
    REASONING_MESSAGE_END: 'reasoning',
    THINKING_START: 'reasoning',
    THINKING_END: 'reasoning',
    THINKING_TEXT_MESSAGE_START: 'reasoning',
    THINKING_TEXT_MESSAGE_CONTENT: 'reasoning',
    THINKING_TEXT_MESSAGE_END: 'reasoning',
    TOOL_CALL_START: 'tool',
    TOOL_CALL_ARGS: 'tool',
    TOOL_CALL_END: 'tool',
    TOOL_CALL_RESULT: 'tool',
    ACTIVITY_SNAPSHOT: 'state',
    ACTIVITY_DELTA: 'state',
    STATE_SNAPSHOT: 'state',
    STATE_DELTA: 'state',
    MESSAGES_SNAPSHOT: 'state',
    RAW: 'state',
    CUSTOM: 'custom',
}

/** Category of a wire event type; unknown types count as lifecycle noise. */
export function categoryOfType(type: string): EventCategory {
    return CATEGORY_BY_TYPE[type] ?? 'lifecycle'
}

export function categoryOfEvent(event: AguiEvent): EventCategory {
    return categoryOfType(event.type)
}

export const CATEGORY_LABELS: Record<EventCategory, string> = {
    lifecycle: 'Lifecycle',
    text: 'Text',
    reasoning: 'Reasoning',
    tool: 'Tools',
    state: 'Activity & state',
    custom: 'Custom (ragbits.*)',
}
