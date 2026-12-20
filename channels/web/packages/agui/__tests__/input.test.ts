import { expectTypeOf, it } from 'vitest'
import type { AguiMessage, RunAgentInput, RunInputMessage, RunInputPart } from '../src'

it('separates permissive replay from role-specific outbound messages', () => {
    type Replay = { role: 'user'; content: string }
    expectTypeOf<Replay>().toMatchTypeOf<AguiMessage>()
    expectTypeOf<Replay>().not.toMatchTypeOf<RunInputMessage>()
    expectTypeOf<{ id: string; role: 'tool'; content: string }>().not.toMatchTypeOf<RunInputMessage>()
    expectTypeOf<{ id: string; role: 'user'; content: null }>().not.toMatchTypeOf<RunInputMessage>()
    expectTypeOf<{ id: string; role: 'assistant'; toolCalls: [{}] }>().not.toMatchTypeOf<RunInputMessage>()
    expectTypeOf<{ type: 'image'; source: { type: 'data'; value: string } }>().not.toMatchTypeOf<RunInputPart>()
    expectTypeOf<{}>().not.toMatchTypeOf<RunAgentInput['tools'][number]>()
    expectTypeOf<{}>().not.toMatchTypeOf<RunAgentInput['context'][number]>()
})

it('accepts each supported role and both kinds of upload source', () => {
    const messages = [
        { id: 's', role: 'system', content: 'system' },
        { id: 'd', role: 'developer', content: 'developer' },
        { id: 'u', role: 'user', content: [
            { type: 'text', text: 'Describe' },
            { type: 'image', source: { type: 'data', value: 'YQ==', mimeType: 'image/png' } },
            { type: 'document', source: { type: 'url', value: '/blobs/b' } },
        ] },
        { id: 'a', role: 'assistant', toolCalls: [{ id: 'c', function: { name: 'lookup', arguments: '{}' } }] },
        { id: 'r', role: 'reasoning', content: 'summary' },
        { id: 't', role: 'tool', toolCallId: 'c', content: 'answer' },
        { id: 'p', role: 'activity', activityType: 'PLAN', content: { tasks: [] } },
    ] satisfies RunInputMessage[]
    expectTypeOf(messages).toMatchTypeOf<RunAgentInput['messages']>()
})
