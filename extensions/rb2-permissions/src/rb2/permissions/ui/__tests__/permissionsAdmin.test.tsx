import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { parsePermissionsConfig } from '../src/index'
import { PermissionsPanel } from '../src/PermissionsAdmin'
import type { PermissionsClient, RoleMapping, Scope, UserAssignment } from '../src/client'

afterEach(cleanup)

function fakeClient() {
    const scopes: Scope[] = [
        { id: 'permissions:admin', description: 'Administer', declared: true },
        { id: 'reports:read', description: 'Read reports', declared: true },
    ]
    const roles: RoleMapping[] = [{ role: 'admin', scopes: ['permissions:admin'], declared: true, stored: false }]
    const users: UserAssignment[] = []
    const client = {
        listScopes: vi.fn(async () => [...scopes]),
        addScope: vi.fn(async (id: string, description: string) => {
            const scope = { id, description, declared: false }
            scopes.push(scope)
            return scope
        }),
        removeScope: vi.fn(async (id: string) => {
            scopes.splice(scopes.findIndex((s) => s.id === id), 1)
        }),
        listRoles: vi.fn(async () => ({ roles: [...roles], known_roles: ['admin', 'manager'] })),
        setRole: vi.fn(async (role: string, picked: string[]) => {
            const mapping = { role, scopes: picked, declared: false, stored: true }
            roles.push(mapping)
            return mapping
        }),
        clearRole: vi.fn(async () => {}),
        listUsers: vi.fn(async () => [...users]),
        getUser: vi.fn(async (user_id: string) => ({ user_id, grants: [], denies: [] })),
        setUser: vi.fn(async (user_id: string, grants: string[], denies: string[]) => {
            const row = { user_id, grants, denies }
            users.push(row)
            return row
        }),
    }
    return client as unknown as PermissionsClient & typeof client
}

describe('parsePermissionsConfig', () => {
    it('is off unless the server says enabled and names the admin scope', () => {
        expect(parsePermissionsConfig(undefined)).toBeNull()
        expect(parsePermissionsConfig({})).toBeNull()
        expect(parsePermissionsConfig({ enabled: true, admin_scope: 'permissions:admin' })).toEqual({
            enabled: true,
            adminScope: 'permissions:admin',
        })
    })
})

describe('PermissionsPanel', () => {
    it('lists the catalog and adds a custom scope', async () => {
        const client = fakeClient()
        render(<PermissionsPanel client={client} />)
        await screen.findByText('reports:read')
        expect(screen.queryByRole('button', { name: 'Remove scope reports:read' })).toBeNull() // declared

        fireEvent.change(screen.getByLabelText('Scope id'), { target: { value: 'custom:x' } })
        fireEvent.change(screen.getByLabelText('Description'), { target: { value: 'Mine' } })
        fireEvent.click(screen.getByRole('button', { name: 'Add scope' }))

        await waitFor(() => expect(client.addScope).toHaveBeenCalledWith('custom:x', 'Mine'))
        await screen.findByRole('button', { name: 'Remove scope custom:x' })
    })

    it('shows the server reason when a write is refused', async () => {
        const client = fakeClient()
        client.addScope.mockRejectedValueOnce(new Error("scope id 'Bad' must match ..."))
        render(<PermissionsPanel client={client} />)
        await screen.findByText('reports:read')

        fireEvent.change(screen.getByLabelText('Scope id'), { target: { value: 'Bad' } })
        fireEvent.click(screen.getByRole('button', { name: 'Add scope' }))

        expect(await screen.findByRole('alert')).toHaveTextContent("scope id 'Bad' must match")
    })

    it('maps a role to picked scopes', async () => {
        const client = fakeClient()
        render(<PermissionsPanel client={client} />)
        await screen.findByText('reports:read')
        fireEvent.click(screen.getByRole('tab', { name: 'Roles' }))
        await screen.findByText('admin')

        fireEvent.change(screen.getByLabelText('Role'), { target: { value: 'manager' } })
        fireEvent.click(screen.getByLabelText(/reports:read/))
        fireEvent.click(screen.getByRole('button', { name: 'Save mapping' }))

        await waitFor(() => expect(client.setRole).toHaveBeenCalledWith('manager', ['reports:read']))
        await screen.findByText('manager')
    })

    it('keeps a scope out of both lists of one user assignment', async () => {
        const client = fakeClient()
        render(<PermissionsPanel client={client} />)
        await screen.findByText('reports:read')
        fireEvent.click(screen.getByRole('tab', { name: 'Users' }))
        await screen.findByText('No direct assignments yet.')

        fireEvent.change(screen.getByLabelText('User id'), { target: { value: 'bob' } })
        const [grant, deny] = screen.getAllByLabelText(/reports:read/)
        fireEvent.click(grant)
        expect(deny).toBeDisabled()
        fireEvent.click(screen.getByRole('button', { name: 'Save assignment' }))

        await waitFor(() => expect(client.setUser).toHaveBeenCalledWith('bob', ['reports:read'], []))
        await screen.findByText('bob')
    })
})
