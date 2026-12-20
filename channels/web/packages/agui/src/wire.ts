import type { AguiEvent } from './events'

/** These entries record actions on this client. They never come from the server. */
export const LOCAL_ENTRY_TYPES = new Set(['USER_MESSAGE', 'CONFIRMATION_RESPONSE', 'RUN_CANCELLED'])

/** Shared checks before live delivery or replay. Unknown event names belong to plugins. */
export function isWireEvent(event: AguiEvent): boolean {
    if (!event || typeof event.type !== 'string' || !event.type.trim() || LOCAL_ENTRY_TYPES.has(event.type)) {
        return false
    }
    if (event.type !== 'MESSAGES_SNAPSHOT') return true
    return Array.isArray(event.messages) && event.messages.every(message =>
        message && typeof message.role === 'string' &&
        (message.toolCalls == null || (Array.isArray(message.toolCalls) &&
            message.toolCalls.every(call => call && typeof call === 'object' && !Array.isArray(call))))
    )
}
