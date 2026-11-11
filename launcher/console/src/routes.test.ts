import { describe, expect, it } from 'vitest'
import { canonicalPath, parsePath, routeAvailable } from './routes'

describe('the Access addresses', () => {
    it.each([
        ['/admin/access/users', 'access-users'],
        ['/admin/access/service-accounts', 'access-service'],
        ['/admin/access/roles', 'access-roles'],
    ])('%s is its own page', (path, route) => {
        expect(parsePath(path).route).toBe(route)
        expect(canonicalPath(path)).toBeNull()
    })

    it.each([
        ['/admin/users', '/admin/access/users'],
        ['/admin/admins', '/admin/access/users'],
        ['/admin/access', '/admin/access/users'],
        ['/admin/roles', '/admin/access/roles'],
        ['/admin/scopes', '/admin/access/roles'],
        ['/admin/projects/travel/access', '/admin/access/users'],
        ['/admin/projects/travel/scopes', '/admin/access/roles'],
    ])('%s keeps working and moves to %s', (old, canonical) => {
        expect(canonicalPath(old)).toBe(canonical)
    })

    it('a project path from when the console fronted several still resolves', () => {
        expect(parsePath('/admin/projects/travel/scopes').route).toBe('access-roles')
    })

    it('leaves every other address alone', () => {
        expect(canonicalPath('/admin/analytics')).toBeNull()
        expect(canonicalPath('/admin/')).toBeNull()
        expect(parsePath('/admin/annotations').route).toBe('annotations')
    })
})

describe('the Experiments page', () => {
    it('has its own address', () => {
        expect(parsePath('/admin/experiments').route).toBe('experiments')
        expect(canonicalPath('/admin/experiments')).toBeNull()
    })

    it('is offered only when the experiments extension is on, or the project did not answer', () => {
        expect(routeAvailable('experiments', new Set(['experiments']))).toBe(true)
        expect(routeAvailable('experiments', new Set(['evaluations']))).toBe(false)
        expect(routeAvailable('experiments', null)).toBe(true)
    })
})
