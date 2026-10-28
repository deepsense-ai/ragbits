import { describe, expect, it } from 'vitest'
import { foldLog, type LogEntry } from '@ragbits/agui'
import { MAX_SELECTED, orderedSelection, reportTurns, toggled } from '../src/selection'

const order = ['a', 'b', 'c', 'd', 'e']

describe('toggled', () => {
    it('adds and removes one turn', () => {
        const added = toggled(order, new Set(), 'b', undefined, false)
        expect([...added]).toEqual(['b'])
        expect([...toggled(order, added, 'b', 'b', false)]).toEqual([])
    })

    it('extends a range from the anchor, in either direction, as the clicked turn would change', () => {
        expect([...toggled(order, new Set(['b']), 'd', 'b', true)]).toEqual(['b', 'c', 'd'])
        expect([...toggled(order, new Set(['d']), 'b', 'd', true)].sort()).toEqual(['b', 'c', 'd'])
        expect([...toggled(order, new Set(['a', 'b', 'c', 'd']), 'c', 'a', true)]).toEqual(['d'])
    })

    it('ignores a turn that cannot be selected and refuses to pass the cap', () => {
        const held = new Set(['a'])
        expect(toggled(order, held, 'legacy', undefined, false)).toBe(held)
        const many = Array.from({ length: MAX_SELECTED + 1 }, (_, i) => `t${i}`)
        const full = new Set(many.slice(0, MAX_SELECTED))
        expect(toggled(many, full, many[MAX_SELECTED], undefined, false)).toBe(full)
    })
})

describe('turns', () => {
    it('orders the selection by the conversation, dropping ids that are gone', () => {
        expect(orderedSelection(order, new Set(['d', 'zzz', 'b']))).toEqual(['b', 'd'])
    })

    it('marks a turn the server cannot name as not selectable', () => {
        const log: LogEntry[] = [
            { type: 'USER_MESSAGE', id: 'x', content: 'old', stored: false },
            { type: 'USER_MESSAGE', id: 'y', content: 'new' },
        ]
        expect(reportTurns(foldLog(log).items).map((turn) => turn.selectable)).toEqual([false, true])
    })
})
