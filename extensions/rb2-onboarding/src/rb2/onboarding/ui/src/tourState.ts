/**
 * The reads behind the onboarding extension's widget: the latest release note, and
 * whether this person has finished — or dismissed — the tour. Plus the one pure step builder the
 * tour starts from.
 *
 * Every read degrades rather than fails: optional content that is not there is `null`.
 */
import { type createApiTransport, requireApiSuccess } from '@ragbits/agui'

type Request = ReturnType<typeof createApiTransport>

/** The newest release note, as `GET /api/onboarding/release-notes/latest` publishes it. */
export interface ReleaseNotes {
    /** The file's stem (`2026-09-30-hotel-prices`) — what "seen" is remembered as. */
    id: string
    title: string
    markdown: string
}

/** The newest note, or `null` when the app keeps none (204), the read failed, or the payload is
 *  malformed — What's new then simply offers nothing. */
export async function fetchLatestReleaseNotes(request: Request, signal?: AbortSignal): Promise<ReleaseNotes | null> {
    const response = await request('/api/onboarding/release-notes/latest', { signal })
    if (response.status === 204 || !response.ok) return null
    const body = (await response.json()) as Partial<Record<keyof ReleaseNotes, unknown>>
    if (typeof body.id !== 'string' || !body.id || typeof body.markdown !== 'string') return null
    return { id: body.id, title: typeof body.title === 'string' && body.title ? body.title : "What's new", markdown: body.markdown }
}

/** Whether the tour is done for this person: `true`/`false`, or `null` when there is nobody to
 *  remember it for (401 — no identified person). Any other failure throws, which the widget shows
 *  as a "Retry tour" entry. */
export async function fetchTourCompleted(request: Request, signal?: AbortSignal): Promise<boolean | null> {
    const response = await request('/api/onboarding/tour', { signal })
    if (response.status === 401) return null
    await requireApiSuccess(response, `/api/onboarding/tour responded ${response.status}`)
    const body = (await response.json()) as { completed?: unknown }
    return body.completed === true
}

/** Record the tour as done. Idempotent on the server, which keeps the first time. A failure only
 *  means the tour offers itself again next session, so it is logged rather than surfaced. */
export async function markTourCompleted(request: Request): Promise<void> {
    try {
        const response = await request('/api/onboarding/tour/completed', { method: 'POST' })
        if (!response.ok) console.warn(`tour completion was not saved (${response.status})`)
    } catch (error) {
        console.warn('tour completion was not saved', error)
    }
}

/** One stop of the tour. A `null` target is a centred card over the whole widget. */
export interface TourStep {
    target: HTMLElement | null
    title: string
    content: string
}

/**
 * The controls the tour visits, in order, found by what already identifies them — the labels a
 * screen reader announces and each workspace entry's test id — so no other feature carries a marker
 * for the tour's sake. A selector that matches nothing shown (a feature that is off, a layout that
 * hides it) simply drops its stop.
 */
const CONTROLS: readonly (readonly [selector: string, title: string, content: string])[] = [
    ['button[aria-label="New chat"]', 'Start fresh', 'Begin a new conversation whenever you change topic.'],
    ['.agui-rail-main', 'Your conversations', 'Every earlier chat is here, ready to pick up where you left it.'],
    ['textarea[aria-label="Message the agent"]', 'Ask anything', 'Type your question here. Enter sends it; Shift+Enter adds a line.'],
    ['[data-testid="settings-workspace-item"]', 'Settings', 'How the assistant answers you, applied to every conversation.'],
    ['[data-testid="memory-workspace-item"]', 'Memory', 'What the assistant remembers about you, and the switch to make it forget.'],
    ['[data-testid="connections-workspace-item"]', 'Connections', 'Link the tools and accounts the assistant may use on your behalf.'],
    ['[data-testid="skills-workspace-item"]', 'Skills', 'The procedures this assistant knows how to follow.'],
    ['[data-testid="whats-new"]', "What's new", 'The latest changes to this assistant.'],
    ['[data-testid="take-tour"]', 'Take a tour', 'Replay this walkthrough at any time.'],
]

/** The header's overflow menu, which holds the workspace entries while the sidebar is down. */
export function workspaceMenu(scope: HTMLElement): HTMLDetailsElement | null {
    const summary = scope.querySelector('summary[aria-label="Workspace menu"]')
    return summary?.parentElement instanceof HTMLDetailsElement ? summary.parentElement : null
}

/** Whether an element is on screen at all — an entry inside a closed menu is in the DOM but not
 *  shown, and a spotlight on it would point at nothing. */
export function isShown(element: HTMLElement): boolean {
    return element.getClientRects().length > 0
}

/**
 * The tour as the widget looks right now: a welcome card, one stop per control that is shown, and a
 * closing card. Built when the tour starts, inside one widget only (`scope`), so a page embedding two
 * widgets never has one tour point at the other's controls.
 */
export function buildTourSteps(scope: HTMLElement, shown: (element: HTMLElement) => boolean = isShown): TourStep[] {
    const steps: TourStep[] = [
        { target: null, title: 'Welcome', content: 'A quick look at where everything is. It takes under a minute.' },
    ]
    for (const [selector, title, content] of CONTROLS) {
        const target = [...scope.querySelectorAll<HTMLElement>(selector)].find(shown)
        if (target) steps.push({ target, title, content })
    }
    steps.push({ target: null, title: 'Ready to begin', content: 'That is everything. Ask your first question whenever you like.' })
    return steps
}
