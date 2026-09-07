/**
 * The Annotations page's read model: the draft an operator builds for one dimension, and every
 * decision the form makes about it — pure, so the parts worth getting right are testable without a
 * DOM or a server.
 *
 * A dimension is a closed label set an LLM picks from as each turn persists (ADR 0010). It is
 * either *declared*, in the agent's own code, or *configured*, here — and a declared name always
 * wins, because agent code reads a declared dimension's labels and a configured one taking the name
 * would change what that code sees.
 *
 * The bounds below are one specification with three implementations: `ragbits_annotations/llm.py`
 * (`DimensionSpec`), where they are written down and re-checked by the instance; the launcher's
 * `admin_annotations.rs`, which is what actually refuses a write; and this, which exists to name the
 * field before a round trip. Change one, change all three.
 */

/** One configured dimension, as the launcher stores and serves it. */
export interface Dimension {
    name: string
    display_name: string
    labels: string[]
    prompt: string
    model: string | null
    phase: 'before' | 'after'
    multi_label: boolean
    input: 'message' | 'conversation'
    /** The taxonomy revision, computed by the launcher from what changed. Never sent by the client. */
    version: string
    enabled: boolean
}

/** One agent's whole taxonomy at one revision. `revision` counts writes to the document and is the
 *  optimistic-concurrency handle — unrelated to a dimension's taxonomy `version`. */
export interface AnnotationsDocument {
    revision: number
    updated_at: string
    updated_by: string
    dimensions: Dimension[]
}

/** A dimension declared in the agent's code, as `/api/config` publishes it: names, phases and label
 *  sets only — never a prompt, since that payload is public. */
export interface DeclaredDimension {
    name: string
    phase: 'before' | 'after'
    labels: string[]
}

export const annotationsUrl = (project: string): string =>
    `/ragbits/api/agents/${encodeURIComponent(project)}/annotations`

export interface DimensionDraft {
    name: string
    displayName: string
    /** Free text, one label per line or comma-separated — parsed by `labelsFromText`. */
    labels: string
    prompt: string
    model: string
    phase: 'before' | 'after'
    multiLabel: boolean
    input: 'message' | 'conversation'
    enabled: boolean
}

export const emptyDimensionDraft = (): DimensionDraft => ({
    name: '',
    displayName: '',
    labels: '',
    prompt: '',
    model: '',
    phase: 'after',
    multiLabel: false,
    input: 'message',
    enabled: true,
})

export function draftFromDimension(dimension: Dimension): DimensionDraft {
    return {
        name: dimension.name,
        displayName: dimension.display_name,
        labels: labelsToText(dimension.labels),
        prompt: dimension.prompt,
        model: dimension.model ?? '',
        phase: dimension.phase,
        multiLabel: dimension.multi_label,
        input: dimension.input,
        enabled: dimension.enabled,
    }
}

/** Labels as typed: one per line or comma-separated, whichever an operator reaches for. Lower-cased
 *  and deduplicated because the launcher canonicalises them the same way — so what the form shows
 *  is what will be stored, rather than something the server quietly rewrites. */
export function labelsFromText(text: string): string[] {
    const seen: string[] = []
    for (const raw of text.split(/[\n,]/)) {
        const label = raw.trim().toLowerCase()
        if (label && !seen.includes(label)) seen.push(label)
    }
    return seen
}

export const labelsToText = (labels: string[]): string => labels.join('\n')

export type DimensionDraftErrors = Partial<
    Record<'name' | 'displayName' | 'labels' | 'prompt' | 'model', string>
>

const NAME_PATTERN = /^[a-z][a-z0-9_]{0,63}$/
const LABEL_PATTERN = /^[a-z0-9][a-z0-9_-]{0,63}$/
export const MAX_PROMPT_CHARS = 8000
const MIN_LABELS = 2
const MAX_LABELS = 64

/**
 * The launcher re-validates all of this; the form checks it to refuse before a round trip and to say
 * *which* field is wrong, which a 422 body cannot.
 *
 * `taken` is the configured names that already exist and `declared` the ones the agent's code owns;
 * both name the collision here rather than surfacing it as a refusal after the click — and for
 * `declared` the launcher cannot refuse it at all, since it does not know the agent's source.
 */
export function validateDimensionDraft(
    draft: DimensionDraft,
    taken: string[],
    declared: string[],
): DimensionDraftErrors {
    const errors: DimensionDraftErrors = {}
    const name = draft.name.trim().toLowerCase()
    if (!name) errors.name = 'A name is required — lower-case letters, digits and underscores.'
    else if (!NAME_PATTERN.test(name))
        errors.name = 'Start with a letter; lower-case letters, digits and underscores only.'
    else if (declared.includes(name))
        errors.name = `"${name}" is declared in this project's code — rename this one, or change the code.`
    else if (taken.includes(name)) errors.name = 'A dimension with that name already exists.'

    if (draft.displayName.trim().length > 120) errors.displayName = 'At most 120 characters.'
    if (draft.model.trim().length > 200) errors.model = 'At most 200 characters.'

    const labels = labelsFromText(draft.labels)
    if (labels.length < MIN_LABELS)
        // A dimension whose classifier has no choice to make is a constant, and a constant is
        // cheaper to store than to ask a model for.
        errors.labels = `At least ${MIN_LABELS} labels — one per line, or comma-separated.`
    else if (labels.length > MAX_LABELS) errors.labels = `At most ${MAX_LABELS} labels.`
    else {
        const bad = labels.find((label) => !LABEL_PATTERN.test(label))
        if (bad) errors.labels = `"${bad}" — lower-case letters, digits, underscores and hyphens only.`
    }

    const prompt = draft.prompt.trim()
    if (!prompt) errors.prompt = 'Tell the model how to choose between the labels.'
    else if (prompt.length > MAX_PROMPT_CHARS) errors.prompt = `At most ${MAX_PROMPT_CHARS} characters.`

    return errors
}

/** The dimension a draft would save, without the version — that is the launcher's to compute. */
export function dimensionFromDraft(draft: DimensionDraft): Omit<Dimension, 'version'> {
    return {
        name: draft.name.trim().toLowerCase(),
        display_name: draft.displayName.trim(),
        labels: labelsFromText(draft.labels),
        prompt: draft.prompt.trim(),
        model: draft.model.trim() || null,
        phase: draft.phase,
        multi_label: draft.multiLabel,
        input: draft.input,
        enabled: draft.enabled,
    }
}

/** The `PUT` body: the whole document, because leaving a dimension out is how one is deleted. */
export function documentBody(
    revision: number,
    dimensions: Array<Omit<Dimension, 'version'>>,
): Record<string, unknown> {
    return { revision, dimensions }
}

/** The list with one dimension updated or appended, keeping name order. */
export function withDimension<T extends { name: string }>(dimensions: T[], updated: T): T[] {
    const known = dimensions.some((dimension) => dimension.name === updated.name)
    const merged = known
        ? dimensions.map((dimension) => (dimension.name === updated.name ? updated : dimension))
        : [...dimensions, updated]
    return merged.sort((a, b) => a.name.localeCompare(b.name))
}

export const withoutDimension = <T extends { name: string }>(dimensions: T[], name: string): T[] =>
    dimensions.filter((dimension) => dimension.name !== name)

/** One dimension's enabled switch flipped. */
export const toggled = (dimensions: Dimension[], name: string): Dimension[] =>
    dimensions.map((d) => (d.name === name ? { ...d, enabled: !d.enabled } : d))

/**
 * Whether saving this draft would start a new taxonomy version.
 *
 * The six fields a classification depends on, and only those: the display name and the enabled
 * switch change nothing about how to read the rows already written. Mirrors `meaning_changed` in
 * `admin_annotations.rs`, which is what actually stamps the version — the same six, or this warning
 * lies to the operator.
 */
export function bumpsVersion(stored: Dimension | undefined, draft: DimensionDraft): boolean {
    if (!stored) return false // a new dimension starts at 1; nothing to bump
    const next = dimensionFromDraft(draft)
    return (
        stored.labels.join(' ') !== next.labels.join(' ') ||
        stored.prompt !== next.prompt ||
        (stored.model ?? null) !== next.model ||
        stored.phase !== next.phase ||
        stored.multi_label !== next.multi_label ||
        stored.input !== next.input
    )
}

/** The version a save would stamp, for the warning line. */
export function nextVersion(stored: Dimension | undefined, draft: DimensionDraft): string {
    if (!stored) return '1'
    if (!bumpsVersion(stored, draft)) return stored.version
    const current = Number.parseInt(stored.version, 10)
    return Number.isFinite(current) ? String(current + 1) : '1'
}

/** How a dimension's phase reads in the listing. */
export const describePhase = (phase: 'before' | 'after'): string =>
    phase === 'before' ? 'before the reply' : 'after the reply'
