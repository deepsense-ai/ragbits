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
    byGroup,
    canGovern,
    effectivePermissions,
    EXPERIMENTS_MANAGE,
    EXPERIMENTS_READ,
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
    expires_at: string | null = null,
): Override => ({ effect, permission, expires_at })

describe('resolution mirrors admin_roles::resolve', () => {
    it('a missing role grants nothing', () => {
        const resolved = effectivePermissions(undefined, [], NOW)
        expect(allows(resolved, 'admin:logs:read')).toBe(false)
    })

    it('a grant holds its permission', () => {
        const resolved = effectivePermissions(role([{ permission: 'admin:logs:read' }]), [], NOW)
        expect(allows(resolved, 'admin:logs:read')).toBe(true)
    })

    it('an allow override adds to the role', () => {
        const resolved = effectivePermissions(
            role([{ permission: 'admin:projects:read' }]),
            [entry('allow', 'admin:auth:users:manage')],
            NOW,
        )
        expect(allows(resolved, 'admin:auth:users:manage')).toBe(true)
    })

    it('a deny override removes what the role grants', () => {
        const resolved = effectivePermissions(
            role([{ permission: 'admin:auth:users:manage' }]),
            [entry('deny', 'admin:auth:users:manage')],
            NOW,
        )
        expect(allows(resolved, 'admin:auth:users:manage')).toBe(false)
    })

    it('a deny wins whatever the order', () => {
        const entries = [entry('deny', 'admin:projects:operate'), entry('allow', 'admin:projects:operate')]
        for (const overrides of [entries, [...entries].reverse()]) {
            const resolved = effectivePermissions(role([]), overrides, NOW)
            expect(allows(resolved, 'admin:projects:operate')).toBe(false)
        }
    })

    it('an expired override grants nothing and denies nothing', () => {
        const past = '2026-09-04T11:59:59Z'
        const future = '2026-09-04T13:00:00Z'
        expect(allows(effectivePermissions(role([]), [entry('allow', 'admin:projects:operate', past)], NOW), 'admin:projects:operate')).toBe(false)
        expect(allows(effectivePermissions(role([]), [entry('allow', 'admin:projects:operate', future)], NOW), 'admin:projects:operate')).toBe(true)
        // A lapsed deny stops denying, or a temporary revocation would be permanent.
        const resolved = effectivePermissions(
            role([{ permission: 'admin:projects:operate' }]),
            [entry('deny', 'admin:projects:operate', past)],
            NOW,
        )
        expect(allows(resolved, 'admin:projects:operate')).toBe(true)
    })

    it('an unreadable expiry counts as expired', () => {
        const resolved = effectivePermissions(role([]), [entry('allow', 'admin:projects:operate', 'next tuesday')], NOW)
        expect(allows(resolved, 'admin:projects:operate')).toBe(false)
    })
})

describe('canGovern', () => {
    const governing = ['admin:console:users:manage', 'admin:console:roles:manage']

    it('needs both', () => {
        expect(canGovern(governing.map((permission) => ({ permission })), governing)).toBe(true)
        expect(canGovern([{ permission: 'admin:console:users:manage' }], governing)).toBe(false)
        expect(canGovern([], governing)).toBe(false)
    })
})

describe('byGroup', () => {
    const entries: PermissionInfo[] = [
        { id: 'a', group: 'One', label: 'A', help: '' },
        { id: 'b', group: 'One', label: 'B', help: '' },
        { id: 'c', group: 'Two', label: 'C', help: '' },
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
})

describe('experiment permissions', () => {
    it('are the launcher ids the Rust catalogue checks, and read never implies manage', () => {
        expect(EXPERIMENTS_READ).toBe('admin:experiments:read')
        expect(EXPERIMENTS_MANAGE).toBe('admin:experiments:manage')
        const reader = {allow: [{permission: EXPERIMENTS_READ}], deny: []}
        expect(allows(reader, EXPERIMENTS_READ)).toBe(true)
        expect(allows(reader, EXPERIMENTS_MANAGE)).toBe(false)
        expect(allows({allow: [{permission: 'admin:experiments:*'}], deny: []}, EXPERIMENTS_MANAGE)).toBe(true)
    })
})

describe('expiry rendering', () => {
    it('says how long is left, or that it has gone', () => {
        expect(expiresIn(entry('allow', 'x'), NOW)).toBeNull()
        expect(expiresIn(entry('allow', 'x', '2026-09-04T11:00:00Z'), NOW)).toBe('expired')
        expect(expiresIn(entry('allow', 'x', '2026-09-04T12:30:00Z'), NOW)).toBe('in 30 min')
        expect(expiresIn(entry('allow', 'x', '2026-09-11T12:00:00Z'), NOW)).toBe('in 7 d')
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
        expect(canGovern(permissions.allow, ['admin:console:users:manage', 'admin:console:roles:manage'])).toBe(true)
        const branch = { allow: [{ permission: 'admin:analytics:*' }], deny: [] }
        expect(allows(branch, 'admin:analytics:read')).toBe(true)
        expect(allows(branch, 'admin:analytics_extra:read')).toBe(false)
        expect(allows(branch, 'admin:analytics')).toBe(false)
    })
})
