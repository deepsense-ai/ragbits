import type { RJSFSchema } from '@rjsf/utils'

export interface BotWindowStats {
  successful: number
  failed: number
}

export interface BotStats {
  last_run_at: string | null
  last_status: string | null
  window_24h: BotWindowStats
  window_7d: BotWindowStats
}

export interface BotSummary {
  id: string
  name: string
  description: string
  /** False while the workflow is still a test bot; declared in the bot's metadata. */
  production: boolean
  triggers: string[]
  enabled: boolean
  config_schema: RJSFSchema
  /** Params for a manual run; null when the workflow cannot be run manually. */
  run_params_schema: RJSFSchema | null
  stats: BotStats
}

export interface BotConfig {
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

export interface BotRun {
  id: string
  bot_id: string
  trigger_source: string
  status: string
  summary: string
  error: string | null
  started_at: string
  finished_at: string | null
}

export interface RunResult {
  bot_id: string
  run_id: string
  status: string
  summary: string
  error: string | null
}
