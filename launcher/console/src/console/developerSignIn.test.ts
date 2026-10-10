import { describe, expect, it } from 'vitest'
import { attributesOf, developerMode, mergeList, splitList, summary } from './developerSignIn'

describe('developer sign-in data', () => {
    it('reads where the page finishes from the launcher redirect', () => {
        expect(developerMode('?developer=application')).toBe('application')
        expect(developerMode('?developer=console&signin=expired')).toBe('console')
        expect(developerMode('?developer=elsewhere')).toBeNull()
        expect(developerMode('')).toBeNull()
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
