import { describe, expect, it } from 'vitest'
import { parsePath, routeAvailable } from './routes'

describe('the Access addresses', () => {
    it.each([
        ['/admin/access/users', 'access-users'],
        ['/admin/access/service-accounts', 'access-service'],
        ['/admin/access/roles', 'access-roles'],
    ])('%s is its own page', (path, route) => {
        expect(parsePath(path)).toBe(route)
    })

    it.each(['/admin/users', '/admin/projects/travel/scopes', '/admin/business-analytics'])('treats %s as unknown', path => {
        expect(parsePath(path)).toBe('overview')
    })
})

describe('the Experiments page', () => {
    it('has its own address', () => {
        expect(parsePath('/admin/experiments')).toBe('experiments')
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
        expect(parsePath(path)).toBe(route)
    })

    it('leaves an unknown or deeper address as typed', () => {
        expect(parsePath('/admin/nowhere')).toBe('overview')
        expect(parsePath('/admin/analytics/extra')).toBe('analytics')
    })

    it('keeps Reports available for bug reports or feedback alone', () => {
        expect(routeAvailable('reports', new Set(['bugreports']))).toBe(true)
        expect(routeAvailable('reports', new Set(['feedback']))).toBe(true)
        expect(routeAvailable('reports', new Set(['analytics']))).toBe(false)
    })
})
