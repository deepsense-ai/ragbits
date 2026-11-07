/**
 * The fold of `ragbits.subagent` (ADR 0244): each sub-agent run is one `subagent` item whose inner
 * events fold, with this same reducer, into a conversation of its own — recursively for a run that
 * calls a sub-agent. A run the turn's end finds still running is cancelled with everything inside
 * it; an envelope the fold cannot place stays visible as an event.
 */
import { describe, expect, it } from 'vitest'
import {
    coalesceEntries,
    findSubagent,
    foldLog,
    subagentsOfLatestTurn,
} from '../src/reducer'
import type {
    EventItem,
    LogEntry,
    SubagentItem,
    TextItem,
    TimelineItem,
    ToolItem,
} from '../src/reducer'
import type { AguiEvent } from '../src/events'
import { scenarioByKey } from '../src/fixtures'
import { ChatStore } from '../src/store'

const THREAD = 'thread-1'

function envelope(runId: string, event: AguiEvent | Record<string, unknown>, start?: object): LogEntry {
    return {
        type: 'CUSTOM',
        name: 'ragbits.subagent',
        value: { runId, name: 'researcher', event, ...start },
    } as LogEntry
}

const START_META = {
    label: 'Researcher',
    framework: 'pydantic_ai',
    parentToolCallId: 'call-1',
    input: { task: 'Find the best month' },
}

function started(runId: string, start: object = START_META): LogEntry {
    return envelope(runId, { type: 'RUN_STARTED', threadId: THREAD, runId }, start)
}

function says(runId: string, messageId: string, ...deltas: string[]): LogEntry[] {
    return [
        envelope(runId, { type: 'TEXT_MESSAGE_START', messageId, role: 'assistant' }),
        ...deltas.map((delta) => envelope(runId, { type: 'TEXT_MESSAGE_CONTENT', messageId, delta })),
        envelope(runId, { type: 'TEXT_MESSAGE_END', messageId }),
    ]
}

function finished(runId: string, result: unknown): LogEntry {
    return envelope(runId, { type: 'RUN_FINISHED', threadId: THREAD, runId, result })
}

function failed(runId: string, message: string): LogEntry {
    return envelope(runId, { type: 'RUN_ERROR', message })
}

/** `inner` — a whole envelope — riding inside `outerRun`'s stream, as a nested run does. */
function within(outerRun: string, inner: LogEntry): LogEntry {
    return envelope(outerRun, inner as unknown as AguiEvent)
}

function turn(body: LogEntry[], { end = 'finished' }: { end?: 'finished' | 'error' | 'open' } = {}): LogEntry[] {
    return [
        { type: 'USER_MESSAGE', id: 'u1', content: 'plan a trip' },
        { type: 'RUN_STARTED', threadId: THREAD, runId: 'turn-1' },
        ...body,
        ...(end === 'finished'
            ? [{ type: 'RUN_FINISHED', threadId: THREAD, runId: 'turn-1' } as LogEntry]
            : end === 'error'
              ? [{ type: 'RUN_ERROR', message: 'the turn failed' } as LogEntry]
              : []),
    ]
}

function subagents(items: readonly TimelineItem[]): SubagentItem[] {
    return items.filter((item): item is SubagentItem => item.kind === 'subagent')
}

function only(items: readonly TimelineItem[]): SubagentItem {
    const found = subagents(items)
    expect(found).toHaveLength(1)
    return found[0]
}

describe('a sub-agent run folds into one item', () => {
    it('carries its start metadata, its own folded run and its structured output', () => {
        const conv = foldLog(
            turn([
                started('run-1'),
                ...says('run-1', 'm1', 'Check', 'ing.'),
                finished('run-1', { headline: 'May', sources: ['ipma'] }),
            ])
        )

        const item = only(conv.items)
        expect(item).toMatchObject({
            kind: 'subagent',
            key: 'subagent:run-1',
            runId: 'run-1',
            name: 'researcher',
            label: 'Researcher',
            framework: 'pydantic_ai',
            parentToolCallId: 'call-1',
            input: { task: 'Find the best month' },
            status: 'completed',
            output: { headline: 'May', sources: ['ipma'] },
            error: null,
        })
        const inner = item.conversation.items
        expect(inner.map((entry) => entry.kind)).toEqual(['text'])
        expect((inner[0] as TextItem).text).toBe('Checking.')
        expect((inner[0] as TextItem).streaming).toBe(false)
        // the inner run's lifecycle is its own, never the turn's
        expect(conv.status).toBe('idle')
        expect(conv.items.map((entry) => entry.kind)).toEqual(['user', 'subagent'])
    })

    it('is running from its first envelope until its own terminal', () => {
        const running = foldLog(turn([started('run-1'), ...says('run-1', 'm1', 'Work')], { end: 'open' }))

        const item = only(running.items)
        expect(item.status).toBe('running')
        expect(item.output).toBeUndefined()
        expect(running.status).toBe('running')
    })

    it('fails with the inner RUN_ERROR message', () => {
        const item = only(foldLog(turn([started('run-1'), failed('run-1', 'provider returned 503')])).items)

        expect(item.status).toBe('failed')
        expect(item.error).toBe('provider returned 503')
        expect(item.output).toBeUndefined()
    })

    it('says something generic when the RUN_ERROR has no message', () => {
        const item = only(
            foldLog(turn([started('run-1'), envelope('run-1', { type: 'RUN_ERROR' })])).items
        )

        expect(item.error).toBe('Sub-agent run failed')
    })

    it('sits where its first envelope landed, and interleaved runs keep apart', () => {
        const conv = foldLog(
            turn([
                { type: 'TOOL_CALL_START', toolCallId: 'call-1', toolCallName: 'researcher' },
                started('a'),
                started('b', { ...START_META, label: 'Writer', parentToolCallId: 'call-2' }),
                ...says('a', 'ma', 'from a'),
                ...says('b', 'mb', 'from b'),
                finished('b', 'b done'),
                finished('a', 'a done'),
                { type: 'TOOL_CALL_END', toolCallId: 'call-1' },
            ])
        )

        expect(conv.items.map((entry) => entry.key)).toEqual([
            expect.anything(),
            expect.anything(),
            'subagent:a',
            'subagent:b',
        ])
        const [a, b] = subagents(conv.items)
        expect([a.label, a.output, (a.conversation.items[0] as TextItem).text]).toEqual([
            'Researcher',
            'a done',
            'from a',
        ])
        expect([b.label, b.parentToolCallId, (b.conversation.items[0] as TextItem).text]).toEqual([
            'Writer',
            'call-2',
            'from b',
        ])
    })

    it('folds a run whose start it never saw, naming it as best it can', () => {
        const conv = foldLog(
            turn([
                {
                    type: 'CUSTOM',
                    name: 'ragbits.subagent',
                    value: { runId: 'late', event: { type: 'TEXT_MESSAGE_START', messageId: 'm' } },
                } as LogEntry,
                ...says('late', 'm2', 'hi'),
                finished('late', 1),
            ])
        )

        const item = only(conv.items)
        // a later envelope that names the run fills the name in; no start, no metadata
        expect(item.name).toBe('researcher')
        expect([item.label, item.framework, item.parentToolCallId, item.input]).toEqual([null, null, null, null])
        expect(item.status).toBe('completed')
    })

    it('starts nameless as "sub-agent" and ignores empty start metadata', () => {
        const conv = foldLog(
            turn([
                {
                    type: 'CUSTOM',
                    name: 'ragbits.subagent',
                    value: {
                        runId: 'r',
                        name: '',
                        label: '',
                        framework: '',
                        parentToolCallId: '',
                        event: { type: 'RUN_STARTED', threadId: THREAD, runId: 'r' },
                    },
                } as LogEntry,
            ])
        )

        expect(only(conv.items)).toMatchObject({ name: 'sub-agent', label: null, framework: null, parentToolCallId: null })
    })

    it('folds a sub-agent’s own tool calls into its conversation, not the turn’s', () => {
        const conv = foldLog(
            turn([
                started('run-1'),
                envelope('run-1', { type: 'TOOL_CALL_START', toolCallId: 's1', toolCallName: 'web_search' }),
                envelope('run-1', { type: 'TOOL_CALL_ARGS', toolCallId: 's1', delta: '{"q":"x"}' }),
                envelope('run-1', { type: 'TOOL_CALL_END', toolCallId: 's1' }),
                envelope('run-1', { type: 'TOOL_CALL_RESULT', messageId: 'r', toolCallId: 's1', content: 'found' }),
                finished('run-1', 'ok'),
            ])
        )

        expect(conv.items.some((entry) => entry.kind === 'tool')).toBe(false)
        const [tool] = only(conv.items).conversation.items as ToolItem[]
        expect(tool.kind).toBe('tool')
        expect(tool.name).toBe('web_search')
    })
})

describe('a sub-agent that calls a sub-agent', () => {
    const nestedLog = (end: 'finished' | 'open' = 'finished') =>
        turn(
            [
                started('outer'),
                within('outer', started('inner', { label: 'Fact checker', parentToolCallId: 'outer-call' })),
                within('outer', says('inner', 'mi', 'checking')[0]),
                within('outer', says('inner', 'mi', 'checking')[1]),
                ...(end === 'finished'
                    ? [
                          within('outer', says('inner', 'mi', 'checking')[2]),
                          within('outer', finished('inner', { verdict: 'true' })),
                          finished('outer', { headline: 'checked' }),
                      ]
                    : []),
            ],
            { end: end === 'finished' ? 'finished' : 'open' }
        )

    it('nests: the inner run is an item of the outer run’s conversation, recursively', () => {
        const conv = foldLog(nestedLog())

        const outer = only(conv.items)
        const inner = only(outer.conversation.items)
        expect(inner).toMatchObject({
            runId: 'inner',
            label: 'Fact checker',
            parentToolCallId: 'outer-call',
            status: 'completed',
            output: { verdict: 'true' },
        })
        expect((inner.conversation.items[0] as TextItem).text).toBe('checking')
        expect(outer.status).toBe('completed')
    })

    it('is found at any depth by its run id, and the tray lists only the turn’s own', () => {
        const items = foldLog(nestedLog()).items

        expect(findSubagent(items, 'inner')?.label).toBe('Fact checker')
        expect(findSubagent(items, 'outer')?.label).toBe('Researcher')
        expect(findSubagent(items, 'missing')).toBeNull()
        expect(subagentsOfLatestTurn(items).map((item) => item.runId)).toEqual(['outer'])
    })

    it('is cancelled with its parent when the turn ends first', () => {
        const log = nestedLog('open')
        log.push({ type: 'RUN_FINISHED', threadId: THREAD, runId: 'turn-1' } as LogEntry)

        const outer = only(foldLog(log).items)
        const inner = only(outer.conversation.items)
        expect([outer.status, inner.status]).toEqual(['cancelled', 'cancelled'])
        expect((inner.conversation.items[0] as TextItem).streaming).toBe(false)
    })
})

describe('the turn’s end settles every run still at work', () => {
    it.each([
        ['finished', 'idle'],
        ['error', 'error'],
    ] as const)('a turn that %s cancels a running sub-agent and stops its text streaming', (end, status) => {
        const conv = foldLog(turn([started('run-1'), ...says('run-1', 'm1', 'half').slice(0, 2)], { end }))

        const item = only(conv.items)
        expect(item.status).toBe('cancelled')
        expect((item.conversation.items[0] as TextItem).streaming).toBe(false)
        expect(conv.status).toBe(status)
    })

    it('a stopped turn cancels it too', () => {
        const log = [...turn([started('run-1')], { end: 'open' }), { type: 'RUN_CANCELLED' } as LogEntry]

        expect(only(foldLog(log).items).status).toBe('cancelled')
    })

    it('leaves a run that already ended as it ended', () => {
        const conv = foldLog(
            turn([started('a'), finished('a', 'done'), started('b'), failed('b', 'no')])
        )

        expect(subagents(conv.items).map((item) => item.status)).toEqual(['completed', 'failed'])
    })

    it('a terminal that still arrives after the turn’s end (a replayed log) settles the run', () => {
        const log = [
            ...turn([started('run-1')]),
            finished('run-1', { headline: 'late' }),
        ]

        const item = only(foldLog(log).items)
        expect(item.status).toBe('completed')
        expect(item.output).toEqual({ headline: 'late' })
    })
})

describe('an envelope the fold cannot place stays visible as an event', () => {
    it.each([
        ['no run id', { name: 'researcher', event: { type: 'RUN_STARTED' } }],
        ['an empty run id', { runId: '', event: { type: 'RUN_STARTED' } }],
        ['a run id that is not text', { runId: 7, event: { type: 'RUN_STARTED' } }],
        ['no event', { runId: 'r' }],
        ['an event that is not an object', { runId: 'r', event: 'RUN_STARTED' }],
        ['an event with no type', { runId: 'r', event: { runId: 'r' } }],
        ['a client-local entry type', { runId: 'r', event: { type: 'USER_MESSAGE', id: 'u', content: 'x' } }],
        ['a value that is not an object', 'oops'],
    ])('%s', (_why, value) => {
        const entry = { type: 'CUSTOM', name: 'ragbits.subagent', value } as LogEntry

        const conv = foldLog(turn([entry]))

        expect(subagents(conv.items)).toEqual([])
        const event = conv.items.find((item): item is EventItem => item.kind === 'event')
        expect(event).toBeDefined()
        expect(conv.status).toBe('idle')
    })
})

describe('coalescing a stored log', () => {
    it('merges one run’s consecutive deltas inside their envelopes and folds to the same thing', () => {
        const log = turn([started('run-1'), ...says('run-1', 'm1', 'a', 'b', 'c'), finished('run-1', 'abc')])

        const coalesced = coalesceEntries(log)

        const deltas = coalesced.flatMap((entry) => {
            if (entry.type !== 'CUSTOM') return []
            const inner = (entry.value as { event: { type: string; delta?: string } }).event
            return inner.type === 'TEXT_MESSAGE_CONTENT' ? [inner.delta] : []
        })
        expect(deltas).toEqual(['abc'])
        expect(foldLog(coalesced)).toEqual(foldLog(log))
    })

    it('merges a nested run’s deltas through both envelopes', () => {
        const inner = says('inner', 'm', 'x', 'y')
        const log = turn([
            started('outer'),
            within('outer', started('inner')),
            ...inner.map((entry) => within('outer', entry)),
        ])

        const coalesced = coalesceEntries(log)

        expect(coalesced.length).toBe(log.length - 1)
        expect(foldLog(coalesced)).toEqual(foldLog(log))
    })

    it('never merges deltas of two runs', () => {
        const log = turn([
            started('a'),
            started('b'),
            envelope('a', { type: 'TEXT_MESSAGE_START', messageId: 'm', role: 'assistant' }),
            envelope('b', { type: 'TEXT_MESSAGE_START', messageId: 'm', role: 'assistant' }),
            envelope('a', { type: 'TEXT_MESSAGE_CONTENT', messageId: 'm', delta: 'A' }),
            envelope('b', { type: 'TEXT_MESSAGE_CONTENT', messageId: 'm', delta: 'B' }),
        ])

        expect(coalesceEntries(log)).toHaveLength(log.length)
        const [a, b] = subagents(foldLog(coalesceEntries(log)).items)
        expect((a.conversation.items[0] as TextItem).text).toBe('A')
        expect((b.conversation.items[0] as TextItem).text).toBe('B')
    })
})

describe('the latest turn’s sub-agents', () => {
    it('are the top-level runs after the last user message', () => {
        const first = turn([started('old'), finished('old', 1)])
        const second: LogEntry[] = [
            { type: 'USER_MESSAGE', id: 'u2', content: 'again' },
            { type: 'RUN_STARTED', threadId: THREAD, runId: 'turn-2' },
            started('new'),
        ]

        expect(subagentsOfLatestTurn(foldLog(first).items).map((item) => item.runId)).toEqual(['old'])
        expect(subagentsOfLatestTurn(foldLog([...first, ...second]).items).map((item) => item.runId)).toEqual([
            'new',
        ])
        expect(subagentsOfLatestTurn(foldLog([...first, second[0]]).items)).toEqual([])
    })
})

describe('the subagents scenario', () => {
    it('folds two parallel researcher runs: one with structured findings, one failed', () => {
        const fixture = scenarioByKey('subagents')
        if (!fixture) throw new Error('no subagents scenario')

        const conv = foldLog(fixture.log)

        const [season, hotels] = subagents(conv.items)
        expect([season.runId, season.status, season.parentToolCallId]).toEqual([
            'sub-season',
            'completed',
            'call-research-1',
        ])
        expect((season.output as { headline: string }).headline).toMatch(/Late spring/)
        expect(season.conversation.items.map((item) => item.kind)).toEqual(['text', 'tool'])
        expect([hotels.runId, hotels.status, hotels.parentToolCallId]).toEqual([
            'sub-hotels',
            'failed',
            'call-research-2',
        ])
        expect(hotels.error).toMatch(/503/)
        expect(conv.status).toBe('idle')
        expect(subagentsOfLatestTurn(conv.items)).toHaveLength(2)
    })

    it('folds the same live, envelope by envelope, through the store', () => {
        const fixture = scenarioByKey('subagents')
        if (!fixture) throw new Error('no subagents scenario')
        const store = new ChatStore({ url: 'http://test.local/agui' })
        try {
            for (const entry of fixture.log) {
                if (entry.type === 'USER_MESSAGE') store.append([entry])
                else store.ingest(entry as AguiEvent)
            }
            store.flushBuffer()

            expect(subagents(store.getState().conversation.items).map((item) => item.status)).toEqual([
                'completed',
                'failed',
            ])
        } finally {
            store.dispose()
        }
    })
})
