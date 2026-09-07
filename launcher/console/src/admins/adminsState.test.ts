import { describe, expect, it } from 'vitest'
import {
    type ConsoleAccount,
    hasProviderlessGrant,
    canGovern,
    canOperate,
    createAdminBody,
    emptyAdminDraft,
    grantSucceeded,
    isLastEnabledAdmin,
    validateNewAdmin,
    withAccount,
} from './adminsState'

const account = (subject: string, overrides: Partial<ConsoleAccount> = {}): ConsoleAccount => ({
    subject,
    display_name: subject,
    role: 'admin',
    disabled: false,
    created_at: '2026-09-03T00:00:00Z',
    updated_at: '2026-09-03T00:00:00Z',
    ...overrides,
})

describe('role capabilities', () => {
    it('a viewer neither operates nor governs; a manager operates; only an admin governs', () => {
        expect(canOperate('viewer')).toBe(false)
        expect(canOperate('manager')).toBe(true)
        expect(canGovern('manager')).toBe(false)
        expect(canGovern('admin')).toBe(true)
    })

    it('an unknown role offers nothing — it is the poll before /me lands, not a way in', () => {
        // Every path through `require_admin` stamps a concrete role, so `undefined` only ever
        // means "the first `/me` has not answered yet". Treating it as able flashed Start/Stop
        // at a viewer on every page load; treating it as unable costs an operator one poll.
        expect(canOperate(undefined)).toBe(false)
        expect(canGovern(undefined)).toBe(false)
    })
})

describe('validateNewAdmin', () => {
    it('requires a subject and refuses the loopback principal name', () => {
        const draft = emptyAdminDraft()
        expect(validateNewAdmin(draft).subject).toBeTruthy()
        draft.subject = 'local-admin'
        expect(validateNewAdmin(draft).subject).toBeTruthy()
        draft.subject = 'Test@Example.com'
        expect(validateNewAdmin(draft).subject).toBeUndefined()
    })

    it('a typed password must meet the floor', () => {
        const draft = { ...emptyAdminDraft(), subject: 'a@b.c', password: 'short' }
        expect(validateNewAdmin(draft).password).toBeTruthy()
        draft.password = 'long enough to pass'
        expect(validateNewAdmin(draft).password).toBeUndefined()
    })

    // A password is optional under linking (ADR 0069): an account with none signs in through any
    // provider that verifies its address, so the form must not demand one.
    it('accepts an account with no password at all', () => {
        const draft = { ...emptyAdminDraft(), subject: 'a@b.c' }
        expect(validateNewAdmin(draft).password).toBeUndefined()
    })
})

describe('createAdminBody and passwords', () => {
    it('sends a typed password with the forced change on', () => {
        const body = createAdminBody({
            ...emptyAdminDraft(),
            subject: 'vlad@corp.io',
            password: 'long enough to pass',
        })
        expect(body.password).toBe('long enough to pass')
        expect(body.must_change_password).toBe(true)
    })
})

describe('createAdminBody', () => {
    it('lower-cases the subject, defaults the display name to it, and omits an absent password', () => {
        const body = createAdminBody({ ...emptyAdminDraft(), subject: ' Test@Example.COM ' })
        expect(body.subject).toBe('test@example.com')
        expect(body.display_name).toBe('test@example.com')
        expect(body).not.toHaveProperty('password')
        expect(body).not.toHaveProperty('projects')
    })

    it('sends only enabled grants, each carrying the shared address under its provider', () => {
        const draft = { ...emptyAdminDraft(), subject: 'test@gmail.com', displayName: 'Vlad' }
        draft.grants = {
            acme: { enabled: true, provider: 'google', rolesText: ' analyst, ops ,' },
            beta: { enabled: false, provider: 'google', rolesText: '' },
            gamma: { enabled: true, provider: '', rolesText: '' }, // no provider chosen — blocked by hasProviderlessGrant
        }
        const body = createAdminBody(draft) as { projects: { project: string; user: Record<string, unknown> }[] }
        expect(body.projects).toHaveLength(1)
        expect(body.projects[0].project).toBe('acme')
        expect(body.projects[0].user).toEqual({
            provider: 'google',
            email: 'test@gmail.com',
            name: 'Vlad',
            roles: ['analyst', 'ops'], // parsed at submit: trimmed, empties dropped, comma typable
        })
        expect(hasProviderlessGrant(draft)).toBe(true)
    })
})

describe('isLastEnabledAdmin', () => {
    it('is true only for the sole enabled admin', () => {
        const admins = [account('ada'), account('bo', { role: 'manager' })]
        expect(isLastEnabledAdmin(admins, 'ada')).toBe(true)
        expect(isLastEnabledAdmin(admins, 'bo')).toBe(false)
    })

    it('a disabled admin does not count as cover', () => {
        const admins = [account('ada'), account('bo', { disabled: true })]
        expect(isLastEnabledAdmin(admins, 'ada')).toBe(true)
        expect(isLastEnabledAdmin([...admins, account('cy')], 'ada')).toBe(false)
    })
})

describe('the tick-a-project-without-typing-roles path', () => {
    it('builds a valid body when a grant has a provider but untouched roles', () => {
        // The crash: the setGrant fallback predated the rolesText rename, so rolesText was
        // undefined and createAdminBody threw on .split — no admin could be created with any
        // grant ticked. tsc cannot see it (non-null indexed access), so this test pins it.
        const draft = { ...emptyAdminDraft(), subject: 'a@b.c' }
        draft.grants = { travel: { enabled: true, provider: 'corp', rolesText: '' } }
        const body = createAdminBody(draft) as { projects: { user: { roles: string[] } }[] }
        expect(body.projects[0].user.roles).toEqual([])
    })
})

describe('withAccount merges rather than replaces', () => {
    it('keeps has_password and identities the PATCH response does not carry', () => {
        const admins = [{ ...account('ada'), has_password: true, identities: ['corp'] }]
        const updated = withAccount(admins, { ...account('ada'), role: 'viewer' as const })
        expect(updated[0].role).toBe('viewer')
        expect(updated[0].has_password).toBe(true)
        expect(updated[0].identities).toEqual(['corp'])
    })
})

describe('listing edits', () => {
    it('withAccount replaces exactly the matching subject', () => {
        const admins = [account('ada'), account('bo')]
        const updated = withAccount(admins, account('bo', { role: 'viewer' }))
        expect(updated[0].role).toBe('admin')
        expect(updated[1].role).toBe('viewer')
    })

    it('grantSucceeded reads the relayed status', () => {
        expect(grantSucceeded({ project: 'acme', status: 201 })).toBe(true)
        expect(grantSucceeded({ project: 'acme', status: 409, detail: 'exists' })).toBe(false)
    })
})
