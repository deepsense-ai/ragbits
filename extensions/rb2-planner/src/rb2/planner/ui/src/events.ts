import { upsertTimelineItem, type CustomItem, type EventPlugin } from '@ragbits/agui'
import { PLAN_EVENT, asPlanEvent } from './api'

/**
 * Folds `planner.plan` events into one transcript card per plan per run: a turn that changes the
 * plan several times shows one card, naming every change. Shared by streaming and replay.
 */
export function plannerEvents(): EventPlugin {
    return {
        name: PLAN_EVENT,
        reduce: (conversation, event) => {
            if (event.type !== 'CUSTOM') return conversation
            const change = asPlanEvent(event.value)
            if (!change) return conversation
            const key = `planner:${change.plan_id}:${conversation.runId ?? 'unstarted'}`
            const make = (earlier?: CustomItem): CustomItem => {
                const before = (earlier?.data as { changes?: string[] } | undefined)?.changes ?? []
                const changes = before.includes(change.change) ? before : [...before, change.change]
                return { kind: 'custom', key, name: PLAN_EVENT, data: { ...change, changes } }
            }
            return upsertTimelineItem<CustomItem>(conversation, key, () => make(), (earlier) => make(earlier))
        },
    }
}
