import { describe, expect, it } from 'vitest'
import { EMPTY_RANGE, rangeIsSet, withinRange } from './timeRange'

/** A timestamp for a local wall-clock moment, so these read the same in any timezone the suite
 *  runs in — the filter compares local time, and a fixed UTC literal would not. */
function at(day: string, hour: number, minute = 0): string {
    const when = new Date(`${day}T00:00:00`)
    when.setHours(hour, minute, 0, 0)
    return when.toISOString()
}

describe('the window two listings narrow by', () => {
    it('admits everything until something is set', () => {
        expect(rangeIsSet(EMPTY_RANGE)).toBe(false)
        expect(withinRange(at('2026-08-20', 12), EMPTY_RANGE)).toBe(true)
    })

    it('bounds the days inclusively at both ends', () => {
        const range = { ...EMPTY_RANGE, from: '2026-08-20', to: '2026-08-22' }

        expect(withinRange(at('2026-08-20', 0), range)).toBe(true)
        expect(withinRange(at('2026-08-22', 23), range)).toBe(true)
        expect(withinRange(at('2026-08-19', 23), range)).toBe(false)
        expect(withinRange(at('2026-08-23', 0), range)).toBe(false)
    })

    /**
     * The hours bound the time of day *within* each day, not one continuous stretch. "The 20th to
     * the 22nd, between 09:00 and 17:00" is three working days — under a single from/to instant it
     * would also admit the 21st at three in the morning, which is not what was asked.
     */
    it('applies the hours within every day of the range', () => {
        const shift = {
            from: '2026-08-20',
            to: '2026-08-22',
            fromHour: '09:00',
            toHour: '17:00',
        }

        expect(withinRange(at('2026-08-21', 10), shift)).toBe(true)
        expect(withinRange(at('2026-08-21', 3), shift)).toBe(false)
        expect(withinRange(at('2026-08-21', 20), shift)).toBe(false)
    })

    it('takes the hours alone, across every day', () => {
        const mornings = { ...EMPTY_RANGE, fromHour: '06:00', toHour: '09:00' }

        expect(withinRange(at('2026-01-01', 7), mornings)).toBe(true)
        expect(withinRange(at('2026-12-31', 7), mornings)).toBe(true)
        expect(withinRange(at('2026-12-31', 18), mornings)).toBe(false)
    })

    /** A row with no timestamp carries no evidence for the filter, so it is outside every window
     *  rather than inside all of them. */
    it('excludes a row with no timestamp once a window is set', () => {
        expect(withinRange(null, EMPTY_RANGE)).toBe(true)
        expect(withinRange(null, { ...EMPTY_RANGE, from: '2026-08-20' })).toBe(false)
        expect(withinRange('not a date', { ...EMPTY_RANGE, from: '2026-08-20' })).toBe(false)
    })
})
