import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it } from 'vitest'
import { foldLog, type AguiEvent, type ReferenceItem, type TimelineItem, type ToolItem } from '@ragbits/agui'
import { AguiProvider, ConversationView, ToolGroupBlock } from '@ragbits/agui-react'
import { runKeyAfter, segmentsOf, toolStatus } from '../src/components/timeline/runs'

afterEach(cleanup)

const user = (key: string): TimelineItem => ({ kind: 'user', key, id: key, text: key })
const tool = (id: string, extra: Partial<ToolItem> = {}): ToolItem => ({
    kind: 'tool',
    key: `tool:${id}`,
    toolCallId: id,
    name: id,
    args: '',
    result: null,
    phase: 'complete',
    ...extra,
})
const reference = (key: string, title: string): ReferenceItem => ({
    kind: 'reference',
    key,
    title,
    content: '',
    url: `https://example.com/${title}`,
})
const text = (key: string): TimelineItem => ({
    kind: 'text',
    key,
    messageId: key,
    text: 'answer',
    streaming: false,
})
const grouped = { groupTools: true, groupReferences: true }

describe('segmentsOf', () => {
    it('starts a run after each user turn and groups consecutive tool calls', () => {
        const segments = segmentsOf(
            [user('u1'), tool('a'), tool('b'), text('t1'), tool('c'), user('u2'), text('t2')],
            grouped
        )
        expect(segments.map((segment) => segment.kind)).toEqual(['item', 'run', 'item', 'run'])
        const run = segments[1]
        if (run.kind !== 'run') throw new Error('expected a run')
        expect(run.steps.map((step) => step.kind)).toEqual(['tools', 'item', 'tools'])
    })

    it('collects the references of a run into its sources once each', () => {
        const [run] = segmentsOf(
            [reference('r1', 'roster'), text('t1'), reference('r2', 'roster'), reference('r3', 'deck')],
            grouped
        )
        if (run.kind !== 'run') throw new Error('expected a run')
        expect(run.sources.map((source) => source.title)).toEqual(['roster', 'deck'])
        expect(run.steps).toHaveLength(1)
    })

    it('keeps references without a URL apart', () => {
        const untitled = (key: string): ReferenceItem => ({ ...reference(key, 'Reference'), url: null })
        const [run] = segmentsOf([untitled('r1'), untitled('r2')], grouped)
        if (run.kind !== 'run') throw new Error('expected a run')
        expect(run.sources).toHaveLength(2)
    })

    it('keys a run by the item before it, so a waiting turn keeps its run', () => {
        const segments = segmentsOf([user('u1'), text('t1')], grouped)
        expect(segments[1].kind === 'run' && segments[1].key).toBe(runKeyAfter(user('u1')))
    })

    it('puts a nested call into the group of its parent across other steps', () => {
        const segments = segmentsOf(
            [user('u'), tool('agent'), text('t'), tool('a', { parentToolCallId: 'agent' })],
            grouped
        )
        const run = segments[1]
        expect(run.kind === 'run' && run.steps.map((step) => step.kind)).toEqual(['tools', 'item'])
        expect(run.kind === 'run' && run.steps[0].kind === 'tools' && run.steps[0].tools).toHaveLength(2)
    })

    it('keeps one step per item when grouping is off', () => {
        const [run] = segmentsOf([tool('a'), tool('b'), reference('r1', 'roster')], {
            groupTools: false,
            groupReferences: false,
        })
        if (run.kind !== 'run') throw new Error('expected a run')
        expect(run.steps.map((step) => step.kind)).toEqual(['item', 'item', 'item'])
    })
})

describe('toolStatus', () => {
    it.each([
        [tool('a', { phase: 'executing' }), undefined, 'running'],
        [tool('a'), undefined, 'done'],
        [tool('a', { failed: true }), undefined, 'failed'],
        [tool('a', { phase: 'executing' }), 'pending', 'awaiting'],
        [tool('a'), 'declined', 'declined'],
        [tool('a', { phase: 'executing' }), 'confirmed', 'running'],
        [tool('a'), 'confirmed', 'done'],
    ] as const)('%#: is %s', (item, decision, expected) => {
        expect(toolStatus(item, decision)).toBe(expected)
    })
})

describe('ToolGroupBlock', () => {
    it('shows the latest three calls and the rest on request', () => {
        const tools = ['a', 'b', 'c', 'd', 'e'].map((id) => tool(id, { phase: 'executing' }))
        render(<ToolGroupBlock tools={tools} />)
        expect(screen.queryByText('a')).not.toBeInTheDocument()
        expect(screen.getByText('e')).toBeInTheDocument()
        fireEvent.click(screen.getByRole('button', { name: 'Show 2 earlier' }))
        expect(screen.getByText('a')).toBeInTheDocument()
    })

    it('moves focus to the first call it reveals', () => {
        const tools = ['a', 'b', 'c', 'd', 'e'].map((id) => tool(id, { phase: 'executing' }))
        render(<ToolGroupBlock tools={tools} />)
        fireEvent.click(screen.getByRole('button', { name: 'Show 2 earlier' }))
        expect(document.activeElement).toHaveTextContent('a')
    })

    it('counts failed calls in its header while closed', () => {
        render(<ToolGroupBlock tools={[tool('a'), tool('b', { failed: true })]} />)
        expect(screen.getByRole('button', { expanded: false })).toHaveTextContent('1 failed')
    })

    it('shows nested calls under their parent, the latest three and the rest on request', () => {
        const tools = [
            tool('agent', { phase: 'executing' }),
            ...['a', 'b', 'c', 'd'].map((id) => tool(id, { parentToolCallId: 'agent' })),
        ]
        const { container } = render(<ToolGroupBlock tools={tools} />)
        expect(screen.getByRole('button', { expanded: true })).toHaveTextContent('1 call · 4 nested')
        const top = container.querySelectorAll('.agui-tools-body > .agui-tools-list > .agui-tools-call')
        expect(top).toHaveLength(1)
        const nested = () => top[0].querySelectorAll('.agui-tools-nested .agui-tools-call')
        expect(nested()).toHaveLength(3)
        fireEvent.click(screen.getByRole('button', { name: 'Show 1 earlier' }))
        expect(nested()).toHaveLength(4)
    })

    it('nests a call under a nested call', () => {
        const tools = [
            tool('agent'),
            tool('inner', { parentToolCallId: 'agent' }),
            tool('deep', { parentToolCallId: 'inner' }),
        ]
        const { container } = render(<ToolGroupBlock tools={tools} />)
        const deepest = container.querySelectorAll('.agui-tools-nested .agui-tools-nested .agui-tools-call')
        expect(deepest).toHaveLength(1)
    })

    it('keeps a call whose parent starts after it at the top, so a cycle hides nothing', () => {
        const tools = [tool('a', { parentToolCallId: 'b' }), tool('b', { parentToolCallId: 'a' })]
        const { container } = render(<ToolGroupBlock tools={tools} />)
        expect(container.querySelectorAll('.agui-tools-call')).toHaveLength(2)
        expect(screen.getByRole('button', { expanded: false })).toHaveTextContent('1 call · 1 nested')
    })

    it('shows the nested calls of a call behind "Show earlier" once it is revealed', () => {
        const tools = [
            tool('agent'),
            tool('inner', { parentToolCallId: 'agent' }),
            ...['b', 'c', 'd'].map((id) => tool(id)),
        ]
        const { container } = render(<ToolGroupBlock tools={tools} />)
        fireEvent.click(screen.getByRole('button', { expanded: false }))
        expect(container.querySelectorAll('.agui-tools-nested')).toHaveLength(0)
        fireEvent.click(screen.getByRole('button', { name: 'Show 1 earlier' }))
        expect(container.querySelectorAll('.agui-tools-nested .agui-tools-call')).toHaveLength(1)
    })

    it('shows a call whose parent is not in the group as a call of its own', () => {
        const { container } = render(<ToolGroupBlock tools={[tool('a', { parentToolCallId: 'gone' })]} />)
        expect(screen.getByRole('button', { expanded: false })).toHaveTextContent('1 call')
        expect(container.querySelectorAll('.agui-tools-call')).toHaveLength(1)
    })
})

describe('ConversationView runs', () => {
    it('shows one sources card for the references of a run', () => {
        render(
            <ConversationView
                items={[user('u1'), reference('r1', 'roster'), reference('r2', 'deck'), text('t1')]}
            />
        )
        expect(screen.getAllByRole('link').map((link) => link.textContent)).toEqual(['roster', 'deck'])
    })

    it('leaves tool calls to a host tool renderer, one row each', () => {
        render(
            <AguiProvider renderers={{ blocks: { tool: () => <p>host tool</p> } }}>
                <ConversationView items={[tool('a'), tool('b')]} />
            </AguiProvider>
        )
        expect(screen.getAllByText('host tool')).toHaveLength(2)
    })

    it('leaves references to a host reference renderer', () => {
        render(
            <AguiProvider renderers={{ blocks: { reference: () => <p>host reference</p> } }}>
                <ConversationView items={[reference('r1', 'roster'), reference('r2', 'deck')]} />
            </AguiProvider>
        )
        expect(screen.getAllByText('host reference')).toHaveLength(2)
    })
})

describe('ConversationView confirmations and names', () => {
    const interruptLog: AguiEvent[] = [
        { type: 'RUN_STARTED', threadId: 't', runId: 'r' },
        { type: 'TOOL_CALL_START', toolCallId: 'call-1', toolCallName: 'send_email' },
        { type: 'TOOL_CALL_END', toolCallId: 'call-1' },
        {
            type: 'RUN_FINISHED',
            threadId: 't',
            runId: 'r',
            outcome: {
                type: 'interrupt',
                interrupts: [
                    {
                        id: 'confirmation-hash',
                        toolCallId: 'call-1',
                        reason: 'tool_call',
                        metadata: { tool_name: 'send_email', tool_description: 'Send it', arguments: {} },
                    },
                ],
            },
        } as AguiEvent,
    ]

    it('shows a call held by a confirmation card as waiting for approval', () => {
        render(<ConversationView items={foldLog(interruptLog).items} />)
        expect(screen.getByRole('button', { name: /1 waiting for approval/ })).toBeInTheDocument()
    })

    it('shows a call whose confirmation was declined as declined', () => {
        const declined = [
            ...interruptLog,
            {
                type: 'CUSTOM',
                name: 'ragbits.resume_decisions',
                value: { decisions: [{ interrupt_id: 'confirmation-hash', approved: false }] },
            } as AguiEvent,
        ]
        render(<ConversationView items={foldLog(declined).items} />)
        fireEvent.click(screen.getByRole('button', { name: /send_email/ }))
        expect(screen.getByText('declined')).toBeInTheDocument()
    })

    it('says a turn that has shown nothing yet is still working on it', () => {
        render(<ConversationView phase="responding" items={[user('u1')]} />)
        expect(screen.getByRole('status')).toHaveTextContent('Working on it')
    })

    it('keeps the run a waiting turn shows when its first event lands', () => {
        const { container, rerender } = render(
            <ConversationView phase="waiting" items={[user('u1')]} />
        )
        const waiting = container.querySelector('.agui-run')
        rerender(<ConversationView phase="responding" items={[user('u1'), text('t1')]} />)
        expect(container.querySelector('.agui-run')).toBe(waiting)
    })

    it('shows each source with its snippet', () => {
        render(<ConversationView items={[{ ...reference('r1', 'roster'), content: 'Owners and rota' }, text('t1')]} />)
        expect(screen.getByText('Owners and rota')).toBeVisible()
    })

    it('shows a source with an unsafe URL as plain text', () => {
        render(
            <ConversationView
                items={[{ ...reference('r1', 'roster'), url: 'javascript:alert(1)' }, text('t1')]}
            />
        )
        expect(screen.getByText('roster').closest('a')).toBeNull()
    })
})
