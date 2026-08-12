import { describe, expect, it } from 'vitest'
import { compactNumber, formatCost, sparklinePoints, timeAgo } from './format'

const NOW = new Date('2026-08-12T12:00:00Z')

describe('timeAgo', () => {
    it('rounds to the natural unit', () => {
        expect(timeAgo('2026-08-12T11:59:30Z', NOW)).toBe('just now')
        expect(timeAgo('2026-08-12T11:53:00Z', NOW)).toBe('7m ago')
        expect(timeAgo('2026-08-12T09:00:00Z', NOW)).toBe('3h ago')
        expect(timeAgo('2026-08-09T12:00:00Z', NOW)).toBe('3d ago')
    })

    it('degrades on garbage instead of rendering NaN', () => {
        expect(timeAgo('not-a-date', NOW)).toBe('—')
    })
})

describe('compactNumber', () => {
    it('keeps small numbers exact and compacts the rest', () => {
        expect(compactNumber(0)).toBe('0')
        expect(compactNumber(950)).toBe('950')
        expect(compactNumber(12_340)).toBe('12.3k')
        expect(compactNumber(2_000_000)).toBe('2M')
    })

    it('shows a dash for the unknown, never a zero', () => {
        expect(compactNumber(null)).toBe('—')
        expect(compactNumber(undefined)).toBe('—')
    })
})

describe('formatCost', () => {
    it('never rounds real spend down to a free-looking $0.00', () => {
        expect(formatCost(0.003)).toBe('<$0.01')
        expect(formatCost(1.5)).toBe('$1.50')
        expect(formatCost(0)).toBe('$0.00')
    })

    it('keeps unknown apart from zero', () => {
        expect(formatCost(null)).toBe('—')
    })
})

describe('sparklinePoints', () => {
    it('spans the box and scales to the peak', () => {
        const points = sparklinePoints([0, 5, 10], 100, 20, 0)
        expect(points).toBe('0,20 50,10 100,0')
    })

    it('draws a quiet hour as a flat baseline, not nothing', () => {
        const points = sparklinePoints([0, 0, 0], 100, 20, 0)
        expect(points).toBe('0,20 50,20 100,20')
    })

    it('cannot make a line from fewer than two points', () => {
        expect(sparklinePoints([], 100, 20)).toBe('')
        expect(sparklinePoints([3], 100, 20)).toBe('')
    })

    it('keeps the padding clear', () => {
        const points = sparklinePoints([0, 10], 100, 20, 2)
        expect(points).toBe('2,18 98,2')
    })
})
