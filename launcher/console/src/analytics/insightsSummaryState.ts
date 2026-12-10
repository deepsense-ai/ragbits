/**
 * The Insights summary: one section per quality signal — online and batch evaluations, annotations,
 * conversation ratings, simulations — built from what one load brought, before any panel is drawn.
 *
 * Pure, so its rules are tests rather than hopes:
 *
 * - **Missing is not failed.** A dataset the project does not offer (its extension is off or not
 *   installed) is `absent`; a provider that answered with an error is `failed`, with its words; a
 *   dataset that answered with nothing yet is `empty`. None of them is ever a zero.
 * - **Denominators come from the provider.** Counts are the provider's population metrics
 *   (`contract/insights/v1.md` §2), computed over what it scanned. A rate this page derives from
 *   rows (a pass rate, a rating distribution) says its denominator, and says when the rows are a
 *   truncated sample or a stopped scan rather than the population.
 * - **Grains stay apart.** Nothing here multiplies a conversation's spend by its scores or labels;
 *   a mean score is per metric *and* version, never pooled across scales; a label distribution
 *   counts conversations per label, so a conversation with two labels counts under both.
 * - **Latest snapshot, not history.** Online scores are the latest per conversation, definition and
 *   check; the section says so instead of implying coverage over time or per turn.
 * - **Simulations are not production**: their section is marked as simulated traffic.
 */
import { analyticsHref, type AnalyticsLink, type ModuleReadiness } from '../insights/contract'
import { describeScopeNote } from './scope'
import type { ShippedPreset, SourceOutcome } from './sources'

export type SectionState = 'loaded' | 'empty' | 'failed' | 'absent'
export type SectionId = 'evaluations' | 'batch' | 'annotations' | 'ratings' | 'simulations'

export interface Tile {
    label: string
    /** Already formatted. `unknown` and `—` are words, never a zero. */
    value: string
    detail?: string
    tone?: 'warn' | 'muted'
}

export interface Breakdown {
    title: string
    rows: { label: string; value: string; detail?: string }[]
    /** Said when the rows are not the whole population. */
    caveat?: string
}

export interface DrillLink {
    label: string
    link: AnalyticsLink
    href: string
}

export interface QualitySection {
    id: SectionId
    title: string
    /** The table the section reads — a quality dataset id, or a native table. */
    dataset: string
    population: 'production' | 'simulation'
    state: SectionState
    /** Why there is nothing to show, for every state but `loaded`. */
    message?: string
    tiles: Tile[]
    breakdown?: Breakdown
    /** What the reader must not miss: a truncated or stopped read, a scope that did not reach. */
    notes: string[]
    links: DrillLink[]
}

export interface InsightsSummary {
    readiness: ModuleReadiness | null | undefined
    preset?: ShippedPreset
    sections: QualitySection[]
}

// --- formatting ----------------------------------------------------------------------------------

/** A count: `unknown` for a provider's `null`, `—` when nothing reported it. */
export function count(value: number | null | undefined): string {
    if (value === undefined) return '—'
    if (value === null) return 'unknown'
    return Number.isInteger(value) ? value.toLocaleString('en-US') : value.toFixed(2)
}

function percent(numerator: number, denominator: number): string {
    return `${Math.round((numerator / denominator) * 1000) / 10}%`
}

function metric(outcome: SourceOutcome, id: string): number | null | undefined {
    return outcome.metrics && id in outcome.metrics ? outcome.metrics[id] : undefined
}

/** Whether the rows are the whole (scoped) population — what a row-derived figure needs. */
function rowsAreWhole(outcome: SourceOutcome): boolean {
    return !!outcome.stats && !outcome.stats.truncated && outcome.stats.complete
}

function partialNotes(outcome: SourceOutcome): string[] {
    const notes: string[] = []
    const stats = outcome.stats
    if (stats?.truncated) {
        const total = stats.total_rows === null ? '' : ` of ${stats.total_rows.toLocaleString('en-US')}`
        notes.push(`Truncated: ${stats.returned_rows.toLocaleString('en-US')}${total} rows returned — figures derived from rows cover only those.`)
    }
    if (stats && !stats.complete) notes.push(`Incomplete: the scan stopped (${stats.stop_reason ?? 'early'}) — totals cover only what was read.`)
    const scope = describeScopeNote('Page filters', outcome.scope)
    if (scope) notes.push(`${scope}.`)
    return notes
}

function link(label: string, dataset: string, filters: AnalyticsLink['filters'] = []): DrillLink {
    const target = { dataset, filters }
    return { label, link: target, href: analyticsHref(target) }
}

const SAMPLE_CAVEAT = 'Over the returned rows only — the read was truncated or stopped.'

// --- sections ------------------------------------------------------------------------------------

interface Spec {
    id: SectionId
    title: string
    dataset: string
    population: 'production' | 'simulation'
    absent: string
    build: (outcome: SourceOutcome, all: ReadonlyMap<string, SourceOutcome>) => Pick<QualitySection, 'tiles' | 'breakdown' | 'links'> & { empty: boolean; notes?: string[]; message?: string }
}

/** Mean value per (metric, version) over scored rows — never pooled across scales or versions. */
function scoreBreakdown(rows: Record<string, unknown>[], whole: boolean, title: string): Breakdown | undefined {
    const groups = new Map<string, { label: string; scale: string; sum: number; scored: number; errors: number }>()
    for (const row of rows) {
        const key = `${String(row.metric)}\u0000${String(row.metric_version)}`
        let group = groups.get(key)
        if (!group) {
            const scale = typeof row.scale_min === 'number' && typeof row.scale_max === 'number' ? `${row.scale_min}–${row.scale_max}` : 'scale unknown'
            group = { label: `${String(row.metric)} (${String(row.metric_version)})`, scale, sum: 0, scored: 0, errors: 0 }
            groups.set(key, group)
        }
        if (row.status === 'error') group.errors += 1
        else if (row.status === 'scored' && typeof row.value === 'number') {
            group.sum += row.value
            group.scored += 1
        }
    }
    if (groups.size === 0) return undefined
    return {
        title,
        rows: [...groups.values()].map((group) => ({
            label: group.label,
            value: group.scored ? (group.sum / group.scored).toFixed(2) : 'no score',
            detail: `${group.scale} · mean of ${group.scored} scored${group.errors ? ` · ${group.errors} errored, not counted` : ''}`,
        })),
        caveat: whole ? undefined : SAMPLE_CAVEAT,
    }
}

/** Passed over judged checks: an errored check or one without bounds is in neither. */
function passRate(rows: Record<string, unknown>[], whole: boolean): Tile {
    const judged = rows.filter((row) => row.status === 'scored' && typeof row.passed === 'boolean')
    if (judged.length === 0) return { label: 'Pass rate', value: '—', detail: 'no check with pass bounds was scored', tone: 'muted' }
    const passed = judged.filter((row) => row.passed === true).length
    return {
        label: 'Pass rate',
        value: percent(passed, judged.length),
        detail: `${passed} of ${judged.length} judged checks${whole ? '' : ' in the returned rows'}`,
        tone: whole ? undefined : 'warn',
    }
}

const SPECS: Spec[] = [
    {
        id: 'evaluations',
        title: 'Online evaluations',
        dataset: 'evaluations.scores',
        population: 'production',
        absent: 'Not offered by this project — the evaluations extension is off or not installed.',
        build(outcome, all) {
            const rows = outcome.rows ?? []
            const whole = rowsAreWhole(outcome)
            const errors = metric(outcome, 'errors')
            const scoredConversations = metric(outcome, 'conversations')
            const production = all.get('conversations')
            // Scores are windowed by `scored_at`, conversations by `created_at`: with a time window on
            // either side the two populations differ, and a ratio of them would mean nothing.
            const sameWindow = (outcome.scope?.time ?? 'unused') === 'unused' && (production?.scope?.time ?? 'unused') === 'unused'
            const total = production?.metrics?.conversations
            const coverage: Tile = { label: 'Scored conversations', value: count(scoredConversations) }
            if (typeof scoredConversations === 'number' && typeof total === 'number' && total > 0 && sameWindow) {
                coverage.detail = `${percent(scoredConversations, total)} of ${total.toLocaleString('en-US')} conversations have a latest score`
            } else {
                coverage.detail = 'conversations with a latest score'
            }
            const dropped = metric(outcome, 'queue_dropped')
            return {
                empty: rows.length === 0 && !metric(outcome, 'scored') && !errors,
                tiles: [
                    { label: 'Scored checks', value: count(metric(outcome, 'scored')) },
                    { label: 'Errored checks', value: count(errors), detail: 'no value, never a zero', tone: errors ? 'warn' : undefined },
                    passRate(rows, whole),
                    coverage,
                    { label: 'Stale scores', value: count(metric(outcome, 'stale')), detail: 'conversation changed after scoring' },
                    {
                        label: 'Dropped offers',
                        value: count(dropped),
                        detail: dropped === null ? 'not known — the scorer is not running in this process' : 'not queued since this process started',
                        tone: dropped ? 'warn' : undefined,
                    },
                ],
                breakdown: scoreBreakdown(rows, whole, 'Mean score per metric — the latest snapshot of each conversation, not a history'),
                links: [link('All scores', 'evaluations.scores'), link('Errored checks', 'evaluations.scores', [['status', 'eq', 'error']])],
            }
        },
    },
    {
        id: 'batch',
        title: 'Batch evaluations',
        dataset: 'evaluations.batch_scores',
        population: 'production',
        absent: 'Not offered by this project — the evaluations extension is off or not installed.',
        build(outcome) {
            const rows = outcome.rows ?? []
            const whole = rowsAreWhole(outcome)
            const errors = metric(outcome, 'errors')
            const skipped = metric(outcome, 'skipped')
            return {
                empty: rows.length === 0 && !metric(outcome, 'runs'),
                tiles: [
                    { label: 'Runs', value: count(metric(outcome, 'runs')) },
                    { label: 'Selected conversations', value: count(metric(outcome, 'selected')) },
                    { label: 'Skipped', value: count(skipped), detail: 'changed or erased before scoring — not scored', tone: skipped ? 'warn' : undefined },
                    { label: 'Scored checks', value: count(metric(outcome, 'scored')) },
                    { label: 'Errored checks', value: count(errors), detail: 'no value, never a zero', tone: errors ? 'warn' : undefined },
                    passRate(rows, whole),
                ],
                breakdown: scoreBreakdown(rows, whole, 'Mean score per metric, across the runs in view'),
                links: [link('All batch scores', 'evaluations.batch_scores'), link('Errored checks', 'evaluations.batch_scores', [['status', 'eq', 'error']])],
            }
        },
    },
    {
        id: 'annotations',
        title: 'Annotations',
        dataset: 'annotations',
        population: 'production',
        absent: 'Conversation analytics are not served by this project, so annotation facts are not read.',
        build(outcome) {
            const rows = outcome.rows ?? []
            const whole = rowsAreWhole(outcome)
            const conversations = metric(outcome, 'conversations')
            const annotated = metric(outcome, 'annotated')
            // Distinct conversations per (dimension, label) among the labels carried now. Two
            // labels on one conversation count under both; a label held twice counts once.
            const carried = new Map<string, Set<string>>()
            for (const row of rows) {
                if (row.is_current !== 1 && row.is_current !== true) continue
                const key = `${String(row.dimension)} · ${String(row.label)}`
                const set = carried.get(key) ?? new Set<string>()
                set.add(`${String(row.tenant_id)}\u0000${String(row.conversation_id)}`)
                carried.set(key, set)
            }
            const top = [...carried.entries()].sort((a, b) => b[1].size - a[1].size || a[0].localeCompare(b[0])).slice(0, 8)
            return {
                empty: rows.length === 0 && !annotated,
                tiles: [
                    {
                        label: 'Annotated conversations',
                        value: count(annotated),
                        detail: typeof annotated === 'number' && conversations ? `${percent(annotated, conversations)} of ${count(conversations)} conversations` : undefined,
                    },
                    { label: 'Not annotated', value: count(metric(outcome, 'unannotated')), detail: 'conversations without any label' },
                    { label: 'Labels carried now', value: count(carried.size), detail: 'distinct dimension · label pairs' },
                ],
                breakdown: top.length
                    ? {
                          title: 'Top labels — conversations carrying each now (a conversation may carry several)',
                          rows: top.map(([label, set]) => ({ label, value: count(set.size) })),
                          caveat: whole ? undefined : SAMPLE_CAVEAT,
                      }
                    : undefined,
                links: [link('All annotation facts', 'annotations'), link('Labels carried now', 'annotations', [['role', 'in', ['main', 'additional']]])],
            }
        },
    },
    {
        id: 'ratings',
        title: 'Conversation ratings',
        dataset: 'feedback.conversation_ratings',
        population: 'production',
        absent: 'Not offered by this project — the feedback extension is off or not installed.',
        build(outcome) {
            const rows = outcome.rows ?? []
            const whole = rowsAreWhole(outcome)
            if (metric(outcome, 'enabled') === 0 && rows.length === 0) {
                return { empty: true, message: 'Conversation ratings are not offered by this application (feedback(conversation_rating=True) turns them on).', tiles: [], links: [] }
            }
            const rated = metric(outcome, 'rated')
            const mean = metric(outcome, 'mean_rating')
            const unrated = metric(outcome, 'unrated')
            const distribution = [0, 1, 2, 3, 4, 5].map((stars) => ({ stars, n: rows.filter((row) => row.rating === stars).length }))
            const retained = rows.filter((row) => row.retained === true).length
            return {
                empty: rows.length === 0 && !rated,
                tiles: [
                    { label: 'Rated conversations', value: count(rated), detail: 'a 0 is a rating' },
                    { label: 'Mean rating', value: mean === null ? 'no ratings' : mean === undefined ? '—' : `${mean.toFixed(2)} / 5`, detail: 'over rated conversations only' },
                    { label: 'Zero ratings', value: count(metric(outcome, 'zero_ratings')) },
                    { label: 'Unrated conversations', value: unrated === null ? 'not counted' : count(unrated), detail: 'live conversations without a rating — never a 0', tone: 'muted' },
                ],
                breakdown: rows.length
                    ? {
                          title: `Rating distribution — of ${rows.length} rated conversations${retained ? ` (${retained} kept after erasure)` : ''}`,
                          rows: distribution.map(({ stars, n }) => ({ label: `${stars} ★`, value: count(n), detail: percent(n, rows.length) })),
                          caveat: whole ? undefined : SAMPLE_CAVEAT,
                      }
                    : undefined,
                links: [link('All ratings', 'feedback.conversation_ratings'), link('Low ratings (0–2)', 'feedback.conversation_ratings', [['rating', 'lt', 3]])],
            }
        },
    },
    {
        id: 'simulations',
        title: 'Simulations',
        dataset: 'simulations.runs',
        population: 'simulation',
        absent: 'Not offered by this project — the simulations extension is off or not installed.',
        build(outcome) {
            const rows = outcome.rows ?? []
            const whole = rowsAreWhole(outcome)
            const errors = metric(outcome, 'errors')
            const targets = new Map<string, Map<string, number>>()
            for (const row of rows) {
                const target = String(row.target_id)
                const outcomes = targets.get(target) ?? new Map<string, number>()
                outcomes.set(String(row.outcome), (outcomes.get(String(row.outcome)) ?? 0) + 1)
                targets.set(target, outcomes)
            }
            return {
                empty: rows.length === 0 && !metric(outcome, 'runs'),
                tiles: [
                    { label: 'Runs', value: count(metric(outcome, 'runs')) },
                    { label: 'Passed', value: count(metric(outcome, 'passed')) },
                    { label: 'Out of turns', value: count(metric(outcome, 'turn_limit')), detail: 'turn budget ran out before every task passed' },
                    { label: 'Cancelled', value: count(metric(outcome, 'cancelled')) },
                    { label: 'Errored', value: count(errors), tone: errors ? 'warn' : undefined },
                    { label: 'In progress', value: count(metric(outcome, 'in_progress')), tone: 'muted' },
                ],
                breakdown: targets.size
                    ? {
                          title: 'Outcomes per target',
                          rows: [...targets.entries()].map(([target, outcomes]) => {
                              const runs = [...outcomes.values()].reduce((a, b) => a + b, 0)
                              return {
                                  label: target,
                                  value: `${runs} run${runs === 1 ? '' : 's'}`,
                                  detail: [...outcomes.entries()].map(([name, n]) => `${n} ${name.replace('_', ' ')}`).join(' · '),
                              }
                          }),
                          caveat: whole ? undefined : SAMPLE_CAVEAT,
                      }
                    : undefined,
                links: [link('All runs', 'simulations.runs'), link('Errored runs', 'simulations.runs', [['outcome', 'eq', 'error']])],
            }
        },
    },
]

/** The summary of one load. `outcomes` is every table's read; a table not among them was not offered. */
export function insightsSummary(load: {
    outcomes: readonly SourceOutcome[]
    readiness?: ModuleReadiness | null
    preset?: ShippedPreset
}): InsightsSummary {
    const byKey = new Map(load.outcomes.map((outcome) => [outcome.key, outcome]))
    const sections = SPECS.map((spec): QualitySection => {
        const base = { id: spec.id, title: spec.title, dataset: spec.dataset, population: spec.population }
        const outcome = byKey.get(spec.dataset)
        if (!outcome) return { ...base, state: 'absent', message: spec.absent, tiles: [], notes: [], links: [] }
        if (outcome.state === 'failed') {
            return {
                ...base,
                state: 'failed',
                message: `The provider failed — ${outcome.error ?? 'no reason given'}. This is a failure, not missing data; reload to retry.`,
                tiles: [],
                notes: [],
                links: [],
            }
        }
        const built = spec.build(outcome, byKey)
        const notes = [...partialNotes(outcome), ...(built.notes ?? [])]
        if (built.empty) {
            return {
                ...base,
                state: 'empty',
                message: built.message ?? 'Answered with no rows yet — nothing has been recorded in view.',
                tiles: built.tiles.length && !built.message ? built.tiles : [],
                notes,
                links: built.links,
            }
        }
        return { ...base, state: 'loaded', tiles: built.tiles, breakdown: built.breakdown, notes, links: built.links }
    })
    return { readiness: load.readiness, preset: load.preset, sections }
}
