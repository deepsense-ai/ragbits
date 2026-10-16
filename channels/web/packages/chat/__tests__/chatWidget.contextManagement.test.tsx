import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useEffect } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatWidget } from '../src/ChatWidget'
import type { ChatPlugin, ChatPluginUiContext, SlashCommand } from '../src/plugins'

Element.prototype.scrollTo = () => {}

/**
 * The widget's side of context management (ADR 0157) and of several plugins sharing the slash
 * menu (ADR 0158): every plugin's commands reach the composer, and the gauge offers Compact only
 * where an app contributed `/compact`.
 */

const json = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), {
        status,
        headers: { 'content-type': 'application/json' },
    })

function commandsPlugin(name: string, commands: SlashCommand[]): ChatPlugin {
    return {
        name,
        Ui: ({ ctx }) => {
            const { setSlashCommands } = ctx
            useEffect(() => {
                setSlashCommands(commands)
                return () => setSlashCommands(undefined)
            }, [setSlashCommands])
            return null
        },
    }
}

function observePlugin() {
    let current: ChatPluginUiContext
    const plugin: ChatPlugin = {
        name: 'observe',
        Ui: ({ ctx }) => {
            current = ctx
            return null
        },
    }
    return { plugin, context: () => current }
}

const READING = {
    type: 'CUSTOM',
    name: 'ragbits.context_usage',
    value: { used_tokens: 150_000, budget_tokens: 180_000, window_tokens: 200_000, resolved: true },
} as const

const COMPACT = { name: 'compact', description: 'Compact the conversation.', hint: '[focus]' }
const SKILL = { name: 'weekly-status', description: 'A skill.' }

async function mount(plugins: ChatPlugin[]) {
    vi.stubGlobal(
        'fetch',
        vi.fn((url: string, init?: RequestInit) => {
            if (url.endsWith('/api/config')) return Promise.resolve(json({}))
            if (url.includes('/agui')) {
                // The run stays open: these tests read what was sent, not what came back.
                return new Promise<Response>((_resolve, reject) =>
                    init?.signal?.addEventListener('abort', () =>
                        reject(new DOMException('Aborted', 'AbortError'))
                    )
                )
            }
            return Promise.resolve(json({}))
        })
    )
    const observer = observePlugin()
    render(<ChatWidget url="/agui" variant="embedded" plugins={[observer.plugin, ...plugins]} />)
    await waitFor(() => expect(observer.context()).toBeDefined())
    const store = observer.context().store
    // A conversation reopened from history: no run open, the last reading is the gauge.
    act(() => store.append([{ type: 'USER_MESSAGE', id: 'u1', content: 'hello' }, READING]))
    return store
}

afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
})

describe('the widget with several plugins and a context reading', () => {
    it("offers every plugin's slash commands in the composer", async () => {
        await mount([commandsPlugin('app', [COMPACT]), commandsPlugin('skills', [SKILL])])
        fireEvent.change(screen.getByLabelText('Message the agent'), { target: { value: '/' } })
        const options = await screen.findAllByRole('option')
        expect(options.map((option) => option.textContent)).toEqual([
            expect.stringContaining('/compact'),
            expect.stringContaining('/weekly-status'),
        ])
    })

    it('shows the gauge and sends /compact from it when an app contributed the command', async () => {
        const store = await mount([commandsPlugin('app', [COMPACT])])
        expect(screen.getByText('83% context used')).toBeInTheDocument()
        fireEvent.click(await screen.findByRole('button', { name: 'Compact' }))
        const sent = store.getState().conversation.items.filter((item) => item.kind === 'user')
        expect(sent.at(-1)).toMatchObject({ text: '/compact' })
    })

    it('shows the gauge without Compact where no plugin contributed the command', async () => {
        await mount([commandsPlugin('skills', [SKILL])])
        expect(screen.getByText('83% context used')).toBeInTheDocument()
        expect(screen.queryByRole('button', { name: 'Compact' })).toBeNull()
    })

    it('disables Compact while a turn is running', async () => {
        await mount([commandsPlugin('app', [COMPACT])])
        fireEvent.click(await screen.findByRole('button', { name: 'Compact' }))
        await waitFor(() => expect(screen.getByRole('button', { name: 'Compact' })).toBeDisabled())
    })

    it('drops the gauge when the conversation is reset', async () => {
        const store = await mount([commandsPlugin('app', [COMPACT])])
        act(() => store.reset())
        expect(screen.queryByText(/context used/)).toBeNull()
    })
})

describe('a plugin that leaves the widget', () => {
    it('takes its slash commands along even when it never withdrew them', async () => {
        vi.stubGlobal('fetch', vi.fn(() => Promise.resolve(json({}))))
        const sticky: ChatPlugin = {
            name: 'sticky',
            Ui: ({ ctx }) => {
                const { setSlashCommands } = ctx
                useEffect(() => setSlashCommands([COMPACT]), [setSlashCommands])
                return null
            },
        }
        const skills = commandsPlugin('skills', [SKILL])
        const { rerender } = render(
            <ChatWidget url="/agui" variant="embedded" plugins={[sticky, skills]} />
        )
        const composer = await screen.findByLabelText('Message the agent')
        fireEvent.change(composer, { target: { value: '/' } })
        await waitFor(() => expect(screen.getAllByRole('option')).toHaveLength(2))

        rerender(<ChatWidget url="/agui" variant="embedded" plugins={[skills]} />)
        fireEvent.change(composer, { target: { value: '/w' } })
        fireEvent.change(composer, { target: { value: '/' } })

        await waitFor(() =>
            expect(screen.getAllByRole('option').map((option) => option.textContent)).toEqual([
                expect.stringContaining('/weekly-status'),
            ])
        )
    })
})
