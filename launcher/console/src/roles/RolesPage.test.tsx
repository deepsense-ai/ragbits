/**
 * The Roles page driven through the DOM: that Edit opens the role you clicked and saves it, that
 * Delete removes one nobody holds, and that a role somebody holds says so rather than failing at
 * the launcher.
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { RolesPage } from './RolesPage'
import type { Catalogue, RolesListing } from '../permissions'

const CATALOGUE: Catalogue = {
    permissions: [
        { id: 'admin:projects:read', group: 'Projects', label: 'Read projects', help: '', scopable: true },
        { id: 'admin:logs:read', group: 'Logs', label: 'Read logs', help: '', scopable: true },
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
            description: 'the launcher-wide role',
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
    in_use: { admin: 2 },
}

let sent: { url: string; method: string; body: unknown }[] = []
/** Roles as the fake launcher holds them — a delete has to actually remove one, or the reload
 *  every write ends with would hand the page back what it just deleted. */
let held: RolesListing

beforeEach(() => {
    sent = []
    held = { roles: [...ROLES.roles], in_use: { ...ROLES.in_use } }
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
        const method = init?.method ?? 'GET'
        if (method !== 'GET') {
            const body = init?.body ? JSON.parse(String(init.body)) : undefined
            sent.push({ url, method, body })
            if (method === 'DELETE') {
                const id = url.split('/').pop()!
                held = { ...held, roles: held.roles.filter((role) => role.id !== id) }
                return new Response(null, { status: 204 })
            }
            return new Response(JSON.stringify({ ...ROLES.roles[1], ...(body as object) }), { status: 200 })
        }
        if (url === '/api/users') {
            return new Response(JSON.stringify({
                admins: [{ subject: 'ada@corp', role: 'admin' }, { subject: 'bo@corp', role: 'admin' }],
            }), { status: 200 })
        }
        return new Response(JSON.stringify(url === '/api/roles' ? held : CATALOGUE), { status: 200 })
    }))
    vi.stubGlobal('confirm', () => true)
})
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const open = async (mayEdit = true) => {
    render(<RolesPage projects={['travel', 'trip-concierge']} mayEdit={mayEdit} />)
    await waitFor(() => expect(screen.getByText('Log reader')).toBeTruthy())
}

/** A role's card. The listing is cards rather than rows: a role's permissions are an
 *  unbounded list of chips, and in a table they scrolled the actions off the right edge. */
const cardOf = (name: string) => screen.getByText(name).closest('.roleCard')! as HTMLElement

describe('editing a role', () => {
    it('opens the role that was clicked, with its grants already ticked', async () => {
        await open()
        fireEvent.click(within(cardOf('Log reader')).getByRole('button', { name: 'Edit' }))

        expect(screen.getByText('Edit log-reader')).toBeTruthy()
        const logs = screen.getByRole('checkbox', { name: /Read logs/ }) as HTMLInputElement
        expect(logs.checked).toBe(true)
        // ...and the reach it was saved with, not a default of "all projects".
        expect((screen.getByLabelText('Reach of Read logs') as HTMLSelectElement).value).toBe('some')
        expect((screen.getByRole('button', { name: 'travel' }) as HTMLButtonElement).getAttribute('aria-pressed')).toBe('true')
    })

    it('saves the edit as a PATCH on that role', async () => {
        await open()
        fireEvent.click(within(cardOf('Log reader')).getByRole('button', { name: 'Edit' }))
        fireEvent.click(screen.getByRole('checkbox', { name: /Read projects/ }))
        fireEvent.click(screen.getByRole('button', { name: 'Save role' }))

        await waitFor(() => expect(sent).toHaveLength(1))
        expect(sent[0].url).toBe('/api/roles/log-reader')
        expect(sent[0].method).toBe('PATCH')
        const body = sent[0].body as { grants: { permission: string }[] }
        expect(body.grants.map((g) => g.permission).sort()).toEqual(['admin:logs:read', 'admin:projects:read'])
    })

    it('the id cannot be retyped on an edit — it is the row\'s key', async () => {
        await open()
        fireEvent.click(within(cardOf('Log reader')).getByRole('button', { name: 'Edit' }))
        expect((screen.getByLabelText(/^ID/) as HTMLInputElement).disabled).toBe(true)
    })
})

describe('a role with more grants than a card shows', () => {
    /** Nine grants, against a cap of six — the `admin` role's real shape is thirteen. */
    const wide = {
        ...ROLES.roles[1],
        id: 'wide',
        display_name: 'Wide role',
        grants: Array.from({ length: 9 }, (_, i) => ({ permission: `logs.read${i || ''}` })),
    }

    it('caps the chips and offers the rest, so one big role does not stretch its row', async () => {
        vi.stubGlobal('fetch', vi.fn(async (url: string) => new Response(JSON.stringify(
            url === '/api/roles' ? { roles: [wide], in_use: {} } : CATALOGUE), { status: 200 })))
        render(<RolesPage projects={[]} mayEdit />)
        await waitFor(() => expect(screen.getByText('Wide role')).toBeTruthy())

        const chips = () => cardOf('Wide role').querySelectorAll('.accessState')
        expect(chips()).toHaveLength(6)
        fireEvent.click(screen.getByRole('button', { name: '+3 more' }))
        expect(chips()).toHaveLength(9)
        fireEvent.click(screen.getByRole('button', { name: 'show fewer' }))
        expect(chips()).toHaveLength(6)
    })
})

describe('deleting a role', () => {
    it('deletes one nobody holds, once confirmed', async () => {
        await open()
        fireEvent.click(within(cardOf('Log reader')).getByRole('button', { name: 'Delete' }))
        // Scoped to the confirmation: the row's own Delete toggle is still on the page, and
        // clicking that one would close the confirmation rather than act on it.
        const confirm = screen.getByText('Nobody holds it.').closest('.confirmDelete')!
        fireEvent.click(within(confirm as HTMLElement).getByRole('button', { name: 'Delete' }))

        await waitFor(() => expect(sent).toHaveLength(1))
        expect(sent[0]).toMatchObject({ url: '/api/roles/log-reader', method: 'DELETE' })
        await waitFor(() => expect(screen.queryByText('Log reader')).toBeNull())
    })

    // The launcher refuses to delete a held role, and refusing was all the console did — which
    // left every role that had ever been assigned undeletable. Moving the holders is the way
    // through, and offering it here beats sending the operator to another page to do it by hand.
    it('a role somebody holds moves them first, in one gesture', async () => {
        await open()
        fireEvent.click(within(cardOf('Administrator')).getByRole('button', { name: 'Delete' }))
        expect(screen.getByText(/2 users hold it/)).toBeTruthy()

        const confirm = screen.getByRole('button', { name: 'Move and delete' }) as HTMLButtonElement
        expect(confirm.disabled).toBe(true)

        fireEvent.click(screen.getByRole('button', { name: 'Move holders of admin to' }))
        fireEvent.click(within(screen.getByRole('listbox')).getByRole('option', { name: /Log reader/ }))
        expect((screen.getByRole('button', { name: 'Move and delete' }) as HTMLButtonElement).disabled).toBe(false)
        fireEvent.click(screen.getByRole('button', { name: 'Move and delete' }))

        // One PATCH per holder, then the delete — sequential writes, not a pretend-atomic group.
        await waitFor(() => expect(sent).toHaveLength(3))
        expect(sent.slice(0, 2).map((call) => [call.method, (call.body as { role: string }).role]))
            .toEqual([['PATCH', 'log-reader'], ['PATCH', 'log-reader']])
        expect(sent[2]).toMatchObject({ url: '/api/roles/admin', method: 'DELETE' })
    })

    it('refuses to strand the holders when it is the only role there is', async () => {
        vi.stubGlobal('fetch', vi.fn(async (url: string) => new Response(JSON.stringify(
            url === '/api/roles'
                ? { roles: [ROLES.roles[0]], in_use: { admin: 2 } }
                : CATALOGUE), { status: 200 })))
        render(<RolesPage projects={[]} mayEdit />)
        await waitFor(() => expect(screen.getByText('Administrator')).toBeTruthy())
        fireEvent.click(screen.getByRole('button', { name: 'Delete' }))

        expect(screen.getByText(/only role there is/)).toBeTruthy()
        expect((screen.getByRole('button', { name: 'Move and delete' }) as HTMLButtonElement).disabled).toBe(true)
    })
})

describe('without permission to manage roles', () => {
    it('offers no Edit, no Delete and no builder', async () => {
        await open(false)
        expect((within(cardOf('Log reader')).getByRole('button', { name: 'Edit' }) as HTMLButtonElement).disabled).toBe(true)
        expect((within(cardOf('Log reader')).getByRole('button', { name: 'Delete' }) as HTMLButtonElement).disabled).toBe(true)
        expect(screen.queryByRole('button', { name: 'Build a role' })).toBeNull()
    })
})

describe('the listing', () => {
    it('searches by name, id, description and the permissions a role grants', async () => {
        await open()
        const search = screen.getByLabelText('Search roles')
        fireEvent.change(search, { target: { value: 'admin:logs:read' } })
        expect(screen.queryByText('Administrator')).toBeNull()
        expect(screen.getByText('Log reader')).toBeTruthy()

        fireEvent.change(search, { target: { value: 'launcher-wide' } })
        expect(screen.getByText('Administrator')).toBeTruthy()
        expect(screen.queryByText('Log reader')).toBeNull()

        fireEvent.change(search, { target: { value: 'zzz' } })
        expect(screen.getByText('No role matches')).toBeTruthy()
    })

    it('says which roles can govern, and how many hold each', async () => {
        await open()
        expect(within(cardOf('Administrator')).getByText('governs')).toBeTruthy()
        expect(within(cardOf('Administrator')).getByText(/users hold it/)).toBeTruthy()
        expect(within(cardOf('Log reader')).queryByText('governs')).toBeNull()
        expect(within(cardOf('Log reader')).getByText(/0/)).toBeTruthy()
    })

    it('the builder opens from the toolbar and closes again', async () => {
        await open()
        // Scoped to the toolbar: the form carries a Cancel of its own once it is open.
        const tools = () => document.querySelector('.accessTools') as HTMLElement
        fireEvent.click(within(tools()).getByRole('button', { name: 'Build a role' }))
        expect(screen.getByText('New role')).toBeTruthy()
        fireEvent.click(within(tools()).getByRole('button', { name: 'Cancel' }))
        expect(screen.queryByText('New role')).toBeNull()
    })
})
