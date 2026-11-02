/**
 * The console half of one account: exceptions and the add-user form. What only exists as interaction
 * is pinned here — that revoking a role's grant writes a deny rather than editing the role, that a
 * save sends the whole list, and that nobody is handed a console role by default.
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Catalogue, Override, Role } from '../permissions'
import { CreateUser, OverridesEditor } from './ConsoleAccess'

const CATALOGUE: Catalogue = {
    permissions: [
        { id: 'admin:logs:read', group: 'Logs', label: 'Read logs', help: '', scopable: true },
        { id: 'admin:console:users:manage', group: 'Console', label: 'Manage console users', help: '', scopable: false },
    ],
    governing: ['admin:console:users:manage'],
}

const ROLE: Role = {
    id: 'viewer',
    display_name: 'Viewer',
    description: '',
    grants: [{ permission: 'admin:logs:read', projects: ['travel'] }],
    built_in: true,
    created_at: '2026-09-04T00:00:00Z',
    updated_at: '2026-09-04T00:00:00Z',
}

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const editor = (overrides: Override[] = [], onSave = vi.fn()) => {
    render(<OverridesEditor subject="ada@corp" role={ROLE} overrides={overrides} catalogue={CATALOGUE} projects={['travel']} onSave={onSave} />)
    return onSave
}

describe('exceptions', () => {
    it('revoking what the role grants writes a deny, not an edit to the role', () => {
        const onSave = editor()
        fireEvent.click(screen.getByRole('button', { name: 'revoke' }))
        fireEvent.click(screen.getByRole('button', { name: 'Save exceptions' }))
        expect(onSave).toHaveBeenCalledWith([{ effect: 'deny', permission: 'admin:logs:read', projects: null, expires_at: null }])
    })

    it('saving is off until the set changes', () => {
        editor()
        expect(screen.getByRole('button', { name: 'Save exceptions' })).toBeDisabled()
    })

    it('an expired exception says it grants nothing', () => {
        editor([{ effect: 'allow', permission: 'admin:logs:read', projects: null, expires_at: '2000-01-01T00:00:00Z' }])
        expect(screen.getByText('expired — grants nothing')).toBeInTheDocument()
    })
})

describe('adding a person', () => {
    beforeEach(() => {
        vi.stubGlobal('fetch', vi.fn(async (_url: string, init?: RequestInit) => {
            const body = JSON.parse(String(init?.body)) as { subject: string }
            return new Response(JSON.stringify({ account: { subject: body.subject }, projects: [] }), { status: 201 })
        }))
    })

    it('hands out no console role unless someone picks one', async () => {
        const onCreated = vi.fn()
        render(<CreateUser projects={[]} roles={[ROLE]} catalogue={CATALOGUE} signInProviders={[]} onCreated={onCreated} onCancel={() => {}} onError={() => {}} />)
        expect(screen.getByRole('button', { name: 'Console role for the new user' })).toHaveTextContent('No console access')
        fireEvent.change(screen.getByLabelText('SUBJECT (EMAIL)'), { target: { value: 'ada@corp.example' } })
        fireEvent.click(within(screen.getByText('New user').closest('section')!).getByRole('button', { name: 'Create user' }))
        await waitFor(() => expect(onCreated).toHaveBeenCalled())
        const init = vi.mocked(fetch).mock.calls[0][1]
        expect(JSON.parse(String(init?.body))).toMatchObject({ subject: 'ada@corp.example', role: '' })
    })
})
