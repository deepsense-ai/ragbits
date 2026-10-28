/**
 * The onboarding extension's widget (ADR 0149): the tour for a first-time reader, and the release
 * notes for a reader coming back after a release — never to a newcomer, never both at once.
 */
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { useMemo, useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { ShellSurfaces, type ChatPluginUiContext } from '@ragbits/chat'
import { buildTourSteps, type TourStep } from '../src/tourState'
import { isNewer, OnboardingUi, parseOnboardingConfig, seenNotesKey } from '../src/Onboarding'
import { Tour } from '../src/Tour'

const json = (body: unknown, status = 200) => new Response(JSON.stringify(body), { status })
const KEY = seenNotesKey('http://api.test')
const NOTES = { id: '2026-09-30-hotel-prices', title: 'Hotel prices', markdown: 'Fares now show **hotels**.' }

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
    localStorage.clear()
})
beforeEach(() => {
    vi.stubGlobal('requestAnimationFrame', (callback: FrameRequestCallback) => {
        callback(0)
        return 0
    })
})

describe('buildTourSteps', () => {
    it('visits only the marked controls that are on screen, between a welcome and a closing card', () => {
        const root = document.createElement('div')
        root.innerHTML = `
            <textarea aria-label="Message the agent"></textarea>
            <button data-testid="settings-workspace-item" data-hidden></button>
            <button aria-label="New chat" data-hidden></button>
            <button aria-label="New chat"></button>
            <button data-testid="unknown"></button>`
        const steps = buildTourSteps(root, (element) => !element.hasAttribute('data-hidden'))
        expect(steps.map((step) => step.title)).toEqual(['Welcome', 'Start fresh', 'Ask anything', 'Ready to begin'])
        expect(steps[0].target).toBeNull()
        expect(steps[1].target?.hasAttribute('data-hidden')).toBe(false) // the shown one of two
    })
})

/** The tour inside a widget-sized scope, as the plugin mounts it. */
function renderTour(steps: TourStep[], onFinish: (outcome: string) => void) {
    const scope = document.createElement('div')
    document.body.append(scope)
    return { scope, ...render(<Tour steps={steps} scope={scope} onFinish={onFinish} />, { container: scope }) }
}

describe('Tour', () => {
    const centred: TourStep[] = [
        { target: null, title: 'Welcome', content: 'Hi.' },
        { target: null, title: 'Ready to begin', content: 'Bye.' },
    ]

    it('walks forward and back, and reports completed at the end', () => {
        const onFinish = vi.fn()
        renderTour(centred, onFinish)
        fireEvent.click(screen.getByRole('button', { name: 'Next' }))
        expect(screen.getByRole('dialog')).toHaveAccessibleName('Ready to begin')
        fireEvent.click(screen.getByRole('button', { name: 'Back' }))
        expect(screen.getByRole('dialog')).toHaveAccessibleName('Welcome')
        fireEvent.keyDown(screen.getByRole('dialog'), { key: 'ArrowRight' })
        fireEvent.click(screen.getByRole('button', { name: 'Done' }))
        expect(onFinish).toHaveBeenCalledExactlyOnceWith('completed')
    })

    it('counts Skip and Esc as dismissed, once', () => {
        const onFinish = vi.fn()
        renderTour(centred, onFinish)
        fireEvent.keyDown(screen.getByRole('dialog'), { key: 'Escape' })
        fireEvent.click(screen.getByRole('button', { name: 'Skip' }))
        expect(onFinish).toHaveBeenCalledExactlyOnceWith('dismissed')
    })

    it('hears only its own widget: keys typed in the host page never move or end it', () => {
        const onFinish = vi.fn()
        renderTour(centred, onFinish)
        fireEvent.keyDown(document.body, { key: 'ArrowRight' })
        fireEvent.keyDown(document.body, { key: 'Escape' })
        expect(screen.getByRole('dialog')).toHaveAccessibleName('Welcome')
        expect(onFinish).not.toHaveBeenCalled()
    })

    it('a press on the tour never reaches the page, so the header menu holding its stops stays open', () => {
        const outside = vi.fn()
        document.addEventListener('pointerdown', outside)
        try {
            renderTour(centred, vi.fn())
            fireEvent.pointerDown(screen.getByRole('button', { name: 'Next' }))
            expect(outside).not.toHaveBeenCalled()
        } finally {
            document.removeEventListener('pointerdown', outside)
        }
    })

    it('skips a stop still on the page but no longer shown, rather than pointing at nothing', () => {
        const hidden = document.createElement('button')
        document.body.append(hidden) // connected, but jsdom gives it no client rects: not shown
        const onFinish = vi.fn()
        renderTour([centred[0], { target: hidden, title: 'Hidden', content: '' }, centred[1]], onFinish)
        fireEvent.click(screen.getByRole('button', { name: 'Next' }))
        expect(screen.getByRole('dialog')).toHaveAccessibleName('Ready to begin')
        expect(onFinish).not.toHaveBeenCalled()
    })

    it('ends quietly when the next control has left the page', () => {
        const gone = document.createElement('button')
        const onFinish = vi.fn()
        renderTour([centred[0], { target: gone, title: 'Gone', content: '' }], onFinish)
        fireEvent.click(screen.getByRole('button', { name: 'Next' }))
        expect(onFinish).toHaveBeenCalledExactlyOnceWith('lost')
    })
})

function Harness({
    variant = 'full',
    featureConfig = { tour: true, release_notes: true },
    apiUrl = 'http://api.test',
    positioned = true,
}: {
    variant?: 'full' | 'embedded'
    featureConfig?: unknown
    apiUrl?: string
    positioned?: boolean
}) {
    const [sidebar, setSidebar] = useState<HTMLDivElement | null>(null)
    const shell = useMemo(() => new ShellSurfaces(), [])
    const ctx = {
        apiUrl,
        variant,
        featureConfig,
        shell,
        slots: { headerActions: null, headerCenter: null, sidebar, menu: null, composerAbove: null, dock: null },
        onAuthError: vi.fn(),
    } as unknown as ChatPluginUiContext
    // The widget root is the positioned ancestor the plugin finds from its own mount.
    return (
        <div data-testid="widget" style={positioned ? { position: 'relative' } : undefined}>
            <div ref={setSidebar} />
            <OnboardingUi ctx={ctx} />
        </div>
    )
}

function serve({ completed, notes = NOTES }: { completed: boolean | number; notes?: typeof NOTES | null }) {
    const fetcher = vi.fn(async (url: string, init?: RequestInit) => {
        if (url.endsWith('/api/onboarding/release-notes/latest')) return notes ? json(notes) : new Response(null, { status: 204 })
        if (url.endsWith('/api/onboarding/tour/completed') && init?.method === 'POST') return new Response(null, { status: 204 })
        if (url.endsWith('/api/onboarding/tour'))
            return typeof completed === 'number' ? json({ detail: 'nope' }, completed) : json({ completed })
        throw new Error(`unexpected fetch: ${url}`)
    })
    vi.stubGlobal('fetch', fetcher)
    return fetcher
}

const posted = (fetcher: ReturnType<typeof serve>) =>
    fetcher.mock.calls.filter(([, init]) => (init as RequestInit | undefined)?.method === 'POST')

describe('OnboardingUi', () => {
    it('gives a first-time reader the tour and saves it, but no release notes: nothing is new to them', async () => {
        const fetcher = serve({ completed: false })
        render(<Harness />)
        await screen.findByRole('dialog', { name: 'Welcome' })
        fireEvent.click(screen.getByRole('button', { name: 'Skip' }))
        await waitFor(() => expect(posted(fetcher)).toHaveLength(1))
        await act(async () => {})
        expect(screen.queryByTestId('whats-new-drawer')).toBeNull()
        // The current note is their starting point: only a later release is news.
        expect(localStorage.getItem(KEY)).toBe(NOTES.id)
        expect(screen.getByTestId('whats-new')).not.toHaveTextContent('New')
    })

    it('opens a release added since the last visit, once, and remembers it as seen', async () => {
        localStorage.setItem(KEY, '2026-09-01')
        serve({ completed: true })
        const { unmount } = render(<Harness />)
        expect(await screen.findByTestId('whats-new-drawer')).toHaveTextContent('Fares now show hotels.')
        expect(screen.getByTestId('whats-new')).toHaveTextContent('New')
        // Pressed until heard: the drawer's key listener is attached in an effect that can run
        // after the drawer is on screen.
        await waitFor(() => {
            fireEvent.keyDown(document, { key: 'Escape' })
            expect(screen.queryByTestId('whats-new-drawer')).toBeNull()
        })
        expect(localStorage.getItem(KEY)).toBe(NOTES.id)
        expect(screen.getByTestId('whats-new')).not.toHaveTextContent('New')
        unmount()

        render(<Harness />)
        await screen.findByTestId('whats-new')
        await act(async () => {})
        expect(screen.queryByTestId('whats-new-drawer')).toBeNull()
    })

    it('with no widget to run the tour in, still opens a new release and offers no tour', async () => {
        localStorage.setItem(KEY, '2026-09-01')
        serve({ completed: false })
        render(<Harness positioned={false} />)
        expect(await screen.findByTestId('whats-new-drawer')).toHaveTextContent('Fares now show hotels.')
        expect(screen.getByTestId('take-tour')).toBeDisabled()
        expect(screen.queryByRole('dialog', { name: 'Welcome' })).toBeNull()
    })

    it('never shows a new release over the tour: it waits until the tour is settled', async () => {
        localStorage.setItem(KEY, '2026-09-01')
        serve({ completed: false })
        render(<Harness />)
        await screen.findByRole('dialog', { name: 'Welcome' })
        expect(screen.queryByTestId('whats-new-drawer')).toBeNull()
        fireEvent.click(screen.getByRole('button', { name: 'Skip' }))
        await screen.findByTestId('whats-new-drawer')
    })

    it('a tour that lost its way is not saved, so it runs again next time', async () => {
        const fetcher = serve({ completed: false, notes: null })
        render(<Harness />)
        await screen.findByRole('dialog', { name: 'Welcome' })
        fireEvent.click(screen.getByRole('button', { name: 'Next' }))
        fireEvent.click(screen.getByRole('button', { name: 'Done' }))
        await waitFor(() => expect(posted(fetcher)).toHaveLength(1))
        expect(screen.queryByTestId('whats-new')).toBeNull() // no notes, no entry
    })

    it('treats a 401 as nobody to remember it for: no tour, no sign-in, still replayable', async () => {
        const fetcher = serve({ completed: 401, notes: null })
        render(<Harness />)
        const entry = await screen.findByTestId('take-tour')
        await waitFor(() => expect(entry).toBeEnabled())
        expect(screen.queryByRole('dialog')).toBeNull()
        fireEvent.click(entry)
        await screen.findByRole('dialog', { name: 'Welcome' })
        expect(fetcher).toHaveBeenCalledTimes(2)
    })

    it('offers a Retry entry when the milestone cannot be read, and retrying asks again', async () => {
        const fetcher = serve({ completed: 500, notes: null })
        render(<Harness />)
        fireEvent.click(await screen.findByTestId('tour-retry'))
        await waitFor(() => expect(fetcher.mock.calls.filter(([url]) => url.endsWith('/api/onboarding/tour'))).toHaveLength(2))
    })

    it('an embedded widget never starts anything unprompted, nor asks for the milestone', async () => {
        const fetcher = serve({ completed: false })
        render(<Harness variant="embedded" />)
        await screen.findByTestId('whats-new')
        await act(async () => {})
        expect(screen.queryByRole('dialog')).toBeNull()
        expect(screen.queryByTestId('whats-new-drawer')).toBeNull()
        expect(fetcher.mock.calls.some(([url]) => url.endsWith('/api/onboarding/tour'))).toBe(false)
    })
})

describe('which note is news', () => {
    it('only a newer release, never a different or older one', () => {
        expect(isNewer('2026-10-01', '2026-09-30-hotel-prices')).toBe(true)
        expect(isNewer('2026-09-01', '2026-09-30-hotel-prices')).toBe(false)
        expect(isNewer('2026-09-30-hotel-prices', '2026-09-30-hotel-prices')).toBe(false)
    })

    it('keeps what was seen per application, so two apps on one origin never trade notes', () => {
        expect(seenNotesKey('/travel')).not.toBe(seenNotesKey('/concierge'))
        expect(seenNotesKey('http://api.test')).toBe(KEY)
    })

    it('a note rolled back to an older one does not open as news, nor rewind what was seen', async () => {
        localStorage.setItem(KEY, '2026-10-15')
        serve({ completed: true })
        render(<Harness />)
        await screen.findByTestId('whats-new')
        await act(async () => {})
        expect(screen.queryByTestId('whats-new-drawer')).toBeNull()
        fireEvent.click(screen.getByTestId('whats-new'))
        fireEvent.keyDown(document, { key: 'Escape' })
        expect(localStorage.getItem(KEY)).toBe('2026-10-15')
    })

    it("the first-run tour includes What's new even when the note arrives after the milestone", async () => {
        let release!: () => void
        const late = new Promise<void>((done) => (release = done))
        vi.stubGlobal('fetch', vi.fn(async (url: string) => {
            if (url.endsWith('/api/onboarding/tour')) return json({ completed: false })
            if (url.endsWith('/api/onboarding/release-notes/latest')) {
                await late
                return json(NOTES)
            }
            return new Response(null, { status: 204 })
        }))
        // Shown stops only: every element counts as on screen for this check.
        vi.spyOn(HTMLElement.prototype, 'getClientRects').mockReturnValue([{}] as unknown as DOMRectList)
        render(<Harness />)
        await act(async () => {})
        expect(screen.queryByRole('dialog')).toBeNull() // waiting for the note
        await act(async () => release())
        await screen.findByRole('dialog', { name: 'Welcome' })
        const titles: string[] = []
        while (!titles.includes('Ready to begin')) {
            titles.push(screen.getByRole('heading').textContent ?? '')
            fireEvent.click(screen.getByRole('button', { name: /Next|Done/ }))
            await act(async () => {})
        }
        expect(titles).toEqual(['Welcome', "What's new", 'Take a tour', 'Ready to begin'])
    })
})

describe('what the application declared', () => {
    it('reads features.onboarding, and nothing declared is nothing on', () => {
        expect(parseOnboardingConfig({})).toEqual({ tour: false, releaseNotes: false })
        expect(parseOnboardingConfig(undefined)).toEqual({ tour: false, releaseNotes: false })
        expect(parseOnboardingConfig({ tour: true, release_notes: false })).toEqual({ tour: true, releaseNotes: false })
    })

    it('renders and asks for nothing when no feature is declared', async () => {
        const fetcher = serve({ completed: false })
        render(<Harness featureConfig={{}} />)
        await act(async () => {})
        expect(screen.queryByTestId('take-tour')).toBeNull()
        expect(screen.queryByTestId('whats-new')).toBeNull()
        expect(fetcher).not.toHaveBeenCalled()
    })

    it('a tour-only app never reads release notes', async () => {
        const fetcher = serve({ completed: true })
        render(<Harness featureConfig={{ tour: true, release_notes: false }} />)
        await screen.findByTestId('take-tour')
        await act(async () => {})
        expect(screen.queryByTestId('whats-new')).toBeNull()
        expect(fetcher.mock.calls.some(([url]) => url.includes('release-notes'))).toBe(false)
    })
})
