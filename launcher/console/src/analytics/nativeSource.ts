/**
 * The native conversation read model as an analytics source: the fact tables the project's host
 * computes over its own record, with the panels the page has always shipped for them.
 *
 * Its table names — `conversations`, `turns`, `annotations`, `subagents`, `spend` — are the ones every
 * saved layout already holds, and its panel ids are unchanged, so existing layouts restore exactly.
 * `spend` and `subagent_runs` are newer than the rest: a host that predates one serves no such table,
 * and its panels stay dormant rather than failing the load.
 */
import { analyticsPath } from '../launcherAnalytics'
import { assertCurrentAnalyticsPayload } from './dashboardState'
import { browserNote, describeScopeNote, isScoped, scopeRows, UNSCOPED, type PageScope, type ScopeColumns } from './scope'
import type { AnalyticsSource, ColumnType, LoadedTable, PanelSpec, SourceLoad, SourceOutcome } from './sources'

export type NativeTable = 'conversations' | 'turns' | 'annotations' | 'subagents' | 'subagent_runs' | 'spend'

export const NATIVE_TABLE_TITLES: Record<NativeTable, string> = {
    conversations: 'Conversations',
    turns: 'Conversation turns',
    annotations: 'Annotations',
    subagents: 'Subagent activity',
    subagent_runs: 'Sub-agent runs',
    spend: 'Spend by purpose',
}

export interface FactsPayload {
    /** `"host"` when the project's host answered, which is what says a transcript can be opened
     *  from a row. */
    scope: { all_tenants: true; agents: string[]; limit: number; source?: string }
    stats: {
        total_conversations: number | null
        scanned_conversations: number
        returned_conversations: number
        returned_rows: number
        annotated_conversations: number
        annotation_facts: number
        returned_annotation_facts: number
        inexact_time_facts: number
        truncated: boolean
        summary_complete: boolean
        stop_reason: string | null
    }
    dimensions: string[]
    label_columns: string[]
    totals: {
        conversations: number
        turns: number
        messages: number
        total_tokens: number
        cost_usd: number | null
    }
    conversations: Record<string, unknown>[]
    turns: Record<string, unknown>[]
    annotations: Record<string, unknown>[]
    subagents: Record<string, unknown>[]
    /** One row per declared sub-agent run, with its outcome and duration (ADR 0251). Absent from a
     *  host that predates the table. */
    subagent_runs?: Record<string, unknown>[]
    /** Absent from a host that predates the table. */
    spend?: Record<string, unknown>[]
}


export const NATIVE_SCHEMAS: Record<NativeTable, Record<string, ColumnType>> = {
    conversations: {
        tenant_id: 'string',
        conversation_id: 'string',
        agent: 'string',
        user_id: 'string',
        status: 'string',
        provider: 'string',
        model: 'string',
        created_at: 'datetime',
        last_activity_at: 'datetime',
        duration_seconds: 'integer',
        turns: 'integer',
        failed_turns: 'integer',
        unharvested_turns: 'integer',
        user_messages: 'integer',
        assistant_messages: 'integer',
        messages: 'integer',
        tool_calls: 'integer',
        input_tokens: 'integer',
        output_tokens: 'integer',
        cached_tokens: 'integer',
        total_tokens: 'integer',
        llm_calls: 'integer',
        billed_input_tokens: 'integer',
        billed_output_tokens: 'integer',
        billed_cached_tokens: 'integer',
        billed_cache_write_tokens: 'integer',
        priced_calls: 'integer',
        unpriced_calls: 'integer',
        cost_usd: 'float',
        latency_ms_total: 'integer',
        latency_samples: 'integer',
        max_latency_ms: 'integer',
        providers: 'integer',
        models: 'integer',
        dimensions: 'integer',
        labels: 'integer',
        dropped_labels: 'integer',
        annotated: 'integer',
    },
    turns: {
        tenant_id: 'string',
        conversation_id: 'string',
        turn_index: 'integer',
        agent: 'string',
        provider: 'string',
        model: 'string',
        status: 'string',
        created_at: 'datetime',
        duration_ms: 'integer',
        source_rows: 'integer',
        failed: 'integer',
        unharvested: 'integer',
        user_messages: 'integer',
        assistant_messages: 'integer',
        messages: 'integer',
        tool_calls: 'integer',
        input_tokens: 'integer',
        output_tokens: 'integer',
        cached_tokens: 'integer',
        total_tokens: 'integer',
        billed_calls: 'integer',
        billed_input_tokens: 'integer',
        billed_output_tokens: 'integer',
        billed_cached_tokens: 'integer',
        billed_cache_write_tokens: 'integer',
        priced_calls: 'integer',
        unpriced_calls: 'integer',
        cost_usd: 'float',
        latency_ms_total: 'integer',
        latency_samples: 'integer',
    },
    annotations: {
        tenant_id: 'string',
        conversation_id: 'string',
        dimension: 'string',
        label: 'string',
        role: 'string',
        version: 'string',
        turn_index: 'integer',
        at: 'datetime',
        time_exact: 'integer',
        agent: 'string',
        user_id: 'string',
        conv_created_at: 'datetime',
        conv_turns: 'integer',
        dim_label_count: 'integer',
        dim_seen_count: 'integer',
        is_current: 'integer',
    },
    subagents: {
        tenant_id: 'string',
        conversation_id: 'string',
        turn_index: 'integer',
        agent: 'string',
        subagent: 'string',
        at: 'datetime',
    },
    subagent_runs: {
        tenant_id: 'string',
        conversation_id: 'string',
        turn_index: 'integer',
        agent: 'string',
        run_id: 'string',
        subagent: 'string',
        depth: 'integer',
        outcome: 'string',
        failed: 'integer',
        cancelled: 'integer',
        duration_ms: 'integer',
        started_at: 'datetime',
        at: 'datetime',
    },
    spend: {
        tenant_id: 'string',
        conversation_id: 'string',
        turn_index: 'integer',
        agent: 'string',
        purpose: 'string',
        calls: 'integer',
        input_tokens: 'integer',
        output_tokens: 'integer',
        cached_tokens: 'integer',
        priced_calls: 'integer',
        unpriced_calls: 'integer',
        cost_usd: 'float',
        at: 'datetime',
    },
}

/**
 * The panels.
 *
 * Built from the payload rather than written out, because the annotation dimensions are whatever the
 * agent's developer declared — `ann_topic` here, something else in another project. A hardcoded column
 * name would produce an empty chart on any project but ours.
 *
 * `settings: true` on the first panel is deliberate: the point of a pivot UI is the config sidebar, and
 * a panel that opens with it collapsed looks like a static table. The rest open clean, one click from
 * the same thing.
 */
export function nativePanels(payload: FactsPayload): PanelSpec[] {
    const [first, second] = payload.label_columns
    const dimension = first ?? 'agent'
    const cross = second ?? 'agent'
    const label = (column: string) => column.replace(/^ann_/, '')

    return [
        {
            id: 'conversation-pivot',
            title: 'conversations — drag a column into Group By, or filter under Where',
            table: 'conversations',
            w: 12,
            config: {
                group_by: [dimension],
                columns: [
                    'conversation_id',
                    'cost_usd',
                    'total_tokens',
                    'turns',
                    'tool_calls',
                    'latency_ms_total',
                    'latency_samples',
                ],
                // This table already has exactly one row per (tenant, conversation). Counting rows
                // preserves that composite identity; a distinct id would merge equal ids from two
                // tenants.
                aggregates: { conversation_id: 'count' },
                plugin: 'Datagrid',
                settings: true,
            },
        },
        {
            id: 'spend-by-label',
            title: `spend by ${label(dimension)}`,
            table: 'conversations',
            config: { group_by: [dimension], columns: ['cost_usd'], plugin: 'Y Bar' },
        },
        {
            id: 'spend-per-day',
            title: 'spend per day',
            table: 'conversations',
            config: {
                // A raw timestamp groups to one row per conversation; the bucket is what makes this a
                // time series.
                expressions: { day: `bucket("created_at", 'D')` },
                group_by: ['day'],
                columns: ['cost_usd'],
                plugin: 'Y Line',
            },
        },
        {
            id: 'tokens-label-cross',
            // A crosstab, as a grid. `Heatmap` is the obvious plugin for this and is deliberately not
            // used: its `restore()` never resolves, which used to hang every panel after it. Switching
            // plugin from the config sidebar works, so the chart is one click away for anyone who
            // wants to find out whether that reproduces for them.
            title: `tokens: ${label(dimension)} × ${label(cross)}`,
            table: 'conversations',
            config: {
                group_by: [dimension],
                split_by: [cross],
                columns: ['total_tokens'],
                plugin: 'Datagrid',
            },
        },
        {
            id: 'turn-duration-by-agent',
            title: 'turn duration by agent',
            table: 'turns',
            config: {
                group_by: ['agent'],
                columns: ['duration_ms'],
                aggregates: { duration_ms: 'avg' },
                plugin: 'Y Bar',
            },
        },
        {
            id: 'tokens-by-agent',
            title: 'reported and billed tokens by agent',
            table: 'turns',
            config: {
                group_by: ['agent'],
                columns: ['input_tokens', 'output_tokens', 'billed_input_tokens', 'billed_output_tokens'],
                plugin: 'Datagrid',
            },
        },
        {
            id: 'annotation-label-distribution',
            // Rows are (conversation, dimension, label, role); `is_current` keeps the labels a
            // conversation carries now, one row each, so the row count is conversations carrying
            // that label. A conversation with two labels counts under both: this is a distribution
            // of labels, not a partition of conversations — no spend is ever summed here.
            title: 'annotation labels — conversations carrying each label now',
            table: 'annotations',
            config: {
                group_by: ['dimension', 'label'],
                columns: ['conversation_id'],
                aggregates: { conversation_id: 'count' },
                filter: [['is_current', '==', 1]],
                plugin: 'X Bar',
            },
        },
        {
            id: 'labels-current-vs-ever',
            title: 'labels — carried now vs ever',
            table: 'annotations',
            config: {
                group_by: ['dimension', 'label'],
                split_by: ['role'],
                columns: ['conversation_id'],
                // Within one dimension/label/role bucket there is at most one annotation row per
                // conversation, so row count is the cross-tenant conversation count.
                aggregates: { conversation_id: 'count' },
                plugin: 'Datagrid',
            },
        },
        {
            id: 'subagent-activity',
            title: 'sub-agent activity',
            table: 'subagents',
            config: {
                group_by: ['agent', 'subagent'],
                columns: ['turn_index'],
                // Sub-agent facts are already unique per (tenant, conversation, turn, sub-agent).
                aggregates: { turn_index: 'count' },
                plugin: 'Datagrid',
            },
        },
        {
            id: 'subagent-run-health',
            title: 'sub-agent runs — failure rate and latency',
            table: 'subagent_runs',
            config: {
                group_by: ['agent', 'subagent'],
                columns: ['run_id', 'failed', 'cancelled', 'duration_ms'],
                // One row per run: the row count is runs, and the mean of a 0/1 column is its rate.
                // An unfinished or undated run has no duration and stays out of the mean.
                aggregates: { run_id: 'count', failed: 'avg', cancelled: 'avg', duration_ms: 'avg' },
                plugin: 'Datagrid',
            },
        },
        {
            id: 'subagent-run-outcomes',
            title: 'sub-agent runs by outcome',
            table: 'subagent_runs',
            config: {
                group_by: ['subagent'],
                split_by: ['outcome'],
                columns: ['run_id'],
                aggregates: { run_id: 'count' },
                plugin: 'Y Bar',
            },
        },
        {
            id: 'spend-by-purpose',
            title: 'spend by purpose',
            table: 'spend',
            // `answer` is the agent's own run; compaction, titles and other purposes are what the
            // turn cost besides it.
            config: { group_by: ['purpose'], columns: ['cost_usd'], plugin: 'Y Bar' },
        },
        {
            id: 'busiest-conversations',
            title: 'busiest conversations',
            table: 'conversations',
            config: {
                columns: ['tenant_id', 'conversation_id', 'agent', 'turns', 'total_tokens', 'cost_usd', 'created_at'],
                sort: [['total_tokens', 'desc']],
                plugin: 'Datagrid',
            },
        },
    ]
}

/** The status clause for one native load. A capped scan that stays quiet reads as the whole population. */
export function describeFacts(payload: FactsPayload): { text: string; warn: boolean } {
    const { stats, totals } = payload
    const summary =
        `${stats.returned_conversations} conversations · ${stats.returned_rows} rows · ` +
        `${totals.turns} turns · ${totals.messages} messages · ` +
        `${totals.total_tokens.toLocaleString()} tokens · ` +
        `${stats.annotated_conversations} annotated · ` +
        `${stats.annotation_facts} labels` +
        (stats.inexact_time_facts > 0 ? ` · ${stats.inexact_time_facts} undated` : '')
    return {
        text: stats.truncated ? `${summary} — TRUNCATED: ${stats.stop_reason ?? `row limit ${payload.scope.limit}`}` : summary,
        warn: stats.truncated,
    }
}

/** The column each native table is scoped by: every table carries `agent`; the time is its own. */
export const NATIVE_SCOPE: Record<NativeTable, ScopeColumns> = {
    conversations: { agentColumn: 'agent', timeColumn: 'created_at' },
    turns: { agentColumn: 'agent', timeColumn: 'created_at' },
    // A label's own time is inexact for `seen_only` rows; the conversation's start never is.
    annotations: { agentColumn: 'agent', timeColumn: 'conv_created_at' },
    subagents: { agentColumn: 'agent', timeColumn: 'at' },
    subagent_runs: { agentColumn: 'agent', timeColumn: 'started_at' },
    spend: { agentColumn: 'agent', timeColumn: 'at' },
}

export function nativeTables(payload: FactsPayload, scope: PageScope = UNSCOPED, now: Date = new Date()): LoadedTable[] {
    const served = (Object.keys(NATIVE_SCHEMAS) as NativeTable[]).filter((name) => Array.isArray(payload[name]))
    return served.map((name) => {
        const note = browserNote(scope, NATIVE_SCOPE[name])
        const schema = { ...NATIVE_SCHEMAS[name] }
        if (name === 'conversations') {
            for (const column of payload.label_columns) schema[column] = 'string'
        }
        return {
            key: name,
            title: NATIVE_TABLE_TITLES[name],
            schema,
            rows: scopeRows(payload[name] ?? [], NATIVE_SCOPE[name], scope, note, now),
            scope: isScoped(scope) ? note : undefined,
            inferFromRows: true,
            preferredColumns: payload.label_columns,
            conversationLink: { tenantColumn: 'tenant_id', idColumn: 'conversation_id' },
        }
    })
}

/**
 * The native read as the Insights summary sees it: conversations and their annotation coverage.
 *
 * Counted over the conversation rows — one per conversation — so an annotated conversation with
 * five labels counts once, and the unannotated remainder is measurable. Over a scoped page the
 * counts are of the scoped rows; over a truncated scan they cover only what was scanned, and the
 * stats say so.
 */
export function nativeOutcomes(payload: FactsPayload, tables: LoadedTable[]): SourceOutcome[] {
    const conversations = tables.find((table) => table.key === 'conversations')
    const annotations = tables.find((table) => table.key === 'annotations')
    if (!conversations) return []
    const rows = conversations.rows
    const annotated = rows.filter((row) => typeof row.annotated === 'number' && row.annotated > 0).length
    const stats = {
        returned_rows: rows.length,
        limit: payload.scope.limit,
        truncated: payload.stats.truncated,
        complete: payload.stats.summary_complete && !payload.stats.truncated,
        total_rows: payload.stats.total_conversations,
        stop_reason: payload.stats.stop_reason,
    }
    const scope = conversations.scope
    const outcomes: SourceOutcome[] = [
        { key: 'conversations', title: NATIVE_TABLE_TITLES.conversations, state: 'loaded', rows, stats, scope, metrics: { conversations: rows.length } },
    ]
    if (annotations) {
        outcomes.push({
            key: 'annotations',
            title: NATIVE_TABLE_TITLES.annotations,
            state: 'loaded',
            rows: annotations.rows,
            stats: { ...stats, returned_rows: annotations.rows.length },
            scope: annotations.scope,
            metrics: { conversations: rows.length, annotated, unannotated: rows.length - annotated },
        })
    }
    return outcomes
}

export const nativeSource: AnalyticsSource = {
    id: 'native',
    async load(project, signal, scope = UNSCOPED): Promise<SourceLoad | null> {
        if (!project.native) return null
        const response = await fetch(analyticsPath(project.name, 'facts'), { signal })
        if (!response.ok) {
            throw new Error((await response.text()).trim() || `HTTP ${response.status}`)
        }
        const body: unknown = await response.json()
        assertCurrentAnalyticsPayload(body)
        const payload = body as FactsPayload
        const summary = describeFacts(payload)
        const tables = nativeTables(payload, scope)
        // The scope is applied in the browser over the scanned rows: said once, for the whole read.
        const scoped = isScoped(scope) ? describeScopeNote('conversation analytics', tables[0]?.scope) : null
        const agents = new Set<string>(payload.scope.agents)
        for (const row of payload.conversations) if (typeof row.agent === 'string' && row.agent) agents.add(row.agent)
        return {
            tables,
            defaults: nativePanels(payload),
            summary: scoped ? `${summary.text} · ${scoped}` : summary.text,
            warn: summary.warn || scoped !== null,
            conversationReader: payload.scope.source,
            outcomes: nativeOutcomes(payload, tables),
            agents: [...agents],
        }
    },
}
