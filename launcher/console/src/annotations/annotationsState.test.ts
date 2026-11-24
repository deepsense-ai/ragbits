import { describe, expect, it } from 'vitest'

import statusExample from '../../../../contract/agent-image/v1/annotation-status.example.json'
import { parseAnalyticsLink } from '../insights/contract'
import { LINKS_FIXTURE } from '../insights/fixtures'
import {
    type AnnotationFact,
    DIMENSION_EXAMPLES,
    asStatus,
    dimensionAnalyticsHref,
    effectiveOf,
    type Dimension,
    type DimensionDraft,
    asFacts,
    bumpsVersion,
    dimensionFromDraft,
    documentBody,
    draftFromDimension,
    emptyDimensionDraft,
    labelsFromText,
    nextVersion,
    tally,
    toggled,
    validateDimensionDraft,
    withDimension,
    withoutDimension,
} from './annotationsState'

const dimension = (overrides: Partial<Dimension> = {}): Dimension => ({
    name: 'mood',
    display_name: '',
    labels: ['happy', 'upset'],
    prompt: 'pick the mood',
    model: null,
    phase: 'after',
    multi_label: false,
    input: 'message',
    version: '1',
    enabled: true,
    ...overrides,
})

const draft = (overrides: Partial<DimensionDraft> = {}): DimensionDraft => ({
    ...emptyDimensionDraft(),
    name: 'mood',
    labels: 'happy\nupset',
    prompt: 'pick the mood',
    ...overrides,
})

describe('the label list', () => {
    it('takes one label per line or a comma-separated row, whichever an operator typed', () => {
        expect(labelsFromText('happy\nupset')).toEqual(['happy', 'upset'])
        expect(labelsFromText('happy, upset')).toEqual(['happy', 'upset'])
    })

    // The launcher canonicalises the same way, so what the form shows is what will be stored —
    // rather than something the server quietly rewrites after the save.
    it('lower-cases, trims and drops repeats, as the launcher does', () => {
        expect(labelsFromText(' Happy , happy\nUPSET ')).toEqual(['happy', 'upset'])
    })

    it('ignores blank lines rather than counting them as labels', () => {
        expect(labelsFromText('happy\n\n\nupset\n')).toEqual(['happy', 'upset'])
    })
})

describe('the draft', () => {
    it('round-trips a stored dimension', () => {
        const stored = dimension({ display_name: 'Mood', model: 'anthropic:claude', multi_label: true })
        expect(dimensionFromDraft(draftFromDimension(stored))).toEqual({
            name: stored.name,
            display_name: 'Mood',
            labels: stored.labels,
            prompt: stored.prompt,
            model: 'anthropic:claude',
            phase: 'after',
            multi_label: true,
            input: 'message',
            enabled: true,
        })
    })

    it('sends an empty model as absent, so a blank field means "the project default"', () => {
        expect(dimensionFromDraft(draft({ model: '   ' })).model).toBeNull()
    })
})

describe('validating a draft', () => {
    it('accepts a well-formed one', () => {
        expect(validateDimensionDraft(draft(), [], [])).toEqual({})
    })

    it.each(['9mood', 'mo-od', 'm'.repeat(65)])('refuses the name %s', (name) => {
        expect(validateDimensionDraft(draft({ name }), [], []).name).toContain('Start with a letter')
    })

    // The launcher lower-cases a name before storing it, so accepting `Mood` here and showing it
    // stored as `mood` is the honest reading — refusing it would invent a rule the server has not.
    it('accepts a name typed in capitals, which is canonicalised on the way in', () => {
        expect(validateDimensionDraft(draft({ name: 'Mood' }), [], []).name).toBeUndefined()
        expect(dimensionFromDraft(draft({ name: 'Mood' })).name).toBe('mood')
    })

    it('sees a collision through that canonicalisation', () => {
        expect(validateDimensionDraft(draft({ name: 'MOOD' }), ['mood'], []).name).toContain('already exists')
    })

    it('names a collision with a configured dimension rather than waiting for the refusal', () => {
        expect(validateDimensionDraft(draft(), ['mood'], []).name).toContain('already exists')
    })

    // The launcher cannot refuse this one: it does not know the agent's source. The instance gives
    // code the name regardless, so a save here would look like it worked and change nothing.
    it('refuses a name the project declares in code, which no server-side check can catch', () => {
        expect(validateDimensionDraft(draft(), [], ['mood']).name).toContain("declared in this project's code")
    })

    it('needs at least two labels — a classifier with no choice to make is a constant', () => {
        expect(validateDimensionDraft(draft({ labels: 'happy' }), [], []).labels).toContain('At least 2')
    })

    it('refuses a label the stored form cannot hold', () => {
        expect(validateDimensionDraft(draft({ labels: 'happy\nnot a label!' }), [], []).labels).toContain('not a label!')
    })

    it('needs a prompt, and bounds it', () => {
        expect(validateDimensionDraft(draft({ prompt: '  ' }), [], []).prompt).toContain('how to choose')
        expect(validateDimensionDraft(draft({ prompt: 'x'.repeat(8001) }), [], []).prompt).toContain('8000')
    })

    it('bounds the display name and the model', () => {
        expect(validateDimensionDraft(draft({ displayName: 'd'.repeat(121) }), [], []).displayName).toContain('120')
        expect(validateDimensionDraft(draft({ model: 'm'.repeat(201) }), [], []).model).toContain('200')
    })
})

describe('whether a save starts a new taxonomy version', () => {
    // The six fields a classification depends on. Mirrors `meaning_changed` in
    // `admin_annotations.rs`, which is what actually stamps the version — the same six here, or
    // the form's warning lies to the operator.
    it.each([
        ['labels', { labels: 'happy\nupset\nneutral' }],
        ['prompt', { prompt: 'a different question' }],
        ['model', { model: 'anthropic:claude' }],
        ['phase', { phase: 'before' as const }],
        ['multi_label', { multiLabel: true }],
        ['input', { input: 'conversation' as const }],
    ])('%s changes what a label means', (_field, edit) => {
        expect(bumpsVersion(dimension(), draft(edit))).toBe(true)
    })

    it.each([
        ['display name', { displayName: 'Mood' }],
        ['enabled', { enabled: false }],
    ])('%s changes nothing about the rows already written', (_field, edit) => {
        expect(bumpsVersion(dimension(), draft(edit))).toBe(false)
    })

    it('is false for an unchanged draft, so re-saving does not invent a taxonomy', () => {
        expect(bumpsVersion(dimension(), draftFromDimension(dimension()))).toBe(false)
    })

    it('reports the version the save would stamp', () => {
        expect(nextVersion(undefined, draft())).toBe('1')
        expect(nextVersion(dimension({ version: '2' }), draft())).toBe('2')
        expect(nextVersion(dimension({ version: '2' }), draft({ prompt: 'other' }))).toBe('3')
    })
})

describe('the document', () => {
    it('sends the revision it read with the whole set', () => {
        const body = documentBody(4, [dimensionFromDraft(draft())])
        expect(body.revision).toBe(4)
        expect((body.dimensions as unknown[]).length).toBe(1)
    })

    it('keeps the list in name order when one is added or replaced', () => {
        const list = [dimension({ name: 'topic' })]
        expect(withDimension(list, dimension()).map((d) => d.name)).toEqual(['mood', 'topic'])
        expect(withDimension(list, dimension({ name: 'topic', prompt: 'new' }))[0].prompt).toBe('new')
    })

    it('deletes by leaving one out', () => {
        expect(withoutDimension([dimension(), dimension({ name: 'topic' })], 'mood').map((d) => d.name))
            .toEqual(['topic'])
    })

    it('flips one dimension’s switch and leaves the rest alone', () => {
        const [mood, topic] = toggled([dimension(), dimension({ name: 'topic' })], 'mood')
        expect(mood.enabled).toBe(false)
        expect(topic.enabled).toBe(true)
    })
})

describe('tallying what a dimension has labelled', () => {
    const fact = (over: Partial<AnnotationFact> = {}): AnnotationFact => ({
        conversation_id: 'c1',
        dimension: 'intent',
        label: 'search',
        role: 'main',
        version: '1',
        at: '2026-09-08T10:00:00Z',
        ...over,
    })

    it('counts conversations, not rows', () => {
        // One conversation classified over twenty turns is one conversation about that label.
        const facts = [
            fact({ conversation_id: 'c1' }),
            fact({ conversation_id: 'c1' }),
            fact({ conversation_id: 'c2' }),
        ]
        const counts = tally(facts, 'intent', ['search', 'book'])

        expect(counts.conversations).toBe(2)
        expect(counts.labels.find((l) => l.label === 'search')?.main).toBe(2)
    })

    /// The reason to show numbers at all: a label the model never picks is dead weight, and it is
    /// invisible in anything that only plots what occurred.
    it('keeps a declared label nothing has ever landed on', () => {
        const counts = tally([fact()], 'intent', ['search', 'book', 'cancel'])

        expect(counts.labels.map((l) => l.label)).toEqual(['search', 'book', 'cancel'])
        expect(counts.labels.filter((l) => l.main === 0)).toHaveLength(2)
    })

    it('orders declared labels by how much they catch', () => {
        const facts = [
            fact({ conversation_id: 'c1', label: 'book' }),
            fact({ conversation_id: 'c2', label: 'book' }),
            fact({ conversation_id: 'c3', label: 'search' }),
        ]
        const counts = tally(facts, 'intent', ['search', 'book', 'cancel'])

        expect(counts.labels.map((l) => l.label)).toEqual(['book', 'search', 'cancel'])
        expect(counts.labels[0].share).toBeCloseTo(2 / 3)
    })

    it('separates the label a conversation leads with from one it merely touched', () => {
        const facts = [
            fact({ conversation_id: 'c1', label: 'book' }),
            fact({ conversation_id: 'c1', label: 'search', role: 'seen_only' }),
        ]
        const counts = tally(facts, 'intent', ['search', 'book'])

        // The sticky `seen` set is a different question from "what is this conversation about", and
        // collapsing them would make every conversation look like it was about everything.
        expect(counts.conversations).toBe(1)
        expect(counts.labels.find((l) => l.label === 'search')).toMatchObject({ main: 0, seenOnly: 1 })
        expect(counts.labels.find((l) => l.label === 'book')).toMatchObject({ main: 1, seenOnly: 0 })
    })

    /// Rows written before the label set changed still mean what they meant; dropping them would
    /// quietly under-count the past.
    it('keeps a label the dimension no longer declares, marked retired', () => {
        const counts = tally([fact({ label: 'refund' })], 'intent', ['search', 'book'])

        const retired = counts.labels.find((l) => l.label === 'refund')
        expect(retired).toMatchObject({ retired: true, main: 1 })
        // Retired labels sort after the declared ones, however busy they were.
        expect(counts.labels.at(-1)?.label).toBe('refund')
    })

    it('splits the conversations by the taxonomy version that judged them', () => {
        const facts = [
            fact({ conversation_id: 'c1', version: '1' }),
            fact({ conversation_id: 'c2', version: '2' }),
            fact({ conversation_id: 'c3', version: '2' }),
        ]
        const counts = tally(facts, 'intent', ['search'])

        expect(counts.versions).toEqual([
            { version: '2', conversations: 2 },
            { version: '1', conversations: 1 },
        ])
    })

    it('ignores facts belonging to another dimension', () => {
        const facts = [fact(), fact({ dimension: 'trip_purpose', label: 'leisure' })]
        const counts = tally(facts, 'intent', ['search'])

        expect(counts.conversations).toBe(1)
        expect(counts.labels).toHaveLength(1)
    })

    it('is empty rather than broken for a dimension nothing has classified', () => {
        const counts = tally([], 'intent', ['search', 'book'])

        expect(counts.conversations).toBe(0)
        expect(counts.labels.every((l) => l.main === 0 && l.share === 0)).toBe(true)
        expect(counts.lastAt).toBe('')
    })

    it('reports the most recent classification', () => {
        const facts = [
            fact({ at: '2026-09-08T10:00:00Z' }),
            fact({ conversation_id: 'c2', at: '2026-09-08T12:00:00Z' }),
        ]
        expect(tally(facts, 'intent', ['search']).lastAt).toBe('2026-09-08T12:00:00Z')
    })
})

describe('current, additional and seen-only labels', () => {
    const fact = (over: Partial<AnnotationFact> = {}): AnnotationFact => ({
        conversation_id: 'c1',
        tenant_id: 't1',
        dimension: 'topic',
        label: 'billing',
        role: 'main',
        version: '1',
        at: '2026-09-08T10:00:00Z',
        time_exact: 1,
        ...over,
    })

    /// A multi-label conversation: billing leads, account rides along, refund was touched earlier.
    const conversation = [
        fact({ label: 'billing', role: 'main' }),
        fact({ label: 'account', role: 'additional' }),
        fact({ label: 'refund', role: 'seen_only', time_exact: 0, at: '2026-09-08T10:00:00Z' }),
        fact({ conversation_id: 'c2', label: 'account', role: 'main', at: '2026-09-08T09:00:00Z' }),
    ]

    it('counts an additional label as current, never as merely seen', () => {
        const counts = tally(conversation, 'topic', ['billing', 'account', 'refund'])
        const account = counts.labels.find((l) => l.label === 'account')!

        expect(account).toMatchObject({ main: 1, additional: 1, current: 2, seenOnly: 0 })
        // Share is of the primary label only, so the bars still add up to the classified conversations.
        expect(account.share).toBeCloseTo(1 / 2)
        expect(counts.labels.find((l) => l.label === 'refund')).toMatchObject({ current: 0, seenOnly: 1 })
    })

    it('never lets a seen-only stand-in time move the last classification', () => {
        const facts = [
            fact({ at: '2026-09-08T10:00:00Z' }),
            fact({ label: 'refund', role: 'seen_only', time_exact: 0, at: '2026-09-09T00:00:00Z' }),
        ]
        expect(tally(facts, 'topic', ['billing', 'refund']).lastAt).toBe('2026-09-08T10:00:00Z')
    })

    it('reads an older payload without time_exact as exact for current roles only', () => {
        const facts = [
            fact({ time_exact: undefined, at: '2026-09-08T10:00:00Z' }),
            fact({ label: 'refund', role: 'seen_only', time_exact: undefined, at: '2026-09-10T00:00:00Z' }),
        ]
        expect(tally(facts, 'topic', ['billing', 'refund']).lastAt).toBe('2026-09-08T10:00:00Z')
    })

    it('offers recent conversations only for labels they carry now, newest first', () => {
        const counts = tally(conversation, 'topic', ['billing', 'account', 'refund'])

        expect(counts.labels.find((l) => l.label === 'account')!.examples).toEqual([
            { tenantId: 't1', conversationId: 'c1', at: '2026-09-08T10:00:00Z' },
            { tenantId: 't1', conversationId: 'c2', at: '2026-09-08T09:00:00Z' },
        ])
        expect(counts.labels.find((l) => l.label === 'refund')!.examples).toEqual([])
    })
})

describe('the Analytics drill-in', () => {
    it('is the contract\'s current-label link over the native annotations facts', () => {
        const example = LINKS_FIXTURE.examples.find((e) => e.link.dataset === 'annotations')!

        expect(dimensionAnalyticsHref('topic', 'billing')).toBe(example.href)
    })

    it('filters a whole dimension to its current labels and parses back', () => {
        const href = dimensionAnalyticsHref('outcome')

        expect(parseAnalyticsLink(href.slice(href.indexOf('?')))).toEqual({
            dataset: 'annotations',
            filters: [['dimension', 'eq', 'outcome'], ['role', 'in', ['main', 'additional']]],
        })
    })
})

describe('reading the status answer', () => {
    it('reads the published example: effective sources, switched-off names and readiness', () => {
        const status = asStatus(statusExample)!

        expect(status.disabled).toEqual(['topic'])
        expect(effectiveOf(status, 'language')).toMatchObject({ source: 'declared', version: '3' })
        expect(effectiveOf(status, 'mood')).toMatchObject({ source: 'configured', version: '2' })
        expect(status.insights).toMatchObject({ contract: 'ragbits.insights.v1', state: 'ready' })
        expect(status.insights!.checks.filter((c) => !c.ok).map((c) => c.id)).toEqual(['dimension.sentiment'])
    })

    it('reads an instance older than the readiness block as no readiness, not a failure', () => {
        const status = asStatus({ revision: 1, dimensions: [] })!

        expect(status.effective).toEqual([])
        expect(status.disabled).toEqual([])
        expect(status.insights).toBeNull()
    })
})

describe('the example dimensions', () => {
    it('are each a valid draft that starts switched off', () => {
        for (const example of DIMENSION_EXAMPLES) {
            expect(validateDimensionDraft(example.draft, [], [])).toEqual({})
            expect(example.draft.enabled).toBe(false)
        }
        expect(DIMENSION_EXAMPLES.map((e) => e.id)).toEqual(['topic', 'language', 'outcome'])
    })
})

describe('reading the analytics payload', () => {
    it('refuses a body that is not one, so a stale endpoint costs the numbers and not the page', () => {
        expect(asFacts(null)).toBeNull()
        expect(asFacts({ detail: 'no such route' })).toBeNull()
        expect(asFacts('nope')).toBeNull()
    })

    it('drops fact rows missing what a tally needs', () => {
        const payload = asFacts({
            annotations: [
                { conversation_id: 'c1', dimension: 'intent', label: 'search', role: 'main', version: '1', at: 'now' },
                { dimension: 'intent' },
            ],
        })

        expect(payload?.annotations).toHaveLength(1)
    })
})
