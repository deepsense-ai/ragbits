/**
 * Core EventPlugins.
 *
 * `planToolPlugin` — agents that keep their plan in a tool (the common
 * "update_plan / todo scratchpad" pattern) emit it as plain TOOL_CALL_*
 * events, so without folding the UI would show a raw tool card with JSON args
 * instead of the plan. It folds those tool calls into the same `plan`
 * timeline item an `ACTIVITY_SNAPSHOT activityType="PLAN"` produces: one
 * card per run, updated in place on every call within that run.
 *
 * Part of every ChatStore's base fold (after any application plugins, which
 * may shadow it) — plan-in-a-tool is base behaviour, not an opt-in.
 */
import type { AguiEvent, PlanTask } from './events'
import type { Conversation, EventPlugin, PlanItem } from './reducer'
import {
    appendTimelineItem,
    patchTimelineItem,
    reduceEntry,
} from './reducer'

const PLAN_TOOL_EVENTS = new Set([
    'TOOL_CALL_START',
    'TOOL_CALL_ARGS',
    'TOOL_CALL_END',
    'TOOL_CALL_RESULT',
])

/** Normalize the many spellings of task status agents use to the UI's four. */
function normalizeStatus(status: unknown): string {
    switch (String(status ?? 'pending').toLowerCase().replace(/-/g, '_')) {
        case 'done':
        case 'complete':
        case 'completed':
            return 'completed'
        case 'in_progress':
        case 'active':
        case 'running':
            return 'in_progress'
        case 'failed':
        case 'error':
            return 'failed'
        default:
            return 'pending'
    }
}

/** Parse `{steps: [...]}` / `{tasks: [...]}` tool args into PlanTasks. */
function tasksOfArgs(source: string): PlanTask[] | null {
    let parsed: unknown
    try {
        parsed = JSON.parse(source)
    } catch {
        return null // args still streaming (or not JSON) — keep the last plan
    }
    if (typeof parsed !== 'object' || parsed === null) return null
    const record = parsed as Record<string, unknown>
    const list = record.steps ?? record.tasks
    if (!Array.isArray(list)) return null
    return list.map((task, index) => {
        const entry = (
            typeof task === 'object' && task !== null ? task : {}
        ) as Record<string, unknown>
        return {
            id: typeof entry.id === 'string' ? entry.id : `task-${index}`,
            description: String(
                entry.description ?? entry.title ?? entry.step ?? task ?? ''
            ),
            status: normalizeStatus(entry.status),
            order: index,
        }
    })
}

/** The plan item this plugin owns for a toolCallId, if any. */
function planItemFor(
    conv: Conversation,
    key: string,
    toolCallId: string | undefined
): PlanItem | undefined {
    const index = conv.byKey[key]
    if (index === undefined || toolCallId === undefined) return undefined
    const item = conv.items[index]
    return item.kind === 'plan' && item.activityId === toolCallId
        ? item
        : undefined
}

export interface PlanToolPluginOptions {
    /** Tool names whose calls carry the plan (default: `update_plan`). */
    toolNames?: string[]
}

/**
 * Fold `update_plan`-style tool calls into a single live `plan` item instead
 * of raw tool cards. Non-matching tool events fall through to the core fold.
 */
export function planToolPlugin(
    options: PlanToolPluginOptions = {}
): EventPlugin {
    const names = new Set(options.toolNames ?? ['update_plan'])
    // One plan card per tool name and run: repeated calls within a run revise
    // the same card in place; the next run gets a fresh card in the flow.
    const keyOf = (conv: Conversation, name: string) =>
        `plan:tool:${name}:${conv.runId ?? 'unstarted'}`

    return {
        matches: (event) => PLAN_TOOL_EVENTS.has(event.type),
        reduce: (conv, event) => {
            switch (event.type) {
                case 'TOOL_CALL_START': {
                    const name = event.toolCallName ?? ''
                    if (!names.has(name) || event.toolCallId === undefined) {
                        break
                    }
                    const key = keyOf(conv, name)
                    const index = conv.byKey[key]
                    if (index === undefined) {
                        return appendTimelineItem(conv, {
                            kind: 'plan',
                            key,
                            activityId: event.toolCallId,
                            tasks: [],
                            source: '',
                        })
                    }
                    // A new call revises the existing plan card in place.
                    return patchTimelineItem<PlanItem>(conv, key, (item) => ({
                        ...item,
                        activityId: event.toolCallId!,
                        source: '',
                    }))
                }

                case 'TOOL_CALL_ARGS':
                case 'TOOL_CALL_END':
                case 'TOOL_CALL_RESULT': {
                    for (const name of names) {
                        const key = keyOf(conv, name)
                        const item = planItemFor(conv, key, event.toolCallId)
                        if (item === undefined) continue
                        const source =
                            (item.source ?? '') +
                            (event.type === 'TOOL_CALL_ARGS'
                                ? (event.delta ?? '')
                                : '')
                        const tasks = tasksOfArgs(source)
                        return patchTimelineItem<PlanItem>(
                            conv,
                            key,
                            (plan) => ({
                                ...plan,
                                source,
                                tasks: tasks ?? plan.tasks,
                            })
                        )
                    }
                    break
                }
            }
            // Not a plan tool call — the core fold handles it as usual.
            return reduceEntry(conv, event as AguiEvent)
        },
    }
}
