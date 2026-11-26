/**
 * The turn-selection seam through the real widget: what `ctx.setSelection` does to the timeline,
 * and when the widget ends it on its own. A plugin owns the set; these tests only press its button.
 */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { ChatStore, LogEntry } from '@ragbits/agui'
import { AguiProvider, ConversationView } from '@ragbits/agui-react'
import type { BlockProps, TurnSelectionApi } from '@ragbits/agui-react'
import { ChatWidget } from '../src/ChatWidget'
import type { ChatPlugin, ChatPluginUiContext } from '../src/plugins'

Element.prototype.scrollTo = () => {}

const json = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
})

const TRANSCRIPT: LogEntry[] = [
    { type: 'USER_MESSAGE', id: 'm1', content: 'first question' },
    { type: 'RUN_STARTED', threadId: 't1', runId: 'r1' },
    { type: 'TEXT_MESSAGE_START', messageId: 'a1' },
    { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a1', delta: 'first answer' },
    { type: 'TEXT_MESSAGE_END', messageId: 'a1' },
    { type: 'RUN_FINISHED', threadId: 't1', runId: 'r1' },
]

const API: TurnSelectionApi = { active: true, onToggle: () => {} }

/** A plugin whose only UI is a button that starts selection mode and one that ends it. */
function pickerPlugin(name = 'picker') {
    const seen: { ctx?: ChatPluginUiContext } = {}
    const onEnd = vi.fn()
    const plugin: ChatPlugin = {
        name,
        Ui: ({ ctx }) => {
            seen.ctx = ctx
            return (
                <>
                    <button type="button" onClick={() => ctx.setSelection({ api: API, selected: new Set(['m1']), onEnd })}>
                        start {name}
                    </button>
                    <button type="button" onClick={() => ctx.setSelection(undefined)}>
                        end {name}
                    </button>
                </>
            )
        },
    }
    return { plugin, ctx: () => seen.ctx!, onEnd }
}

function stubFetch(extra: (url: string) => Response | undefined = () => undefined) {
    vi.stubGlobal(
        'fetch',
        vi.fn(async (url: string) => {
            const answered = extra(url)
            if (answered) return answered
            if (url.endsWith('/api/config')) return json({})
            return json({ conversations: [] })
        })
    )
}

async function widgetWithTranscript(plugins: ChatPlugin[]) {
    render(<ChatWidget url="/agui" variant="embedded" plugins={plugins} />)
    await screen.findByRole('textbox')
    return plugins
}

const showTranscript = async (store: ChatStore) => {
    await act(async () => store.loadLog(TRANSCRIPT))
    await screen.findByText('first question')
}

describe('ctx.setSelection', () => {
    it('puts the timeline into selection mode with the set the plugin holds', async () => {
        stubFetch()
        const picker = pickerPlugin()
        await widgetWithTranscript([picker.plugin])
        await showTranscript(picker.ctx().store)
        expect(screen.queryAllByRole('checkbox')).toHaveLength(0)

        fireEvent.click(screen.getByText('start picker'))
        expect(screen.getByRole('checkbox', { name: /first question/ })).toBeChecked()

        fireEvent.click(screen.getByText('end picker'))
        expect(screen.queryAllByRole('checkbox')).toHaveLength(0)
        // The plugin ended it itself, so it is not told about what it did.
        expect(picker.onEnd).not.toHaveBeenCalled()
    })

    it('lets the chrome around the transcript recede while it is selecting', async () => {
        stubFetch()
        const picker = pickerPlugin()
        const { container } = render(<ChatWidget url="/agui" variant="full" plugins={[picker.plugin]} />)
        await screen.findByRole('textbox')
        await showTranscript(picker.ctx().store)
        const recedes = () => Array.from(container.querySelectorAll<HTMLElement>('.agui-recede'))
        const isInert = (el: HTMLElement) => el.inert === true
        expect(recedes().length).toBeGreaterThan(0)
        expect(container.querySelector('[data-selecting]')).toBeNull()
        expect(recedes().some(isInert)).toBe(false)

        fireEvent.click(screen.getByText('start picker'))
        expect(container.querySelector('[data-selecting]')).not.toBeNull()
        expect(recedes().every(isInert)).toBe(true)
        expect(isInert(screen.getByText('end picker').closest('.agui-recede') ?? document.body)).toBe(false)

        fireEvent.click(screen.getByText('end picker'))
        expect(container.querySelector('[data-selecting]')).toBeNull()
        expect(recedes().some(isInert)).toBe(false)
    })

    it('belongs to one plugin: the last to set it wins, and only its holder can end it', async () => {
        stubFetch()
        const first = pickerPlugin('first')
        const second = pickerPlugin('second')
        await widgetWithTranscript([first.plugin, second.plugin])
        await showTranscript(first.ctx().store)

        fireEvent.click(screen.getByText('start first'))
        fireEvent.click(screen.getByText('start second'))
        fireEvent.click(screen.getByText('end first'))
        expect(screen.getAllByRole('checkbox')).toHaveLength(1)

        fireEvent.click(screen.getByText('end second'))
        expect(screen.queryAllByRole('checkbox')).toHaveLength(0)
    })

    it('ends when the conversation changes', async () => {
        stubFetch()
        const picker = pickerPlugin()
        await widgetWithTranscript([picker.plugin])
        await showTranscript(picker.ctx().store)
        fireEvent.click(screen.getByText('start picker'))
        expect(screen.getAllByRole('checkbox')).toHaveLength(1)

        expect(picker.onEnd).not.toHaveBeenCalled()

        fireEvent.click(screen.getByRole('button', { name: /new chat/i }))
        await showTranscript(picker.ctx().store)
        expect(screen.queryAllByRole('checkbox')).toHaveLength(0)
        expect(picker.onEnd).toHaveBeenCalledTimes(1)
    })

    it('ends when the user signs out', async () => {
        stubFetch((url) => {
            if (url.endsWith('/api/config')) return json({ authentication: { enabled: true, providers: [{ name: 'google', display_name: 'Google', kind: 'redirect' }] } })
            if (url.endsWith('/api/auth/user')) return json({ user_id: 'u1' })
            if (url.endsWith('/api/auth/logout')) return json({})
            return undefined
        })
        const picker = pickerPlugin()
        render(<ChatWidget url="/agui" variant="full" plugins={[picker.plugin]} />)
        await screen.findByRole('textbox')
        await showTranscript(picker.ctx().store)
        fireEvent.click(screen.getByText('start picker'))
        expect(screen.getAllByRole('checkbox')).toHaveLength(1)

        fireEvent.click(screen.getByRole('button', { name: 'Sign out' }))
        await screen.findByRole('textbox')
        await showTranscript(picker.ctx().store)
        expect(screen.queryAllByRole('checkbox')).toHaveLength(0)
        expect(picker.onEnd).toHaveBeenCalledTimes(1)
    })

    it('is inert in a read-only conversation', async () => {
        stubFetch((url) => {
            if (url.includes('/api/share-links/')) return json({ conversation_id: 'c1' })
            if (url.includes('/api/conversations/')) {
                return json({
                    turns: [{ user: { message_id: 'm1', content: 'a shared question' }, events: [] }],
                    feedback: {},
                    owned: false,
                    permission: 'read',
                })
            }
            return undefined
        })
        const picker = pickerPlugin()
        render(<ChatWidget url="/agui" variant="embedded" shareToken="tok" plugins={[picker.plugin]} />)
        await screen.findByText('a shared question')
        await waitFor(() => expect(picker.ctx().readOnly).toBe(true))

        fireEvent.click(screen.getByText('start picker'))
        expect(screen.queryAllByRole('checkbox')).toHaveLength(0)
        // Refused, and the plugin is told, so its bar does not stand over a transcript with no boxes.
        expect(picker.onEnd).toHaveBeenCalledTimes(1)
    })

    it('ends when the plugin that holds it leaves the active list', async () => {
        stubFetch()
        const picker = pickerPlugin()
        const { rerender } = render(<ChatWidget url="/agui" variant="embedded" plugins={[picker.plugin]} />)
        await screen.findByRole('textbox')
        await showTranscript(picker.ctx().store)
        fireEvent.click(screen.getByText('start picker'))
        expect(screen.getAllByRole('checkbox')).toHaveLength(1)

        rerender(<ChatWidget url="/agui" variant="embedded" plugins={[]} />)
        expect(screen.queryAllByRole('checkbox')).toHaveLength(0)
        expect(picker.onEnd).toHaveBeenCalledTimes(1)
        rerender(<ChatWidget url="/agui" variant="embedded" plugins={[picker.plugin]} />)
        expect(screen.queryAllByRole('checkbox')).toHaveLength(0)
    })
})

describe('ctx.renderers', () => {
    it('lets a plugin view render items with the app’s own blocks', async () => {
        stubFetch()
        const Mine = ({ item }: BlockProps) => <p>{item.kind === 'text' ? `mine: ${item.text}` : null}</p>
        const app: ChatPlugin = { name: 'app', renderers: { blocks: { text: Mine } } }
        const viewer: ChatPlugin = {
            name: 'viewer',
            Ui: ({ ctx }) => (
                <aside aria-label="preview">
                    <AguiProvider renderers={ctx.renderers}>
                        <ConversationView
                            items={[{ kind: 'text', key: 'text:p', messageId: 'p', text: 'preview', streaming: false }]}
                        />
                    </AguiProvider>
                </aside>
            ),
        }
        render(<ChatWidget url="/agui" variant="embedded" plugins={[app, viewer]} />)
        expect(await screen.findByText('mine: preview')).toBeInTheDocument()
    })

    it('is undefined when no active plugin brings a renderer', async () => {
        stubFetch()
        const picker = pickerPlugin()
        await widgetWithTranscript([picker.plugin])
        expect(picker.ctx().renderers).toBeUndefined()
    })
})
