import { afterEach, expect, it, vi } from 'vitest'
import { ChatStore } from '../src/store'
import { foldLog, type ConfirmationItem, type LogEntry } from '../src/reducer'

afterEach(() => vi.unstubAllGlobals())

const questionnaire = {
    title: 'Your trip',
    questions: [
        { id: 'airport', question: 'Flying from?', options: ['WAW', 'KRK'] },
        { id: 'interests', question: 'Interests?', options: ['food', 'museums'], multiple: true },
        { id: 'budget', question: 'Budget?' },
        { question: 'no id — dropped' },
    ],
}

const asked: LogEntry[] = [
    { type: 'USER_MESSAGE', id: 'u1', content: 'plan a trip' },
    { type: 'RUN_STARTED', threadId: 't', runId: 'r1' },
    {
        type: 'RUN_FINISHED',
        threadId: 't',
        runId: 'r1',
        outcome: {
            type: 'interrupt',
            interrupts: [
                { id: 'ask-1', toolCallId: 'ask-1', reason: 'questionnaire', metadata: { questionnaire } },
            ],
        },
    },
] as LogEntry[]

const card = (items: { kind: string }[]) =>
    items.find((item): item is ConfirmationItem => item.kind === 'confirmation')

it('raises a questionnaire interrupt as a pending form card', () => {
    const conv = foldLog(asked)
    expect(card(conv.items)).toMatchObject({
        confirmationId: 'ask-1',
        toolCallId: 'ask-1',
        toolName: 'questionnaire',
        description: 'Your trip',
        decision: 'pending',
        questionnaire: {
            title: 'Your trip',
            questions: [
                { id: 'airport', options: ['WAW', 'KRK'], multiple: false },
                { id: 'interests', multiple: true },
                { id: 'budget', options: [], multiple: false },
            ],
        },
    })
    expect(card(conv.items)?.questionnaire?.questions).toHaveLength(3)
    expect(conv.status).toBe('awaiting-confirmation')
})

it('an interrupt with no readable question stays a plain confirmation card', () => {
    const log = structuredClone(asked) as LogEntry[]
    ;(log[2] as { outcome: { interrupts: { metadata: unknown }[] } }).outcome.interrupts[0].metadata = {
        questionnaire: { questions: [] },
    }
    expect(card(foldLog(log).items)?.questionnaire).toBeUndefined()
})

it('answering marks the card answered with its answers, never declined', () => {
    const answer = { airport: 'KRK', interests: ['food'] }
    const conv = foldLog([
        ...asked,
        { type: 'CONFIRMATION_RESPONSE', confirmationId: 'ask-1', confirmed: false, answer },
    ] as LogEntry[])
    expect(card(conv.items)).toMatchObject({ decision: 'answered', answer })
    expect(conv.status).toBe('idle')
})

it('a replay reads the answers back from the ask_user call result', () => {
    const result = {
        answered: true,
        answers: [
            { id: 'airport', answered: true, selected: ['KRK'] },
            { id: 'interests', answered: true, selected: ['food', 'museums'], text: 'wine too' },
            { id: 'budget', answered: false },
        ],
    }
    const conv = foldLog([
        ...asked,
        { type: 'RUN_STARTED', threadId: 't', runId: 'r2' },
        {
            type: 'CUSTOM',
            name: 'ragbits.resume_decisions',
            value: { decisions: [{ interrupt_id: 'ask-1', approved: false, answered: true }] },
        },
        { type: 'TOOL_CALL_RESULT', messageId: 'm', toolCallId: 'ask-1', content: JSON.stringify(result) },
        { type: 'RUN_FINISHED', threadId: 't', runId: 'r2' },
    ] as LogEntry[])
    expect(card(conv.items)).toMatchObject({
        decision: 'answered',
        answer: { airport: 'KRK', interests: ['food', 'museums'], interests_other: 'wine too' },
    })
})

it('sends the answers as the resume payload', async () => {
    let runs = 0
    const fetcher = vi.fn(async (_url: unknown, options?: RequestInit) => {
        const input = JSON.parse(options!.body as string)
        const outcome =
            runs++ === 0
                ? {
                      outcome: {
                          type: 'interrupt',
                          interrupts: [{ id: 'ask-1', reason: 'questionnaire', metadata: { questionnaire } }],
                      },
                  }
                : {}
        const events = [
            { type: 'RUN_STARTED', threadId: input.threadId, runId: input.runId },
            { type: 'RUN_FINISHED', threadId: input.threadId, runId: input.runId, ...outcome },
        ]
        return new Response(events.map((event) => `data: ${JSON.stringify(event)}\n\n`).join(''), {
            headers: { 'Content-Type': 'text/event-stream' },
        })
    })
    vi.stubGlobal('fetch', fetcher)
    const store = new ChatStore({ url: '/agui' })
    store.sendMessage('plan a trip')
    await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))

    store.respondToConfirmation('ask-1', false, undefined, { airport: 'WAW', budget_other: '2k' })
    await vi.waitFor(() => expect(fetcher).toHaveBeenCalledTimes(2))
    await vi.waitFor(() => expect(store.getState().connection).toBe('idle'))

    expect(JSON.parse(fetcher.mock.calls[1][1]!.body as string).resume).toEqual([
        { interruptId: 'ask-1', status: 'resolved', payload: { airport: 'WAW', budget_other: '2k' } },
    ])
    expect(card(store.getState().conversation.items)).toMatchObject({
        decision: 'answered',
        answer: { airport: 'WAW', budget_other: '2k' },
    })
    store.dispose()
})
