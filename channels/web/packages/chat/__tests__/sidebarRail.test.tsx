/**
 * The sidebar rail: conversations and plugin sections share ONE bordered column.
 *
 * Before this, the widget rendered its history `<aside>` and then a slot next to it into which a
 * plugin portalled a second `<aside>` — with both open the app showed two 16rem bordered columns
 * side by side. What's guarded here is that there is exactly one, that the conversation list and
 * the plugin section land in their respective halves of it, and that one toggle at the rail's head
 * collapses the whole thing to an icon strip (ADR 0230).
 */
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { createPortal } from 'react-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ChatWidget } from '../src/ChatWidget'
import type { ChatPlugin } from '../src/plugins'

// jsdom implements no scrolling; the follow-the-stream effect calls scrollTo on mount.
Element.prototype.scrollTo = () => {}

const AGUI_URL = 'http://api.test/agui'
const SIDEBAR_PREF_KEY = 'agui.sidebar'
const stored = new Map<string, string>()
const storage = {
    getItem: (key: string) => stored.get(key) ?? null,
    setItem: (key: string, value: string) => stored.set(key, value),
    removeItem: (key: string) => stored.delete(key),
    clear: () => stored.clear(),
}

const json = (body: unknown) =>
    new Response(JSON.stringify(body), {
        status: 200,
        headers: { 'content-type': 'application/json' },
    })

function stubFetch() {
    vi.stubGlobal(
        'fetch',
        vi.fn(async (input: RequestInfo | URL) => {
            const url = input.toString()
            // The permissions feature on, and this caller holding the preview scope, so the
            // widget's own workspace entries are shown (they are gated on it).
            if (url.endsWith('/api/config')) return json({ features: { permissions: { enabled: true, admin_scope: 'permissions:admin' } } })
            if (url.endsWith('/api/permissions/me')) return json({ scopes: ['ui:preview'], roles: [], admin: false })
            if (url.includes('/api/conversations')) {
                return json({
                    conversations: [
                        { conversation_id: 'c1', title: 'Tokyo trip', owned: true },
                    ],
                })
            }
            throw new Error(`unexpected fetch: ${url}`)
        })
    )
}

/** jsdom ships no `matchMedia`; the widget reads it to decide whether the rail fits. */
function stubViewport(wide: boolean | 'medium') {
    // `medium`: wide enough for the header's centre slot (640px), too narrow for the rail (1024px).
    if (wide === 'medium') {
        vi.stubGlobal(
            'matchMedia',
            vi.fn((query: string) => ({
                matches: !query.includes('1024px'),
                addEventListener: () => {},
                removeEventListener: () => {},
            }))
        )
        return
    }
    vi.stubGlobal(
        'matchMedia',
        vi.fn(() => ({
            matches: wide,
            addEventListener: () => {},
            removeEventListener: () => {},
        }))
    )
}

/** Counts how often a plugin was handed a live slot — i.e. how often it would have done work. */
const mounted = vi.fn()

/** Stands in for the connections plugin: portals a bare section into the rail's slot. */
const sectionPlugin: ChatPlugin = {
    name: 'rail-probe',
    Ui: ({ ctx }) => {
        if (!ctx.slots.sidebar) return null
        mounted()
        return createPortal(<p>a plugin section</p>, ctx.slots.sidebar)
    },
}

const renderWidget = () =>
    render(
        <ChatWidget
            url={AGUI_URL}
            token="embed-token"
            variant="full"
            plugins={[sectionPlugin]}
        />
    )

beforeEach(() => {
    vi.stubGlobal('localStorage', storage)
    localStorage.setItem(SIDEBAR_PREF_KEY, '1')
    mounted.mockClear()
    stubViewport(true)
    stubFetch()
})

afterEach(() => {
    cleanup()
    localStorage.clear()
    vi.unstubAllGlobals()
})

describe('sidebar rail', () => {
    it('puts conversations and the plugin section in one column', async () => {
        const { container } = renderWidget()

        await screen.findByText('a plugin section')
        await screen.findByText('Tokyo trip')

        const rails = container.querySelectorAll('.agui-rail')
        expect(rails).toHaveLength(1)

        // Each half holds what it should — the plugin below the conversations, not beside them.
        const rail = rails[0]
        expect(rail.querySelector('.agui-rail-main')).toContainElement(
            screen.getByText('Tokyo trip')
        )
        expect(rail.querySelector('.agui-rail-foot')).toContainElement(
            screen.getByText('a plugin section')
        )
    })

    it('collapses to an icon strip that keeps the workspace and drops the conversations', async () => {
        const { container } = renderWidget()
        await screen.findByText('Tokyo trip')

        // The toggle lives at the rail's head now, not in the header.
        expect(container.querySelector('.agui-header')).not.toContainElement(
            screen.getByRole('button', { name: 'Collapse sidebar' })
        )
        fireEvent.click(screen.getByRole('button', { name: 'Collapse sidebar' }))

        await waitFor(() => expect(screen.queryByText('Tokyo trip')).not.toBeInTheDocument())
        expect(container.querySelector('.agui-rail')).toHaveAttribute('data-collapsed')
        expect(screen.getByText('a plugin section')).toBeInTheDocument()
        expect(localStorage.getItem(SIDEBAR_PREF_KEY)).toBe('0')

        fireEvent.click(screen.getByRole('button', { name: 'Expand sidebar' }))
        expect(await screen.findByText('Tokyo trip')).toBeInTheDocument()
        expect(container.querySelector('.agui-rail')).not.toHaveAttribute('data-collapsed')
    })

    it('starts collapsed when no preference is stored', async () => {
        localStorage.clear()
        const { container } = renderWidget()
        await screen.findByText('a plugin section')
        expect(container.querySelector('.agui-rail')).toHaveAttribute('data-collapsed')
        expect(screen.queryByText('Tokyo trip')).not.toBeInTheDocument()
    })

    it('does not mount the rail — or its plugins — on a narrow viewport', async () => {
        // The rail used to be hidden with `display: none`, which still mounted the sections
        // inside it: a connections panel that mounts fetches, so a phone paid for an
        // authenticated round-trip to populate a column it could never show.
        stubViewport(false)
        const { container } = renderWidget()

        await waitFor(() =>
            expect(fetch).toHaveBeenCalledWith(
                expect.stringContaining('/api/config'),
                expect.anything()
            )
        )
        expect(container.querySelector('.agui-rail')).toBeNull()
        expect(mounted).not.toHaveBeenCalled()
    })

    it('shows the conversation, not the list, when a stored preference meets a narrow window', async () => {
        // `agui.sidebar` is set by `beforeEach`. At rail width it means "keep the column open"; here
        // there is no column to keep, and honouring it would open a narrow window onto the
        // conversation list instead of the conversation.
        stubViewport(false)
        const { container } = renderWidget()

        await screen.findByRole('button', { name: 'Toggle sidebar' })
        expect(container.querySelector('.agui-history-panel')).toBeNull()
        expect(container.querySelector('.agui-rail')).toBeNull()
    })

    it('offers the history as a panel where the rail does not fit', async () => {
        // The gap this closes: the toggle used to be withheld wherever the rail could not fit, and
        // the panel branch was for the embedded variant only — so a narrow full-variant window had
        // no route to its conversations at all.
        stubViewport(false)
        const { container } = renderWidget()

        fireEvent.click(await screen.findByRole('button', { name: 'Toggle sidebar' }))

        expect(await screen.findByText('Tokyo trip')).toBeInTheDocument()
        expect(container.querySelector('.agui-history-panel')).not.toBeNull()
        // The panel replaces the conversation rather than standing beside it, and it carries no
        // plugin slot — which is what makes it safe where the rail is not.
        expect(container.querySelector('.agui-rail')).toBeNull()
        expect(mounted).not.toHaveBeenCalled()
    })

    it('renders no rail at all in the embedded variant', async () => {
        const { container } = render(
            <ChatWidget
                url={AGUI_URL}
                token="embed-token"
                variant="embedded"
                plugins={[sectionPlugin]}
            />
        )
        await waitFor(() =>
            expect(container.querySelector('.agui-rail')).toBeNull()
        )
        expect(screen.queryByText('a plugin section')).not.toBeInTheDocument()
    })
    describe('the three homes (ADR 0142)', () => {
        it("keeps the session chrome in the account row at the rail's foot, out of the header (ADR 0230)", async () => {
            const { container } = renderWidget()
            await screen.findByText('a plugin section')

            const theme = screen.getByRole('button', { name: /cycle theme/i })
            expect(container.querySelector('.agui-rail .agui-account')).toContainElement(theme)
            expect(container.querySelector('.agui-header')).not.toContainElement(theme)
            // A row of its own, not an entry among the workspace list's.
            expect(container.querySelector('.agui-rail-foot')).not.toContainElement(theme)
        })

        it('moves the account row into the overflow menu where there is no rail', async () => {
            stubViewport(false)
            const { container } = renderWidget()
            await screen.findByTestId('placeholder-scheduled-tasks')
            const theme = screen.getByRole('button', { name: /cycle theme/i })
            expect(container.querySelector('.agui-menu-panel')).toContainElement(theme)
        })

        it("lists the widget's own workspace entries after the plugins' in the rail foot", async () => {
            const { container } = renderWidget()
            const section = await screen.findByText('a plugin section')

            const foot = container.querySelector('.agui-rail-foot')!
            // Shown once the caller's scopes are read.
            const tasks = await screen.findByTestId('placeholder-scheduled-tasks')
            expect(foot).toContainElement(tasks)
            // Plugins first, then the widget's own.
            expect(section.compareDocumentPosition(tasks) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
        })

        it('mirrors the workspace entries into the header overflow menu on a narrow viewport', async () => {
            stubViewport(false)
            const { container } = renderWidget()
            const tasks = await screen.findByTestId('placeholder-scheduled-tasks')
            expect(container.querySelector('.agui-menu-panel')).toContainElement(tasks)
            expect(container.querySelector('.agui-rail')).toBeNull()
        })
    })

    describe('header centre slot', () => {
        /** Stands in for the search plugin: a trigger in the header's centre, a workspace entry
         *  where the widget mounts no centre slot. */
        const centrePlugin: ChatPlugin = {
            name: 'centre-probe',
            Ui: ({ ctx }) =>
                (ctx.slots.navigation ?? ctx.slots.headerCenter)
                    ? createPortal(<button type="button">centre trigger</button>, (ctx.slots.navigation ?? ctx.slots.headerCenter)!)
                    : ctx.slots.sidebar ?? ctx.slots.menu
                      ? createPortal(<p>workspace fallback</p>, (ctx.slots.sidebar ?? ctx.slots.menu)!)
                      : null,
        }

        it("gives way to the rail's navigation slot where the rail is up", async () => {
            const { container } = render(
                <ChatWidget url={AGUI_URL} token="embed-token" variant="full" plugins={[centrePlugin]} />
            )
            const trigger = await screen.findByText('centre trigger')
            expect(container.querySelector('.agui-rail [data-chat-slot="navigation"]')).toContainElement(trigger)
            expect(container.querySelector('[data-chat-slot="header-center"]')).toBeNull()
        })

        it('sits between the title and the action cluster of the full header', async () => {
            stubViewport('medium')
            const { container } = render(
                <ChatWidget url={AGUI_URL} token="embed-token" variant="full" plugins={[centrePlugin]} />
            )
            const trigger = await screen.findByText('centre trigger')
            const slot = container.querySelector('[data-chat-slot="header-center"]')
            expect(slot).toContainElement(trigger)
            const header = container.querySelector('header')!
            const order = Array.from(header.querySelectorAll('.agui-header-title, .agui-header-center, .agui-header-actions-cluster')).map((el) => el.className.split(' ')[0])
            expect(order).toEqual(['agui-header-title', 'agui-header-center', 'agui-header-actions-cluster'])
            expect(screen.queryByText('workspace fallback')).not.toBeInTheDocument()
        })

        it('is not mounted on a narrow viewport — the plugin falls back to the menu', async () => {
            stubViewport(false)
            const { container } = render(
                <ChatWidget url={AGUI_URL} token="embed-token" variant="full" plugins={[centrePlugin]} />
            )
            await screen.findByText('workspace fallback')
            expect(container.querySelector('[data-chat-slot="header-center"]')).toBeNull()
            expect(screen.queryByText('centre trigger')).not.toBeInTheDocument()
        })

        it('is never mounted in the compact embedded header', async () => {
            const { container } = render(
                <ChatWidget url={AGUI_URL} token="embed-token" variant="embedded" plugins={[centrePlugin]} />
            )
            await screen.findByText('workspace fallback')
            expect(container.querySelector('[data-chat-slot="header-center"]')).toBeNull()
        })
    })

    it.each(['full', 'embedded'] as const)('mounts application notices above the %s composer', async (variant) => {
        const notice: ChatPlugin = {
            name: 'notice',
            Ui: ({ ctx }) => ctx.slots.composerAbove
                ? createPortal(<p>Application notice</p>, ctx.slots.composerAbove)
                : null,
        }
        const { container } = render(<ChatWidget url={AGUI_URL} variant={variant} plugins={[notice]} />)
        const rendered = await screen.findByText('Application notice')
        expect(container.querySelector('[data-chat-slot="composer-above"]')).toContainElement(rendered)
    })

    it.each(['full', 'embedded'] as const)('mounts a turn control in the %s composer bar, before Send', async (variant) => {
        const control: ChatPlugin = {
            name: 'bar-probe',
            Ui: ({ ctx }) => (ctx.slots.composerBar ? createPortal(<button type="button">Bar control</button>, ctx.slots.composerBar) : null),
        }
        const { container } = render(<ChatWidget url={AGUI_URL} variant={variant} plugins={[control]} />)
        const rendered = await screen.findByRole('button', { name: 'Bar control' })
        const slot = container.querySelector('[data-chat-slot="composer-bar"]')
        expect(slot).toContainElement(rendered)
        expect(slot?.closest('form')).toContainElement(screen.getByRole('button', { name: 'Send' }))
    })

    it.each(['full', 'embedded'] as const)('docks a plugin panel beside the %s transcript', async (variant) => {
        const panel: ChatPlugin = {
            name: 'dock-probe',
            Ui: ({ ctx }) => (ctx.slots.dock ? createPortal(<aside>Docked panel</aside>, ctx.slots.dock) : null),
        }
        const { container } = render(<ChatWidget url={AGUI_URL} variant={variant} plugins={[panel]} />)
        const rendered = await screen.findByText('Docked panel')
        const dock = container.querySelector('[data-chat-slot="dock"]')
        expect(dock).toContainElement(rendered)
        expect(dock?.previousElementSibling).toContainElement(container.querySelector('[data-chat-slot="composer-above"]'))
    })

    it('leaves the dock empty when no plugin uses it', async () => {
        const { container } = render(<ChatWidget url={AGUI_URL} variant="full" plugins={[]} />)
        await waitFor(() => expect(container.querySelector('[data-chat-slot="dock"]')).not.toBeNull())
        expect(container.querySelector('[data-chat-slot="dock"]')?.childElementCount).toBe(0)
    })
})
