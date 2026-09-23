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
    directory: {
        available: true,
        truncated: false,
        instance: 'travel',
        roles: ['admin', 'reviewer'],
        providers: ['google'],
    },
    usage: {
        available: true,
        source: 'host',
        exact: true,
        window: { days: 30, bucket_days: 1, start: '2026-07-15T00:00:00+00:00', end: '2026-08-14T00:00:00+00:00' },
        unattributed: null,
    },
    ...overrides,
})

/** Route fetch by method + path, so a test says what the server does rather than call-order. */
function serve(handlers: {
    list?: () => Response | Promise<Response>
    remove?: (url: string) => Response | Promise<Response>
    patch?: () => Response | Promise<Response>
    post?: (body: unknown) => Response | Promise<Response>
}) {
    return vi.fn(async (url: string, init?: RequestInit) => {
        if ((init?.method ?? 'GET') === 'DELETE') {
            if (!handlers.remove) throw new Error(`unexpected DELETE ${url}`)
            return handlers.remove(url)
        }
        if ((init?.method ?? 'GET') === 'POST') {
            if (!handlers.post) throw new Error(`unexpected POST ${url}`)
            return handlers.post(JSON.parse(String(init?.body ?? '{}')))
        }
        if ((init?.method ?? 'GET') === 'PATCH') {
            if (!handlers.patch) throw new Error(`unexpected PATCH ${url}`)
            return handlers.patch()
        }
        if (!handlers.list) throw new Error(`unexpected GET ${url}`)
        return handlers.list()
    })
}

const ok = (body: unknown) => new Response(JSON.stringify(body), { status: 200 })

/** A project serving both kinds of sign-in — the deployment the add-user form has to cover. */
const bothProviders = () =>
    listing({
        directory: {
            available: true,
            truncated: false,
            instance: 'travel',
            roles: ['admin', 'reviewer'],
            providers: ['google', 'password'],
        },
    })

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
        render(<AccessPage project="classify" />)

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
        render(<AccessPage project="classify" />)

        const guest = await row('guest')
        expect(chip(guest, 'unmanaged')).toBeInTheDocument()
        for (const box of within(guest).getAllByRole('checkbox')) expect(box).toBeDisabled()
        // The row's access toggle too — there is no directory row to write, so offering it would
        // hand the operator a button that 404s. (Roles moved into the expanded panel, which carries
        // its own disabled state; see the role tests below.)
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
        render(<AccessPage project="classify" />)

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
        render(<AccessPage project="classify" />)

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
        render(<AccessPage project="classify" />)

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
        render(<AccessPage project="classify" />)

        // Both the panel's explanation and the metric tile's subtitle say so.
        expect(await screen.findByText(/its host could not answer/i)).toBeInTheDocument()
        expect(screen.getByText('no usage data available')).toBeInTheDocument()
        // Telling the operator to install what they already have is the bug this replaces.
        expect(screen.queryByText(/covers the last/i)).not.toBeInTheDocument()
    })

    it('keeps a confirmed change and clears the error', async () => {
        const confirmed = { user_id: 'ada', roles: [], disabled: true, in_directory: true }
        vi.stubGlobal('fetch', serve({ list: () => ok(listing()), patch: () => ok(confirmed) }))
        render(<AccessPage project="classify" />)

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
        render(<AccessPage project="classify" />)

        expect(await screen.findByText(/its host could not answer/i)).toBeInTheDocument()
    })

    it('says when the directory was capped rather than implying a complete listing', async () => {
        vi.stubGlobal(
            'fetch',
            serve({
                list: () =>
                    ok(listing({ directory: { available: true, truncated: true, instance: 'travel' } })),
            })
        )
        render(<AccessPage project="classify" />)

        expect(await screen.findByRole('status')).toHaveTextContent(/capped/i)
    })

    it('explains a project with usage but no user directory instead of failing', async () => {
        vi.stubGlobal(
            'fetch',
            serve({ list: () => ok(listing({ directory: { available: false, truncated: false, instance: 'travel' } })) })
        )
        render(<AccessPage project="classify" />)

        // Analytics answered, auth is simply not installed — a usable tab, not a gateway error.
        expect(await screen.findByRole('status')).toHaveTextContent(/no user directory/i)
        expect(await screen.findByText('Ada Lovelace')).toBeInTheDocument()
    })

    it('explains an unreachable project instead of showing an empty user list', async () => {
        vi.stubGlobal('fetch', serve({ list: () => new Response('project is not running\n', { status: 503 }) }))
        render(<AccessPage project="classify" />)

        expect(await screen.findByText('Access is unavailable')).toBeInTheDocument()
        expect(screen.getByRole('alert')).toHaveTextContent(/project is not running/)
    })

    it('filters by the search box', async () => {
        render(<AccessPage project="classify" />)
        await screen.findByText('Ada Lovelace')

        fireEvent.change(screen.getByRole('searchbox', { name: 'Search users' }), { target: { value: 'quiet' } })

        expect(screen.queryByText('Ada Lovelace')).not.toBeInTheDocument()
        expect(screen.getByText('Quiet Newcomer')).toBeInTheDocument()
    })

    it('opens a per-user panel without asking the server for anything more', async () => {
        const fetchMock = serve({ list: () => ok(listing()) })
        vi.stubGlobal('fetch', fetchMock)
        render(<AccessPage project="classify" />)

        // `^` because the roles summary also expands this row, and its label ends with the name.
        fireEvent.click(await screen.findByRole('button', { expanded: false, name: /^Ada Lovelace/ }))

        expect(screen.getByText('CONVERSATIONS WRITTEN IN')).toBeInTheDocument()
        expect(fetchMock).toHaveBeenCalledTimes(1)
    })

    it('assigns roles from the expanded panel, not from the row', async () => {
        // Five declared roles — a project with one per connection reaches that easily — used to be
        // five pills wide in a table cell, which crowded the name out of its own column.
        const fetchMock = serve({ list: () => ok(listing()) })
        vi.stubGlobal('fetch', fetchMock)
        render(<AccessPage project="classify" />)

        const ada = await row('Ada Lovelace')
        expect(within(ada).queryByRole('switch', { name: /admin role/ })).toBeNull()

        fireEvent.click(within(ada).getByRole('button', { name: 'Roles for Ada Lovelace' }))

        expect(await screen.findByRole('switch', { name: 'admin role for Ada Lovelace' })).toBeInTheDocument()
    })

    it('offers the role controls to a user with no recorded usage', async () => {
        // The one being granted access for the first time is exactly the one analytics has never
        // seen, and the panel used to return early on missing usage — hiding the control from them.
        vi.stubGlobal('fetch', serve({ list: () => ok(listing()) }))
        render(<AccessPage project="classify" />)

        const quiet = await row('Quiet Newcomer')
        fireEvent.click(within(quiet).getByRole('button', { name: 'Roles for Quiet Newcomer' }))

        expect(await screen.findByRole('switch', { name: 'admin role for Quiet Newcomer' })).toBeInTheDocument()
        expect(screen.getByText(/No usage recorded/)).toBeInTheDocument()
    })
})

describe('adding a user', () => {
    const created = {
        user_id: 'pending_deadbeef',
        email: 'grace@example.com',
        name: 'Grace Hopper',
        provider: 'google',
        roles: ['admin'],
        disabled: false,
        pending: true,
        in_directory: true,
        usage: null,
    }

    const openForm = async () => {
        render(<AccessPage project="classify" />)
        fireEvent.click(await screen.findByRole('button', { name: 'Add user' }))
        return screen.getByRole('form', { name: 'Add a user' })
    }


    const fill = (form: HTMLElement, email: string, name: string) => {
        fireEvent.change(within(form).getByLabelText('Email'), { target: { value: email } })
        fireEvent.change(within(form).getByLabelText('Name'), { target: { value: name } })
    }

    it('offers a checkbox per declared role rather than only admin', async () => {
        const form = await openForm()
        const roles = within(form).getByRole('group', { name: 'Roles' })
        expect(within(roles).getByRole('checkbox', { name: 'admin' })).toBeInTheDocument()
        expect(within(roles).getByRole('checkbox', { name: 'reviewer' })).toBeInTheDocument()
    })

    it('falls back to admin on a project that declares no roles', async () => {
        vi.stubGlobal(
            'fetch',
            serve({
                list: () =>
                    ok(listing({ directory: { available: true, truncated: false, instance: 'travel', providers: ['google'] } })),
            })
        )
        const form = await openForm()
        const roles = within(form).getByRole('group', { name: 'Roles' })
        expect(within(roles).getByRole('checkbox', { name: 'admin' })).toBeInTheDocument()
        expect(within(roles).queryByRole('checkbox', { name: 'reviewer' })).not.toBeInTheDocument()
    })

    it('is not offered at all when the project serves no sign-in provider', async () => {
        // A pre-created grant is claimed at sign-in, so with no provider there is nothing to claim
        // it — offering the form would only produce a 422.
        vi.stubGlobal(
            'fetch',
            serve({
                list: () =>
                    ok(listing({ directory: { available: true, truncated: false, instance: 'travel', providers: [] } })),
            })
        )
        render(<AccessPage project="classify" />)
        await screen.findByRole('checkbox', { name: 'Select Ada Lovelace' })
        expect(screen.queryByRole('button', { name: 'Add user' })).not.toBeInTheDocument()
    })

    it('says which instance the user is written to', async () => {
        // The directory is per instance (ADR 0025) and this write reaches exactly one of them.
        const form = await openForm()
        expect(within(form).getByText('travel')).toBeInTheDocument()
    })

    it('sends the drafted user and puts the new row at the top', async () => {
        const post = vi.fn((_body: unknown) => new Response(JSON.stringify(created), { status: 201 }))
        vi.stubGlobal('fetch', serve({ list: () => ok(listing()), post }))

        const form = await openForm()
        fill(form, 'grace@example.com', 'Grace Hopper')
        fireEvent.click(within(within(form).getByRole('group', { name: 'Roles' })).getByRole('checkbox', { name: 'admin' }))
        fireEvent.submit(form)

        await waitFor(() => expect(post).toHaveBeenCalled())
        expect(post.mock.calls[0][0]).toEqual({
            email: 'grace@example.com',
            name: 'Grace Hopper',
            roles: ['admin'],
            provider: 'google',
        })

        const grace = await row('Grace Hopper')
        expect(chip(grace, 'pending')).toBeInTheDocument()
        // The form closes on success, so a second submit cannot repeat the create.
        expect(screen.queryByRole('form', { name: 'Add a user' })).not.toBeInTheDocument()
    })

    it('trims what the operator typed before sending it', async () => {
        const post = vi.fn((_body: unknown) => new Response(JSON.stringify(created), { status: 201 }))
        vi.stubGlobal('fetch', serve({ list: () => ok(listing()), post }))

        const form = await openForm()
        fill(form, '  grace@example.com  ', '  Grace Hopper  ')
        fireEvent.submit(form)

        await waitFor(() => expect(post).toHaveBeenCalled())
        expect(post.mock.calls[0][0]).toMatchObject({ email: 'grace@example.com', name: 'Grace Hopper' })
    })

    it('names the bad field instead of spending a round trip on it', async () => {
        const post = vi.fn((_body: unknown) => new Response(JSON.stringify(created), { status: 201 }))
        vi.stubGlobal('fetch', serve({ list: () => ok(listing()), post }))

        const form = await openForm()
        fill(form, 'not-an-address', '')
        fireEvent.submit(form)

        expect(await within(form).findByText(/does not look like an email/i)).toBeInTheDocument()
        expect(within(form).getByText(/name is required/i)).toBeInTheDocument()
        expect(post).not.toHaveBeenCalled()
    })

    it('catches a duplicate address against the listing it already has', async () => {
        const form = await openForm()
        fill(form, 'ADA@example.com', 'Ada Again')
        fireEvent.submit(form)
        expect(await within(form).findByText(/already has a user with that address/i)).toBeInTheDocument()
    })

    it('surfaces the project’s refusal and keeps the draft to fix', async () => {
        vi.stubGlobal(
            'fetch',
            serve({
                list: () => ok(listing()),
                post: () =>
                    new Response(JSON.stringify({ detail: 'That address is already in the directory' }), {
                        status: 409,
                    }),
            })
        )

        const form = await openForm()
        fill(form, 'grace@example.com', 'Grace Hopper')
        fireEvent.submit(form)

        await waitFor(() => expect(screen.getByRole('alert')).toHaveTextContent(/already in the directory/i))
        // Nothing was inserted, and the form is still there with what was typed.
        expect(screen.queryByRole('checkbox', { name: 'Select Grace Hopper' })).not.toBeInTheDocument()
        expect(within(form).getByLabelText('Email')).toHaveValue('grace@example.com')
    })

    it('closes the form without creating anything on cancel', async () => {
        const post = vi.fn((_body: unknown) => new Response(JSON.stringify(created), { status: 201 }))
        vi.stubGlobal('fetch', serve({ list: () => ok(listing()), post }))

        const form = await openForm()
        fill(form, 'grace@example.com', 'Grace Hopper')
        fireEvent.click(screen.getByRole('button', { name: 'Cancel' }))

        expect(screen.queryByRole('form', { name: 'Add a user' })).not.toBeInTheDocument()
        expect(post).not.toHaveBeenCalled()
    })
})

describe('adding a local password account', () => {
    const createdLocal = {
        user_id: 'ada.lovelace@example.com',
        email: null,
        name: 'ada.lovelace@example.com',
        provider: 'password',
        roles: ['admin'],
        disabled: false,
        pending: false,
        in_directory: true,
        usage: null,
    }

    const openWith = async (post?: (body: unknown) => Response) => {
        vi.stubGlobal('fetch', serve({ list: () => ok(bothProviders()), post }))
        render(<AccessPage project="classify" />)
        fireEvent.click(await screen.findByRole('button', { name: 'Add user' }))
        return screen.getByRole('form', { name: 'Add a user' })
    }

    it('swaps the address fields for a username and a secret', async () => {
        const form = await openWith()
        expect(within(form).getByLabelText('Email address')).toBeInTheDocument()
        expect(within(form).getByLabelText('Password')).toBeInTheDocument()
        // The OAuth2 half's fields are gone, not merely ignored — an operator filling in an email
        // for an account that will never have one is a form telling them something untrue.
        expect(within(form).queryByLabelText('Email')).not.toBeInTheDocument()
        expect(within(form).queryByLabelText('Name')).not.toBeInTheDocument()
    })

    it('masks the secret and keeps it out of the browser’s password manager', async () => {
        const form = await openWith()
        const password = within(form).getByLabelText('Password')
        expect(password).toHaveAttribute('type', 'password')
        // The operator is setting someone else's credential; offering to save it would attach
        // another person's password to this login.
        expect(password).toHaveAttribute('autocomplete', 'new-password')
    })

    it('sends the local half only, never the untouched address fields', async () => {
        const post = vi.fn((_body: unknown) => new Response(JSON.stringify(createdLocal), { status: 201 }))
        const form = await openWith(post)
        fireEvent.change(within(form).getByLabelText('Email address'), { target: { value: '  ADA.Lovelace@Example.com ' } })
        fireEvent.change(within(form).getByLabelText('Password'), { target: { value: 'a-long-enough-secret' } })
        fireEvent.click(within(within(form).getByRole('group', { name: 'Roles' })).getByRole('checkbox', { name: 'admin' }))
        fireEvent.submit(form)

        await waitFor(() => expect(post).toHaveBeenCalled())
        expect(post.mock.calls[0][0]).toEqual({
            provider: 'password',
            roles: ['admin'],
            username: 'ada.lovelace@example.com',
            password: 'a-long-enough-secret',
            must_change_password: true,
        })
    })

    it('offers the forced password change, on by default', async () => {
        const post = vi.fn((_body: unknown) => new Response(JSON.stringify(createdLocal), { status: 201 }))
        const form = await openWith(post)
        const toggle = within(form).getByRole('checkbox', { name: /choose a new password/i })
        expect(toggle).toBeChecked()

        fireEvent.click(toggle)
        fireEvent.change(within(form).getByLabelText('Email address'), { target: { value: 'ada.lovelace@example.com' } })
        fireEvent.change(within(form).getByLabelText('Password'), { target: { value: 'a-long-enough-secret' } })
        fireEvent.submit(form)

        await waitFor(() => expect(post).toHaveBeenCalled())
        expect(post.mock.calls[0][0]).toMatchObject({ must_change_password: false })
    })

    it('names a bad address or a short secret without spending a round trip', async () => {
        const post = vi.fn((_body: unknown) => new Response(JSON.stringify(createdLocal), { status: 201 }))
        const form = await openWith(post)
        fireEvent.change(within(form).getByLabelText('Email address'), { target: { value: 'x' } })
        fireEvent.change(within(form).getByLabelText('Password'), { target: { value: 'short' } })
        fireEvent.submit(form)

        expect(await within(form).findByText(/An email address/i)).toBeInTheDocument()
        expect(within(form).getByText(/At least 12 characters\./)).toBeInTheDocument()
        expect(post).not.toHaveBeenCalled()
    })

    it('inserts the new account as active, not pending — it can sign in now', async () => {
        const post = vi.fn((_body: unknown) => new Response(JSON.stringify(createdLocal), { status: 201 }))
        const form = await openWith(post)
        fireEvent.change(within(form).getByLabelText('Email address'), { target: { value: 'ada.lovelace@example.com' } })
        fireEvent.change(within(form).getByLabelText('Password'), { target: { value: 'a-long-enough-secret' } })
        fireEvent.submit(form)

        const row = await screen.findByRole('checkbox', { name: 'Select ada.lovelace@example.com' })
        // eslint-disable-next-line testing-library/no-node-access -- the row is the assertion target
        expect(chip(row.closest('tr') as HTMLElement, 'active')).toBeInTheDocument()
    })

    it('never asks which provider — the project decides, and the answer is the same account', async () => {
        // The picker was a false choice: a pending grant records no provider and is claimed by the
        // first sign-in that verifies the address, and a local account is resolved onto by a later
        // issuer asserting that same address (ADR 0069). Serving `password` means the local half,
        // and nothing else in the form is a question about it.
        const form = await openWith()
        expect(within(form).queryByLabelText('Signs in with')).not.toBeInTheDocument()
        expect(within(form).queryByRole('combobox')).not.toBeInTheDocument()
        expect(within(form).getByLabelText('Email address')).toBeInTheDocument()
        // And the form says so, rather than leaving the operator to know it.
        expect(within(form).getByText(/resolves to this same account/i)).toBeInTheDocument()
    })

    it('falls back to the held-until-first-sign-in half when the project stores no passwords', async () => {
        vi.stubGlobal('fetch', serve({ list: () => ok(listing()) }))
        render(<AccessPage project="classify" />)
        fireEvent.click(await screen.findByRole('button', { name: 'Add user' }))
        const form = screen.getByRole('form', { name: 'Add a user' })
        expect(within(form).queryByLabelText('Signs in with')).not.toBeInTheDocument()
        expect(within(form).getByLabelText('Email')).toBeInTheDocument()
        expect(within(form).queryByLabelText('Password')).not.toBeInTheDocument()
    })
})

describe('removing a user', () => {
    /** Disabling keeps the account and can be undone; removing is the other lever, and the one that
     *  had no control at all — `rb2-auth` served no DELETE until ADR 0147. */
    it('removes a user from the project once the operator confirms', async () => {
        const removed: string[] = []
        vi.stubGlobal(
            'fetch',
            serve({
                list: () => ok(listing()),
                remove: (url) => {
                    removed.push(url)
                    return ok({ user_id: 'ada', roles: [], disabled: false, in_directory: true })
                },
            })
        )
        vi.spyOn(window, 'confirm').mockReturnValue(true)
        render(<AccessPage project="classify" />)

        fireEvent.click(await screen.findByRole('button', { expanded: false, name: /^Ada Lovelace/ }))
        fireEvent.click(await screen.findByRole('button', { name: 'Remove from this project' }))

        await waitFor(() => expect(removed).toHaveLength(1))
        expect(removed[0]).toBe('/api/agents/classify/users/ada')
        // Gone from the table without a reload: the project answered, so the row is not theirs any more.
        await waitFor(() => expect(screen.queryByText('Ada Lovelace')).toBeNull())
    })

    /** The one write here that cannot be undone by clicking the same control again, so it asks
     *  first — and a refusal is a refusal, not a slower yes. */
    it('sends nothing when the confirmation is declined', async () => {
        const removed: string[] = []
        vi.stubGlobal(
            'fetch',
            serve({
                list: () => ok(listing()),
                remove: (url) => {
                    removed.push(url)
                    return ok({})
                },
            })
        )
        vi.spyOn(window, 'confirm').mockReturnValue(false)
        render(<AccessPage project="classify" />)

        fireEvent.click(await screen.findByRole('button', { expanded: false, name: /^Ada Lovelace/ }))
        fireEvent.click(await screen.findByRole('button', { name: 'Remove from this project' }))

        expect(removed).toEqual([])
        expect(screen.getByText('Ada Lovelace')).toBeInTheDocument()
    })

    /** A usage-only id has no directory row to delete, so the control is not drawn for one: every
     *  other control on such a row is already withheld for the same reason. */
    it('is not offered for an id the directory never recorded', async () => {
        render(<AccessPage project="classify" />)

        fireEvent.click(await screen.findByRole('button', { expanded: false, name: /^guest/ }))

        expect(screen.queryByRole('button', { name: 'Remove from this project' })).toBeNull()
    })
})
