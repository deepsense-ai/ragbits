import { describe, expect, it } from 'vitest'
import {
    accountCanGovern,
    allows,
    type ConsoleAccount,
    createUserBody,
    emptyUserDraft,
    grantSucceeded,
    grantShape,
    hasProviderlessGrant,
    isLastGoverningUser,
    matchesUser,
    needsProjectPassword,
    type NewUserDraft,
    validateNewUser,
    withAccount,
} from './usersState'
import { CONSOLE_ROLES_MANAGE, CONSOLE_USERS_MANAGE, type Grant, type Role } from '../permissions'

const GOVERNING = [CONSOLE_USERS_MANAGE, CONSOLE_ROLES_MANAGE]
const NOW = new Date('2026-09-04T12:00:00Z')

const role = (id: string, grants: Grant[]): Role => ({
    id,
    display_name: id,
    description: '',
    grants,
    built_in: false,
    created_at: '2026-09-03T00:00:00Z',
    updated_at: '2026-09-03T00:00:00Z',
})

const ROLES: Role[] = [
    role('admin', GOVERNING.map((permission) => ({ permission }))),
    role('manager', [{ permission: 'admin:projects:operate' }]),
]

const account = (subject: string, overrides: Partial<ConsoleAccount> = {}): ConsoleAccount => ({
    subject,
    display_name: subject,
    role: 'admin',
    disabled: false,
    created_at: '2026-09-03T00:00:00Z',
    updated_at: '2026-09-03T00:00:00Z',
    ...overrides,
})

const emptyDraft = () => emptyUserDraft('viewer')

describe('what the console offers', () => {
    it('reads the resolved permission set, not the role name', () => {
        const held = { allow: [{ permission: 'admin:projects:operate', projects: ['travel'] }], deny: [] }
        expect(allows(held, 'admin:projects:operate', 'travel')).toBe(true)
        expect(allows(held, 'admin:projects:operate', 'trip-concierge')).toBe(false)
        // A grant narrowed to one project is not authority over the launcher.
        expect(allows(held, 'admin:projects:operate', null)).toBe(false)
    })

    it('an unknown set offers nothing — it is the poll before /me lands, not a way in', () => {
        // Treating it as able flashed Start/Stop at a viewer on every page load; treating it as
        // unable costs an operator one poll.
        expect(allows(undefined, 'admin:projects:operate', 'travel')).toBe(false)
    })
})

describe('validateNewUser', () => {
    it('requires a subject and refuses the loopback principal name', () => {
        const draft = emptyDraft()
        expect(validateNewUser(draft).subject).toBeTruthy()
        draft.subject = 'local-admin'
        expect(validateNewUser(draft).subject).toBeTruthy()
        draft.subject = 'Test@Example.com'
        expect(validateNewUser(draft).subject).toBeUndefined()
    })

    it('a typed password must meet the floor', () => {
        const draft = { ...emptyDraft(), subject: 'a@b.c', password: 'short' }
        expect(validateNewUser(draft).password).toBeTruthy()
        draft.password = 'long enough to pass'
        expect(validateNewUser(draft).password).toBeUndefined()
    })

    // A password is optional under linking (ADR 0069): an account with none signs in through any
    // provider that verifies its address, so the form must not demand one.
    it('accepts an account with no password at all', () => {
        const draft = { ...emptyDraft(), subject: 'a@b.c' }
        expect(validateNewUser(draft).password).toBeUndefined()
    })
})

describe('createUserBody and passwords', () => {
    it('sends a typed password with the forced change on', () => {
        const body = createUserBody({
            ...emptyDraft(),
            subject: 'vlad@corp.io',
            password: 'long enough to pass',
        })
        expect(body.password).toBe('long enough to pass')
        expect(body.must_change_password).toBe(true)
    })
})

describe('createUserBody', () => {
    it('lower-cases the subject, defaults the display name to it, and omits an absent password', () => {
        const body = createUserBody({ ...emptyDraft(), subject: ' Test@Example.COM ' })
        expect(body.subject).toBe('test@example.com')
        expect(body.display_name).toBe('test@example.com')
        expect(body).not.toHaveProperty('password')
        expect(body).not.toHaveProperty('projects')
    })

    it('sends a complete account to a password project and an invitation to a redirect one', () => {
        // Both in one submit, because one person joining two projects is one operator intent — and
        // the two projects genuinely take different things.
        const draft: NewUserDraft = {
            ...emptyDraft(),
            subject: 'test@gmail.com',
            displayName: 'Vlad',
            intoProjects: true,
            projectPassword: 'a long enough password',
            grants: {
                travel: { enabled: true, provider: '', roles: ['admin'] },
                acme: { enabled: true, provider: 'google', roles: ['analyst'] },
                beta: { enabled: false, provider: 'google', roles: [] },
            },
            directories: {
                travel: { providers: ['password', 'google'], roles: ['admin'] },
                acme: { providers: ['google'], roles: ['analyst'] },
                beta: { providers: ['google'], roles: [] },
            },
        }
        const body = createUserBody(draft) as { projects: { project: string; user: Record<string, unknown> }[] }
        expect(body.projects.map((entry) => entry.project).sort()).toEqual(['acme', 'travel'])

        const travel = body.projects.find((entry) => entry.project === 'travel')!.user
        expect(travel).toEqual({
            provider: 'password',
            username: 'test@gmail.com',
            password: 'a long enough password',
            must_change_password: true,
            roles: ['admin'],
        })
        // A project serving both takes the password shape: it gives them something usable today,
        // and the address is what a later Google sign-in resolves onto (ADR 0069).
        const acme = body.projects.find((entry) => entry.project === 'acme')!.user
        expect(acme).toEqual({ provider: 'google', email: 'test@gmail.com', name: 'Vlad', roles: ['analyst'] })
    })

    it('sends no projects at all while the marker is off', () => {
        const draft: NewUserDraft = {
            ...emptyDraft(),
            subject: 'a@b.c',
            intoProjects: false,
            grants: { travel: { enabled: true, provider: '', roles: ['admin'] } },
            directories: { travel: { providers: ['password'], roles: ['admin'] } },
        }
        expect(createUserBody(draft)).not.toHaveProperty('projects')
    })

    it('drops a ticked project whose directory has not been read, rather than sending a refusal', () => {
        const draft: NewUserDraft = {
            ...emptyDraft(),
            subject: 'a@b.c',
            intoProjects: true,
            grants: { unread: { enabled: true, provider: '', roles: [] } },
            directories: {},
        }
        expect(createUserBody(draft)).not.toHaveProperty('projects')
        expect(hasProviderlessGrant(draft)).toBe(true)
    })
})

describe('grantShape', () => {
    it('prefers the password shape, falls back to the grant, and admits neither', () => {
        expect(grantShape(['password', 'google'])).toBe('password')
        expect(grantShape(['password'])).toBe('password')
        expect(grantShape(['google'])).toBe('redirect')
        expect(grantShape([])).toBe('none')
        expect(grantShape(undefined)).toBe('none')
    })
})

describe('a subject a project would refuse', () => {
    const intoTravel = (subject: string): NewUserDraft => ({
        ...emptyDraft(),
        subject,
        intoProjects: true,
        projectPassword: 'a long enough password',
        grants: { travel: { enabled: true, provider: '', roles: [] } },
        directories: { travel: { providers: ['password'], roles: ['admin'] } },
    })

    // `mgr@corp` is a valid console subject and a 422 from the project — reported per project,
    // after the console account had already been created. Caught at the field instead.
    it('is refused at the field once a local project account is in play', () => {
        expect(validateNewUser(intoTravel('mgr@corp')).subject).toBeTruthy()
        expect(validateNewUser(intoTravel('mgr@corp.io')).subject).toBeUndefined()
    })

    it('is still fine for a console-only account, whose subject need not be an address at all', () => {
        expect(validateNewUser({ ...intoTravel('mgr@corp'), intoProjects: false }).subject).toBeUndefined()
    })
})

describe('the initial project password', () => {
    const withProjects = (providers: string[]): NewUserDraft => ({
        ...emptyDraft(),
        subject: 'a@b.c',
        intoProjects: true,
        grants: { travel: { enabled: true, provider: 'google', roles: [] } },
        directories: { travel: { providers, roles: ['admin'] } },
    })

    it('is required when a ticked project signs people in with one', () => {
        const draft = withProjects(['password'])
        expect(needsProjectPassword(draft)).toBe(true)
        expect(validateNewUser(draft).projectPassword).toBeTruthy()
        expect(validateNewUser({ ...draft, projectPassword: 'short' }).projectPassword).toBeTruthy()
        expect(validateNewUser({ ...draft, projectPassword: 'a long enough password' }).projectPassword).toBeUndefined()
    })

    // Demanding one here would be asking for a secret nothing will ever check.
    it('is not asked for when every ticked project only invites', () => {
        const draft = withProjects(['google'])
        expect(needsProjectPassword(draft)).toBe(false)
        expect(validateNewUser(draft).projectPassword).toBeUndefined()
    })

    it('is not asked for while the marker is off', () => {
        expect(needsProjectPassword({ ...withProjects(['password']), intoProjects: false })).toBe(false)
    })
})

describe('matchesUser', () => {
    const roles = ROLES

    it('matches on the address, the display name and both spellings of the role', () => {
        const ada = account('ada@corp', { display_name: 'Ada Lovelace', role: 'manager' })
        expect(matchesUser(ada, 'lovelace', roles)).toBe(true)
        expect(matchesUser(ada, 'ADA@', roles)).toBe(true)
        // An operator reading the table sees the shown name; one reading the API sees the id.
        // A search that knew only one would come up empty for whichever they typed.
        expect(matchesUser(ada, 'manager', roles)).toBe(true)
        expect(matchesUser(ada, 'nobody', roles)).toBe(false)
    })

    it('matches a permission somebody holds by exception, which is why they are hard to find', () => {
        const bo = account('bo@corp', {
            overrides: [{ effect: 'allow', permission: 'admin:auth:users:manage' }],
        })
        expect(matchesUser(bo, 'auth:users', roles)).toBe(true)
    })

    it('an empty query keeps everyone', () => {
        expect(matchesUser(account('ada@corp'), '   ', roles)).toBe(true)
    })
})

describe('isLastGoverningUser', () => {
    it('is true only for the sole user who can still manage console users and roles', () => {
        const admins = [account('ada'), account('bo', { role: 'manager' })]
        expect(isLastGoverningUser(admins, 'ada', ROLES, GOVERNING, NOW)).toBe(true)
        expect(isLastGoverningUser(admins, 'bo', ROLES, GOVERNING, NOW)).toBe(false)
    })

    it('a disabled user does not count as cover — they cannot sign in to restore anyone', () => {
        const admins = [account('ada'), account('bo', { disabled: true })]
        expect(isLastGoverningUser(admins, 'ada', ROLES, GOVERNING, NOW)).toBe(true)
        expect(isLastGoverningUser([...admins, account('cy')], 'ada', ROLES, GOVERNING, NOW)).toBe(false)
    })

    // The case a role-name comparison would get wrong, and the reason this had to stop being one:
    // governance now depends on the role's grants and the person's overrides, not on an id.
    it('an override can be what makes somebody the cover, and a deny can take it away', () => {
        const lent = account('bo', {
            role: 'manager',
            overrides: GOVERNING.map((permission) => ({ effect: 'allow' as const, permission })),
        })
        expect(accountCanGovern(lent, ROLES, GOVERNING, NOW)).toBe(true)
        expect(isLastGoverningUser([account('ada'), lent], 'ada', ROLES, GOVERNING, NOW)).toBe(false)

        const clipped = account('ada', {
            overrides: [{ effect: 'deny' as const, permission: CONSOLE_ROLES_MANAGE }],
        })
        expect(accountCanGovern(clipped, ROLES, GOVERNING, NOW)).toBe(false)
    })

    it('an expired allow is not cover — the week ended, and nobody swept the row', () => {
        const lapsed = account('bo', {
            role: 'manager',
            overrides: GOVERNING.map((permission) => ({
                effect: 'allow' as const,
                permission,
                expires_at: '2026-09-04T11:59:59Z',
            })),
        })
        expect(accountCanGovern(lapsed, ROLES, GOVERNING, NOW)).toBe(false)
        expect(isLastGoverningUser([account('ada'), lapsed], 'ada', ROLES, GOVERNING, NOW)).toBe(true)
    })

    it('a user whose role no longer exists governs nothing', () => {
        const orphan = account('ada', { role: 'retired' })
        expect(accountCanGovern(orphan, ROLES, GOVERNING, NOW)).toBe(false)
    })
})

describe('the tick-a-project-without-typing-roles path', () => {
    it('builds a valid body when a grant has a provider but no roles ticked', () => {
        // A role is access; the console ticks none for anybody. An empty list has to survive to
        // the wire rather than becoming undefined and throwing on the way.
        const draft: NewUserDraft = {
            ...emptyDraft(),
            subject: 'a@b.c',
            intoProjects: true,
            grants: { travel: { enabled: true, provider: 'corp', roles: [] } },
            directories: { travel: { providers: ['corp'], roles: ['admin'] } },
        }
        const body = createUserBody(draft) as { projects: { user: { roles: string[] } }[] }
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
