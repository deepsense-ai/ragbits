/**
 * The historical/channel analytics as a compatibility source for the unified analytics page.
 *
 * Before applications could declare datasets, the page read a second, application-served payload
 * (`/api/console/business-analytics/facts`, relayed by the launcher) and the generic dashboard
 * branched on its `business_` table names throughout. Those branches live here now, behind the same
 * {@link AnalyticsSource} contract every source implements: the tables keep the `business_*` keys
 * saved layouts already name, the default panels keep their `business-*` ids, and the one-off import
 * of panels saved by the retired business dashboard stays available.
 *
 * This adapter is the migration path, not the model to copy: an application moving these tables to
 * `analytics(datasets=[...])` gets them rendered without any console code. Retire it once no
 * deployment serves the business payload and no saved layout still names a `business_*` table.
 */
import type { AnalyticsSource, LoadedTable, SourceLoad } from '../analytics/sources'
import { analyticsApi } from './api/analytics'
import { TABLE_NAMES, type AnalyticsPayload, type TableName } from './dashboardState'
import { DEFAULT_PANELS } from './panels'

export const BUSINESS_TABLE_TITLES: Record<TableName, string> = {
  turns: 'Historical and channel turns',
  llm_calls: 'Historical and channel model calls',
  tools: 'Historical and channel tool calls',
  annotations: 'Historical and channel annotations',
}

/** The key a business table has always been saved under on the unified page. */
export const businessKey = (table: TableName) => `business_${table}`

/** The part of the historical/channel payload the status line reads. */
export interface BusinessSummary {
  stats: { limit: number; truncated: boolean; orphaned_annotations: number }
  summary: {
    total_conversations: number
    measured_conversations: number
    chat_turns: number
    turns_with_stats: number
    chat_turns_with_stats: number
    non_chat_sessions: number
    stats_coverage: number | null
    total_tokens: number
    total_cost: number | null
    unpriced_calls: number
    annotated_turns: number
    annotation_coverage: number | null
  }
}

/**
 * The historical/channel data, in one clause-per-fact line for the status summary.
 *
 * Every optional clause names a thing that otherwise reads as a bug: conversations older than
 * measurement are left out rather than shown as free and instant, an unpriced call is not a free
 * one, and a coverage ratio is only stated when the backend could define it (`null` when the two
 * counts stopped describing one population, which `null * 100` would have rendered as a confident
 * "0%").
 */
export function describeBusiness(business: BusinessSummary): string {
  const { summary, stats } = business
  const cost = summary.total_cost === null ? 'no priced turns' : `$${summary.total_cost.toFixed(2)}`
  const parts = [
    `${summary.measured_conversations} conversations`,
    `${summary.turns_with_stats} measured turns`,
    `${cost}${summary.unpriced_calls > 0 ? ` (+${summary.unpriced_calls} unpriced)` : ''}`,
    `${summary.total_tokens.toLocaleString()} tokens`,
  ]
  if (summary.non_chat_sessions > 0) parts.push(`${summary.non_chat_sessions} channel sessions`)
  const unmeasured = summary.total_conversations - summary.measured_conversations
  if (unmeasured > 0) parts.push(`${unmeasured} unmeasured conversations excluded`)
  if (summary.stats_coverage !== null && summary.chat_turns > summary.chat_turns_with_stats) {
    parts.push(`measures cover ${Math.round(summary.stats_coverage * 100)}% of ${summary.chat_turns} chat turns`)
  }
  if (summary.annotation_coverage !== null && summary.annotated_turns < summary.turns_with_stats) {
    parts.push(`labels cover ${Math.round(summary.annotation_coverage * 100)}% of measured turns`)
  }
  if (stats.orphaned_annotations > 0) parts.push(`${stats.orphaned_annotations} labels outlived their conversation`)
  if (stats.truncated) parts.push(`TRUNCATED at ${stats.limit} rows per table — showing the most recent`)
  return parts.join(' · ')
}


export function businessTables(payload: AnalyticsPayload): LoadedTable[] {
  return TABLE_NAMES.map((table) => ({
    key: businessKey(table),
    title: BUSINESS_TABLE_TITLES[table],
    schema: payload.schemas[table],
    rows: payload[table],
    preferredColumns: payload.label_columns,
  }))
}

export const businessSource: AnalyticsSource = {
  id: 'business',
  async load(project, signal): Promise<SourceLoad | null> {
    const api = analyticsApi(project.name)
    let payload: AnalyticsPayload
    try {
      payload = await api.fetchFacts(signal)
    } catch (cause) {
      if (signal.aborted) throw cause
      // Most projects do not serve this payload at all, so its absence stays a quiet note.
      return { tables: [], defaults: [], summary: 'historical/channel data unavailable', warn: false }
    }
    return {
      tables: businessTables(payload),
      defaults: DEFAULT_PANELS(payload).map((panel) => ({
        ...panel,
        id: `business-${panel.id}`,
        table: businessKey(panel.table),
      })),
      summary: `historical/channel: ${describeBusiness(payload)}`,
      warn: payload.stats.truncated,
      async importPanels() {
        const layouts = await api.fetchLayouts()
        const layout = layouts.personal ?? layouts.main
        if (!layout) return null
        return layout.panels.flatMap((panel) =>
          TABLE_NAMES.includes(panel.table as TableName)
            ? [{ table: businessKey(panel.table as TableName), title: panel.title, config: panel.config }]
            : [],
        )
      },
    }
  },
}
