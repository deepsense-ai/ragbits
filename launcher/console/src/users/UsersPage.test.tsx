/**
 * The Users page's two new surfaces, driven through the DOM: picking a role by search, and editing
 * one person's exceptions.
 *
 * The pure arithmetic lives in `usersState.test.ts`; these are the parts that only exist as
 * interaction — that the picker filters, that revoking a role's grant writes a *deny* rather than
 * editing the role, and that the save sends the whole list.
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { UsersPage } from './UsersPage'
import type { ConsoleAccount } from './usersState'
import type { Catalogue, RolesListing } from '../permissions'

const CATALOGUE: Catalogue = {
    permissions: [
        { id: 'admin:logs:read', group: 'Logs', label: 'Read logs', help: '', scopable: true },
        { id: 'admin:auth:users:manage', group: 'Project users', label: 'Manage project users', help: '', scopable: true },
        { id: 'admin:console:users:manage', group: 'Console', label: 'Manage console users', help: '', scopable: false },
        { id: 'admin:console:roles:manage', group: 'Console', label: 'Manage roles', help: '', scopable: false },
    ],
    governing: ['admin:console:users:manage', 'admin:console:roles:manage'],
}

const ROLES: RolesListing = {
    roles: [
        {
            id: 'admin',
            display_name: 'Administrator',
            description: 'governs',
            grants: [{ permission: 'admin:console:users:manage' }, { permission: 'admin:console:roles:manage' }],
            built_in: true,
            created_at: '2026-09-04T00:00:00Z',
            updated_at: '2026-09-04T00:00:00Z',
        },
        {
            id: 'log-reader',
            display_name: 'Log reader',
            description: 'reads logs',
            grants: [{ permission: 'admin:logs:read', projects: ['travel'] }],
            built_in: false,
            created_at: '2026-09-04T00:00:00Z',
            updated_at: '2026-09-04T00:00:00Z',
        },
    ],
    in_use: { admin: 1, 'log-reader': 1 },
}

// Display names differ from subjects on purpose: a fixture where they match cannot tell a query
// that found the name from one that found the address.
const account = (subject: string, over: Partial<ConsoleAccount> = {}): ConsoleAccount => ({
    subject,
    display_name: subject.split('@')[0].toUpperCase(),
    role: 'admin',
    disabled: false,
    created_at: '2026-09-04T00:00:00Z',
    updated_at: '2026-09-04T00:00:00Z',
    ...over,
})

const USERS = { admins: [account('root@corp'), account('scout@corp', { role: 'log-reader' })], default_password_stands: false }

/** Every write the page makes, in order, so a test can assert the body rather than the call count. */
let sent: { url: string; method: string; body: unknown }[] = []

/** Three projects, one of each shape the create form has to handle. */
const DIRECTORIES: Record<string, { providers: string[]; roles?: string[] }> = {
    travel: { providers: ['password', 'corp-sso'], roles: ['admin', 'analyst'] },
    'sso-only': { providers: ['corp-sso', 'google'] },
    dark: { providers: [] },
}

const answer = (url: string): unknown => {
    if (url.startsWith('/api/agents/')) {
        return { directory: DIRECTORIES[decodeURIComponent(url.split('/')[3])] ?? { providers: [] } }
    }
    if (url.startsWith('/api/users')) return USERS
    if (url === '/api/roles') return ROLES
    if (url === '/api/permissions') return CATALOGUE
    return {}
}

beforeEach(() => {
    sent = []
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
        const method = init?.method ?? 'GET'
        if (method !== 'GET') {
            const body = init?.body ? JSON.parse(String(init.body)) : undefined
            sent.push({ url, method, body })
            // Echo the account back the way the launcher does.
            const subject = (body as { subject?: string })?.subject ?? ''
            return new Response(JSON.stringify({ ...account(subject), ...(body as object) }), { status: 200 })
        }
        return new Response(JSON.stringify(answer(url)), { status: 200 })
    }))
})
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const open = async () => {
    render(<UsersPage projects={['travel', 'sso-only', 'dark']} self="root@corp" providers={[]} />)
    await waitFor(() => expect(screen.getByText('scout@corp')).toBeTruthy())
}

describe('the role picker', () => {
    const picker = (subject: string) => screen.getByRole('button', { name: `Console role for ${subject}` })

    it('shows the role a person holds by its display name, not its id', async () => {
        await open()
        expect(picker('scout@corp').textContent).toContain('Log reader')
    })

    it('filters the list and assigns the picked role', async () => {
        await open()
        fireEvent.click(picker('scout@corp'))
        fireEvent.change(screen.getByRole('combobox'), { target: { value: 'admin' } })
        const listbox = screen.getByRole('listbox', { name: 'Console role for scout@corp' })
        expect(within(listbox).queryByText('Log reader')).toBeNull()

        fireEvent.click(within(listbox).getByRole('option', { name: /Administrator/ }))
        await waitFor(() => expect(sent).toHaveLength(1))
        expect(sent[0]).toMatchObject({
            url: '/api/users',
            method: 'PATCH',
            body: { subject: 'scout@corp', role: 'admin' },
        })
    })

    it('a filter that matches nothing says so rather than showing an empty box', async () => {
        await open()
        fireEvent.click(picker('scout@corp'))
        fireEvent.change(screen.getByRole('combobox'), { target: { value: 'zzz' } })
        expect(screen.getByText('no role matches')).toBeTruthy()
    })

    // Roles are built, so their number has no bound — a radio per role stops being a choice
    // anybody can make somewhere around a dozen.
    it('the create form picks a role by search too, not a radio each', async () => {
        await open()
        // The form is behind the toolbar's toggle now, as the Access tab's is.
        fireEvent.click(screen.getByRole('button', { name: 'Add user' }))
        expect(screen.queryByRole('radio')).toBeNull()
        fireEvent.click(screen.getByRole('button', { name: 'Console role for the new user' }))
        fireEvent.change(screen.getByRole('combobox'), { target: { value: 'log' } })
        const listbox = screen.getByRole('listbox', { name: 'Console role for the new user' })
        expect(within(listbox).queryByText('Administrator')).toBeNull()
        fireEvent.click(within(listbox).getByRole('option', { name: /Log reader/ }))
        expect(screen.getByRole('button', { name: 'Console role for the new user' }).textContent).toContain('Log reader')
    })
})

describe('the overrides editor', () => {
    const expand = async (subject: string) => {
        await open()
        const row = screen.getByText(subject).closest('tr')!
        fireEvent.click(within(row).getByRole('button', { name: /Exceptions/ }))
    }

    it('revoking what the role grants writes a deny, not an edit to the role', async () => {
        await expand('scout@corp')
        fireEvent.click(screen.getByRole('button', { name: 'revoke' }))
        fireEvent.click(screen.getByRole('button', { name: 'Save exceptions' }))

        await waitFor(() => expect(sent).toHaveLength(1))
        expect(sent[0].url).toBe('/api/users/overrides')
        expect(sent[0].method).toBe('PUT')
        expect(sent[0].body).toMatchObject({
            subject: 'scout@corp',
            overrides: [{ effect: 'deny', permission: 'admin:logs:read' }],
        })
    })

    it('adds a scoped, expiring permission and sends the whole list', async () => {
        await expand('scout@corp')
        fireEvent.click(screen.getByRole('button', { name: 'Add a permission' }))
        // The permission list grows with the launcher's routes, so it is searched, not scrolled.
        fireEvent.click(screen.getByRole('button', { name: 'Permission' }))
        // Named, because a bare `<select>` is a combobox too — the allow/deny one sits beside it.
        fireEvent.change(screen.getByRole('combobox', { name: 'Permission' }), { target: { value: 'project users' } })
        fireEvent.click(within(screen.getByRole('listbox', { name: 'Permission' })).getByRole('option', { name: /Manage project users/ }))
        fireEvent.change(screen.getByLabelText('Reach'), { target: { value: 'some' } })
        fireEvent.click(screen.getByRole('button', { name: 'travel' }))
        fireEvent.change(screen.getByLabelText('Expires'), { target: { value: '2026-09-11T12:00' } })
        fireEvent.click(screen.getByRole('button', { name: 'Add' }))
        fireEvent.click(screen.getByRole('button', { name: 'Save exceptions' }))

        await waitFor(() => expect(sent).toHaveLength(1))
        const body = sent[0].body as { overrides: { permission: string; projects: string[]; expires_at: string }[] }
        expect(body.overrides).toHaveLength(1)
        expect(body.overrides[0].permission).toBe('admin:auth:users:manage')
        expect(body.overrides[0].projects).toEqual(['travel'])
        expect(body.overrides[0].expires_at).toBeTruthy()
    })

    it('the permission list stays open while it scrolls, and closes when the page does', async () => {
        await expand('scout@corp')
        fireEvent.click(screen.getByRole('button', { name: 'Add a permission' }))
        fireEvent.click(screen.getByRole('button', { name: 'Permission' }))
        const list = screen.getByRole('listbox', { name: 'Permission' })

        fireEvent.scroll(list)
        expect(screen.queryByRole('listbox', { name: 'Permission' })).not.toBeNull()
        // A filter longer than its input scrolls the input itself.
        fireEvent.scroll(screen.getByRole('combobox', { name: 'Permission' }))
        expect(screen.queryByRole('listbox', { name: 'Permission' })).not.toBeNull()

        fireEvent.scroll(document)
        await waitFor(() => expect(screen.queryByRole('listbox', { name: 'Permission' })).toBeNull())
    })

    // The whole point of an editor over a set: the save is refused until something changed, so an
    // operator who opened a row to look does not write an identical list back over somebody's.
    it('save is disabled until the set actually changes', async () => {
        await expand('scout@corp')
        const save = screen.getByRole('button', { name: 'Save exceptions' }) as HTMLButtonElement
        expect(save.disabled).toBe(true)
        fireEvent.click(screen.getByRole('button', { name: 'revoke' }))
        expect((screen.getByRole('button', { name: 'Save exceptions' }) as HTMLButtonElement).disabled).toBe(false)
    })

    it('an expired exception is labelled as granting nothing', async () => {
        const lapsed = account('scout@corp', {
            role: 'log-reader',
            overrides: [{ effect: 'allow', permission: 'admin:logs:read', projects: null, expires_at: '2020-01-01T00:00:00Z' }],
        })
        vi.stubGlobal('fetch', vi.fn(async (url: string) =>
            new Response(JSON.stringify(
                url.startsWith('/api/users') ? { admins: [account('root@corp'), lapsed], default_password_stands: false }
                : url === '/api/roles' ? ROLES : CATALOGUE), { status: 200 })))
        await expand('scout@corp')
        expect(screen.getByText('expired — grants nothing')).toBeTruthy()
    })
})

describe('the listing', () => {
    it('searches, and says so rather than showing an empty table', async () => {
        await open()
        const search = screen.getByLabelText('Search users')
        fireEvent.change(search, { target: { value: 'scout' } })
        expect(screen.queryByText('root@corp')).toBeNull()
        expect(screen.getByText('scout@corp')).toBeTruthy()

        fireEvent.change(search, { target: { value: 'zzz' } })
        expect(screen.getByText('No user matches')).toBeTruthy()
    })

    it('the create form is behind a toggle, so the table is what the page opens on', async () => {
        await open()
        expect(screen.queryByText('New console user')).toBeNull()
        fireEvent.click(screen.getByRole('button', { name: 'Add user' }))
        expect(screen.getByText('New console user')).toBeTruthy()
        // Scoped to the toolbar: the form carries a Cancel of its own once it is open.
        const tools = document.querySelector('.accessTools') as HTMLElement
        fireEvent.click(within(tools).getByRole('button', { name: 'Cancel' }))
        expect(screen.queryByText('New console user')).toBeNull()
    })
})

describe('provisioning into projects', () => {
    const openForm = async () => {
        await open()
        fireEvent.click(screen.getByRole('button', { name: 'Add user' }))
        fireEvent.change(screen.getByLabelText(/SUBJECT/), { target: { value: 'new@corp.io' } })
    }
    const tick = async (project: string) => {
        fireEvent.click(screen.getByRole('checkbox', { name: project }))
        await waitFor(() => expect(screen.queryByText('reading…')).toBeNull())
    }

    it('the marker hides the whole project step until it is on', async () => {
        await openForm()
        expect(screen.queryByRole('checkbox', { name: 'travel' })).toBeNull()
        fireEvent.click(screen.getByRole('checkbox', { name: /Also give them an account inside projects/ }))
        expect(screen.getByRole('checkbox', { name: 'travel' })).toBeTruthy()
    })

    it('a password project asks for an initial password and creates a real account', async () => {
        await openForm()
        fireEvent.click(screen.getByRole('checkbox', { name: /Also give them an account inside projects/ }))
        // No password asked for until something needs one.
        expect(screen.queryByLabelText(/INITIAL PROJECT PASSWORD/)).toBeNull()
        await tick('travel')
        expect(screen.getByText(/signs in with a password/)).toBeTruthy()
        fireEvent.change(screen.getByLabelText(/INITIAL PROJECT PASSWORD/), { target: { value: 'a long enough password' } })
        // Roles come from what the project declares, ticked rather than typed.
        fireEvent.click(screen.getByRole('checkbox', { name: 'analyst' }))
        fireEvent.click(screen.getByRole('button', { name: 'Create user' }))

        await waitFor(() => expect(sent).toHaveLength(1))
        const body = sent[0].body as { projects: { project: string; user: Record<string, unknown> }[] }
        expect(body.projects[0]).toEqual({
            project: 'travel',
            user: {
                provider: 'password',
                username: 'new@corp.io',
                password: 'a long enough password',
                must_change_password: true,
                roles: ['analyst'],
            },
        })
    })

    it('an SSO-only project is an invitation, and asks for no password', async () => {
        await openForm()
        fireEvent.click(screen.getByRole('checkbox', { name: /Also give them an account inside projects/ }))
        await tick('sso-only')
        expect(screen.getByText(/claimed at first sign-in/)).toBeTruthy()
        expect(screen.queryByLabelText(/INITIAL PROJECT PASSWORD/)).toBeNull()
        // Two redirect providers is a real choice, so it is asked as one.
        fireEvent.click(screen.getByRole('button', { name: 'Sign-in provider for sso-only' }))
        fireEvent.click(within(screen.getByRole('listbox')).getByRole('option', { name: 'google' }))
        fireEvent.click(screen.getByRole('button', { name: 'Create user' }))

        await waitFor(() => expect(sent).toHaveLength(1))
        const body = sent[0].body as { projects: { user: Record<string, unknown> }[] }
        expect(body.projects[0].user).toMatchObject({ provider: 'google', email: 'new@corp.io' })
        expect(body.projects[0].user).not.toHaveProperty('password')
    })

    // The console's own subject rule is looser than a project's: `new@corp` opens this console
    // fine and is a 422 from every project it is sent to.
    it('refuses a subject the project would refuse, before the account is created', async () => {
        await openForm()
        fireEvent.change(screen.getByLabelText(/SUBJECT/), { target: { value: 'new@corp' } })
        fireEvent.click(screen.getByRole('checkbox', { name: /Also give them an account inside projects/ }))
        await tick('travel')
        expect(screen.getByText(/full email address/)).toBeTruthy()
        expect((screen.getByRole('button', { name: 'Create user' }) as HTMLButtonElement).disabled).toBe(true)
    })

    it('a project that serves no sign-in says so and blocks the submit', async () => {
        await openForm()
        fireEvent.click(screen.getByRole('checkbox', { name: /Also give them an account inside projects/ }))
        await tick('dark')
        expect(screen.getByText(/serves no sign-in/)).toBeTruthy()
        expect((screen.getByRole('button', { name: 'Create user' }) as HTMLButtonElement).disabled).toBe(true)
    })
})

describe('the launcher-wide guard', () => {
    it('the last user who can govern cannot be moved, disabled or deleted', async () => {
        await open()
        const row = screen.getByText('root@corp').closest('tr')!
        expect(within(row).getByText(/the last user who can manage console users and roles/)).toBeTruthy()
        expect((within(row).getByRole('button', { name: 'Delete' }) as HTMLButtonElement).disabled).toBe(true)
        expect((within(row).getByRole('switch') as HTMLButtonElement).disabled).toBe(true)
    })

    it('an operator cannot disable or delete their own account', async () => {
        // Signed in as scout@corp, who is *not* the last governing user — so what freezes this row
        // is that it is theirs, not the launcher-wide guard above. Both take effect on the very
        // next request, which is the screen this was clicked on.
        render(<UsersPage projects={[]} self="scout@corp" providers={[]} />)
        await waitFor(() => expect(screen.getByText('scout@corp')).toBeTruthy())
        const row = screen.getByText('scout@corp').closest('tr')!

        expect(within(row).getByText(/your own account/)).toBeTruthy()
        expect((within(row).getByRole('switch') as HTMLButtonElement).disabled).toBe(true)
        expect((within(row).getByRole('button', { name: 'Delete' }) as HTMLButtonElement).disabled).toBe(true)
        // Their role is still theirs to change: it is reversible by anyone else who governs, and
        // the launcher refuses the one that would leave nobody.
        expect((within(row).getByRole('button', { name: 'Console role for scout@corp' }) as HTMLButtonElement).disabled).toBe(false)

        // Somebody else's row is untouched by this rule.
        const other = screen.getByText('root@corp').closest('tr')!
        expect(within(other).queryByText(/your own account/)).toBeNull()
    })
})
