import type { RJSFSchema } from '@rjsf/utils'

/**
 * The project-side contract behind the Workflows page, relayed by the launcher from
 * `/api/console/workflows`. `rb2-workflows` serves `ragbits.workflows/v1`; an application's own
 * older router serves the legacy shape (no `contract`, `title` or `capabilities`, synchronous
 * runs). `normalizeWorkflow` reads both, so the page needs no per-application code.
 */
export const WORKFLOWS_CONTRACT = 'ragbits.workflows/v1'

export interface WindowStats {
  successful: number
  failed: number
}

export interface WorkflowStats {
  last_run_at: string | null
  last_status: string | null
  window_24h: WindowStats
  window_7d: WindowStats
}

export interface WorkflowCapabilities {
  /** False when the workflow only runs from its own trigger. */
  manual_run: boolean
  /** `inline` runs answer with the finished run; `background` runs are polled by id. */
  execution: 'inline' | 'background'
  /** Advertised only when the application's executor implements cancellation. */
  cancel: boolean
}

/** A workflow as the project describes it on the wire; every optional field is v1-only. */
export interface WorkflowDescriptor {
  contract?: string
  id: string
  title?: string
  /** Legacy display name; v1 sends it equal to `title`. */
  name?: string
  description?: string
  /** False while the workflow is still a test workflow. Absent: no badge. */
  production?: boolean
  triggers?: string[]
  enabled: boolean
  config_schema: RJSFSchema
  /** Params for a manual run; null when the workflow cannot be run manually. */
  run_params_schema: RJSFSchema | null
  capabilities?: WorkflowCapabilities
  stats?: WorkflowStats
}

/** The descriptor after `normalizeWorkflow`: what the page renders. */
export interface Workflow {
  /** The contract version, or null for the legacy router. */
  contract: string | null
  id: string
  title: string
  description: string
  production: boolean | null
  triggers: string[]
  enabled: boolean
  config_schema: RJSFSchema
  run_params_schema: RJSFSchema | null
  capabilities: WorkflowCapabilities
  stats: WorkflowStats
}

const EMPTY_STATS: WorkflowStats = {
  last_run_at: null,
  last_status: null,
  window_24h: { successful: 0, failed: 0 },
  window_7d: { successful: 0, failed: 0 },
}

export function normalizeWorkflow(wire: WorkflowDescriptor): Workflow {
  const manual = wire.run_params_schema !== null
  return {
    contract: wire.contract ?? null,
    id: wire.id,
    title: wire.title ?? wire.name ?? wire.id,
    description: wire.description ?? '',
    production: typeof wire.production === 'boolean' ? wire.production : null,
    triggers: Array.isArray(wire.triggers) ? wire.triggers : [],
    enabled: wire.enabled,
    config_schema: wire.config_schema ?? { type: 'object' },
    run_params_schema: wire.run_params_schema ?? null,
    capabilities: {
      manual_run: manual && (wire.capabilities?.manual_run ?? true),
      execution: wire.capabilities?.execution ?? 'inline',
      cancel: wire.capabilities?.cancel ?? false,
    },
    stats: { ...EMPTY_STATS, ...wire.stats },
  }
}

export interface WorkflowConfig {
  enabled: boolean
  config: Record<string, unknown>
}

export interface TimeseriesBucket {
  start: string
  successful: number
  failed: number
}

export interface TimeseriesResponse {
  range: string
  bucket_seconds: number
  buckets: TimeseriesBucket[]
}

export interface WorkflowRun {
  id: string
  /** v1 names the workflow; the legacy contract sent `bot_id`. */
  workflow_id?: string
  trigger_source?: string
  status: string
  summary: string
  error: string | null
  started_at: string
  finished_at?: string | null
  /** v1 only: whether the status can still change. */
  terminal?: boolean
  /** v1 only: whether Cancel applies to this run now. */
  cancellable?: boolean
}

/** What `POST /run` answers: the finished run (inline), or a queued one to poll (background). */
export interface RunResult {
  run_id: string
  id?: string
  status: string
  summary: string
  error: string | null
  terminal?: boolean
  cancellable?: boolean
}

export const TERMINAL_STATUSES = ['success', 'failed', 'cancelled', 'skipped', 'approved', 'rejected_by_user']

/**
 * Whether Run is refused while the workflow is switched off. `rb2-workflows` answers 409 then;
 * the legacy router ran a disabled workflow manually, so its Run button stays available.
 */
export function runBlockedWhileDisabled(workflow: Workflow): boolean {
  return workflow.contract !== null && !workflow.enabled
}

/** Whether the page should keep polling a run it started. Legacy results are always final. */
export function isPending(workflow: Workflow, run: RunResult): boolean {
  if (workflow.capabilities.execution !== 'background') return false
  return run.terminal === undefined
    ? !TERMINAL_STATUSES.includes(run.status)
    : !run.terminal
}
