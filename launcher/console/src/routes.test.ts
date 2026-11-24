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

describe('the Insights addresses', () => {
    it.each([
        ['/admin/analytics', 'analytics'],
        ['/admin/evaluations', 'evaluations'],
        ['/admin/annotations', 'annotations'],
        ['/admin/reports', 'reports'],
        ['/admin/simulations', 'simulations'],
        ['/admin/experiments', 'experiments'],
    ])('%s is its own page and stays where it is', (path, route) => {
        expect(parsePath(path).route).toBe(route)
        expect(canonicalPath(path)).toBeNull()
    })

    it.each([
        ['/admin/business-analytics', 'analytics', '/admin/analytics'],
        ['/admin/business-analytics/', 'analytics', '/admin/analytics'],
        ['/admin/projects/travel/analytics', 'analytics', '/admin/analytics'],
        ['/admin/projects/travel/business-analytics', 'analytics', '/admin/analytics'],
        ['/admin/projects/travel/annotations', 'annotations', '/admin/annotations'],
        ['/admin/projects/travel/evaluations', 'evaluations', '/admin/evaluations'],
        ['/admin/projects/travel/reports', 'reports', '/admin/reports'],
        ['/admin/projects/travel/simulations', 'simulations', '/admin/simulations'],
        ['/admin/projects/travel/experiments', 'experiments', '/admin/experiments'],
        ['/admin/projects/travel', 'overview', '/admin/'],
    ])('the bookmark %s opens %s, now at %s', (old, route, canonical) => {
        expect(parsePath(old).route).toBe(route)
        expect(canonicalPath(old)).toBe(canonical)
    })

    it('a drill-in keeps its query: only the path is ever moved', () => {
        // The shell rewrites `${canonical}${location.search}`; the path alone decides the page.
        expect(parsePath('/admin/analytics').route).toBe('analytics')
        expect(canonicalPath('/admin/analytics')).toBeNull()
    })

    it('leaves an unknown or deeper address as typed', () => {
        expect(parsePath('/admin/nowhere').route).toBe('overview')
        expect(canonicalPath('/admin/nowhere')).toBeNull()
        expect(canonicalPath('/admin/projects/travel/nowhere')).toBeNull()
        expect(parsePath('/admin/analytics/extra').route).toBe('analytics')
        expect(canonicalPath('/admin/analytics/extra')).toBeNull()
    })

    it('keeps Reports available for bug reports or feedback alone', () => {
        expect(routeAvailable('reports', new Set(['bugreports']))).toBe(true)
        expect(routeAvailable('reports', new Set(['feedback']))).toBe(true)
        expect(routeAvailable('reports', new Set(['analytics']))).toBe(false)
    })
})
