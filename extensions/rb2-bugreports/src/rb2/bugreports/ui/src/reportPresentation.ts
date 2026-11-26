const KIND_LABELS: Record<string, string> = {
    bug: '🐞 Bug',
    feedback: '💡 Feedback',
}

/** The label a report kind is offered under. */
export const label = (kind: string) => KIND_LABELS[kind] ?? kind

/** A tracker link is server-supplied but rendered as a navigation: only http(s) may be followed. */
export function safeExternalRef(ref: string | null | undefined): string | null {
    if (typeof ref !== 'string' || !/^https?:\/\//i.test(ref.trim())) return null
    return ref.trim()
}
