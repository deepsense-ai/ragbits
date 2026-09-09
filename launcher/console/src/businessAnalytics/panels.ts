/**
 * The panels a fresh dashboard opens with.
 *
 * Built from the payload rather than hardcoded, because annotation dimensions are
 * configuration (`ANNOTATIONS__TOPICS`) and a deployment may have none at all — in
 * which case the label-driven panels fall back to grouping by user.
 *
 * `Heatmap` is deliberately never used, even where it is the obvious plugin for a
 * crosstab: its `restore()` does not settle on this Perspective line, which hangs
 * every panel created after it. Crosstabs are Datagrids here.
 */

import { isLiveTable } from './dashboardState'
import type {
  AnalyticsPayload,
  SavedDashboardLayout,
  TableName,
} from './dashboardState'

export interface PanelSpec {
  id: string
  title: string
  table: TableName
  config: Record<string, unknown>
  /** Restored if `config` names something this deployment no longer has. */
  fallbackConfig?: Record<string, unknown>
  x?: number
  y?: number
  w?: number
  h?: number
}

export function restorePanels(
  saved: SavedDashboardLayout,
  defaults: PanelSpec[],
): PanelSpec[] {
  const fallbacks = new Map(defaults.map((panel) => [panel.id, panel.config]))
  // A panel on a retired table has nothing left to show. Dropped rather than
  // rendered empty, which reads as broken, and rather than rejected, which would
  // cost the reader every other panel they arranged. flatMap, not filter, because
  // this is also where a stored table name narrows to one this build ships.
  return saved.panels.flatMap((panel) =>
    isLiveTable(panel.table)
      ? [
          {
            ...panel,
            table: panel.table,
            fallbackConfig: fallbacks.get(panel.id) ?? panel.config,
          },
        ]
      : [],
  )
}

/**
 * A blank panel, shaped like the one the dashboard leads with.
 *
 * Deliberately a copy of "All turns" rather than something narrower: the point of
 * adding a panel is to reshape it, and starting from the full table means every
 * column is already there to keep or drop. Named for what it is — the reader is
 * about to rename it anyway (double-click the title), and a title describing the
 * table it started as would be wrong the moment they do.
 */
export function createPanelSpec(
  payload: AnalyticsPayload,
  table: TableName,
  id: string,
): PanelSpec {
  const schema = payload.schemas[table]
  return {
    id,
    title: 'New panel',
    table,
    w: 12,
    h: 7,
    config: {
      plugin: 'Datagrid',
      columns: Object.keys(schema),
      // Newest first, on any grain that has a timestamp. The conversations table
      // has no single `at`, so it keeps the payload's own order.
      ...('at' in schema
        ? { sort: [['at', 'desc']] as [string, string][] }
        : {}),
    },
  }
}

// The dimension worth grouping by first. Label columns arrive sorted, so taking the
// first would group "spend by label" by *language* — true, but nearly useless next to
// spend by topic, which is the question these panels exist to answer.
const PREFERRED_DIMENSION = 'ann_topic'

export function DEFAULT_PANELS(payload: AnalyticsPayload): PanelSpec[] {
  const preferred =
    payload.label_columns.find((column) => column === PREFERRED_DIMENSION) ??
    payload.label_columns[0]
  // Falls back to grouping by user where a deployment has no annotations at all.
  const dimension = preferred ?? 'user_email'
  const cross =
    payload.label_columns.find((column) => column !== preferred) ?? 'user_email'

  return [
    {
      id: 'turn-pivot',
      title: 'All turns',
      // The turn is the grain everything else is measured at: one row per question
      // asked, carrying its own labels, latency, spend and the role it ran under.
      // The conversation view below still answers conversation-shaped questions.
      table: 'turns',
      w: 12,
      h: 7,
      config: {
        plugin: 'Datagrid',
        columns: Object.keys(payload.schemas.turns),
        // Newest first. The payload arrives ordered per conversation rather than
        // globally, so without this the first screen is whichever conversation
        // happened to be read first — and the question this table is opened with
        // is nearly always "what just happened".
        sort: [['at', 'desc']],
      },
    },
    {
      id: 'spend-by-label',
      title: 'Spend by label',
      // Turns, not conversations. The label columns exist at both grains, but only
      // the turn's own label attributes its spend correctly: grouping conversations
      // charges a twenty-turn conversation's whole bill to whatever it was *mostly*
      // about, even when the money went on one turn about something else.
      table: 'turns',
      w: 6,
      h: 5,
      config: {
        plugin: 'Y Bar',
        group_by: [dimension],
        columns: ['estimated_cost'],
        // Unlabelled turns — a classifier that failed open, or any surface that is
        // not annotated at all — would otherwise show as a bar named "no label",
        // which reads as a topic rather than as an absence. The label datagrids
        // below keep their null row, where it is a fact rather than a distraction.
        filter: [[dimension, 'is not null']],
      },
    },
    {
      id: 'spend-per-day',
      title: 'Spend per day',
      table: 'turns',
      w: 6,
      h: 5,
      config: {
        plugin: 'Y Line',
        expressions: { day: `bucket("at", 'D')` },
        // Split by surface: one line per surface answers "is Slack growing?" while
        // the stacked total still reads as overall spend.
        group_by: ['day'],
        split_by: ['surface'],
        columns: ['estimated_cost'],
      },
    },
    {
      id: 'by-surface',
      title: 'Cost and usage by surface',
      table: 'turns',
      w: 6,
      h: 5,
      config: {
        plugin: 'Datagrid',
        group_by: ['surface'],
        // Latency as a total plus a sample count, never a pre-divided mean — the
        // grid can then average correctly at whatever grouping the user picks.
        columns: [
          'estimated_cost',
          'total_tokens',
          'tool_call_count',
          'unpriced_calls',
          'duration_ms',
        ],
        aggregates: {
          estimated_cost: 'sum',
          total_tokens: 'sum',
          tool_call_count: 'sum',
          unpriced_calls: 'sum',
          duration_ms: 'avg',
        },
      },
    },
    {
      id: 'cost-by-model',
      title: 'Cost and tokens by model',
      table: 'llm_calls',
      w: 6,
      h: 5,
      config: {
        plugin: 'Datagrid',
        group_by: ['model'],
        // `unpriced_calls` sits next to the cost on purpose: a model with no price
        // must read as unknown spend, not as free.
        columns: [
          'estimated_cost',
          'total_tokens',
          'prompt_tokens',
          'completion_tokens',
          'cache_read_input_tokens',
          'cache_creation_input_tokens',
          'reasoning_tokens',
          'n_requests',
          'unpriced_calls',
        ],
      },
    },
    {
      id: 'tool-usage-by-role',
      title: 'Tool usage by role',
      table: 'tools',
      w: 6,
      h: 5,
      config: {
        plugin: 'Y Bar',
        // One bar per role, segmented by tool: the question is which tools a role
        // leans on, so the role is the bar and the tool is the split.
        //
        // Only `calls` is summed here. The tools grain deliberately carries no tokens
        // or cost — a turn that called three tools would otherwise triple its spend —
        // so "what does HR cost" is a question for the turns table, not this one.
        group_by: ['role'],
        split_by: ['tool'],
        columns: ['calls'],
        // Turns from before roles were recorded have none, and an unlabelled bar
        // beside the real ones invites reading "no role" as a role. The count is
        // still in the summary and in any grid over this table.
        filter: [['role', 'is not null']],
      },
    },
    {
      id: 'tool-usage',
      title: 'Tool usage',
      table: 'tools',
      w: 6,
      h: 5,
      config: {
        plugin: 'Y Bar',
        group_by: ['tool'],
        columns: ['calls'],
      },
    },
    {
      id: 'latency-by-label',
      title: 'Latency by label',
      table: 'turns',
      w: 6,
      h: 5,
      config: {
        plugin: 'Datagrid',
        group_by: [dimension],
        // A turn holds one duration, so averaging them here is a real mean over
        // turns — no total-and-sample-count pair needed, which is what the
        // conversation grain required to avoid averaging averages. Turns that never
        // finished carry a null duration and drop out of the average rather than
        // counting as instant.
        columns: ['duration_ms', 'ttft_ms'],
        aggregates: { duration_ms: 'avg', ttft_ms: 'avg' },
      },
    },
    {
      id: 'tokens-label-cross',
      title: 'Tokens by label, split',
      table: 'turns',
      w: 6,
      h: 5,
      config: {
        plugin: 'Datagrid',
        group_by: [dimension],
        split_by: [cross],
        columns: ['total_tokens'],
      },
    },
    {
      id: 'labels-by-turn',
      title: 'Turns by label',
      table: 'annotations',
      w: 6,
      h: 5,
      config: {
        plugin: 'Datagrid',
        group_by: ['dimension', 'label'],
        // One row per turn per dimension, so counting turn ids is exactly "how many
        // turns were about this" — no de-duplication needed and none possible to get
        // wrong. Every dimension in one panel, which is what this grain is for; the
        // per-label money questions live on the turns table.
        columns: ['message_id'],
        aggregates: { message_id: 'count' },
      },
    },
    {
      id: 'busiest-conversations',
      title: 'Most expensive conversations',
      // Built by grouping turns rather than read from a conversation table, because
      // every figure here is a sum over the turns anyway. `session_key` groups chat
      // conversations, Slack threads and scheduled tasks alike, so an expensive
      // Slack thread shows up beside an expensive chat.
      table: 'turns',
      w: 12,
      h: 5,
      config: {
        plugin: 'Datagrid',
        group_by: ['session_key'],
        columns: [
          // Also the group key, which the grid already shows as the row label — but
          // as a column it is a cell you can sort, copy and export, and an opaque id
          // is exactly the thing you want to lift out rather than read off a header.
          'session_key',
          'surface',
          'estimated_cost',
          'total_tokens',
          'tool_call_count',
          'message_id',
          'user_email',
          'conv_last_interaction_at',
        ],
        aggregates: {
          estimated_cost: 'sum',
          total_tokens: 'sum',
          tool_call_count: 'sum',
          // The turn count, and the attributes every turn of a conversation shares —
          // `last` reports the conversation's value rather than summing it, which for
          // a repeated column would be meaningless.
          message_id: 'count',
          session_key: 'last',
          surface: 'last',
          user_email: 'last',
          conv_last_interaction_at: 'last',
        },
        sort: [['estimated_cost', 'desc']],
      },
    },
  ]
}
