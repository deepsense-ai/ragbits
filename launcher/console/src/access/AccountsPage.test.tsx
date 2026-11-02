/**
 * The Access list driven through the DOM: one row per person, the kind filter and the automatic
 * toggle, what a bulk action actually sends, and that each write names the account and re-reads.
 */
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { Catalogue, Permissions, RolesListing } from '../permissions'
import type { Account, AccountsListing } from './accountsState'
import { AccountsPage } from './AccountsPage'

const CATALOGUE: Catalogue = {
    permissions: [
        { id: 'admin:logs:read', group: 'Logs', label: 'Read logs', help: '', scopable: true },
        { id: 'admin:console:users:manage', group: 'Console', label: 'Manage console users', help: '', scopable: false },
        { id: 'admin:console:roles:manage', group: 'Console', label: 'Manage roles', help: '', scopable: false },
    ],
    governing: ['admin:console:users:manage', 'admin:console:roles:manage'],
}

const stamp = '2026-09-04T00:00:00Z'
const ROLES: RolesListing = {
    roles: [
        { id: 'admin', display_name: 'Administrator', description: '', grants: [{ permission: 'admin:console:users:manage' }, { permission: 'admin:console:roles:manage' }], built_in: true, created_at: stamp, updated_at: stamp },
        { id: 'viewer', display_name: 'Viewer', description: '', grants: [{ permission: 'admin:logs:read', projects: ['travel'] }], built_in: true, created_at: stamp, updated_at: stamp },
    ],
    in_use: {},
}

const person = (id: string, name: string, role: string, over: Partial<Account> = {}): Account => ({
    id: `${id}@corp`,
    kind: 'person',
    origin: null,
    origin_source: null,
    display_name: name,
    email: `${id}@corp`,
    subject: `${id}@corp`,
    user_id: `google_${id}`,
    disabled: false,
    linked_by: 'sign-in',
    console: { subject: `${id}@corp`, display_name: name, role, disabled: false, created_at: stamp, updated_at: stamp },
    project: { user_id: `google_${id}`, roles: ['member'], disabled: false, in_directory: true },
    ...over,
})

const service = (id: string, origin: Account['origin'], over: Partial<Account> = {}): Account => ({
    id: `project:${id}`,
    kind: 'service_account',
    origin,
    origin_source: origin === 'automatic' ? 'slack-location-auto-create' : null,
    display_name: id,
    email: null,
    subject: null,
    user_id: `svc_${id}`,
    disabled: false,
    linked_by: null,
    console: null,
    project: { user_id: `svc_${id}`, roles: [], disabled: false, in_directory: true, kind: 'service_account' },
    ...over,
})

const listing = (accounts: Account[], over: Partial<AccountsListing> = {}): AccountsListing => ({
    accounts,
    sections: { console: true, project: true },
    default_password_stands: false,
    tenant: 'corp',
    directory: { available: true, inventory: true, truncated: false, instance: 'i-1', roles: ['member', 'staff'], providers: ['google'], reason: null },
    usage: { available: false, reason: null, source: null, exact: null, window: null, unattributed: null },
    ...over,
})

const ADMIN: Permissions = { allow: [{ permission: 'admin:*' }], deny: [] }
const PEOPLE = [person('root', 'Root', 'admin'), person('ada', 'Ada', 'viewer'), person('ben', 'Ben', 'viewer')]
const ALL = [...PEOPLE, service('support', 'manual'), service('slack-bot', 'automatic'), service('old-bot', 'unknown')]

let current: AccountsListing
let sent: { url: string; method: string; body: Record<string, unknown> }[] = []
let refusal: { status: number; body: unknown } | null = null

const respond = (status: number, body: unknown) =>
    new Response(typeof body === 'string' ? body : JSON.stringify(body), { status })

beforeEach(() => {
    current = listing(ALL)
    sent = []
    refusal = null
    vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
        const method = init?.method ?? 'GET'
        if (method !== 'GET') {
            sent.push({ url, method, body: JSON.parse(String(init?.body ?? '{}')) })
            if (refusal) return respond(refusal.status, refusal.body)
            if (url.includes('/access/bulk')) return respond(200, { failed: 0, results: [] })
            return respond(200, { console: { status: 200, detail: null }, project: null })
        }
        if (url.includes('/access/accounts')) return respond(200, current)
        if (url.includes('/access/effective')) return respond(200, { console: null, project: { scopes: ['reports:read'], explained: [{ scope: 'reports:read', sources: ['role member'], denied: false }] } })
        if (url === '/api/roles') return respond(200, ROLES)
        if (url === '/api/permissions') return respond(200, CATALOGUE)
        if (url.includes('/permissions/tenants')) return respond(200, { tenants: ['corp'], default: 'corp' })
        if (url.includes('/permissions/scopes')) return respond(200, { scopes: [{ id: 'reports:read', description: '', declared: true }] })
        if (url.includes('/permissions/users')) return respond(200, { users: [] })
        return respond(404, 'unexpected')
    }))
})

afterEach(() => { cleanup(); vi.unstubAllGlobals() })

const open = async (kind: 'people' | 'service' | 'all' = 'all', held: Permissions = ADMIN, self = 'root@corp') => {
    render(<AccountsPage project="travel" kind={kind} projects={['travel']} self={self} providers={[]} held={held} />)
    await screen.findByRole('group', { name: 'Show accounts of kind' })
    await waitFor(() => expect(screen.queryByText('Loading…')).not.toBeInTheDocument())
}

const rowNames = () => screen.queryAllByRole('row').slice(1).map((row) => row.querySelector('.accessName b')?.textContent ?? '')
const tick = (name: string) => fireEvent.click(screen.getByRole('checkbox', { name: `Select ${name}` }))

describe('one list', () => {
    it('shows a person once, with both planes on one row', async () => {
        current = listing([person('ada', 'Ada', 'viewer')])
        await open()
        expect(screen.getAllByRole('row')).toHaveLength(2)
        const row = screen.getByRole('button', { name: /Ada/ }).closest('tr')!
        expect(within(row).getByText('viewer')).toBeInTheDocument()
        expect(within(row).getByText('member')).toBeInTheDocument()
    })

    it('badges service accounts by their recorded origin', async () => {
        await open('service')
        expect(screen.getByText('automatic')).toBeInTheDocument()
        expect(screen.getByText('manual')).toBeInTheDocument()
        expect(screen.getByText('origin unknown')).toBeInTheDocument()
        expect(screen.getAllByText('service account')).toHaveLength(3)
    })

    it('a plane the caller may not read is said to be missing, not shown empty', async () => {
        current = listing([person('ada', 'Ada', 'viewer', { console: null, subject: null })], { sections: { console: false, project: true } })
        await open()
        expect(screen.getByText(/may not read console accounts/)).toBeInTheDocument()
        expect(screen.getByText('not shown')).toBeInTheDocument()
    })
})

describe('the filters', () => {
    it('the nav decides which kind opens, and the tabs switch between them', async () => {
        await open('people')
        expect(rowNames()).toEqual(['Ada', 'Ben', 'Root (you)'])
        expect(screen.queryByRole('checkbox', { name: /automatic/ })).not.toBeInTheDocument()
        fireEvent.click(screen.getByRole('button', { name: /^Service accounts/ }))
        expect(rowNames()).toEqual(['old-bot', 'slack-bot', 'support'])
    })

    it('hiding automatic accounts leaves manual and unknown in sight', async () => {
        await open('service')
        fireEvent.click(screen.getByRole('checkbox', { name: /automatic accounts/ }))
        expect(rowNames()).toEqual(['old-bot', 'support'])
    })
})

describe('bulk actions', () => {
    it('name exactly what is ticked and visible, never a filter', async () => {
        await open('all')
        tick('Ada')
        tick('slack-bot')
        fireEvent.click(screen.getByRole('checkbox', { name: /automatic accounts/ }))
        const bulk = screen.getByRole('group', { name: 'Bulk access actions' })
        expect(within(bulk).getByText(/1 selected · 1 hidden by the filter/)).toBeInTheDocument()
        fireEvent.click(within(bulk).getByRole('button', { name: 'Disable selected' }))
        await waitFor(() => expect(sent).toHaveLength(1))
        expect(sent[0].url).toBe('/api/agents/travel/access/bulk')
        expect(sent[0].body).toMatchObject({
            accounts: [{ subject: 'ada@corp', user_id: 'google_ada' }],
            disabled: true,
        })
    })

    it('select all takes only what is shown', async () => {
        await open('service')
        fireEvent.click(screen.getByRole('checkbox', { name: /automatic accounts/ }))
        fireEvent.click(screen.getByRole('checkbox', { name: 'Select every account shown' }))
        fireEvent.click(screen.getByRole('button', { name: 'Enable selected' }))
        await waitFor(() => expect(sent).toHaveLength(1))
        expect((sent[0].body.accounts as unknown[])).toHaveLength(2)
        expect(sent[0].body).toMatchObject({ disabled: false })
    })

    it('reports each refusal the launcher names', async () => {
        await open('people')
        refusal = { status: 200, body: { failed: 1, results: [{ account: { subject: 'ada@corp' }, status: 409, outcome: { console: { status: 409, detail: 'refused' }, project: null } }] } }
        tick('Ada')
        fireEvent.click(screen.getByRole('button', { name: 'Disable selected' }))
        expect(await screen.findByRole('alert')).toHaveTextContent('ada@corp: Console: refused')
    })
})

describe('editing one account', () => {
    const expand = async (name: RegExp) => { fireEvent.click(screen.getByRole('button', { name })) }

    it('writes a project role to both keys and re-reads', async () => {
        await open('people')
        await expand(/^Ada/)
        fireEvent.click(await screen.findByRole('switch', { name: 'staff role for Ada' }))
        await waitFor(() => expect(sent).toHaveLength(1))
        expect(sent[0]).toMatchObject({
            url: '/api/agents/travel/access/accounts',
            method: 'PATCH',
            body: { subject: 'ada@corp', user_id: 'google_ada', project_roles: ['member', 'staff'] },
        })
    })

    it('shows what the evaluator says the account holds', async () => {
        await open('people')
        await expand(/^Ada/)
        expect(await screen.findByLabelText('Effective scopes for Ada')).toHaveTextContent('reports:read')
    })

    it('a person may be given no console access at all', async () => {
        await open('people')
        await expand(/^Ada/)
        fireEvent.click(await screen.findByRole('button', { name: 'Console role for Ada' }))
        fireEvent.click(await screen.findByRole('option', { name: /No console access/ }))
        await waitFor(() => expect(sent).toHaveLength(1))
        expect(sent[0].body).toMatchObject({ console_role: '' })
    })

    it('says which plane failed on a partial write', async () => {
        await open('people')
        refusal = { status: 207, body: { console: { status: 200, detail: null }, project: { status: 503, detail: 'the project could not be reached' } } }
        fireEvent.click(screen.getByRole('switch', { name: 'Allow access for Ada' }))
        expect(await screen.findByRole('alert')).toHaveTextContent('Project: the project could not be reached')
    })

    it('a refusal keeps its own words', async () => {
        await open('people')
        refusal = { status: 409, body: { console: { status: 409, detail: 'refused: nobody could manage' }, project: null } }
        fireEvent.click(screen.getByRole('switch', { name: 'Allow access for Ada' }))
        expect(await screen.findByRole('alert')).toHaveTextContent('refused: nobody could manage')
    })

    it('nobody disables or deletes themselves, or the last account that governs', async () => {
        await open('people')
        expect(screen.getByRole('switch', { name: 'Allow access for Root' })).toBeDisabled()
        await expand(/^Root/)
        expect(await screen.findByRole('button', { name: 'Delete account' })).toBeDisabled()
    })

    it('a service account has no console controls and no expiry', async () => {
        await open('service')
        await expand(/^support/)
        expect(await screen.findByLabelText('Provenance')).toHaveTextContent('Created by an operator')
        expect(screen.queryByLabelText(/Console role/)).not.toBeInTheDocument()
        expect(screen.queryByLabelText(/Access ends/)).not.toBeInTheDocument()
        expect(screen.queryByRole('button', { name: 'Delete account' })).not.toBeInTheDocument()
    })

    it('a reader sees no controls that would be refused', async () => {
        const reader: Permissions = { allow: [{ permission: 'admin:auth:users:read' }], deny: [] }
        await open('people', reader, 'someone@corp')
        expect(screen.queryByRole('button', { name: 'Add user' })).not.toBeInTheDocument()
        await expand(/^Ada/)
        expect(await screen.findByRole('switch', { name: 'staff role for Ada' })).toBeDisabled()
    })
})
