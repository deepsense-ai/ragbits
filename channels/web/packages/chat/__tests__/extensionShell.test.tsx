/**
 * The extension shell (website/pages/chat-plugins.md): the authed fetch conventions, the
 * feature-availability rule, workspace entries landing in the right slot, and the surface
 * registry arbitrating one panel / drawer / modal at a time across plugins.
 */
import { act, cleanup, fireEvent, render, renderHook, screen } from '@testing-library/react'
import { useEffect, useRef, useState } from 'react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { ChatWidget } from '../src/ChatWidget'
import { AuthedFetchError, apiBase, useAuthedFetch, useRequestScope } from '../src/extension/authedFetch'
import { featureAvailability, featureEnabled, useFeature } from '../src/extension/features'
import { ShellSurface, ShellSurfaces, useCanOpen, useOpenRequest, useOpenSurface } from '../src/extension/surfaces'
import { HeaderAction, HeaderActionPortal, WorkspaceItem, WorkspacePortal, workspaceSlot } from '../src/extension/workspace'
import type { ChatPlugin, ChatPluginUiContext } from '../src/plugins'

Element.prototype.scrollTo = () => {}

afterEach(() => {
    cleanup()
    vi.restoreAllMocks()
    vi.unstubAllGlobals()
})

const json = (body: unknown, status = 200) =>
    new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })

describe('useAuthedFetch', () => {
    const ctx = (over: Partial<Pick<ChatPluginUiContext, 'apiUrl' | 'authHeaders' | 'onAuthError'>> = {}) => ({
        apiUrl: 'http://api.test/',
        authHeaders: { Authorization: 'Bearer t' },
        onAuthError: vi.fn(),
        ...over,
    })

    it('joins the origin without doubling the slash and carries cookies plus the bearer headers', async () => {
        const fetchMock = vi.fn(async () => json({ ok: 1 }))
        vi.stubGlobal('fetch', fetchMock)
        const c = ctx()
        const { result } = renderHook(() => useAuthedFetch(c))
        const response = await result.current('/api/skills', {
            signal: new AbortController().signal,
            failure: 'Skills unavailable',
            headers: { 'content-type': 'application/json' },
        })
        expect(await response.json()).toEqual({ ok: 1 })
        expect(apiBase('http://api.test/')).toBe('http://api.test')
        expect(fetchMock).toHaveBeenCalledWith(
            'http://api.test/api/skills',
            expect.objectContaining({
                credentials: 'include',
                headers: { Authorization: 'Bearer t', 'content-type': 'application/json' },
            })
        )
    })

    it('routes a 401 into the auth-expiry flow and throws the caller-worded failure with the status', async () => {
        vi.stubGlobal('fetch', vi.fn(async () => json({ detail: 'expired' }, 401)))
        const c = ctx()
        const { result } = renderHook(() => useAuthedFetch(c))
        const attempt = result.current('/api/memory', { signal: new AbortController().signal, failure: 'Memory unavailable' })
        await expect(attempt).rejects.toMatchObject({
            name: 'AuthedFetchError',
            message: 'Memory unavailable',
            status: 401,
            detail: 'expired',
        })
        await expect(attempt).rejects.toBeInstanceOf(AuthedFetchError)
        expect(c.onAuthError).toHaveBeenCalledTimes(1)
    })

    it('never hands back a response once the scope aborted', async () => {
        const controller = new AbortController()
        vi.stubGlobal(
            'fetch',
            vi.fn(async () => {
                controller.abort()
                return json({})
            })
        )
        const { result } = renderHook(() => useAuthedFetch(ctx()))
        await expect(result.current('/api/x', { signal: controller.signal, failure: 'x' })).rejects.toMatchObject({
            name: 'AbortError',
        })
    })

    it('is identity-stable across renders with the same origin and headers', () => {
        const c = ctx()
        const { result, rerender } = renderHook(() => useAuthedFetch(c))
        const first = result.current
        rerender()
        expect(result.current).toBe(first)
    })

    it('useRequestScope aborts on unmount', () => {
        const { result, unmount } = renderHook(() => useRequestScope())
        const scope = result.current
        expect(scope).not.toBeNull()
        expect(scope!.signal.aborted).toBe(false)
        unmount()
        expect(scope!.signal.aborted).toBe(true)
    })
})

describe('feature availability', () => {
    it('a feature is on when its key is present and it did not switch itself off', () => {
        expect(featureEnabled(undefined)).toBe(false)
        expect(featureEnabled(null)).toBe(false)
        expect(featureEnabled([])).toBe(false)
        expect(featureEnabled('yes')).toBe(false)
        expect(featureEnabled({})).toBe(true)
        expect(featureEnabled({ enabled: true, kinds: ['bug'] })).toBe(true)
        expect(featureEnabled({ enabled: false })).toBe(false)
    })

    it('useFeature parses defensively and reports the flag', () => {
        const parse = (raw: Record<string, unknown>) => ({
            kinds: Array.isArray(raw.kinds) ? (raw.kinds as string[]) : [],
        })
        const { result, rerender } = renderHook(({ featureConfig }) => useFeature({ featureConfig }, parse), {
            initialProps: { featureConfig: { kinds: ['bug'] } as unknown },
        })
        expect(result.current).toEqual({ enabled: true, config: { kinds: ['bug'] } })
        rerender({ featureConfig: undefined })
        expect(result.current).toEqual({ enabled: false, config: { kinds: [] } })
        rerender({ featureConfig: { enabled: false, kinds: ['bug'] } })
        expect(result.current).toEqual({ enabled: false, config: { kinds: [] } })
    })

    it('featureAvailability answers cross-feature questions from the config map', () => {
        const available = featureAvailability({ features: { shares: { org_links: false }, memory: { enabled: false } } })
        expect(available.has('shares')).toBe(true)
        expect(available.has('memory')).toBe(false)
        expect(available.has('skills')).toBe(false)
        expect(available.config('shares')).toEqual({ org_links: false })
        expect(available.config('skills')).toEqual({})
        expect(available.config('memory')).toEqual({})
    })
})

describe('workspace entries', () => {
    const slots = (over: Partial<ChatPluginUiContext['slots']>): Pick<ChatPluginUiContext, 'slots'> => ({
        slots: { headerActions: null, headerCenter: null, sidebar: null, menu: null, composerAbove: null, dock: null, ...over },
    })

    it('land in the rail while it is mounted, the overflow menu otherwise, nowhere when neither is', () => {
        const rail = document.createElement('div')
        const menu = document.createElement('div')
        expect(workspaceSlot(slots({ sidebar: rail, menu }))).toBe(rail)
        expect(workspaceSlot(slots({ menu }))).toBe(menu)
        expect(workspaceSlot(slots({}))).toBeNull()

        const { rerender } = render(
            <WorkspacePortal ctx={slots({ menu })}>
                <WorkspaceItem icon="search" label="Search" testId="entry" />
            </WorkspacePortal>
        )
        expect(menu.querySelector('[data-testid="entry"]')).not.toBeNull()
        rerender(
            <WorkspacePortal ctx={slots({})}>
                <WorkspaceItem icon="search" label="Search" testId="entry" />
            </WorkspacePortal>
        )
        expect(document.querySelector('[data-testid="entry"]')).toBeNull()
    })

    it('an entry with href is a new-tab link, otherwise a button that presses', () => {
        const onPress = vi.fn()
        const rail = document.createElement('div')
        document.body.append(rail)
        render(
            <>
                <WorkspacePortal ctx={slots({ sidebar: rail })}>
                    <WorkspaceItem icon="compass" label="Docs" href="/mkdocs/" badge="new" />
                    <WorkspaceItem icon="bookmark" label="Skills" tour="skills" onPress={onPress} />
                </WorkspacePortal>
                <HeaderActionPortal ctx={slots({})}>
                    <span>never</span>
                </HeaderActionPortal>
            </>
        )
        const link = screen.getByRole('link', { name: /docs/i })
        expect(link).toHaveAttribute('href', '/mkdocs/')
        expect(link).toHaveAttribute('target', '_blank')
        expect(screen.getByText('new')).toHaveClass('agui-workspace-badge')
        expect(screen.getByRole('button', { name: /skills/i })).toHaveAttribute('data-tour', 'skills')
        fireEvent.click(screen.getByRole('button', { name: /skills/i }))
        expect(onPress).toHaveBeenCalledTimes(1)
        expect(screen.queryByText('never')).toBeNull()
        rail.remove()
    })

    it('a conversation action lands in the header row, with its count after the label', () => {
        const onPress = vi.fn()
        const header = document.createElement('div')
        document.body.append(header)
        render(
            <HeaderActionPortal ctx={slots({ headerActions: header })}>
                <HeaderAction icon="download" label="Files" badge={3} tour="files" onPress={onPress} />
            </HeaderActionPortal>
        )
        const action = screen.getByRole('button', { name: /files/i })
        expect(header.contains(action)).toBe(true)
        expect(action).toHaveAttribute('data-tour', 'files')
        expect(screen.getByText('3')).toHaveClass('agui-header-badge')
        fireEvent.click(action)
        expect(onPress).toHaveBeenCalledTimes(1)
        header.remove()
    })
})

describe('shell surfaces', () => {
    it('one holder per kind: a second claim closes the first, release is claim-specific', () => {
        const shell = new ShellSurfaces()
        const closeA = vi.fn()
        const closeB = vi.fn()
        const releaseA = shell.claim('panel', 'a', closeA)
        expect(shell.current('panel')).toBe('a')
        shell.claim('panel', 'b', closeB)
        expect(closeA).toHaveBeenCalledTimes(1)
        expect(shell.current('panel')).toBe('b')
        releaseA() // stale release must not evict b
        expect(shell.current('panel')).toBe('b')
        const releaseC = shell.claim('drawer', 'c', vi.fn())
        expect(shell.current('drawer')).toBe('c')
        expect(closeB).not.toHaveBeenCalled() // kinds stack; only same-kind claims evict
        expect(shell.top()).toBe('c')
        releaseC()
        expect(shell.top()).toBe('b')
        shell.closeAll()
        expect(closeB).toHaveBeenCalledTimes(1)
    })

    it('a surface opens on request through the owner it registered, while it is mounted', () => {
        const shell = new ShellSurfaces()
        const opened: unknown[] = []
        expect(shell.requestOpen('a.panel')).toBe(false)

        const { result, unmount } = renderHook(() => {
            useOpenRequest(shell, 'a.panel', (detail) => opened.push(detail))
            return useCanOpen(shell, 'a.panel')
        })
        expect(result.current).toBe(true)
        expect(shell.requestOpen('a.panel', { focus: 'row' })).toBe(true)
        expect(opened).toEqual([{ focus: 'row' }])

        unmount()
        expect(shell.canOpen('a.panel')).toBe(false)
        expect(shell.requestOpen('a.panel')).toBe(false)
    })

    it('useOpenSurface follows claims', () => {
        const shell = new ShellSurfaces()
        const { result } = renderHook(() => useOpenSurface(shell, 'modal'))
        expect(result.current).toBeNull()
        let release!: () => void
        act(() => {
            release = shell.claim('modal', 'confirm', () => {})
        })
        expect(result.current).toBe('confirm')
        act(() => release())
        expect(result.current).toBeNull()
    })

    function Feature({ shell, id, kind, label }: { shell: ShellSurfaces; id: string; kind: 'panel' | 'drawer' | 'modal'; label: string }) {
        const [open, setOpen] = useState(false)
        return (
            <>
                <button type="button" onClick={() => setOpen(true)}>
                    open {label}
                </button>
                <ShellSurface shell={shell} kind={kind} id={id} open={open} onClose={() => setOpen(false)} title={label} testId={id}>
                    <input aria-label={`${label} field`} />
                </ShellSurface>
            </>
        )
    }

    it('two features opening panels never show both; a drawer stacks over a panel; Esc closes the top one', () => {
        const shell = new ShellSurfaces()
        render(
            <div className="relative">
                <Feature shell={shell} id="skills.panel" kind="panel" label="Skills" />
                <Feature shell={shell} id="memory.panel" kind="panel" label="Memory" />
                <Feature shell={shell} id="reports.form" kind="drawer" label="Report" />
            </div>
        )
        fireEvent.click(screen.getByText('open Skills'))
        expect(screen.getByRole('dialog', { name: 'Skills' })).toBeInTheDocument()
        expect(screen.getByLabelText('Skills field')).toHaveFocus()

        fireEvent.click(screen.getByText('open Memory'))
        expect(screen.queryByRole('dialog', { name: 'Skills' })).toBeNull()
        expect(screen.getByRole('dialog', { name: 'Memory' })).toBeInTheDocument()

        fireEvent.click(screen.getByText('open Report'))
        expect(screen.getByRole('dialog', { name: 'Memory' })).toBeInTheDocument()
        expect(screen.getByRole('dialog', { name: 'Report' })).toBeInTheDocument()
        expect(screen.getByTestId('reports.form').parentElement).toHaveAttribute('data-surface', 'drawer')

        fireEvent.keyDown(document, { key: 'Escape' })
        expect(screen.queryByRole('dialog', { name: 'Report' })).toBeNull()
        expect(screen.getByRole('dialog', { name: 'Memory' })).toBeInTheDocument()

        fireEvent.click(screen.getByRole('button', { name: 'Close' }))
        expect(screen.queryByRole('dialog')).toBeNull()
        expect(shell.current('panel')).toBeNull()
    })

    it('a non-dismissable surface ignores Esc and the backdrop', () => {
        const shell = new ShellSurfaces()
        const onClose = vi.fn()
        render(
            <ShellSurface shell={shell} kind="modal" id="m" open onClose={onClose} title="Sending" dismissable={false} testId="m">
                <p>hold on</p>
            </ShellSurface>
        )
        fireEvent.keyDown(document, { key: 'Escape' })
        fireEvent.click(screen.getByTestId('m').parentElement!)
        expect(onClose).not.toHaveBeenCalled()
        fireEvent.click(screen.getByRole('button', { name: 'Close' }))
        expect(onClose).toHaveBeenCalledTimes(1)
    })

    it('focus returns to each surface’s opener, but an evicted surface never pulls it out of its replacement', () => {
        const shell = new ShellSurfaces()
        render(
            <div className="relative">
                <Feature shell={shell} id="skills.panel" kind="panel" label="Skills" />
                <Feature shell={shell} id="memory.panel" kind="panel" label="Memory" />
                <Feature shell={shell} id="reports.form" kind="drawer" label="Report" />
            </div>
        )
        const openSkills = screen.getByText('open Skills')
        openSkills.focus()
        fireEvent.click(openSkills)
        expect(screen.getByLabelText('Skills field')).toHaveFocus()

        // Memory evicts Skills; Skills unmounting must not send focus back to its own opener.
        screen.getByText('open Memory').focus()
        fireEvent.click(screen.getByText('open Memory'))
        expect(screen.queryByRole('dialog', { name: 'Skills' })).toBeNull()
        expect(screen.getByLabelText('Memory field')).toHaveFocus()

        // A drawer opened from inside the panel gives focus back to the panel when it closes.
        fireEvent.click(screen.getByText('open Report'))
        expect(screen.getByLabelText('Report field')).toHaveFocus()
        fireEvent.keyDown(screen.getByLabelText('Report field'), { key: 'Escape' })
        expect(screen.getByLabelText('Memory field')).toHaveFocus()

        fireEvent.keyDown(screen.getByLabelText('Memory field'), { key: 'Escape' })
        expect(screen.queryByRole('dialog')).toBeNull()
        expect(screen.getByText('open Memory')).toHaveFocus()
    })

    it('Tab cycles inside the topmost surface only', () => {
        const shell = new ShellSurfaces()
        render(
            <div className="relative">
                <Feature shell={shell} id="skills.panel" kind="panel" label="Skills" />
                <Feature shell={shell} id="reports.form" kind="drawer" label="Report" />
            </div>
        )
        fireEvent.click(screen.getByText('open Skills'))
        fireEvent.click(screen.getByText('open Report'))
        const drawer = screen.getByRole('dialog', { name: 'Report' })
        const close = drawer.querySelector<HTMLElement>('button[aria-label="Close"]')!
        const field = screen.getByLabelText('Report field')
        expect(field).toHaveFocus()
        // Last control → Tab wraps to the first (the drawer's Close), and Shift+Tab wraps back.
        fireEvent.keyDown(field, { key: 'Tab' })
        expect(close).toHaveFocus()
        fireEvent.keyDown(close, { key: 'Tab', shiftKey: true })
        expect(field).toHaveFocus()
    })

    it('content that focuses its own field keeps focus, and the opener is still the one restored', () => {
        const shell = new ShellSurfaces()
        function SelfFocusing() {
            const ref = useRef<HTMLTextAreaElement>(null)
            useEffect(() => ref.current?.focus(), [])
            return (
                <>
                    <button type="button">first control</button>
                    <textarea ref={ref} aria-label="Description" />
                </>
            )
        }
        function Host() {
            const [open, setOpen] = useState(false)
            return (
                <>
                    <button type="button" onClick={() => setOpen(true)}>
                        report
                    </button>
                    <ShellSurface shell={shell} kind="drawer" id="reports.form" open={open} onClose={() => setOpen(false)} title="Report">
                        <SelfFocusing />
                    </ShellSurface>
                </>
            )
        }
        render(<Host />)
        const opener = screen.getByText('report')
        opener.focus()
        fireEvent.click(opener)
        expect(screen.getByLabelText('Description')).toHaveFocus()
        fireEvent.keyDown(screen.getByLabelText('Description'), { key: 'Escape' })
        expect(opener).toHaveFocus()
    })

    it('content that arrives after opening receives focus once it renders', () => {
        const shell = new ShellSurfaces()
        const { rerender } = render(
            <ShellSurface shell={shell} kind="modal" id="settings.form" open onClose={() => {}} title="Settings" testId="s">
                <p>Loading…</p>
            </ShellSurface>
        )
        expect(screen.getByTestId('s')).toHaveFocus()
        rerender(
            <ShellSurface shell={shell} kind="modal" id="settings.form" open onClose={() => {}} title="Settings" testId="s">
                <input aria-label="Tone" />
            </ShellSurface>
        )
        expect(screen.getByLabelText('Tone')).toHaveFocus()
        // Once placed, later renders leave focus where the user put it.
        screen.getByRole('button', { name: 'Close' }).focus()
        rerender(
            <ShellSurface shell={shell} kind="modal" id="settings.form" open onClose={() => {}} title="Settings" testId="s">
                <input aria-label="Tone" />
                <input aria-label="Verbose" />
            </ShellSurface>
        )
        expect(screen.getByRole('button', { name: 'Close' })).toHaveFocus()
    })

    it('two widgets keep independent registries: Esc inside one widget’s surface leaves the other open', () => {
        const left = new ShellSurfaces()
        const right = new ShellSurfaces()
        render(
            <>
                <div className="relative" data-testid="left">
                    <Feature shell={left} id="settings.form" kind="modal" label="Left settings" />
                </div>
                <div className="relative" data-testid="right">
                    <Feature shell={right} id="settings.form" kind="modal" label="Right settings" />
                </div>
            </>
        )
        fireEvent.click(screen.getByText('open Left settings'))
        fireEvent.click(screen.getByText('open Right settings'))
        // The same id and kind in another widget is not a competing claim.
        expect(screen.getByRole('dialog', { name: 'Left settings' })).toBeInTheDocument()
        expect(screen.getByRole('dialog', { name: 'Right settings' })).toBeInTheDocument()
        expect(left.current('modal')).toBe('settings.form')
        expect(right.current('modal')).toBe('settings.form')

        fireEvent.keyDown(screen.getByLabelText('Right settings field'), { key: 'Escape' })
        expect(screen.queryByRole('dialog', { name: 'Right settings' })).toBeNull()
        expect(screen.getByRole('dialog', { name: 'Left settings' })).toBeInTheDocument()

        // Tab inside the left surface is trapped by the left widget alone.
        const leftDialog = screen.getByRole('dialog', { name: 'Left settings' })
        const leftField = screen.getByLabelText('Left settings field')
        leftField.focus()
        fireEvent.keyDown(leftField, { key: 'Tab' })
        expect(leftDialog.querySelector('button[aria-label="Close"]')).toHaveFocus()
    })

    it('a wide panel grows to 1040px; the default panel keeps its width', () => {
        const shell = new ShellSurfaces()
        const { rerender } = render(
            <div className="relative">
                <ShellSurface shell={shell} kind="panel" id="wide.panel" open onClose={() => {}} title="Wide" size="wide" testId="wide.panel">
                    <p>body</p>
                </ShellSurface>
            </div>
        )
        expect(screen.getByTestId('wide.panel')).toHaveClass('max-w-[1040px]')
        expect(screen.getByTestId('wide.panel')).not.toHaveClass('max-w-3xl')

        rerender(
            <div className="relative">
                <ShellSurface shell={shell} kind="panel" id="wide.panel" open onClose={() => {}} title="Wide" testId="wide.panel">
                    <p>body</p>
                </ShellSurface>
            </div>
        )
        expect(screen.getByTestId('wide.panel')).toHaveClass('max-w-3xl')
        expect(screen.getByTestId('wide.panel')).not.toHaveClass('max-w-[1040px]')
    })

    it('a wide drawer grows to 1088px; the default drawer keeps its width', () => {
        const shell = new ShellSurfaces()
        const { rerender } = render(
            <div className="relative">
                <ShellSurface shell={shell} kind="drawer" id="wide.drawer" open onClose={() => {}} title="Wide" size="wide" testId="wide.drawer">
                    <p>body</p>
                </ShellSurface>
            </div>
        )
        expect(screen.getByTestId('wide.drawer')).toHaveClass('max-w-[1088px]')
        expect(screen.getByTestId('wide.drawer')).not.toHaveClass('max-w-xl')

        rerender(
            <div className="relative">
                <ShellSurface shell={shell} kind="drawer" id="wide.drawer" open onClose={() => {}} title="Wide" testId="wide.drawer">
                    <p>body</p>
                </ShellSurface>
            </div>
        )
        expect(screen.getByTestId('wide.drawer')).toHaveClass('max-w-xl')
        expect(screen.getByTestId('wide.drawer')).not.toHaveClass('max-w-[1088px]')
    })

    it.each(['panel', 'drawer', 'modal'] as const)(
        'the %s body keeps room for the scrollbar, so content does not shift when it appears',
        (kind) => {
            render(
                <div className="relative">
                    <ShellSurface shell={new ShellSurfaces()} kind={kind} id={`gutter.${kind}`} open onClose={() => {}} title="Gutter" testId={`gutter.${kind}`}>
                        <p>body</p>
                    </ShellSurface>
                </div>
            )
            const body = screen.getByText('body').parentElement
            expect(body).toHaveClass('overflow-y-auto', '[scrollbar-gutter:stable]')
        }
    )

    it('the widget hands every plugin the same registry and its authorized open', async () => {
        vi.stubGlobal(
            'fetch',
            vi.fn(async (url: string) => {
                if (url.endsWith('/api/config')) return json({})
                return json({ conversations: [] })
            })
        )
        const seen: ChatPluginUiContext[] = []
        const plugins: ChatPlugin[] = ['a', 'b'].map((name) => ({
            name,
            Ui: ({ ctx }) => {
                seen.push(ctx)
                return null
            },
        }))
        render(<ChatWidget url="/agui" variant="embedded" plugins={plugins} />)
        await screen.findByRole('textbox')
        const [a, b] = [seen.find((c) => c.uiConfig !== undefined), seen[seen.length - 1]]
        expect(a!.shell).toBeInstanceOf(ShellSurfaces)
        expect(b!.shell).toBe(a!.shell)
        expect(typeof a!.openConversation).toBe('function')
    })
})
