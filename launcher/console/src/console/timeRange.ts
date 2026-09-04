/**
 * The window two listings narrow by: a span of days, optionally a span of hours within each.
 *
 * Shared because the conversation index and the reports table ask the same question of different
 * timestamps, and two implementations of "is this inside the window" would eventually disagree
 * about a boundary.
 *
 * Every comparison happens in the reader's own timezone. The day someone means when they type a
 * date is the one their screen showed them; resolving it in UTC would quietly drop the evening on
 * one side of the range and add it on the other.
 */

export interface TimeRange {
    /** `YYYY-MM-DD`, inclusive. Empty means unbounded on that side. */
    from: string
    to: string
    /** `HH:MM`, inclusive, applied within every day of the range. Empty means the whole day. */
    fromHour: string
    toHour: string
}

export const EMPTY_RANGE: TimeRange = { from: '', to: '', fromHour: '', toHour: '' }

export function rangeIsSet(range: TimeRange): boolean {
    return Boolean(range.from || range.to || range.fromHour || range.toHour)
}

/** `YYYY-MM-DD` in the reader's timezone, or `''` when there is no timestamp to read. */
function localDay(at: string | null | undefined): string {
    const when = parse(at)
    if (!when) return ''
    return `${when.getFullYear()}-${pad(when.getMonth() + 1)}-${pad(when.getDate())}`
}

/** `HH:MM` in the reader's timezone. */
function localHour(at: string | null | undefined): string {
    const when = parse(at)
    if (!when) return ''
    return `${pad(when.getHours())}:${pad(when.getMinutes())}`
}

/**
 * Whether a timestamp falls inside the window.
 *
 * The two halves are independent: the dates bound which days count, the hours bound the time of
 * day *within* each of them. Asking for the 20th to the 24th between 09:00 and 17:00 means five
 * working days, not one continuous stretch from the 20th at nine to the 24th at five — which is
 * what a single from/to instant would have meant, and is not what a shift-shaped question asks.
 *
 * A row with no timestamp is outside every window rather than inside all of them: it cannot be
 * shown to satisfy a filter it carries no evidence for.
 */
export function withinRange(at: string | null | undefined, range: TimeRange): boolean {
    if (!rangeIsSet(range)) return true
    const day = localDay(at)
    if (!day) return false
    if (range.from && day < range.from) return false
    if (range.to && day > range.to) return false
    const hour = localHour(at)
    if (range.fromHour && hour < range.fromHour) return false
    if (range.toHour && hour > range.toHour) return false
    return true
}

function parse(at: string | null | undefined): Date | null {
    if (!at) return null
    const when = new Date(at)
    return Number.isNaN(when.getTime()) ? null : when
}

const pad = (value: number) => `${value}`.padStart(2, '0')
