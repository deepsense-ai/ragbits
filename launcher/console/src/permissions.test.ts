/**
 * The console's resolution must answer what the launcher's does, or the UI offers a control whose
 * click is a 403 — or, worse, hides one the person actually holds.
 *
 * The cases below are the same ones `admin_roles.rs`'s tests pin, in the same order and with the
 * same names where the language allows. When one side changes, both should.
 */
import { describe, expect, it } from 'vitest'
import {
    allows,
    allowsAnywhere,
    byGroup,
    canGovern,
    effectivePermissions,
    expiresIn,
    fromLocalInput,
    type Grant,
    type Override,
    type PermissionInfo,
    type Role,
    SIMULATIONS_READ,
    SIMULATIONS_RUN,
    toLocalInput,
} from './permissions'

const NOW = new Date('2026-09-04T12:00:00Z')

const role = (grants: Grant[]): Role => ({
    id: 'custom',
    display_name: 'Custom',
    description: '',
    grants,
    built_in: false,
    created_at: '2026-09-04T00:00:00Z',
    updated_at: '2026-09-04T00:00:00Z',
})

const entry = (
    effect: Override['effect'],
    permission: string,
    projects: string[] | null = null,
    expires_at: string | null = null,
): Override => ({ effect, permission, projects, expires_at })

describe('resolution mirrors admin_roles::resolve', () => {
    it('a missing role grants nothing', () => {
        const resolved = effectivePermissions(undefined, [], NOW)
        expect(allows(resolved, 'admin:logs:read', 'travel')).toBe(false)
        expect(allowsAnywhere(resolved, 'admin:logs:read')).toBe(false)
    })

    it('a scoped grant reaches its projects and nothing else', () => {
        const resolved = effectivePermissions(role([{ permission: 'admin:logs:read', projects: ['travel'] }]), [], NOW)
        expect(allows(resolved, 'admin:logs:read', 'travel')).toBe(true)
        expect(allows(resolved, 'admin:logs:read', 'trip-concierge')).toBe(false)
        // Authority over one project is not authority over the launcher.
        expect(allows(resolved, 'admin:logs:read', null)).toBe(false)
        expect(allowsAnywhere(resolved, 'admin:logs:read')).toBe(true)
    })

    it('an unscoped grant reaches everywhere', () => {
        const resolved = effectivePermissions(role([{ permission: 'admin:logs:read' }]), [], NOW)
        expect(allows(resolved, 'admin:logs:read', 'anything')).toBe(true)
        expect(allows(resolved, 'admin:logs:read', null)).toBe(true)
    })

    it('an allow override adds to the role', () => {
        const resolved = effectivePermissions(
            role([{ permission: 'admin:projects:read' }]),
            [entry('allow', 'admin:auth:users:manage', ['travel'])],
            NOW,
        )
        expect(allows(resolved, 'admin:auth:users:manage', 'travel')).toBe(true)
        expect(allows(resolved, 'admin:auth:users:manage', 'trip-concierge')).toBe(false)
    })

    it('a deny override removes what the role grants', () => {
        const resolved = effectivePermissions(
            role([{ permission: 'admin:auth:users:manage' }]),
            [entry('deny', 'admin:auth:users:manage', ['travel'])],
            NOW,
        )
        expect(allows(resolved, 'admin:auth:users:manage', 'travel')).toBe(false)
        expect(allows(resolved, 'admin:auth:users:manage', 'trip-concierge')).toBe(true)
    })

    it('a deny wins whatever the order', () => {
        const entries = [entry('deny', 'admin:projects:operate'), entry('allow', 'admin:projects:operate')]
        for (const overrides of [entries, [...entries].reverse()]) {
            const resolved = effectivePermissions(role([]), overrides, NOW)
            expect(allows(resolved, 'admin:projects:operate', 'travel')).toBe(false)
        }
    })

    it('a launcher-wide deny beats a project-scoped allow', () => {
        const resolved = effectivePermissions(
            role([]),
            [entry('allow', 'admin:logs:read', ['travel']), entry('deny', 'admin:logs:read')],
            NOW,
        )
        expect(allows(resolved, 'admin:logs:read', 'travel')).toBe(false)
        expect(allowsAnywhere(resolved, 'admin:logs:read')).toBe(false)
    })

    it('an expired override grants nothing and denies nothing', () => {
        const past = '2026-09-04T11:59:59Z'
        const future = '2026-09-04T13:00:00Z'
        expect(allows(effectivePermissions(role([]), [entry('allow', 'admin:projects:operate', null, past)], NOW), 'admin:projects:operate')).toBe(false)
        expect(allows(effectivePermissions(role([]), [entry('allow', 'admin:projects:operate', null, future)], NOW), 'admin:projects:operate')).toBe(true)
        // A lapsed deny stops denying, or a temporary revocation would be permanent.
        const resolved = effectivePermissions(
            role([{ permission: 'admin:projects:operate' }]),
            [entry('deny', 'admin:projects:operate', null, past)],
            NOW,
        )
        expect(allows(resolved, 'admin:projects:operate')).toBe(true)
    })

    it('an unreadable expiry counts as expired', () => {
        const resolved = effectivePermissions(role([]), [entry('allow', 'admin:projects:operate', null, 'next tuesday')], NOW)
        expect(allows(resolved, 'admin:projects:operate')).toBe(false)
    })

    it('allowsAnywhere admits a scoped holder and refuses a fully cancelled one', () => {
        const scoped = effectivePermissions(role([{ permission: 'admin:projects:read', projects: ['travel'] }]), [], NOW)
        expect(allowsAnywhere(scoped, 'admin:projects:read')).toBe(true)

        const cancelled = effectivePermissions(
            role([{ permission: 'admin:projects:read', projects: ['travel'] }]),
            [entry('deny', 'admin:projects:read', ['travel'])],
            NOW,
        )
        expect(allowsAnywhere(cancelled, 'admin:projects:read')).toBe(false)
    })
})

describe('canGovern', () => {
    const governing = ['admin:console:users:manage', 'admin:console:roles:manage']

    it('needs both, launcher-wide', () => {
        expect(canGovern(governing.map((permission) => ({ permission })), governing)).toBe(true)
        expect(canGovern([{ permission: 'admin:console:users:manage' }], governing)).toBe(false)
        expect(canGovern([], governing)).toBe(false)
    })
})

describe('byGroup', () => {
    const entries: PermissionInfo[] = [
        { id: 'a', group: 'One', label: 'A', help: '', scopable: false },
        { id: 'b', group: 'One', label: 'B', help: '', scopable: true },
        { id: 'c', group: 'Two', label: 'C', help: '', scopable: false },
    ]

    it('keeps the server order, which is the form order', () => {
        expect(byGroup(entries).map(([group, members]) => [group, members.length])).toEqual([
            ['One', 2],
            ['Two', 1],
        ])
    })
})

describe('simulation permissions', () => {
    it('are the launcher ids the Rust catalogue checks', () => {
        expect(SIMULATIONS_READ).toBe('admin:simulations:read')
        expect(SIMULATIONS_RUN).toBe('admin:simulations:run')
    })

    // Read and run are scoped independently: reading one project's results grants nothing for
    // another, and running is its own grant rather than implied by, or implying, read.
    it('scope read and run to projects independently', () => {
        const resolved = effectivePermissions(
            role([
                { permission: SIMULATIONS_READ, projects: ['travel', 'shop'] },
                { permission: SIMULATIONS_RUN, projects: ['travel'] },
            ]),
            [entry('deny', SIMULATIONS_RUN, ['travel'], null), entry('allow', SIMULATIONS_RUN, ['shop'])],
            NOW,
        )
        expect(allows(resolved, SIMULATIONS_READ, 'travel')).toBe(true)
        expect(allows(resolved, SIMULATIONS_RUN, 'travel')).toBe(false)
        expect(allows(resolved, SIMULATIONS_RUN, 'shop')).toBe(true)
        expect(allows(resolved, SIMULATIONS_READ, 'crm')).toBe(false)
        expect(allows(resolved, SIMULATIONS_READ, null)).toBe(false)
    })
})

describe('expiry rendering', () => {
    it('says how long is left, or that it has gone', () => {
        expect(expiresIn(entry('allow', 'x'), NOW)).toBeNull()
        expect(expiresIn(entry('allow', 'x', null, '2026-09-04T11:00:00Z'), NOW)).toBe('expired')
        expect(expiresIn(entry('allow', 'x', null, '2026-09-04T12:30:00Z'), NOW)).toBe('in 30 min')
        expect(expiresIn(entry('allow', 'x', null, '2026-09-11T12:00:00Z'), NOW)).toBe('in 7 d')
    })

    // The field is local wall-clock and the stored value is UTC; a round trip that shifted the
    // time would move every expiry an operator opened and re-saved without touching it.
    it('a datetime-local round trip does not move the instant', () => {
        const iso = '2026-09-11T12:30:00Z'
        expect(fromLocalInput(toLocalInput(iso))).toBe(new Date(iso).toISOString())
        expect(toLocalInput(null)).toBe('')
        expect(fromLocalInput('')).toBeNull()
    })
})

describe('hierarchical console permissions', () => {
    it('matches branches at colon boundaries and lets a specific deny win', () => {
        const permissions = { allow: [{ permission: 'admin:*' }], deny: [{ permission: 'admin:analytics:layouts:*' }] }
        expect(allows(permissions, 'admin:analytics:read')).toBe(true)
        expect(allows(permissions, 'admin:analytics:layouts:write')).toBe(false)
        expect(allowsAnywhere(permissions, 'admin:analytics:layouts:write')).toBe(false)
        expect(canGovern(permissions.allow, ['admin:console:users:manage', 'admin:console:roles:manage'])).toBe(true)
        const branch = { allow: [{ permission: 'admin:analytics:*', projects: ['travel'] }], deny: [] }
        expect(allows(branch, 'admin:analytics:read', 'travel')).toBe(true)
        expect(allows(branch, 'admin:analytics:read', 'other')).toBe(false)
        expect(allows(branch, 'admin:analytics_extra:read', 'travel')).toBe(false)
        expect(allows(branch, 'admin:analytics', 'travel')).toBe(false)
    })
})
