/** A report in the making, held per conversation so it outlives closing the panel. */
export interface ReportDraft {
    kind: string
    description: string
    /** Consent to share exactly the excerpt the preview shows. */
    consent: boolean
    /** Selected turn ids (user message ids). */
    selected: ReadonlySet<string>
}

/** The key a draft is held under: the conversation id, or `''` for a report about the app itself. */
export const draftKey = (conversationId: string | null): string => conversationId ?? ''

/**
 * Selecting something new takes consent back: the filer agreed to share what they saw, and a turn
 * added since is one they have not. Taking turns out only narrows it, so it is kept.
 */
export function withSelection(draft: ReportDraft, selected: ReadonlySet<string>): ReportDraft {
    const widened = [...selected].some((id) => !draft.selected.has(id))
    return { ...draft, selected, consent: widened ? false : draft.consent }
}
