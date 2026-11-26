/**
 * The message-actions seam through the real widget: what `ctx.setMessageActions` puts beside the
 * answers, how several plugins share it, and when the widget drops a plugin's list on its own.
 */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useEffect } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { ChatStore, LogEntry } from '@ragbits/agui'
import type { MessageActionItem } from '@ragbits/agui-react'
import { ChatWidget } from '../src/ChatWidget'
import { mergeMessageActions, type ChatPlugin, type ChatPluginUiContext } from '../src/plugins'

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

const action = (label: string, onSelect: (id: string) => void = () => {}): MessageActionItem => ({
    id: 'act',
    label,
    icon: 'flag',
    onSelect,
})

/** A plugin whose only UI is buttons that add and withdraw one action named after it. */
function actingPlugin(name: string, onSelect?: (id: string) => void) {
    const seen: { ctx?: ChatPluginUiContext } = {}
    const mine = [action(`${name} action`, onSelect)]
    const plugin: ChatPlugin = {
        name,
        Ui: ({ ctx }) => {
            seen.ctx = ctx
            return (
                <>
                    <button type="button" onClick={() => ctx.setMessageActions(mine)}>
                        add {name}
                    </button>
                    <button type="button" onClick={() => ctx.setMessageActions(undefined)}>
                        withdraw {name}
                    </button>
                </>
            )
        },
    }
    return { plugin, ctx: () => seen.ctx! }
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

const showTranscript = async (store: ChatStore) => {
    await act(async () => store.loadLog(TRANSCRIPT))
    await screen.findByText('first question')
}
const actionNamed = (name: string) => screen.queryAllByRole('button', { name })

async function widget(plugins: ChatPlugin[], ctx: () => ChatPluginUiContext) {
    render(<ChatWidget url="/agui" variant="embedded" plugins={plugins} />)
    await screen.findByRole('textbox')
    await showTranscript(ctx().store)
}

describe('ctx.setMessageActions', () => {
    it('adds nothing to the timeline until a plugin contributes', async () => {
        stubFetch()
        const one = actingPlugin('one')
        await widget([one.plugin], one.ctx)
        expect(document.querySelector('.agui-actions')).toBeNull()
    })

    it('puts the action on the finished answer, with no feedback plugin, and withdraws it', async () => {
        stubFetch()
        const onSelect = vi.fn()
        const one = actingPlugin('one', onSelect)
        await widget([one.plugin], one.ctx)

        fireEvent.click(screen.getByText('add one'))
        fireEvent.click(screen.getByRole('button', { name: 'one action' }))
        expect(onSelect).toHaveBeenCalledExactlyOnceWith('a1')

        fireEvent.click(screen.getByText('withdraw one'))
        expect(actionNamed('one action')).toHaveLength(0)
    })

    it('shows every plugin’s actions, in plugin order, and one plugin withdrawing keeps the other’s', async () => {
        stubFetch()
        const first = actingPlugin('first')
        const second = actingPlugin('second')
        await widget([first.plugin, second.plugin], first.ctx)

        fireEvent.click(screen.getByText('add second'))
        fireEvent.click(screen.getByText('add first'))
        const labels = () =>
            Array.from(document.querySelectorAll('.agui-actions button')).map((button) => button.getAttribute('aria-label'))
        expect(labels()).toEqual(['first action', 'second action'])

        fireEvent.click(screen.getByText('withdraw first'))
        expect(labels()).toEqual(['second action'])
    })

    it('ends when the conversation changes', async () => {
        stubFetch()
        const one = actingPlugin('one')
        await widget([one.plugin], one.ctx)
        fireEvent.click(screen.getByText('add one'))
        expect(actionNamed('one action')).toHaveLength(1)

        fireEvent.click(screen.getByRole('button', { name: /new chat/i }))
        await showTranscript(one.ctx().store)
        expect(actionNamed('one action')).toHaveLength(0)
    })

    it('shows a list a plugin contributes again for the next conversation', async () => {
        stubFetch()
        const seen: { ctx?: ChatPluginUiContext } = {}
        const mine = [action('again action')]
        const plugin: ChatPlugin = {
            name: 'again',
            Ui: ({ ctx }) => {
                seen.ctx = ctx
                // The documented way to keep actions across conversations: contribute on every ctx.
                useEffect(() => ctx.setMessageActions(mine), [ctx])
                return null
            },
        }
        await widget([plugin], () => seen.ctx!)
        await waitFor(() => expect(actionNamed('again action')).toHaveLength(1))

        fireEvent.click(screen.getByRole('button', { name: /new chat/i }))
        await showTranscript(seen.ctx!.store)
        await waitFor(() => expect(actionNamed('again action')).toHaveLength(1))
    })

    it('ends when the user signs out', async () => {
        stubFetch((url) => {
            if (url.endsWith('/api/config')) return json({ authentication: { enabled: true, providers: [{ name: 'google', display_name: 'Google', kind: 'redirect' }] } })
            if (url.endsWith('/api/auth/user')) return json({ user_id: 'u1' })
            if (url.endsWith('/api/auth/logout')) return json({})
            return undefined
        })
        const one = actingPlugin('one')
        render(<ChatWidget url="/agui" variant="full" plugins={[one.plugin]} />)
        await screen.findByRole('textbox')
        await showTranscript(one.ctx().store)
        fireEvent.click(screen.getByText('add one'))
        expect(actionNamed('one action')).toHaveLength(1)

        fireEvent.click(screen.getByRole('button', { name: 'Sign out' }))
        await screen.findByRole('textbox')
        await showTranscript(one.ctx().store)
        expect(actionNamed('one action')).toHaveLength(0)
    })

    it('is inert in a read-only conversation', async () => {
        stubFetch((url) => {
            if (url.includes('/api/share-links/')) return json({ conversation_id: 'c1' })
            if (url.includes('/api/conversations/')) {
                return json({
                    turns: [
                        {
                            user: { message_id: 'm1', content: 'a shared question' },
                            events: [
                                { type: 'TEXT_MESSAGE_START', messageId: 'a1' },
                                { type: 'TEXT_MESSAGE_CONTENT', messageId: 'a1', delta: 'a shared answer' },
                                { type: 'TEXT_MESSAGE_END', messageId: 'a1' },
                            ],
                        },
                    ],
                    feedback: {},
                    owned: false,
                    permission: 'read',
                })
            }
            return undefined
        })
        const one = actingPlugin('one')
        render(<ChatWidget url="/agui" variant="embedded" shareToken="tok" plugins={[one.plugin]} />)
        await screen.findByText('a shared answer')
        await waitFor(() => expect(one.ctx().readOnly).toBe(true))

        fireEvent.click(screen.getByText('add one'))
        expect(actionNamed('one action')).toHaveLength(0)
    })

    it('ends when the plugin leaves the active list, and does not come back with it', async () => {
        stubFetch()
        const one = actingPlugin('one')
        const { rerender } = render(<ChatWidget url="/agui" variant="embedded" plugins={[one.plugin]} />)
        await screen.findByRole('textbox')
        await showTranscript(one.ctx().store)
        fireEvent.click(screen.getByText('add one'))
        expect(actionNamed('one action')).toHaveLength(1)

        rerender(<ChatWidget url="/agui" variant="embedded" plugins={[]} />)
        expect(actionNamed('one action')).toHaveLength(0)
        rerender(<ChatWidget url="/agui" variant="embedded" plugins={[one.plugin]} />)
        expect(actionNamed('one action')).toHaveLength(0)
    })
})

describe('refreshing what isVisible says', () => {
    it('asks isVisible again when the plugin hands in the same list again', async () => {
        stubFetch()
        const hidden = new Set<string>()
        const seen: { ctx?: ChatPluginUiContext } = {}
        const mine: MessageActionItem[] = [{ ...action('pin action'), isVisible: (id) => !hidden.has(id) }]
        const plugin: ChatPlugin = {
            name: 'pinner',
            Ui: ({ ctx }) => {
                seen.ctx = ctx
                return (
                    <button type="button" onClick={() => ctx.setMessageActions(mine)}>
                        contribute
                    </button>
                )
            },
        }
        await widget([plugin], () => seen.ctx!)
        fireEvent.click(screen.getByText('contribute'))
        expect(actionNamed('pin action')).toHaveLength(1)

        hidden.add('a1')
        fireEvent.click(screen.getByText('contribute'))
        expect(actionNamed('pin action')).toHaveLength(0)
    })
})

describe('a setter kept from the last conversation', () => {
    it('adds nothing to the next one', async () => {
        stubFetch()
        const one = actingPlugin('one')
        await widget([one.plugin], one.ctx)
        const stale = one.ctx().setMessageActions

        fireEvent.click(screen.getByRole('button', { name: /new chat/i }))
        await showTranscript(one.ctx().store)
        act(() => stale([action('late action')]))
        expect(actionNamed('late action')).toHaveLength(0)
    })
})

describe('mergeMessageActions', () => {
    it('namespaces ids by plugin, follows plugin order and is undefined when empty', () => {
        const a = { id: 'report', label: 'A', onSelect: () => {} }
        const b = { id: 'report', label: 'B', onSelect: () => {} }
        const merged = mergeMessageActions(['x', 'y', 'z'], { y: [b], x: [a] })
        expect(merged?.map((item) => item.id)).toEqual(['x:report', 'y:report'])
        expect(mergeMessageActions(['x'], {})).toBeUndefined()
        expect(mergeMessageActions(['x'], { gone: [a] })).toBeUndefined()
    })

    it('hands back the same objects when merged again, so no row re-renders', () => {
        const a = { id: 'report', label: 'A', onSelect: () => {} }
        const b = { id: 'pin', label: 'B', onSelect: () => {} }
        const first = mergeMessageActions(['x', 'y'], { x: [a], y: [b] })
        const again = mergeMessageActions(['x', 'y'], { x: [a], y: [b] })
        expect(again).not.toBe(first)
        expect(again?.[0]).toBe(first?.[0])
        expect(again?.[1]).toBe(first?.[1])
        // The same action under another plugin is that plugin's own copy.
        expect(mergeMessageActions(['z'], { z: [a] })?.[0].id).toBe('z:report')
    })

    it('reads only what was contributed, whatever a plugin is called', () => {
        expect(mergeMessageActions(['constructor', 'toString', '__proto__'], {})).toBeUndefined()
    })
})
