import { describe, expect, it } from 'vitest'
import { compactNumber, formatCost, sparklinePoints, timeAgo, formatSpend } from './format'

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

describe('formatSpend', () => {
    it('is a known zero when nothing happened, not an unknown dash', () => {
        // A quiet project reports `0 conversations`; a dash beside that reads as broken, and it is
        // also wrong — no turns means no calls means no spend.
        expect(formatSpend(null, 0)).toBe('$0.00')
        expect(formatSpend(undefined, 0)).toBe('$0.00')
    })

    it('stays unknown when there was activity it could not price', () => {
        // Here the dash is the point: turns happened and this project cannot say what they cost.
        expect(formatSpend(null, 12)).toBe('—')
    })

    it('passes a real amount straight through', () => {
        expect(formatSpend(1.25, 12)).toBe('$1.25')
        expect(formatSpend(0.004, 3)).toBe('<$0.01')
        expect(formatSpend(0, 5)).toBe('$0.00')
    })
})
