/**
 * The chat's sub-agent surfaces: the tray above the composer that keeps the latest turn's
 * sub-agents in sight, the panel that follows one run live, and the widget's wiring of both — a chip
 * or a timeline card opens the panel, a nested run opens inside it, and back returns.
 */
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatStore, type AguiEvent, type LogEntry } from '@ragbits/agui'
import { scenarioByKey } from '@ragbits/agui/fixtures'
import { SubagentPanel } from '../src/components/SubagentPanel'
import { SubagentTray } from '../src/components/SubagentTray'
import { ChatWidget } from '../src/ChatWidget'
import { ShellSurfaces } from '../src/extension/surfaces'

const stores: ChatStore[] = []

afterEach(() => {
    cleanup()
    stores.splice(0).forEach((store) => store.dispose())
    vi.unstubAllGlobals()
})

function newStore(log: LogEntry[] = []): ChatStore {
    const store = new ChatStore({ url: 'http://test.local/agui' })
    stores.push(store)
    if (log.length > 0) store.loadLog(log)
    return store
}

function scenarioLog(): LogEntry[] {
    const fixture = scenarioByKey('subagents')
    if (!fixture) throw new Error('no subagents scenario')
    return fixture.log
}

function envelope(runId: string, event: object, start: object = {}): LogEntry {
    return { type: 'CUSTOM', name: 'ragbits.subagent', value: { runId, name: 'researcher', event, ...start } } as LogEntry
}

/** A turn whose researcher run delegates to a fact checker of its own. */
function nestedLog(): LogEntry[] {
    const child = (event: object, start: object = {}) =>
        envelope('outer', {
            type: 'CUSTOM',
            name: 'ragbits.subagent',
            value: { runId: 'child', name: 'fact_checker', event, ...start },
        })
    return [
        { type: 'USER_MESSAGE', id: 'u1', content: 'plan a trip' },
        { type: 'RUN_STARTED', threadId: 't', runId: 'turn-1' },
        envelope('outer', { type: 'RUN_STARTED', threadId: 't', runId: 'outer' }, { label: 'Researcher', input: { task: 'Lisbon' } }),
        child({ type: 'RUN_STARTED', threadId: 't', runId: 'child' }, { label: 'Fact checker', input: { claim: 'May is warm' } }),
        child({ type: 'RUN_FINISHED', threadId: 't', runId: 'child', result: { verdict: 'true' } }),
        envelope('outer', { type: 'RUN_FINISHED', threadId: 't', runId: 'outer', result: { headline: 'May' } }),
        { type: 'RUN_FINISHED', threadId: 't', runId: 'turn-1' },
    ]
}

describe('SubagentTray', () => {
    it('lists the latest turn’s runs with their status, and a chip opens one', () => {
        const onOpen = vi.fn()
        render(<SubagentTray store={newStore(scenarioLog())} onOpen={onOpen} />)

        const tray = screen.getByRole('region', { name: 'Sub-agents' })
        const summary = tray.querySelector('.agui-subagent-tray-summary')
        expect(summary?.textContent).toBe('1 done · 1 failed')
        expect(summary?.querySelector('[data-tone="failed"]')?.textContent).toBe(' · 1 failed')
        const chips = within(tray).getAllByRole('button', { name: /Researcher/ })
        expect(chips.map((chip) => chip.getAttribute('aria-label'))).toEqual([
            'Researcher, Find the best time of year to visit Lisbon, done',
            'Researcher, Find well-reviewed budget hotels in Alfama, failed',
        ])

        fireEvent.click(chips[1])
        expect(onOpen).toHaveBeenCalledWith('sub-hotels')
    })

    it('collapses to its summary', () => {
        render(<SubagentTray store={newStore(scenarioLog())} onOpen={() => {}} />)

        const head = screen.getByRole('button', { name: /Sub-agents/ })
        expect(head.getAttribute('aria-expanded')).toBe('true')
        fireEvent.click(head)

        expect(head.getAttribute('aria-expanded')).toBe('false')
        const chips = document.getElementById(head.getAttribute('aria-controls') ?? '')
        expect(chips?.hidden).toBe(true)
    })

    it('shows nothing for a turn that called no sub-agent, even after one that did', () => {
        const store = newStore(scenarioLog())
        const { container } = render(<SubagentTray store={store} onOpen={() => {}} />)
        expect(container.textContent).toContain('Sub-agents')

        act(() =>
            store.loadLog([
                ...scenarioLog(),
                { type: 'USER_MESSAGE', id: 'u2', content: 'thanks' },
                { type: 'RUN_STARTED', threadId: 'thread-demo', runId: 'run-2' },
                { type: 'RUN_FINISHED', threadId: 'thread-demo', runId: 'run-2' },
            ])
        )

        expect(container.textContent).toBe('')
    })

    it('follows a run live, from running to done', () => {
        const store = newStore([{ type: 'USER_MESSAGE', id: 'u1', content: 'go' }])
        render(<SubagentTray store={store} onOpen={() => {}} />)

        act(() => {
            store.ingest({ type: 'RUN_STARTED', threadId: 't', runId: 'turn' } as AguiEvent)
            store.ingest(envelope('r', { type: 'RUN_STARTED', threadId: 't', runId: 'r' }, { label: 'Researcher' }) as AguiEvent)
            store.flushBuffer()
        })
        expect(screen.getByText('1 running')).toBeTruthy()

        act(() => {
            store.ingest(envelope('r', { type: 'RUN_FINISHED', threadId: 't', runId: 'r', result: 'ok' }) as AguiEvent)
            store.flushBuffer()
        })
        expect(screen.getByText('1 done')).toBeTruthy()
    })
})

describe('SubagentPanel', () => {
    function panel(store: ChatStore, runIds: string[], handlers: Partial<Record<'onOpenNested' | 'onBack' | 'onClose', () => void>> = {}) {
        return render(
            <SubagentPanel
                store={store}
                runIds={runIds}
                shell={new ShellSurfaces()}
                onOpenNested={handlers.onOpenNested ?? (() => {})}
                onBack={handlers.onBack ?? (() => {})}
                onClose={handlers.onClose ?? (() => {})}
            />
        )
    }

    it('shows the open run’s detail under its title and brief', () => {
        panel(newStore(scenarioLog()), ['sub-season'])

        const dialog = screen.getByRole('dialog')
        expect(within(dialog).getAllByText('Researcher').length).toBeGreaterThan(0)
        expect(within(dialog).getAllByText('Find the best time of year to visit Lisbon').length).toBeGreaterThan(0)
        expect(within(dialog).getByText('Output')).toBeTruthy()
        expect(within(dialog).queryByRole('button', { name: /Back to/ })).toBeNull()
    })

    it('opens a run the shown run called, and goes back to the caller', () => {
        const onOpenNested = vi.fn()
        const onBack = vi.fn()
        const store = newStore(nestedLog())
        const { rerender } = panel(store, ['outer'], { onOpenNested, onBack })

        fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Open Fact checker' }))
        expect(onOpenNested).toHaveBeenCalledWith('child')

        rerender(
            <SubagentPanel
                store={store}
                runIds={['outer', 'child']}
                shell={new ShellSurfaces()}
                onOpenNested={onOpenNested}
                onBack={onBack}
                onClose={() => {}}
            />
        )
        const dialog = screen.getByRole('dialog')
        expect(within(dialog).getAllByText('Fact checker').length).toBeGreaterThan(0)
        fireEvent.click(within(dialog).getByRole('button', { name: '← Back to Researcher' }))
        expect(onBack).toHaveBeenCalledOnce()
    })

    it('says so when the run is no longer in the conversation', () => {
        panel(newStore(scenarioLog()), ['gone'])

        expect(screen.getByRole('status').textContent).toBe('This sub-agent run is no longer in the conversation.')
    })

    it('fills in as the run streams', async () => {
        const store = newStore([{ type: 'USER_MESSAGE', id: 'u1', content: 'go' }])
        act(() => {
            store.ingest({ type: 'RUN_STARTED', threadId: 't', runId: 'turn' } as AguiEvent)
            store.ingest(envelope('r', { type: 'RUN_STARTED', threadId: 't', runId: 'r' }, { label: 'Researcher' }) as AguiEvent)
            store.flushBuffer()
        })
        panel(store, ['r'])
        expect(screen.getByText('Starting…')).toBeTruthy()

        act(() => {
            store.ingest(envelope('r', { type: 'TEXT_MESSAGE_START', messageId: 'm', role: 'assistant' }) as AguiEvent)
            store.ingest(envelope('r', { type: 'TEXT_MESSAGE_CONTENT', messageId: 'm', delta: 'Looking into it' }) as AguiEvent)
            store.flushBuffer()
        })
        expect(screen.queryByText('Starting…')).toBeNull()
        await waitFor(() => expect(document.body.textContent).toContain('Looking into it'))
    })
})

// --- the widget, end to end --------------------------------------------------------------------------

function jsonResponse(body: unknown, status = 200) {
    return {
        ok: status >= 200 && status < 300,
        status,
        statusText: 'test',
        json: async () => body,
        clone: () => new Response(JSON.stringify(body), { status }),
    }
}

function sse(events: unknown[]) {
    const encoder = new TextEncoder()
    let index = 0
    return {
        ...jsonResponse({}),
        body: {
            getReader: () => ({
                read: async () =>
                    index < events.length
                        ? { done: false, value: encoder.encode(`data: ${JSON.stringify(events[index++])}\n\n`) }
                        : { done: true },
            }),
        },
    }
}

describe('ChatWidget', () => {
    it('shows a turn’s sub-agents in the tray and opens a run in the panel from a chip or its card', async () => {
        // The scenario's turn as the wire carries it: everything but the client's own user entry.
        const wire = scenarioLog().filter((entry) => entry.type !== 'USER_MESSAGE')
        vi.stubGlobal(
            'fetch',
            vi.fn(async (input: unknown, init?: RequestInit) => {
                const url = String(input)
                if (url.endsWith('/api/config')) return jsonResponse({})
                if (url.endsWith('/agui')) {
                    const { threadId, runId } = JSON.parse(String(init?.body))
                    return sse(wire.map(event => event.type === 'RUN_STARTED' || event.type === 'RUN_FINISHED'
                        ? { ...event, threadId, runId }
                        : event))
                }
                return jsonResponse({}, 404)
            })
        )
        Element.prototype.scrollTo = () => {}

        render(<ChatWidget url="http://test.local/agui" variant="embedded" />)
        fireEvent.change(await screen.findByLabelText('Message the agent'), { target: { value: 'Plan a trip to Lisbon' } })
        fireEvent.click(screen.getByRole('button', { name: 'Send' }))

        const tray = await screen.findByRole('region', { name: 'Sub-agents' })
        await waitFor(() => expect(within(tray).getByText('1 done')).toBeTruthy())

        fireEvent.click(within(tray).getByRole('button', { name: /Find well-reviewed budget hotels/ }))
        const dialog = await screen.findByRole('dialog')
        expect(within(dialog).getAllByText('Find well-reviewed budget hotels in Alfama').length).toBeGreaterThan(0)
        expect(dialog.textContent).toContain('503')

        // A card in the timeline opens the same panel, on its own run.
        const cards = document.querySelectorAll('.agui-subagent-run .agui-subagent-run-open')
        expect(cards).toHaveLength(2)
        fireEvent.click(cards[0])
        await waitFor(() =>
            expect(screen.getByRole('dialog').textContent).toContain('Late spring and early autumn')
        )
    })
})
