import { describe, expect, it } from 'vitest'

import {
    assignmentError,
    describeAssignment,
    mappingSource,
    permissionsUrl,
    relayReason,
    resetTitle,
    toggleScope,
} from './scopesState'

describe('permissionsUrl', () => {
    it('addresses the relay and keeps identifiers in the query, never a path segment', () => {
        expect(permissionsUrl('travel', 'scopes')).toBe('/deepsense/api/agents/travel/permissions/scopes')
        expect(permissionsUrl('a b', 'roles', { tenant: 'acme', role: 'x/y' })).toBe(
            '/ragbits/api/agents/a%20b/permissions/roles?tenant=acme&role=x%2Fy',
        )
        // An unset parameter is left out rather than sent empty.
        expect(permissionsUrl('travel', 'users', { tenant: undefined, user_id: '' })).toBe(
            '/ragbits/api/agents/travel/permissions/users',
        )
    })
})

describe('toggleScope', () => {
    it('adds once and removes cleanly', () => {
        expect(toggleScope([], 'a', true)).toEqual(['a'])
        expect(toggleScope(['a'], 'a', true)).toEqual(['a'])
        expect(toggleScope(['a', 'b'], 'a', false)).toEqual(['b'])
    })
})

describe('mappingSource and resetTitle', () => {
    const mapping = (declared: boolean, stored: boolean) => ({ role: 'r', scopes: [], declared, stored })
    it('names where a mapping comes from', () => {
        expect(mappingSource(mapping(true, false))).toBe('default')
        expect(mappingSource(mapping(true, true))).toBe('stored')
        expect(mappingSource(mapping(false, true))).toBe('stored')
        expect(mappingSource(mapping(false, false))).toBe('')
    })
    it('says what a reset falls back to', () => {
        expect(resetTitle(mapping(true, true))).toBe('Back to the declared default')
        expect(resetTitle(mapping(false, true))).toBe('Remove this mapping')
    })
})

describe('assignmentError', () => {
    it('refuses a scope in both lists and nothing else', () => {
        expect(assignmentError(['a'], ['b'])).toBeNull()
        expect(assignmentError([], [])).toBeNull()
        expect(assignmentError(['a', 'b'], ['b'])).toContain('b')
    })
})

describe('describeAssignment', () => {
    it('reads as one line', () => {
        expect(describeAssignment({ user_id: 'u', grants: ['a'], denies: ['b'] })).toBe('grants a · denies b')
        expect(describeAssignment({ user_id: 'u', grants: [], denies: [] })).toBe('nothing assigned')
    })
})

describe('relayReason', () => {
    it('translates the relay’s statuses and keeps the project’s own words', () => {
        expect(relayReason(404, '')).toContain('does not ship the permissions extension')
        expect(relayReason(404, 'unknown project')).toBe('unknown project')
        expect(relayReason(503, 'project is not running')).toContain('not running')
        expect(relayReason(422, "unknown scope(s) ['x']")).toBe("unknown scope(s) ['x']")
        expect(relayReason(500, '')).toBe('Request failed (500).')
    })
})
