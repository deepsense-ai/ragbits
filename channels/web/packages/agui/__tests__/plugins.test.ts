import { describe, expect, it } from 'vitest'
import type { LogEntry, PlanItem, ToolItem } from '../src/reducer'
import { foldLog } from '../src/reducer'
import { planToolPlugin } from '../src/plugins'

const PLAN_ARGS = JSON.stringify({
    steps: [
        { description: 'Clarify travel dates', status: 'done' },
        { description: 'Search flight options', status: 'in_progress' },
        { description: 'Compare prices', status: 'pending' },
    ],
})

function planCall(id: string, args: string, name = 'update_plan'): LogEntry[] {
    return [
        { type: 'TOOL_CALL_START', toolCallId: id, toolCallName: name },
        // args stream in two chunks, like the wire does
        { type: 'TOOL_CALL_ARGS', toolCallId: id, delta: args.slice(0, 15) },
        { type: 'TOOL_CALL_ARGS', toolCallId: id, delta: args.slice(15) },
        { type: 'TOOL_CALL_END', toolCallId: id },
        { type: 'TOOL_CALL_RESULT', toolCallId: id, content: 'Plan updated.' },
    ]
}

describe('planToolPlugin', () => {
    const plugins = [planToolPlugin()]

    it('folds an update_plan tool call into a plan item, not a tool card', () => {
        const conv = foldLog(planCall('tc1', PLAN_ARGS), undefined, plugins)

        expect(conv.items).toHaveLength(1)
        const plan = conv.items[0] as PlanItem
        expect(plan.kind).toBe('plan')
        expect(plan.tasks.map((t) => t.description)).toEqual([
            'Clarify travel dates',
            'Search flight options',
            'Compare prices',
        ])
        // statuses normalized to the UI vocabulary ("done" -> "completed")
        expect(plan.tasks.map((t) => t.status)).toEqual([
            'completed',
            'in_progress',
            'pending',
        ])
    })

    it('revises the same plan card on repeated calls', () => {
        const secondArgs = JSON.stringify({
            steps: [
                { description: 'Clarify travel dates', status: 'done' },
                { description: 'Search flight options', status: 'done' },
                { description: 'Compare prices', status: 'in_progress' },
            ],
        })
        const conv = foldLog(
            [...planCall('tc1', PLAN_ARGS), ...planCall('tc2', secondArgs)],
            undefined,
            plugins
        )

        const plans = conv.items.filter((item) => item.kind === 'plan')
        expect(plans).toHaveLength(1)
        expect((plans[0] as PlanItem).tasks.map((t) => t.status)).toEqual([
            'completed',
            'completed',
            'in_progress',
        ])
    })

    it('gives each run its own plan card', () => {
        const conv = foldLog(
            [
                { type: 'RUN_STARTED', threadId: 't', runId: 'run-1' },
                ...planCall('tc1', PLAN_ARGS),
                { type: 'RUN_FINISHED', threadId: 't', runId: 'run-1' },
                { type: 'RUN_STARTED', threadId: 't', runId: 'run-2' },
                ...planCall('tc2', PLAN_ARGS),
            ],
            undefined,
            plugins
        )
        expect(conv.items.filter((item) => item.kind === 'plan')).toHaveLength(
            2
        )
    })

    it('keeps the plan parsed so far while args are still streaming', () => {
        const conv = foldLog(
            [
                {
                    type: 'TOOL_CALL_START',
                    toolCallId: 'tc1',
                    toolCallName: 'update_plan',
                },
                {
                    type: 'TOOL_CALL_ARGS',
                    toolCallId: 'tc1',
                    delta: PLAN_ARGS.slice(0, 20), // truncated JSON
                },
            ],
            undefined,
            plugins
        )
        const plan = conv.items[0] as PlanItem
        expect(plan.kind).toBe('plan')
        expect(plan.tasks).toEqual([])
    })

    it('leaves other tool calls to the core fold', () => {
        const conv = foldLog(
            [
                {
                    type: 'TOOL_CALL_START',
                    toolCallId: 'tc9',
                    toolCallName: 'web_search',
                },
                {
                    type: 'TOOL_CALL_ARGS',
                    toolCallId: 'tc9',
                    delta: '{"query": "flights"}',
                },
                { type: 'TOOL_CALL_END', toolCallId: 'tc9' },
                {
                    type: 'TOOL_CALL_RESULT',
                    toolCallId: 'tc9',
                    content: '3 results',
                },
            ],
            undefined,
            plugins
        )

        expect(conv.items).toHaveLength(1)
        const tool = conv.items[0] as ToolItem
        expect(tool.kind).toBe('tool')
        expect(tool.name).toBe('web_search')
        expect(tool.result).toBe('3 results')
        expect(tool.phase).toBe('complete')
    })

    it('accepts a {tasks: [...]} payload too', () => {
        const args = JSON.stringify({
            tasks: [{ description: 'Only step', status: 'active' }],
        })
        const conv = foldLog(planCall('tc1', args), undefined, plugins)
        const plan = conv.items[0] as PlanItem
        expect(plan.tasks).toHaveLength(1)
        expect(plan.tasks[0].status).toBe('in_progress')
    })
})
