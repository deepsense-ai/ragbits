import { upsertTimelineItem, type CustomItem, type EventPlugin } from '@ragbits/agui'
import { BREAKDOWN_EVENT, asBreakdownEvent } from './api'

/**
 * Folds `breakdown.changed` events into one transcript card per breakdown per run: a turn that changes
 * it several times shows one card, naming every change. Shared by streaming and replay.
 */
export function breakdownEvents(): EventPlugin {
    return {
        name: BREAKDOWN_EVENT,
        reduce: (conversation, event) => {
            if (event.type !== 'CUSTOM') return conversation
            const change = asBreakdownEvent(event.value)
            if (!change) return conversation
            const key = `breakdown:${change.breakdown_id}:${conversation.runId ?? 'unstarted'}`
            const make = (earlier?: CustomItem): CustomItem => {
                const before = (earlier?.data as { changes?: string[] } | undefined)?.changes ?? []
                const changes = before.includes(change.change) ? before : [...before, change.change]
                return { kind: 'custom', key, name: BREAKDOWN_EVENT, data: { ...change, changes } }
            }
            return upsertTimelineItem<CustomItem>(conversation, key, () => make(), (earlier) => make(earlier))
        },
    }
}
