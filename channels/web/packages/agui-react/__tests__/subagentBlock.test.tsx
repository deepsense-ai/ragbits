/**
 * A sub-agent run in the timeline (ADR 0244): `SubagentBlock`, the card, and `SubagentDetail`, what
 * opening it shows. The card opens the run in the host's view when the host gives one
 * (`onOpenSubagent`), and in place, below itself, when it does not (a read-only render).
 */
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { emptyConversation, foldLog, type LogEntry, type SubagentItem } from '@ragbits/agui'
import { scenarioByKey } from '@ragbits/agui/fixtures'
import {
    SubagentBlock,
    SubagentDetail,
    SubagentOutput,
    subagentBrief,
    subagentFacts,
    subagentTitle,
} from '../src/components/timeline/SubagentBlock'
import { ConversationView } from '../src/components/timeline/ConversationView'
import { AguiProvider } from '../src/registry'

afterEach(cleanup)

function item(overrides: Partial<SubagentItem> = {}): SubagentItem {
    return {
        kind: 'subagent',
        key: 'subagent:run-1',
        runId: 'run-1',
        name: 'researcher',
        label: 'Researcher',
        framework: 'pydantic_ai',
        parentToolCallId: 'call-1',
        input: { task: 'Find the best month' },
        status: 'completed',
        output: { headline: 'Late spring', sources: ['ipma', 'visitlisboa'] },
        error: null,
        conversation: emptyConversation(),
        ...overrides,
    }
}

/** A folded inner run: some text, one tool call and, when asked, a sub-agent of its own. */
function innerRun(withNested = false): SubagentItem['conversation'] {
    const wrap = (runId: string, event: object): LogEntry =>
        ({ type: 'CUSTOM', name: 'ragbits.subagent', value: { runId, name: 'fact_checker', event } }) as LogEntry
    return foldLog([
        { type: 'TEXT_MESSAGE_START', messageId: 'm', role: 'assistant' },
        { type: 'TEXT_MESSAGE_CONTENT', messageId: 'm', delta: 'Checking the climate.' },
        { type: 'TEXT_MESSAGE_END', messageId: 'm' },
        { type: 'TOOL_CALL_START', toolCallId: 's', toolCallName: 'web_search' },
        { type: 'TOOL_CALL_END', toolCallId: 's' },
        ...(withNested
            ? [
                  wrap('child', { type: 'RUN_STARTED', threadId: 't', runId: 'child' }),
                  wrap('child', { type: 'RUN_FINISHED', threadId: 't', runId: 'child', result: 'verified' }),
              ]
            : []),
    ])
}

describe('what a run is called and what it did', () => {
    it('is titled by its label, else its name', () => {
        expect(subagentTitle(item())).toBe('Researcher')
        expect(subagentTitle(item({ label: null }))).toBe('researcher')
    })

    it('is briefed by its input when that is text, else the input’s first text field', () => {
        expect(subagentBrief(item())).toBe('Find the best month')
        expect(subagentBrief(item({ input: '  plain task ' }))).toBe('plain task')
        expect(subagentBrief(item({ input: { depth: 3, question: 'why?' } }))).toBe('why?')
        expect(subagentBrief(item({ input: { depth: 3 } }))).toBeNull()
        expect(subagentBrief(item({ input: null }))).toBeNull()
        expect(subagentBrief(item({ input: '   ' }))).toBeNull()
    })

    it('counts its tool calls and the sub-agents it called', () => {
        expect(subagentFacts(item())).toEqual([])
        expect(subagentFacts(item({ conversation: innerRun() }))).toEqual(['1 tool call'])
        expect(subagentFacts(item({ conversation: innerRun(true) }))).toEqual(['1 tool call', '1 sub-agent'])
    })
})

describe('SubagentBlock', () => {
    it('shows its title, status, facts, brief and one line of its output', () => {
        const { container } = render(<SubagentBlock item={item({ conversation: innerRun() })} />)

        expect(screen.getByText('Researcher')).toBeTruthy()
        expect(screen.getByText('done · 1 tool call')).toBeTruthy()
        expect(screen.getByText('Find the best month')).toBeTruthy()
        expect(container.querySelector('.agui-subagent-run-preview')?.textContent).toBe('Late spring')
        expect(container.querySelector('.agui-subagent-run')?.getAttribute('data-status')).toBe('completed')
        expect(container.querySelector('[data-live]')).toBeNull()
    })

    it.each([
        ['text', 'Late spring.', 'Late spring.'],
        ['an object with no text field', { count: 3 }, '{"count":3}'],
        ['a number', 4, '4'],
    ])('previews an output that is %s', (_shape, output, preview) => {
        const { container } = render(<SubagentBlock item={item({ output })} />)

        expect(container.querySelector('.agui-subagent-run-preview')?.textContent).toBe(preview)
    })

    it('previews why a failed run failed, and nothing while running or after a cancel', () => {
        const { container, rerender } = render(
            <SubagentBlock item={item({ status: 'failed', output: undefined, error: 'provider returned 503' })} />
        )
        const preview = container.querySelector('.agui-subagent-run-preview')
        expect(preview?.textContent).toBe('provider returned 503')
        expect(preview?.getAttribute('data-tone')).toBe('failed')
        expect(screen.getByText('failed')).toBeTruthy()

        rerender(<SubagentBlock item={item({ status: 'running', output: undefined })} />)
        expect(container.querySelector('.agui-subagent-run-preview')).toBeNull()
        expect(container.querySelector('.agui-subagent-run')?.getAttribute('data-live')).toBe('true')
        expect(screen.getByText('running')).toBeTruthy()

        rerender(<SubagentBlock item={item({ status: 'cancelled', output: undefined })} />)
        expect(container.querySelector('.agui-subagent-run-preview')).toBeNull()
        expect(screen.getByText('cancelled')).toBeTruthy()
    })

    it('opens the run in the host’s view when the host gives one', () => {
        const open = vi.fn()
        render(
            <AguiProvider onOpenSubagent={open}>
                <SubagentBlock item={item()} />
            </AguiProvider>
        )

        const button = screen.getByRole('button', { name: 'Open Researcher' })
        expect(button.getAttribute('aria-haspopup')).toBe('dialog')
        fireEvent.click(button)

        expect(open).toHaveBeenCalledWith('run-1')
        expect(screen.queryByText('Input')).toBeNull()
    })

    it('opens in place, below the card, in a read-only render with no host view', () => {
        const { container } = render(<SubagentBlock item={item({ conversation: innerRun() })} />)

        const button = screen.getByRole('button', { name: 'Open Researcher' })
        expect(button.getAttribute('aria-expanded')).toBe('false')
        fireEvent.click(button)

        const hide = screen.getByRole('button', { name: 'Hide Researcher' })
        expect(hide.getAttribute('aria-expanded')).toBe('true')
        const detail = container.querySelector(`#${CSS.escape(hide.getAttribute('aria-controls') ?? '')}`)
        expect(detail).not.toBeNull()
        expect(within(detail as HTMLElement).getByText('Checking the climate.')).toBeTruthy()

        fireEvent.click(hide)
        expect(screen.queryByText('Checking the climate.')).toBeNull()
    })
})

describe('SubagentDetail', () => {
    it('shows who it is and who called it, its input, its activity and its output', () => {
        const { container } = render(<SubagentDetail item={item({ conversation: innerRun() })} />)

        expect(container.querySelector('.agui-subagent-detail-name')?.textContent).toBe('Researcher')
        const meta = container.querySelector('.agui-subagent-detail-meta')?.textContent ?? ''
        expect(meta).toContain('researcher') // the declared name, beside a label that differs
        expect(meta).toContain('pydantic_ai · done')
        expect(meta).toContain('called by tool call call-1')
        expect(screen.getByText('Input')).toBeTruthy()
        expect(container.textContent).toContain('Find the best month')
        expect(screen.getByText('Checking the climate.')).toBeTruthy()
        expect(screen.getByText('Output')).toBeTruthy()
        expect(screen.getByText('headline')).toBeTruthy()
        expect(screen.getByText('Late spring')).toBeTruthy()
    })

    it('leaves out what it does not know', () => {
        const { container } = render(
            <SubagentDetail
                item={item({ label: null, framework: null, parentToolCallId: null, input: null, status: 'running', output: undefined })}
            />
        )

        const meta = container.querySelector('.agui-subagent-detail-meta')?.textContent ?? ''
        expect(meta).toBe('running')
        expect(screen.getByText('No input recorded.')).toBeTruthy()
        expect(screen.getByText('Starting…')).toBeTruthy()
        expect(screen.queryByText('Output')).toBeNull()
    })

    it('shows a failure’s error when its activity does not already', () => {
        render(<SubagentDetail item={item({ status: 'failed', output: undefined, error: 'provider returned 503' })} />)

        expect(screen.getByText('Error')).toBeTruthy()
        expect(screen.getByText('provider returned 503')).toBeTruthy()
        expect(screen.getByText('Nothing happened in this run.')).toBeTruthy()
    })

    it('does not say a failure twice when its activity holds the inner RUN_ERROR', () => {
        const conversation = foldLog([
            { type: 'RUN_STARTED', threadId: 't', runId: 'run-1' },
            { type: 'RUN_ERROR', message: 'provider returned 503' },
        ])
        render(<SubagentDetail item={item({ status: 'failed', output: undefined, error: 'provider returned 503', conversation })} />)

        expect(screen.queryByText('Error')).toBeNull()
    })

    it('says a cancelled run stopped because the turn ended', () => {
        render(<SubagentDetail item={item({ status: 'cancelled', output: undefined })} />)

        expect(screen.getByText('Stopped before it finished: the turn ended first.')).toBeTruthy()
    })

    it('shows a sub-agent the run called as a card of its own, which opens through the host', () => {
        const open = vi.fn()
        render(
            <AguiProvider onOpenSubagent={open}>
                <SubagentDetail item={item({ conversation: innerRun(true) })} />
            </AguiProvider>
        )

        fireEvent.click(screen.getByRole('button', { name: 'Open fact_checker' }))

        expect(open).toHaveBeenCalledWith('child')
    })
})

describe('SubagentOutput', () => {
    it('shows an object field by field: text as text, a list of plain values as a list, the rest as JSON', () => {
        const { container } = render(
            <SubagentOutput value={{ headline: 'May', sources: ['a', 'b'], score: 0.9, extra: { deep: true } }} />
        )

        const fields = Array.from(container.querySelectorAll('.agui-subagent-output-field dt')).map(
            (term) => term.textContent
        )
        expect(fields).toEqual(['headline', 'sources', 'score', 'extra'])
        expect(Array.from(container.querySelectorAll('.agui-subagent-output-list li')).map((li) => li.textContent)).toEqual([
            'a',
            'b',
        ])
        expect(screen.getByText('0.9')).toBeTruthy()
        expect(container.textContent).toContain('deep')
    })

    it.each([['text'], [['a', 'b']], [null], [{}]])('shows %j whole', (value) => {
        const { container } = render(<SubagentOutput value={value} />)

        expect(container.querySelector('.agui-subagent-output')).toBeNull()
    })
})

describe('the timeline', () => {
    it('renders the subagents scenario’s runs as sub-agent cards where they started', () => {
        const fixture = scenarioByKey('subagents')
        if (!fixture) throw new Error('no subagents scenario')

        const { container } = render(<ConversationView items={foldLog(fixture.log).items} />)

        const cards = Array.from(container.querySelectorAll('.agui-subagent-run'))
        expect(cards.map((card) => card.getAttribute('data-status'))).toEqual(['completed', 'failed'])
        expect(cards[1].textContent).toContain('503')
    })
})
