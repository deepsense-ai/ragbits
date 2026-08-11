import { describe, expect, it } from 'vitest'
import { applyJsonPatch } from '../src/jsonPatch'

describe('applyJsonPatch supports the add/replace/remove subset', () => {
    it('adds, replaces, and removes object keys, returning a new document', () => {
        const doc = { a: 1, nested: { b: 2 } }
        const out = applyJsonPatch(doc, [
            { op: 'add', path: '/c', value: 3 },
            { op: 'replace', path: '/nested/b', value: 20 },
            { op: 'remove', path: '/a' },
        ])
        expect(out).toEqual({ c: 3, nested: { b: 20 } })
        expect(doc).toEqual({ a: 1, nested: { b: 2 } }) // input untouched
    })

    it('range-checks array indices and appends with "-"', () => {
        expect(applyJsonPatch([1, 2], [{ op: 'add', path: '/-', value: 3 }])).toEqual([1, 2, 3])
        expect(() => applyJsonPatch([1], [{ op: 'replace', path: '/5', value: 9 }])).toThrow()
    })
})

describe('applyJsonPatch refuses prototype-polluting keys', () => {
    it.each([
        '/__proto__/polluted',
        '/constructor/prototype/polluted',
        '/nested/__proto__/x',
    ])('throws on %s and never touches Object.prototype', (path) => {
        expect(() =>
            applyJsonPatch({ nested: {} }, [{ op: 'add', path, value: 'x' }])
        ).toThrow(/forbidden key/)
        // eslint-disable-next-line @typescript-eslint/no-explicit-any
        expect(({} as Record<string, unknown>).polluted).toBeUndefined()
        expect(({} as Record<string, unknown>).x).toBeUndefined()
    })
})
