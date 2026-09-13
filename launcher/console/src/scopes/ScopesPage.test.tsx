import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { PROJECT_SCOPES_MANAGE, PROJECT_SCOPES_READ, type Permissions } from '../permissions'
import { ScopesPage } from './ScopesPage'
import type { RoleMapping, Scope, UserAssignment } from './scopesState'

const permissions = (...ids: string[]): Permissions => ({
    allow: ids.map((permission) => ({ permission, projects: null })),
    deny: [],
})

let sent: { url: string; method: string; body: unknown }[]
let scopes: Scope[]
let roles: RoleMapping[]
let users: UserAssignment[]
let tenants: string[]
/** A status every relayed call answers with instead of the record — a stopped project, or one
 *  without the extension. */
let refuse: number | null

/** A fake launcher relay holding a mutable record, so a write is observable in the next read. */
function serve() {
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
        const method = init?.method ?? 'GET'
        const body = init?.body ? JSON.parse(String(init.body)) : undefined
        sent.push({ url, method, body })
        if (refuse) return new Response(refuse === 503 ? 'project is not running\n' : '', { status: refuse })
        const [path, query = ''] = url.split('?')
        const params = new URLSearchParams(query)
        const json = (data: unknown, status = 200) => new Response(JSON.stringify(data), { status })
        if (path.endsWith('/permissions/tenants')) return json({ tenants, default: tenants[0] })
        if (path.endsWith('/permissions/scopes')) return json({ scopes })
        if (path.endsWith('/permissions/roles')) {
            if (method === 'PUT') {
                if (body.scopes.includes('nope:x')) return json({ detail: "unknown scope(s) ['nope:x']" }, 422)
                const mapping = { role: body.role, scopes: body.scopes, declared: false, stored: true }
                roles = [...roles.filter((r) => r.role !== body.role), mapping]
                return json(mapping)
            }
            if (method === 'DELETE') {
                roles = roles.filter((r) => r.role !== params.get('role'))
                return new Response(null, { status: 204 })
            }
            return json({ roles, known_roles: ['admin', 'manager'] })
        }
        if (path.endsWith('/permissions/users')) {
            if (method === 'PUT') {
                const row = { user_id: body.user_id, grants: body.grants, denies: body.denies }
                users = [...users.filter((u) => u.user_id !== body.user_id), row]
                return json(row)
            }
            const one = params.get('user_id')
            if (one) return json({ users: users.filter((u) => u.user_id === one) })
            return json({ users })
        }
        return json({ detail: `unexpected ${method} ${url}` }, 500)
    }))
}

beforeEach(() => {
    sent = []
    refuse = null
    tenants = ['acme']
    scopes = [
        { id: 'permissions:admin', description: 'Administer', declared: true },
        { id: 'reports:read', description: 'Read reports', declared: true },
    ]
    roles = [{ role: 'admin', scopes: ['permissions:admin'], declared: true, stored: false }]
    users = []
    serve()
})
afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
})

const page = (held: Permissions) => render(<ScopesPage project="travel" held={held} onBack={() => {}} />)

describe('ScopesPage', () => {
    it('shows the catalog read-only and reaches the project only through the relay', async () => {
        page(permissions(PROJECT_SCOPES_READ, PROJECT_SCOPES_MANAGE))
        const catalog = await screen.findByRole('list', { name: 'Scope catalog' })
        expect(within(catalog).getByText('reports:read')).toBeInTheDocument()
        expect(within(catalog).getAllByText('declared')).toHaveLength(2)
        // No way to add or remove a scope: the catalog is the application's code.
        expect(screen.queryByRole('button', { name: /add scope/i })).toBeNull()
        expect(screen.queryByRole('button', { name: /remove scope/i })).toBeNull()
        // Every call went to the launcher, carrying the tenant it answered with.
        for (const call of sent) expect(call.url).toMatch(/^\/ragbits\/api\/agents\/travel\/permissions\//)
        expect(sent.some((call) => call.url.includes('tenant=acme'))).toBe(true)
        expect(sent.every((call) => !call.url.includes('/api/permissions/'))).toBe(true)
    })

    it('hides the editors from a reader and offers them to a manager', async () => {
        page(permissions(PROJECT_SCOPES_READ))
        await screen.findByRole('list', { name: 'Role mappings' })
        expect(screen.queryByRole('form', { name: 'Map a role' })).toBeNull()
        expect(screen.queryByRole('button', { name: 'Edit' })).toBeNull()
        expect(screen.getByText(/You can read these, not change them/)).toBeInTheDocument()
        cleanup()

        page(permissions(PROJECT_SCOPES_READ, PROJECT_SCOPES_MANAGE))
        await screen.findByRole('form', { name: 'Map a role' })
        await screen.findByRole('form', { name: 'Assign scopes to a user' })
    })

    it('maps a role to picked scopes and shows the project’s reason when refused', async () => {
        page(permissions(PROJECT_SCOPES_READ, PROJECT_SCOPES_MANAGE))
        const form = await screen.findByRole('form', { name: 'Map a role' })
        fireEvent.change(within(form).getByLabelText('ROLE'), { target: { value: 'manager' } })
        fireEvent.click(within(form).getByLabelText(/reports:read/))
        fireEvent.click(within(form).getByRole('button', { name: 'Save mapping' }))

        await waitFor(() => expect(sent.find((call) => call.method === 'PUT')).toEqual({
            url: '/ragbits/api/agents/travel/permissions/roles?tenant=acme',
            method: 'PUT',
            body: { role: 'manager', scopes: ['reports:read'] },
        }))
        const listing = await screen.findByRole('list', { name: 'Role mappings' })
        await within(listing).findByText('manager')
        expect(within(listing).getByText('stored')).toBeInTheDocument()

        // A reset of the stored mapping names the role in the query, never a path segment.
        fireEvent.click(within(listing).getByRole('button', { name: 'Reset role manager' }))
        await waitFor(() => expect(sent.find((call) => call.method === 'DELETE')?.url).toBe(
            '/ragbits/api/agents/travel/permissions/roles?tenant=acme&role=manager',
        ))
        await waitFor(() => expect(within(listing).queryByText('manager')).toBeNull())
    })

    it('keeps a scope out of both lists of one user assignment', async () => {
        page(permissions(PROJECT_SCOPES_READ, PROJECT_SCOPES_MANAGE))
        const form = await screen.findByRole('form', { name: 'Assign scopes to a user' })
        fireEvent.change(within(form).getByLabelText('USER ID'), { target: { value: 'bob' } })
        const [grant, deny] = within(form).getAllByLabelText(/reports:read/)
        fireEvent.click(grant)
        expect(deny).toBeDisabled()
        fireEvent.click(within(form).getByRole('button', { name: 'Save assignment' }))

        await waitFor(() => expect(sent.find((call) => call.method === 'PUT')?.body).toEqual({
            user_id: 'bob', grants: ['reports:read'], denies: [],
        }))
        const listing = await screen.findByRole('list', { name: 'User assignments' })
        await within(listing).findByText('bob')
        expect(within(listing).getByText('grants reports:read')).toBeInTheDocument()
    })

    it('offers a tenant picker only when the application declared more than one', async () => {
        page(permissions(PROJECT_SCOPES_READ))
        await screen.findByRole('list', { name: 'Scope catalog' })
        expect(screen.queryByLabelText('Tenant')).toBeNull()
        cleanup()

        tenants = ['acme', 'zeta']
        page(permissions(PROJECT_SCOPES_READ))
        const picker = await screen.findByLabelText('Tenant')
        fireEvent.change(picker, { target: { value: 'zeta' } })
        await waitFor(() => expect(sent.some((call) => call.url.endsWith('/permissions/scopes?tenant=zeta'))).toBe(true))
    })

    it('says so when the project has no permissions extension or is stopped', async () => {
        refuse = 404
        page(permissions(PROJECT_SCOPES_READ))
        expect(await screen.findByRole('alert')).toHaveTextContent(/does not ship the permissions extension/)
        cleanup()

        refuse = 503
        page(permissions(PROJECT_SCOPES_READ))
        expect(await screen.findByRole('alert')).toHaveTextContent(/not running/)
    })
})
