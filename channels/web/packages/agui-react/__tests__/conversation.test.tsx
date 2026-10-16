import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { foldLog } from '@ragbits/agui'
import type { CustomItem, EventPlugin, TextItem } from '@ragbits/agui'
import { appendTimelineItem, sequenceKey } from '@ragbits/agui'
import { SCENARIOS, scenarioByKey } from '@ragbits/agui/fixtures'
import { AguiProvider, ConversationView } from '@ragbits/agui-react'

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
})

function itemsOf(key: string) {
    const fixture = scenarioByKey(key)
    if (!fixture) throw new Error(`no scenario: ${key}`)
    return foldLog(fixture.log).items
}

describe('ConversationView — a conversation is a pure function of its log', () => {
    it('renders every scenario fixture without throwing', () => {
        for (const fixture of SCENARIOS) {
            const { unmount } = render(
                <ConversationView items={foldLog(fixture.log).items} />
            )
            unmount()
        }
    })

    it('renders the planning scenario: plan tasks + tool calls + final text', () => {
        render(<ConversationView items={itemsOf('planning')} />)
        expect(screen.getByText('Make a plan')).toBeInTheDocument()
        expect(screen.getByText('Run the tests')).toBeInTheDocument()
        fireEvent.click(screen.getByRole('button', { name: /search_docs/ }))
        fireEvent.click(screen.getByRole('button', { name: /Show 2 earlier/ }))
        expect(screen.getByText('search_docs')).toBeInTheDocument()
        expect(screen.getByText('summarize')).toBeInTheDocument()
        expect(
            screen.getByText(/Plan complete - all three tasks finished/)
        ).toBeInTheDocument()
    })

    it('renders the subagents card: rows, summaries, and expandable findings', () => {
        const items = foldLog([
            { type: 'RUN_STARTED', threadId: 't', runId: 'r' },
            {
                type: 'ACTIVITY_SNAPSHOT',
                messageId: 'sub-1',
                activityType: 'SUBAGENTS',
                content: {
                    subagents: [
                        {
                            id: 'expert',
                            label: 'Expert reviews',
                            status: 'completed',
                            summary: '2 sources',
                            detail: {
                                praise: ['great battery'],
                                complaints: ['pricey'],
                                sources: ['https://rtings.com/headphones'],
                            },
                        },
                    ],
                },
            },
            { type: 'RUN_FINISHED', threadId: 't', runId: 'r' },
        ]).items
        render(<ConversationView items={items} />)
        expect(screen.getByText('Expert reviews')).toBeInTheDocument()
        expect(screen.getByText('2 sources')).toBeInTheDocument()
        // findings are present (inside a <details>) and the source renders as a link — labeled by
        // its hostname (spoof-resistant), while the href keeps the full URL.
        expect(screen.getByText('great battery')).toBeInTheDocument()
        expect(screen.getByText('pricey')).toBeInTheDocument()
        expect(screen.getByRole('link', { name: 'rtings.com' })).toHaveAttribute(
            'href',
            'https://rtings.com/headphones'
        )
    })

    it('wires confirmation buttons to the callback', () => {
        const fixture = scenarioByKey('confirmation')!
        const firstRun = fixture.log.slice(
            0,
            fixture.log.findIndex((e) => e.type === 'RUN_FINISHED') + 1
        )
        const onRespond = vi.fn()
        render(
            <ConversationView
                items={foldLog(firstRun).items}
                onRespondToConfirmation={onRespond}
            />
        )
        fireEvent.click(screen.getByRole('button', { name: /run delete_file/i }))
        expect(onRespond).toHaveBeenCalledWith('conf-1', true)
    })

    it('shows the decided state after a confirmation response', () => {
        render(<ConversationView items={itemsOf('confirmation')} />)
        expect(screen.getByText(/approved/i)).toBeInTheDocument()
        expect(
            screen.queryByRole('button', { name: /run delete_file/i })
        ).not.toBeInTheDocument()
    })

    it('renders the streaming caret only while a message streams', () => {
        const fixture = scenarioByKey('text')!
        const midStream = fixture.log.slice(0, 6)
        const { container, rerender } = render(
            <ConversationView items={foldLog(midStream).items} />
        )
        expect(container.querySelector('.agui-caret')).not.toBeNull()
        rerender(<ConversationView items={foldLog(fixture.log).items} />)
        expect(container.querySelector('.agui-caret')).toBeNull()
    })

    it('renders the escalation handoff card', () => {
        render(<ConversationView items={itemsOf('escalation')} />)
        expect(screen.getByText('tier2-support')).toBeInTheDocument()
        expect(screen.getByText(/routing to billing tier-2/i)).toBeInTheDocument()
    })

    it('surfaces run errors', () => {
        render(<ConversationView items={itemsOf('error')} />)
        expect(screen.getByText(/timed out after 30/)).toBeInTheDocument()
        expect(screen.getByText('provider_timeout')).toBeInTheDocument()
    })

    it('renders a produced artifact as a download link resolved against the asset base', () => {
        render(
            <AguiProvider assetBaseUrl="http://localhost:8100">
                <ConversationView items={itemsOf('artifact')} />
            </AguiProvider>
        )
        const link = screen.getByRole('link', { name: /q4-report\.md/ })
        expect(link).toHaveAttribute(
            'href',
            'http://localhost:8100/blobs/demo-report'
        )
        expect(link).toHaveAttribute('download', 'q4-report.md')
    })

    it('downloads a produced artifact through an authenticated fetch in bearer mode', async () => {
        // In embedded/bearer mode a plain <a href> navigation cannot carry Authorization, so the
        // block must fetch the bytes with the header and download the resulting object URL.
        const fetchMock = vi.fn(async () => ({
            ok: true,
            blob: async () => new Blob(['report']),
        }))
        vi.stubGlobal('fetch', fetchMock)
        const createObjectURL = vi.fn(() => 'blob:mock')
        // Subclass rather than spread: keep URL constructable (safeHref uses `new URL()`) while
        // adding the object-URL statics jsdom lacks.
        class StubURL extends URL {
            static createObjectURL = createObjectURL
            static revokeObjectURL = vi.fn()
        }
        vi.stubGlobal('URL', StubURL)
        vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})

        render(
            <AguiProvider
                assetBaseUrl="http://localhost:8100"
                assetHeaders={{ Authorization: 'Bearer tok' }}
            >
                <ConversationView items={itemsOf('artifact')} />
            </AguiProvider>
        )
        fireEvent.click(screen.getByRole('link', { name: /q4-report\.md/ }))

        await waitFor(() => expect(fetchMock).toHaveBeenCalled())
        expect(fetchMock).toHaveBeenCalledWith(
            'http://localhost:8100/blobs/demo-report',
            expect.objectContaining({
                headers: { Authorization: 'Bearer tok' },
                credentials: 'include',
            })
        )
        expect(createObjectURL).toHaveBeenCalled()
    })

    it('renders an uploaded attachment as a chip on the user message', () => {
        render(<ConversationView items={itemsOf('upload')} />)
        expect(screen.getByText('notes.md')).toBeInTheDocument()
    })
})

describe('extensibility — AguiProvider renderers', () => {
    it('renders an unknown CUSTOM event with a registered custom renderer (no plugin needed)', () => {
        const items = foldLog([
            { type: 'CUSTOM', name: 'myapp.chart', value: { points: 3 } },
        ]).items
        render(
            <AguiProvider
                renderers={{
                    custom: {
                        'myapp.chart': ({ item }: { item: CustomItem }) => (
                            <p>
                                chart with{' '}
                                {(item.data as { points: number }).points}{' '}
                                points
                            </p>
                        ),
                    },
                }}
            >
                <ConversationView items={items} />
            </AguiProvider>
        )
        expect(screen.getByText('chart with 3 points')).toBeInTheDocument()
    })

    it('renders plugin-produced custom items via the same registry', () => {
        const plugin: EventPlugin = {
            name: 'myapp.chart',
            reduce: (conv, event) =>
                appendTimelineItem(conv, {
                    kind: 'custom',
                    key: sequenceKey(conv, 'chart'),
                    name: 'myapp.chart',
                    data: (event as { value?: unknown }).value,
                }),
        }
        const items = foldLog(
            [{ type: 'CUSTOM', name: 'myapp.chart', value: { points: 5 } }],
            undefined,
            [plugin]
        ).items
        render(
            <AguiProvider
                renderers={{
                    custom: {
                        'myapp.chart': ({ item }: { item: CustomItem }) => (
                            <p>
                                chart with{' '}
                                {(item.data as { points: number }).points}{' '}
                                points
                            </p>
                        ),
                    },
                }}
            >
                <ConversationView items={items} />
            </AguiProvider>
        )
        expect(screen.getByText('chart with 5 points')).toBeInTheDocument()
    })

    it('falls back to the visible labeled block when no renderer is registered', () => {
        const items = foldLog([
            { type: 'CUSTOM', name: 'someone.else', value: { a: 1 } },
        ]).items
        render(<ConversationView items={items} />)
        expect(screen.getByText('someone.else')).toBeInTheDocument()
    })

    it('lets blocks overrides reskin built-in kinds', () => {
        const items = foldLog([
            { type: 'TEXT_MESSAGE_CHUNK', messageId: 'm1', delta: 'hello' },
        ]).items
        render(
            <AguiProvider
                renderers={{
                    blocks: {
                        text: ({ item }: { item: TextItem }) => (
                            <p>OVERRIDDEN: {item.text}</p>
                        ),
                    },
                }}
            >
                <ConversationView items={items} />
            </AguiProvider>
        )
        expect(screen.getByText('OVERRIDDEN: hello')).toBeInTheDocument()
    })
})
