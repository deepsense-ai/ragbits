import { describe, expect, it } from 'vitest'
import { endpointAtBase, runtimeBasePath } from './basePath'

describe('launcher base path', () => {
    it.each([
        ['/', ''],
        ['/index.html', ''],
        ['/travel/', '/travel'],
        ['/travel/index.html', '/travel'],
        ['/teams/demo/', '/teams/demo'],
    ])('derives the mount from %s', (pathname, expected) => {
        expect(runtimeBasePath(pathname)).toBe(expected)
    })

    it('places every backend endpoint below the mount', () => {
        const base = runtimeBasePath('/travel/')
        expect(endpointAtBase(base, '/agui')).toBe('/travel/agui')
        expect(endpointAtBase(base, 'api/config')).toBe('/travel/api/config')
        expect(endpointAtBase('', '/agui')).toBe('/agui')
    })
})
