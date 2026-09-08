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

/** Try a draft on one sample, in the instance. The launcher relays it: the model credentials are the
 *  project's, so a preview run anywhere else would prove nothing about what a turn will do. */
export const previewUrl = (project: string): string => `${annotationsUrl(project)}/preview`

/** What the running instance says it is doing. Answered by one healthy instance, so it reports that
 *  the taxonomy loads and that instance can classify — not that every replica has converged. */
export const statusUrl = (project: string): string => `${annotationsUrl(project)}/status`

/** One classification of one sample. `labels` is already filtered to the declared set, so an empty
 *  list with a `detail` is the honest answer for "the model said something we will not store". */
export interface PreviewResult {
    labels: string[]
    duration_ms: number
    detail: string
}

/** What a dimension is *observed* to be doing. Never predicted: the model client is built on the
 *  first classification, so a freshly applied dimension is `idle` until something asks it — which is
 *  what the Test button is for. Mirrors `ClassifierProbe` in `ragbits_annotations/llm.py`. */
export type DimensionState = 'running' | 'failing' | 'idle' | 'skipped' | 'unavailable' | 'shadowed'

export interface DimensionStatus {
    name: string
    state: DimensionState
    detail: string
    last_ok: string | null
}

export interface AnnotationsStatus {
    revision: number
    updated_at: string
    applied_at: string
    dimensions: DimensionStatus[]
}

/** How a state reads on a card, and whether it is a complaint. `tone` drives the pill's colour, so
 *  the three that mean "this is not classifying" cannot be styled apart by accident. */
export const STATE_LABEL: Record<DimensionState, string> = {
    running: 'running',
    idle: 'not used yet',
    failing: 'not classifying',
    skipped: 'not loaded',
    unavailable: 'no model client',
    shadowed: 'overridden by code',
}

export const stateTone = (state: DimensionState): 'ok' | 'warn' | 'bad' =>
    state === 'running' ? 'ok' : state === 'idle' ? 'warn' : 'bad'

/** The status of one dimension, or undefined when the project could not be asked. Kept as a lookup
 *  rather than joined into the document: the document is the record and is always readable, the
 *  status is a live reading of one instance and often is not. */
export const statusOf = (
    status: AnnotationsStatus | null,
    name: string,
): DimensionStatus | undefined => status?.dimensions.find((d) => d.name === name)

/**
 * A status body, or null for anything that is not one.
 *
 * This answer comes from another process, relayed: an instance running an older image, a project
 * that never had the route, a proxy that answered something else entirely. The console reads it on
 * every page load, so a body of an unexpected shape has to be "no reading" rather than a crash that
 * takes the whole page — including the record, which is the launcher's and was perfectly readable.
 */
export function asStatus(value: unknown): AnnotationsStatus | null {
    if (typeof value !== 'object' || value === null) return null
    const body = value as Partial<AnnotationsStatus>
    if (typeof body.revision !== 'number' || !Array.isArray(body.dimensions)) return null
    const dimensions = body.dimensions.filter(
        (d): d is DimensionStatus => typeof d?.name === 'string' && typeof d?.state === 'string',
    )
    return {
        revision: body.revision,
        updated_at: body.updated_at ?? '',
        applied_at: body.applied_at ?? '',
        dimensions,
    }
}

/**
 * One row of the launcher's annotation fact table: a label a conversation carries under a dimension.
 *
 * `role` is `main` for the dimension's primary label on the latest turn that classified it, and
 * `seen_only` for one the conversation touched earlier and no longer leads with. Counting the two
 * apart is the difference between "what these conversations are about" and "what they have ever
 * touched" — a distinction the sticky `seen` set exists to preserve (ADR 0010).
 */
export interface AnnotationFact {
    conversation_id: string
    dimension: string
    label: string
    role: string
    version: string
    at: string
}

/** The subset of the analytics payload this page reads. The dashboard reads far more of it. */
export interface FactsPayload {
    annotations: AnnotationFact[]
    stats?: { returned_conversations?: number; truncated?: boolean }
}

export interface LabelCount {
    label: string
    /** Conversations whose primary label for this dimension is this one. */
    main: number
    /** Conversations that touched it earlier but do not lead with it. */
    seenOnly: number
    /** `main` as a fraction of the dimension's classified conversations, 0 when there are none. */
    share: number
    /** A label the dimension no longer declares, still carried by rows written before it changed. */
    retired: boolean
}

export interface DimensionTally {
    /** Conversations carrying a primary label for this dimension. */
    conversations: number
    /** Every declared label, busiest first, then any retired ones still present in the data. */
    labels: LabelCount[]
    /** How many conversations were classified under each taxonomy version, newest version first. */
    versions: { version: string; conversations: number }[]
    /** The most recent classification, or '' when there is none. */
    lastAt: string
}

/**
 * Fold the fact rows for one dimension into what a card shows.
 *
 * `declared` is the dimension's current label set, and every one of them appears in the result even
 * with a count of zero. That is the whole reason to show numbers here: a label nothing ever lands on
 * is dead weight in the taxonomy, and a label catching nearly everything means the prompt is not
 * discriminating — neither is visible in a list that only shows what occurred. A label in the data
 * that is *not* declared any more is kept too, marked `retired`: those rows were written under an
 * older version and still mean what they meant.
 */
export function tally(facts: AnnotationFact[], name: string, declared: string[]): DimensionTally {
    const mine = facts.filter((fact) => fact.dimension === name)
    const main = new Map<string, Set<string>>()
    const seenOnly = new Map<string, Set<string>>()
    const versions = new Map<string, Set<string>>()
    let lastAt = ''
    for (const fact of mine) {
        // Counted as conversations rather than rows: one conversation classified over twenty turns is
        // one conversation about that label, not twenty.
        const into = fact.role === 'main' ? main : seenOnly
        if (!into.has(fact.label)) into.set(fact.label, new Set())
        into.get(fact.label)!.add(fact.conversation_id)
        if (fact.role === 'main') {
            if (!versions.has(fact.version)) versions.set(fact.version, new Set())
            versions.get(fact.version)!.add(fact.conversation_id)
        }
        if (fact.at > lastAt) lastAt = fact.at
    }
    const classified = new Set(mine.filter((f) => f.role === 'main').map((f) => f.conversation_id))
    const count = (map: Map<string, Set<string>>, label: string) => map.get(label)?.size ?? 0
    const build = (label: string, retired: boolean): LabelCount => ({
        label,
        main: count(main, label),
        seenOnly: count(seenOnly, label),
        share: classified.size ? count(main, label) / classified.size : 0,
        retired,
    })
    const byCount = (a: LabelCount, b: LabelCount) =>
        b.main - a.main || b.seenOnly - a.seenOnly || a.label.localeCompare(b.label)
    const known = new Set(declared)
    const retired = [...new Set([...main.keys(), ...seenOnly.keys()])].filter((l) => !known.has(l))
    return {
        conversations: classified.size,
        labels: [
            ...declared.map((label) => build(label, false)).sort(byCount),
            ...retired.map((label) => build(label, true)).sort(byCount),
        ],
        versions: [...versions.entries()]
            .map(([version, ids]) => ({ version, conversations: ids.size }))
            .sort((a, b) => Number(b.version) - Number(a.version) || b.version.localeCompare(a.version)),
        lastAt,
    }
}

/** A facts payload, or null for anything that is not one — the same defence `asStatus` makes, for
 *  the same reason: this body is assembled by another process and read on every page load. */
export function asFacts(value: unknown): FactsPayload | null {
    if (typeof value !== 'object' || value === null) return null
    const body = value as Partial<FactsPayload>
    if (!Array.isArray(body.annotations)) return null
    return {
        annotations: body.annotations.filter(
            (f): f is AnnotationFact =>
                typeof f?.dimension === 'string' &&
                typeof f?.label === 'string' &&
                typeof f?.conversation_id === 'string',
        ),
        stats: body.stats,
    }
}

/** The body a preview sends: the whole dimension, because the instance validates it with the same
 *  model that validates a saved one — previewing something a save would refuse would be a preview of
 *  a dimension the operator cannot have. The version is left out, as it is on a save: it is the
 *  launcher's to compute, and a preview is not a write anyway. */
export const previewBody = (draft: DimensionDraft, text: string): Record<string, unknown> => ({
    dimension: dimensionFromDraft(draft),
    text,
})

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
/** The cap on one agent's whole taxonomy — a document bound rather than a draft one, so it is the
 *  page that enforces it, not `validateDimensionDraft`. Every dimension costs a model call on every
 *  turn, which is why the launcher refuses a document past it. */
export const MAX_DIMENSIONS = 64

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
