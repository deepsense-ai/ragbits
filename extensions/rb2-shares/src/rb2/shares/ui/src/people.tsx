/** How the share dialog and its header action draw a person: initials in a circle, and when they
 *  last did something, in words. */

/** Up to two initials, from a display name or else an address's local part (`anna.kowalska@…` → AK). */
export function initials(nameOrEmail: string): string {
    const source = nameOrEmail.includes('@') && !nameOrEmail.includes(' ') ? nameOrEmail.split('@')[0] : nameOrEmail
    const words = source.split(/[\s._-]+/).filter(Boolean)
    const letters = words.length > 1 ? words[0][0] + words[words.length - 1][0] : (words[0] ?? '?').slice(0, 2)
    return letters.toUpperCase()
}

/** "27 Oct", with the year when it is not this one. */
export function shortDate(iso: string, now: Date = new Date()): string {
    const then = new Date(iso)
    return then.toLocaleDateString(undefined, {
        day: 'numeric',
        month: 'short',
        ...(then.getFullYear() === now.getFullYear() ? {} : { year: 'numeric' }),
    })
}

/** "today", "yesterday", "3 days ago", or a date further back. */
export function relativeDay(iso: string, now: Date = new Date()): string {
    const then = new Date(iso)
    const startOf = (d: Date) => new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()
    const days = Math.round((startOf(now) - startOf(then)) / 86_400_000)
    if (days <= 0) return 'today'
    if (days === 1) return 'yesterday'
    if (days < 7) return `${days} days ago`
    return `on ${shortDate(iso, now)}`
}

export function Avatar({
    label,
    tone = 'soft',
    size = 28,
}: {
    label: string
    /** `soft`: someone else; `ink`: you; `dashed`: invited, not signed in yet. */
    tone?: 'soft' | 'ink' | 'dashed'
    size?: number
}) {
    const toneClass =
        tone === 'ink'
            ? 'bg-ink text-paper'
            : tone === 'dashed'
              ? 'border border-dashed border-ink-faint text-ink-muted'
              : 'bg-accent-soft text-accent'
    return (
        <span
            aria-hidden="true"
            style={{ width: size, height: size, fontSize: Math.round(size * 0.38) }}
            className={`inline-flex shrink-0 items-center justify-center rounded-full font-semibold ${toneClass}`}
        >
            {initials(label)}
        </span>
    )
}
