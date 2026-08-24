import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { AccessPage } from './AccessPage'
import type { AccessListing, UserUsage } from './accessState'

const usage = (overrides: Partial<UserUsage> = {}): UserUsage => ({
    conversations_owned: 2,
    conversations_written: 2,
    agents: ['billing'],
    turns: 12,
    failed_turns: 0,
    messages: 6,
    tool_calls: 0,
    input_tokens: 100,
    output_tokens: 20,
    cached_tokens: 0,
    total_tokens: 120,
    priced_calls: 2,
    unpriced_calls: 0,
    cost_usd: 1.25,
    first_activity_at: '2026-08-01T00:00:00+00:00',
    last_activity_at: '2026-08-10T00:00:00+00:00',
    window_turns: 12,
    window_total_tokens: 120,
    buckets: [
        { start: '2026-08-01T00:00:00+00:00', turns: 4, total_tokens: 40 },
        { start: '2026-08-02T00:00:00+00:00', turns: 8, total_tokens: 80 },
    ],
    ...overrides,
})

const listing = (overrides: Partial<AccessListing> = {}): AccessListing => ({
    users: [
        {
            user_id: 'ada',
            email: 'ada@example.com',
            name: 'Ada Lovelace',
            provider: 'google',
            roles: [],
            disabled: false,
            in_directory: true,
            usage: usage(),
        },
        {
            user_id: 'quiet',
            email: 'quiet@example.com',
            name: 'Quiet Newcomer',
            roles: [],
            disabled: false,
            in_directory: true,
            usage: null,
        },
        {
            user_id: 'guest',
            roles: [],
            disabled: false,
            in_directory: false,
            usage: usage({ turns: 3, cost_usd: 0.5 }),
        },
    ],
    directory: { available: true, truncated: false, instance: 'travel' },
    usage: {
        available: true,
        source: 'aggregate',
        exact: true,
        window: { days: 30, bucket_days: 1, start: '2026-07-15T00:00:00+00:00', end: '2026-08-14T00:00:00+00:00' },
        unattributed: null,
    },
    ...overrides,
})

/** Route fetch by method + path, so a test says what the server does rather than call-order. */
function serve(handlers: { list?: () => Response | Promise<Response>; patch?: () => Response | Promise<Response> }) {
    return vi.fn(async (url: string, init?: RequestInit) => {
        if ((init?.method ?? 'GET') === 'PATCH') {
            if (!handlers.patch) throw new Error(`unexpected PATCH ${url}`)
            return handlers.patch()
        }
        if (!handlers.list) throw new Error(`unexpected GET ${url}`)
        return handlers.list()
    })
}

const ok = (body: unknown) => new Response(JSON.stringify(body), { status: 200 })

beforeEach(() => {
    vi.stubGlobal('fetch', serve({ list: () => ok(listing()) }))
})

afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
    vi.clearAllMocks()
})

/** The row for a user, found by their select checkbox — the one control whose name is unique. */
const row = async (name: string) => {
    const checkbox = await screen.findByRole('checkbox', { name: `Select ${name}` })
    // eslint-disable-next-line testing-library/no-node-access -- the row is the assertion target
    return checkbox.closest('tr') as HTMLElement
}

/** The access chip, not the checkbox that shares its wording. */
const chip = (scope: HTMLElement, state: string) => within(scope).getByText(state, { selector: 'span.accessState' })

describe('AccessPage', () => {
    it('joins usage onto the directory and shows unknown usage as unknown, not zero', async () => {
        render(<AccessPage project="classify" onBack={() => {}} />)

        const ada = await row('Ada Lovelace')
        expect(within(ada).getByText('$1.25')).toBeInTheDocument()
        expect(within(ada).getByText('12')).toBeInTheDocument()

        // A signed-in user with no history: every measure is a dash. Rendering 0 would claim the
        // project knows they did nothing, when it only knows it has nothing recorded.
        const quiet = await row('Quiet Newcomer')
        expect(within(quiet).queryByText('$0.00')).not.toBeInTheDocument()
        expect(within(quiet).getAllByText('—').length).toBeGreaterThan(0)
        expect(within(quiet).getByText('unknown')).toBeInTheDocument()
    })

    it('will not offer to edit a user the directory never recorded', async () => {
        render(<AccessPage project="classify" onBack={() => {}} />)

        const guest = await row('guest')
        expect(chip(guest, 'unmanaged')).toBeInTheDocument()
        for (const box of within(guest).getAllByRole('checkbox')) expect(box).toBeDisabled()
        // Both row controls too — there is no directory row to write, so offering the toggle would
        // hand the operator a button that 404s.
        for (const control of within(guest).getAllByRole('switch')) expect(control).toBeDisabled()
    })

    it('rolls the row back when the project refuses the write', async () => {
        vi.stubGlobal(
            'fetch',
            serve({
                list: () => ok(listing()),
                patch: () => new Response(JSON.stringify({ detail: 'Unknown user' }), { status: 404 }),
            })
        )
        render(<AccessPage project="classify" onBack={() => {}} />)

        const ada = await row('Ada Lovelace')
        const access = within(ada).getByRole('switch', { name: /allow access/ })
        expect(access).toHaveAttribute('aria-checked', 'true')
        fireEvent.click(access)

        // The project's own words, not a bare status code.
        await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('Unknown user'))
        // The optimistic value must not stand: leaving it would show access the project never granted.
        await waitFor(() => expect(access).toHaveAttribute('aria-checked', 'true'))
        expect(chip(await row('Ada Lovelace'), 'active')).toBeInTheDocument()
    })

    it('surfaces a plain-text refusal as itself, not as a parse failure', async () => {
        vi.stubGlobal(
            'fetch',
            serve({
                list: () => ok(listing()),
                patch: () => new Response('unknown user\n', { status: 404 }),
            })
        )
        render(<AccessPage project="classify" onBack={() => {}} />)

        const ada = await row('Ada Lovelace')
        fireEvent.click(within(ada).getByRole('switch', { name: /allow access/ }))

        await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent('unknown user'))
    })

    it('keeps the scope notice visible after a successful write', async () => {
        const confirmed = { user_id: 'ada', roles: [], disabled: true, in_directory: true }
        vi.stubGlobal(
            'fetch',
            serve({
                list: () =>
                    ok(listing({ directory: { available: true, truncated: true, instance: 'travel' } })),
                patch: () => ok(confirmed),
            })
        )
        render(<AccessPage project="classify" onBack={() => {}} />)

        const ada = await row('Ada Lovelace')
        fireEvent.click(within(ada).getByRole('switch', { name: /allow access/ }))
        await waitFor(() => expect(chip(ada, 'disabled')).toBeInTheDocument())

        // The directory is still capped. Clearing that warning because an unrelated write worked
        // would tell the operator the listing is complete when it is not.
        expect(screen.getByRole('status')).toHaveTextContent(/capped/i)
    })

    it('says usage is unavailable rather than showing an empty column', async () => {
        vi.stubGlobal(
            'fetch',
            serve({
                list: () =>
                    ok(
                        listing({
                            // Announced by an instance, but no instance returned a scan.
                            usage: { available: false, source: null, exact: null, window: null, unattributed: null },
                        })
                    ),
            })
        )
        render(<AccessPage project="classify" onBack={() => {}} />)

        // Both the panel's explanation and the metric tile's subtitle say so.
        expect(await screen.findByText(/aggregate holds no record of it/i)).toBeInTheDocument()
        expect(screen.getByText('no usage data available')).toBeInTheDocument()
        // Telling the operator to install what they already have is the bug this replaces.
        expect(screen.queryByText(/covers the last/i)).not.toBeInTheDocument()
    })

    it('keeps a fully applied change and clears the error', async () => {
        const confirmed = {
            user: { user_id: 'ada', roles: [], disabled: true, in_directory: true },
            applied: 1,
            absent: 0,
            failed: [],
        }
        vi.stubGlobal('fetch', serve({ list: () => ok(listing()), patch: () => ok(confirmed) }))
        render(<AccessPage project="classify" onBack={() => {}} />)

        const ada = await row('Ada Lovelace')
        fireEvent.click(within(ada).getByRole('switch', { name: /allow access/ }))

        await waitFor(() => expect(chip(ada, 'disabled')).toBeInTheDocument())
        expect(screen.queryByRole('alert')).not.toBeInTheDocument()
    })

    it('says why usage is missing instead of showing an empty column', async () => {
        vi.stubGlobal(
            'fetch',
            serve({
                list: () =>
                    ok(
                        listing({
                            usage: { available: false, source: null, exact: null, window: null, unattributed: null },
                        })
                    ),
            })
        )
        render(<AccessPage project="classify" onBack={() => {}} />)

        expect(await screen.findByText(/aggregate holds no record of it/i)).toBeInTheDocument()
    })

    it('says when the directory was capped rather than implying a complete listing', async () => {
        vi.stubGlobal(
            'fetch',
            serve({
                list: () =>
                    ok(listing({ directory: { available: true, truncated: true, instance: 'travel' } })),
            })
        )
        render(<AccessPage project="classify" onBack={() => {}} />)

        expect(await screen.findByRole('status')).toHaveTextContent(/capped/i)
    })

    it('explains a project with usage but no user directory instead of failing', async () => {
        vi.stubGlobal(
            'fetch',
            serve({ list: () => ok(listing({ directory: { available: false, truncated: false, instance: 'travel' } })) })
        )
        render(<AccessPage project="classify" onBack={() => {}} />)

        // Analytics answered, auth is simply not installed — a usable tab, not a gateway error.
        expect(await screen.findByRole('status')).toHaveTextContent(/no user directory/i)
        expect(await screen.findByText('Ada Lovelace')).toBeInTheDocument()
    })

    it('explains an unreachable project instead of showing an empty user list', async () => {
        vi.stubGlobal('fetch', serve({ list: () => new Response('project is not running\n', { status: 503 }) }))
        render(<AccessPage project="classify" onBack={() => {}} />)

        expect(await screen.findByText('Access is unavailable')).toBeInTheDocument()
        expect(screen.getByRole('alert')).toHaveTextContent(/project is not running/)
    })

    it('filters by the search box', async () => {
        render(<AccessPage project="classify" onBack={() => {}} />)
        await screen.findByText('Ada Lovelace')

        fireEvent.change(screen.getByRole('searchbox', { name: 'Search users' }), { target: { value: 'quiet' } })

        expect(screen.queryByText('Ada Lovelace')).not.toBeInTheDocument()
        expect(screen.getByText('Quiet Newcomer')).toBeInTheDocument()
    })

    it('opens a per-user panel without asking the server for anything more', async () => {
        const fetchMock = serve({ list: () => ok(listing()) })
        vi.stubGlobal('fetch', fetchMock)
        render(<AccessPage project="classify" onBack={() => {}} />)

        fireEvent.click(await screen.findByRole('button', { expanded: false, name: /Ada Lovelace/ }))

        expect(screen.getByText('CONVERSATIONS WRITTEN IN')).toBeInTheDocument()
        expect(fetchMock).toHaveBeenCalledTimes(1)
    })
})
