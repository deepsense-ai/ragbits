import { describe, expect, it } from 'vitest'
import { attributesOf, developerMode, mergeList, returnToFrom, safeReturnTo, splitList, summary } from './developerSignInState'

describe('developer sign-in data', () => {
    it('reads where the page finishes from the launcher redirect', () => {
        expect(developerMode('?developer=application')).toBe('application')
        expect(developerMode('?developer=console&signin=expired')).toBe('console')
        expect(developerMode('?developer=elsewhere')).toBeNull()
        expect(developerMode('')).toBeNull()
    })

    it('keeps only a same-origin relative return_to', () => {
        for (const good of ['/', '/oauth/authorize?request=abc', '/a/b#frag'])
            expect(safeReturnTo(good)).toBe(good)
        for (const bad of ['', null, undefined, 'oauth', 'https://evil.example/', '//evil.example', '/\\evil', '/a\\b', '/a b', '/a\tb', '/a\nb', '/a\u007f', 'javascript:alert(1)', `/${'a'.repeat(2048)}`])
            expect(safeReturnTo(bad)).toBeNull()
        expect(safeReturnTo(`/${'a'.repeat(2047)}`)).not.toBeNull()
        expect(returnToFrom('?return_to=%2Foauth%2Fauthorize%3Frequest%3Dabc')).toBe('/oauth/authorize?request=abc')
        expect(returnToFrom('?return_to=https%3A%2F%2Fevil.example')).toBeNull()
        expect(returnToFrom('')).toBeNull()
    })

    it('turns comma-separated fields and picks into clean lists', () => {
        expect(splitList(' eng, ,ops,eng ')).toEqual(['eng', 'ops'])
        expect(mergeList(new Set(['reports:read']), 'tools:core, reports:read')).toEqual(['reports:read', 'tools:core'])
    })

    it('drops attribute rows without a name', () => {
        expect(attributesOf([['team', 'core'], ['  ', 'lost'], [' level ', '3']])).toEqual({ team: 'core', level: '3' })
    })

    it('summarises what a remembered user holds', () => {
        const record = { email: 'a@b.c', full_name: '', groups: [], roles: ['admin'], scopes: [], attributes: {} }
        expect(summary(record)).toContain('admin')
        expect(summary({ ...record, roles: [] })).not.toContain('admin')
    })
})
