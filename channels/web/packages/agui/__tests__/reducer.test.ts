import { describe, expect, it } from 'vitest'
import {
    appendTimelineItem,
    coalesceEntries,
    emptyConversation,
    foldLog,
    messagesOfConversation,
    pendingConfirmations,
    sequenceKey,
} from '../src/reducer'
import type {
    ConfirmationItem,
    EventItem,
    EventPlugin,
    LogEntry,
    PlanItem,
    ReasoningItem,
    SubagentsItem,
    TextItem,
    ToolItem,
} from '../src/reducer'
import type { CustomEvent } from '../src/events'
import { scenarioByKey, SCENARIOS } from '../src/fixtures'

function scenario(key: string): LogEntry[] {
    const fixture = scenarioByKey(key)
    if (!fixture) throw new Error(`no scenario fixture: ${key}`)
    return fixture.log
}

describe('foldLog', () => {
    it('is deterministic: the same log always folds to the same conversation', () => {
        for (const fixture of SCENARIOS) {
            expect(foldLog(fixture.log)).toEqual(foldLog(fixture.log))
        }
    })

    it('folds the text scenario into user + streamed text + usage + followups', () => {
        const conv = foldLog(scenario('text'))
        const kinds = conv.items.map((item) => item.kind)
        expect(kinds).toEqual(['user', 'text'])

        const text = conv.items[1] as TextItem
        expect(text.text).toContain('streamed token-by-token')
        expect(text.streaming).toBe(false)

        expect(conv.status).toBe('idle')
        expect(conv.threadId).toBe('thread-demo')
        expect(conv.usage?.['gpt-4o']?.total_tokens).toBe(376)
        expect(conv.followups).toHaveLength(3)
        expect(conv.state).toEqual({ last_scenario: 'text' })
    })

    it('marks text as streaming between START and END', () => {
        const log = scenario('text')
        const midStream = log.slice(0, 6) // user, run, state, START, 2 deltas
        const conv = foldLog(midStream)
        const text = conv.items[1] as TextItem
        expect(text.streaming).toBe(true)
        expect(text.text.length).toBeGreaterThan(0)
        expect(conv.status).toBe('running')
    })

    it('builds a text item from standalone TEXT_MESSAGE_CHUNK events', () => {
        const conv = foldLog([
            { type: 'TEXT_MESSAGE_CHUNK', messageId: 'm1', delta: 'Hel' },
            { type: 'TEXT_MESSAGE_CHUNK', messageId: 'm1', delta: 'lo' },
        ])
        expect((conv.items[0] as TextItem).text).toBe('Hello')
    })

    it('accumulates reasoning deltas and closes the block on END', () => {
        const conv = foldLog(scenario('thinking'))
        const reasoning = conv.items.find(
            (item): item is ReasoningItem => item.kind === 'reasoning'
        )
        expect(reasoning).toBeDefined()
        expect(reasoning!.text).toContain('Let me think about this carefully.')
        expect(reasoning!.streaming).toBe(false)
    })

    it('treats legacy THINKING_* events as reasoning', () => {
        const conv = foldLog([
            { type: 'RUN_STARTED', threadId: 't', runId: 'r' },
            { type: 'THINKING_START' },
            { type: 'THINKING_TEXT_MESSAGE_CONTENT', delta: 'hmm ' },
            { type: 'THINKING_TEXT_MESSAGE_CONTENT', delta: 'indeed' },
            { type: 'THINKING_END' },
        ])
        const reasoning = conv.items[0] as ReasoningItem
        expect(reasoning.kind).toBe('reasoning')
        expect(reasoning.text).toBe('hmm indeed')
        expect(reasoning.streaming).toBe(false)
    })

    it('runs the tool-call lifecycle through its phases', () => {
        const start: LogEntry[] = [
            {
                type: 'TOOL_CALL_START',
                toolCallId: 'tc1',
                toolCallName: 'search_docs',
            },
            { type: 'TOOL_CALL_ARGS', toolCallId: 'tc1', delta: '{"q":' },
            { type: 'TOOL_CALL_ARGS', toolCallId: 'tc1', delta: '1}' },
        ]
        let tool = foldLog(start).items[0] as ToolItem
        expect(tool.phase).toBe('streaming-args')
        expect(tool.args).toBe('{"q":1}')

        tool = foldLog([...start, { type: 'TOOL_CALL_END', toolCallId: 'tc1' }])
            .items[0] as ToolItem
        expect(tool.phase).toBe('executing')

        tool = foldLog([
            ...start,
            { type: 'TOOL_CALL_END', toolCallId: 'tc1' },
            { type: 'TOOL_CALL_RESULT', toolCallId: 'tc1', content: 'found 3' },
        ]).items[0] as ToolItem
        expect(tool.phase).toBe('complete')
        expect(tool.result).toBe('found 3')
        expect(tool.name).toBe('search_docs')
    })

    it('replaces the plan on each ACTIVITY_SNAPSHOT instead of appending', () => {
        const conv = foldLog(scenario('planning'))
        const plans = conv.items.filter(
            (item): item is PlanItem => item.kind === 'plan'
        )
        expect(plans).toHaveLength(1)
        expect(plans[0].tasks.map((task) => task.status)).toEqual([
            'completed',
            'completed',
            'completed',
        ])
        // and the five tool calls all completed around it
        const tools = conv.items.filter((item) => item.kind === 'tool')
        expect(tools).toHaveLength(5)
    })

    it('folds a SUBAGENTS activity into one live card, patched in place by deltas', () => {
        const log: LogEntry[] = [
            { type: 'RUN_STARTED', threadId: 't', runId: 'r' },
            {
                type: 'ACTIVITY_SNAPSHOT',
                messageId: 'sub-1',
                activityType: 'SUBAGENTS',
                content: {
                    subagents: [
                        { id: 'planner', label: 'Planning', status: 'in_progress' },
                    ],
                },
            },
            {
                type: 'ACTIVITY_SNAPSHOT',
                messageId: 'sub-1',
                activityType: 'SUBAGENTS',
                content: {
                    subagents: [
                        { id: 'planner', label: 'Planning', status: 'completed' },
                        {
                            id: 'expert',
                            label: 'Expert reviews',
                            status: 'in_progress',
                            summary: 'searching…',
                        },
                    ],
                },
            },
            {
                type: 'ACTIVITY_DELTA',
                messageId: 'sub-1',
                activityType: 'SUBAGENTS',
                patch: [
                    { op: 'replace', path: '/subagents/1/status', value: 'completed' },
                    { op: 'replace', path: '/subagents/1/summary', value: '3 sources' },
                    {
                        op: 'replace',
                        path: '/subagents/1/detail',
                        value: {
                            praise: ['battery'],
                            complaints: ['price'],
                            sources: ['https://rtings.com'],
                        },
                    },
                ],
            },
            { type: 'RUN_FINISHED', threadId: 't', runId: 'r' },
        ]
        const conv = foldLog(log)
        const cards = conv.items.filter(
            (item): item is SubagentsItem => item.kind === 'subagents'
        )
        // The second snapshot replaces the first in place — one card, not two.
        expect(cards).toHaveLength(1)
        const rows = cards[0].rows
        expect(rows).toHaveLength(2)
        expect(rows[0].status).toBe('completed')
        // The delta patched only the expert row, leaving the planner untouched.
        expect(rows[1].status).toBe('completed')
        expect(rows[1].summary).toBe('3 sources')
        expect(rows[1].detail?.sources).toEqual(['https://rtings.com'])
    })

    it('walks the confirmation round-trip: pending -> awaiting -> confirmed -> executed', () => {
        const log = scenario('confirmation')
        const firstRunEnd = log.findIndex((e) => e.type === 'RUN_FINISHED') + 1

        const awaiting = foldLog(log.slice(0, firstRunEnd))
        expect(awaiting.status).toBe('awaiting-confirmation')
        expect(pendingConfirmations(awaiting)).toHaveLength(1)
        expect(pendingConfirmations(awaiting)[0].toolName).toBe('delete_file')

        const done = foldLog(log)
        const confirmation = done.items.find(
            (item): item is ConfirmationItem => item.kind === 'confirmation'
        )
        expect(confirmation!.decision).toBe('confirmed')
        expect(done.status).toBe('idle')
        const tool = done.items.find(
            (item): item is ToolItem => item.kind === 'tool'
        )
        expect(tool!.result).toBe('Tool executed after confirmation.')
    })

    it('maps a RUN_FINISHED interrupt outcome to a pending confirmation', () => {
        const conv = foldLog([
            { type: 'RUN_STARTED', threadId: 't', runId: 'r' },
            {
                type: 'RUN_FINISHED',
                outcome: {
                    type: 'interrupt',
                    interrupts: [
                        {
                            id: 'int-1',
                            reason: 'tool_confirmation',
                            metadata: {
                                tool_name: 'delete_file',
                                tool_description: 'Deletes a file.',
                                arguments: { path: 'x.csv' },
                            },
                        },
                    ],
                },
            },
        ])
        expect(conv.status).toBe('awaiting-confirmation')
        const confirmation = conv.items[0] as ConfirmationItem
        expect(confirmation.confirmationId).toBe('int-1')
        expect(confirmation.args).toEqual({ path: 'x.csv' })
    })

    describe('several confirmations across runs', () => {
        const interrupt = (id: string) => ({
            id,
            reason: 'tool_confirmation',
            metadata: { tool_name: 'create_event', tool_description: id, arguments: {} },
        })
        const finished = (...ids: string[]): LogEntry => ({
            type: 'RUN_FINISHED',
            outcome: { type: 'interrupt', interrupts: ids.map(interrupt) },
        })
        const decisions = (...pairs: [string, boolean][]): LogEntry => ({
            type: 'CUSTOM',
            name: 'ragbits.resume_decisions',
            value: { decisions: pairs.map(([interrupt_id, approved]) => ({ interrupt_id, approved })) },
        })
        const cards = (log: LogEntry[]) =>
            foldLog(log)
                .items.filter((item): item is ConfirmationItem => item.kind === 'confirmation')
                .map((item) => [item.confirmationId, item.decision])

        it('updates a card a later run raises again instead of duplicating it', () => {
            const log = [
                finished('c1', 'c2', 'c3'),
                { type: 'CONFIRMATION_RESPONSE', confirmationId: 'c1', confirmed: true } as LogEntry,
                finished('c2', 'c3'),
            ]
            expect(cards(log)).toEqual([
                ['c1', 'confirmed'],
                ['c2', 'pending'],
                ['c3', 'pending'],
            ])
        })

        it('asks again with a new card when an answered id is raised again', () => {
            // Ids are deterministic over the call: a declined call the user later asks for again
            // comes back under the same id, and the server is waiting for an answer to it.
            const log = [
                finished('c1'),
                { type: 'CONFIRMATION_RESPONSE', confirmationId: 'c1', confirmed: false } as LogEntry,
                finished('c1'),
            ]
            expect(cards(log)).toEqual([
                ['c1', 'declined'],
                ['c1', 'pending'],
            ])
            expect(foldLog(log).status).toBe('awaiting-confirmation')

            const answered = foldLog([
                ...log,
                { type: 'CONFIRMATION_RESPONSE', confirmationId: 'c1', confirmed: true } as LogEntry,
            ])
            const decided = answered.items.filter((item): item is ConfirmationItem => item.kind === 'confirmation')
            expect(decided.map((item) => item.decision)).toEqual(['declined', 'confirmed'])
            expect(new Set(decided.map((item) => item.key)).size).toBe(2)
        })

        it('gives every confirmation without an id its own card', () => {
            const anonymous = (tool: string) => ({
                reason: 'tool_confirmation',
                metadata: { tool_name: tool, arguments: {} },
            })
            const conv = foldLog([
                {
                    type: 'RUN_FINISHED',
                    outcome: { type: 'interrupt', interrupts: [anonymous('first'), anonymous('second')] },
                } as LogEntry,
            ])
            const shown = conv.items.filter((item): item is ConfirmationItem => item.kind === 'confirmation')
            expect(shown.map((item) => item.toolName)).toEqual(['first', 'second'])
        })

        it('skips a malformed decisions record instead of failing the fold', () => {
            const malformed = (value: unknown): LogEntry => ({
                type: 'CUSTOM',
                name: 'ragbits.resume_decisions',
                value,
            })
            const log = [
                finished('c1'),
                malformed({ decisions: {} }),
                malformed({ decisions: [{ interrupt_id: 'c1', approved: 'yes' }, null] }),
            ]
            expect(cards(log)).toEqual([['c1', 'pending']])
        })

        it('replays stored resume decisions so answered cards stay answered after a reload', () => {
            const log = [
                finished('c1', 'c2', 'c3'),
                decisions(['c1', true]),
                finished('c2', 'c3'),
                decisions(['c2', false]),
                finished('c3'),
            ]
            expect(cards(log)).toEqual([
                ['c1', 'confirmed'],
                ['c2', 'declined'],
                ['c3', 'pending'],
            ])
            expect(foldLog(log).status).toBe('awaiting-confirmation')
        })

        it('leaves awaiting-confirmation once stored decisions answer every card', () => {
            const conv = foldLog([finished('c1', 'c2'), decisions(['c1', true], ['c2', true])])
            expect(pendingConfirmations(conv)).toEqual([])
            expect(conv.status).not.toBe('awaiting-confirmation')
        })
    })

    it('maps a RUN_FINISHED escalation interrupt to an escalation item', () => {
        const conv = foldLog([
            {
                type: 'RUN_FINISHED',
                outcome: {
                    type: 'interrupt',
                    interrupts: [
                        {
                            id: 'i1',
                            reason: 'escalation',
                            metadata: {
                                reason: 'policy',
                                target: { queue: 'tier2' },
                                summary: 'needs human',
                            },
                        },
                    ],
                },
            },
        ])
        expect(conv.items[0]).toMatchObject({
            kind: 'escalation',
            queue: 'tier2',
            summary: 'needs human',
        })
    })

    it('extracts structured escalation fields from the escalation scenario', () => {
        const conv = foldLog(scenario('escalation'))
        const escalation = conv.items.find((i) => i.kind === 'escalation')
        expect(escalation).toMatchObject({
            reason: 'low_confidence',
            queue: 'tier2-support',
            skill: 'billing',
            priority: 'high',
        })
    })

    it('applies STATE_SNAPSHOT and STATE_DELTA (RFC 6902)', () => {
        const conv = foldLog([
            { type: 'STATE_SNAPSHOT', snapshot: { a: 1, nested: { b: 2 } } },
            {
                type: 'STATE_DELTA',
                delta: [
                    { op: 'replace', path: '/nested/b', value: 3 },
                    { op: 'add', path: '/c', value: [1] },
                    { op: 'remove', path: '/a' },
                ],
            },
        ])
        expect(conv.state).toEqual({ nested: { b: 3 }, c: [1] })
    })

    it('rebuilds the timeline from MESSAGES_SNAPSHOT', () => {
        const conv = foldLog(scenario('restore'))
        expect(conv.items.map((item) => item.kind)).toEqual([
            'user',
            'text',
            'user',
            'text',
        ])
        expect(messagesOfConversation(conv)).toHaveLength(4)
    })

    it('keeps unknown event types visible as fallback items', () => {
        const conv = foldLog([
            { type: 'SOME_FUTURE_EVENT', payload: 42 } as never,
        ])
        const item = conv.items[0] as EventItem
        expect(item.kind).toBe('event')
        expect(item.event.type).toBe('SOME_FUTURE_EVENT')
    })

    it('keeps unknown CUSTOM names visible as fallback items', () => {
        const conv = foldLog([
            { type: 'CUSTOM', name: 'someone.else', value: { a: 1 } },
        ])
        expect(conv.items[0].kind).toBe('event')
    })

    it('lets an EventPlugin fold a new CUSTOM name into a custom item', () => {
        const chartPlugin: EventPlugin = {
            name: 'myapp.chart',
            reduce: (conv, event) =>
                appendTimelineItem(conv, {
                    kind: 'custom',
                    key: sequenceKey(conv, 'chart'),
                    name: 'myapp.chart',
                    data: (event as CustomEvent).value,
                }),
        }
        const conv = foldLog(
            [
                { type: 'CUSTOM', name: 'myapp.chart', value: { points: 3 } },
                { type: 'CUSTOM', name: 'someone.else', value: {} },
            ],
            undefined,
            [chartPlugin]
        )
        expect(conv.items[0]).toMatchObject({
            kind: 'custom',
            name: 'myapp.chart',
            data: { points: 3 },
        })
        // unmatched names still fall back to visible event items
        expect(conv.items[1].kind).toBe('event')
    })

    it('lets an EventPlugin override a built-in fold via matches()', () => {
        const dropSteps: EventPlugin = {
            matches: (event) => event.type === 'STEP_STARTED',
            reduce: (conv) => conv,
        }
        const conv = foldLog(
            [{ type: 'STEP_STARTED', stepName: 'retrieve' }],
            undefined,
            [dropSteps]
        )
        expect(conv.items).toHaveLength(0)
    })

    it('surfaces RUN_ERROR and finalizes streaming items', () => {
        const conv = foldLog(scenario('error'))
        expect(conv.status).toBe('error')
        expect(conv.error).toContain('timed out')
        const text = conv.items.find(
            (item): item is TextItem => item.kind === 'text'
        )
        expect(text!.streaming).toBe(false)
        expect(conv.items.at(-1)!.kind).toBe('error')
    })

    it('derives RunAgentInput messages from user and assistant items only', () => {
        const conv = foldLog(scenario('planning'))
        const messages = messagesOfConversation(conv)
        expect(messages.map((m) => m.role)).toEqual(['user', 'assistant'])
        expect(messages[0].content).toBe('Make a plan')
    })

    it('carries attachment data only on the trailing user message', () => {
        const attachment = {
            name: 'spec.pdf',
            mimeType: 'application/pdf',
            kind: 'document' as const,
            data: 'QkFTRTY0',
        }
        const conv = foldLog([
            { type: 'USER_MESSAGE', id: 'u1', content: 'first', attachments: [attachment] },
            { type: 'USER_MESSAGE', id: 'u2', content: 'second', attachments: [attachment] },
        ])
        const messages = messagesOfConversation(conv)
        // Earlier upload is dropped to plain text — the backend only reads the trailing message's
        // attachments (ADR 0005), so resending its base64 every turn is pure waste.
        expect(messages[0].content).toBe('first')
        expect(Array.isArray(messages[1].content)).toBe(true)
        const parts = messages[1].content as { type: string }[]
        expect(parts.some((p) => p.type === 'document')).toBe(true)
    })

    it('folds a ragbits.annotations event into an annotations item', () => {
        const conv = foldLog([
            {
                type: 'CUSTOM',
                name: 'ragbits.annotations',
                value: { annotations: { topic: ['compensation'], language: ['en'] } },
            },
        ])
        expect(conv.items[0]).toMatchObject({
            kind: 'annotations',
            annotations: { topic: ['compensation'], language: ['en'] },
        })
    })

    it('falls back to a visible event item when ragbits.annotations is empty', () => {
        // No dimensions to show — nothing to render as a card, so it stays a generic custom item.
        const conv = foldLog([
            { type: 'CUSTOM', name: 'ragbits.annotations', value: { annotations: {} } },
        ])
        expect(conv.items[0].kind).toBe('event')
    })
})

describe('coalesceEntries', () => {
    it('merges adjacent deltas for the same message', () => {
        const out = coalesceEntries([
            { type: 'TEXT_MESSAGE_CONTENT', messageId: 'm1', delta: 'a' },
            { type: 'TEXT_MESSAGE_CONTENT', messageId: 'm1', delta: 'b' },
            { type: 'TEXT_MESSAGE_CONTENT', messageId: 'm1', delta: 'c' },
        ])
        expect(out).toEqual([
            { type: 'TEXT_MESSAGE_CONTENT', messageId: 'm1', delta: 'abc' },
        ])
    })

    it('does not merge across different targets or event types', () => {
        const entries: LogEntry[] = [
            { type: 'TEXT_MESSAGE_CONTENT', messageId: 'm1', delta: 'a' },
            { type: 'TEXT_MESSAGE_CONTENT', messageId: 'm2', delta: 'b' },
            { type: 'TOOL_CALL_ARGS', toolCallId: 't1', delta: '{' },
            { type: 'TOOL_CALL_ARGS', toolCallId: 't1', delta: '}' },
            { type: 'TEXT_MESSAGE_END', messageId: 'm2' },
        ]
        const out = coalesceEntries(entries)
        expect(out).toHaveLength(4)
        expect(out[2]).toEqual({
            type: 'TOOL_CALL_ARGS',
            toolCallId: 't1',
            delta: '{}',
        })
    })

    it('folds to the same conversation as the raw entries', () => {
        for (const fixture of SCENARIOS) {
            expect(foldLog(coalesceEntries(fixture.log))).toEqual(
                foldLog(fixture.log)
            )
        }
    })
})

describe('emptyConversation', () => {
    it('starts idle and empty', () => {
        expect(emptyConversation().items).toEqual([])
        expect(emptyConversation().status).toBe('idle')
    })
})
