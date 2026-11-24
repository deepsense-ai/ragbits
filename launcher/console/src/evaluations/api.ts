export type Filters = {
  annotations: Record<string, string[]>
  user_properties: Record<string, string | number | boolean | null>
  tools: string[]
  user_id: string | null
  agent_id: string | null
  min_messages: number
  max_messages: number | null
  sample_percent: number
  sample_seed: string
  max_conversations: number
}
export type MetricCheck = {id: string; metric: string; minimum: number | null; maximum: number | null; text: string}
export type Definition = {id?: string; name: string; filters: Filters; metrics: MetricCheck[]; online?: boolean}
/** A judge's server-side configuration, read-only: the console never edits a rubric or a credential. */
export type JudgeConfig = {
  model: string; rubric: string; credential: 'set' | 'missing' | 'provider environment'
  timeout_s: number; retries: number; concurrency: number; max_input_chars: number
  ready: boolean; detail: string | null
}
export type Metric = {
  id: string; title: string; version: string
  kind?: 'builtin' | 'custom' | 'llm_judge'
  scale_min?: number | null; scale_max?: number | null; description?: string
  judge?: JudgeConfig
}
export type ReadinessCheck = {id: string; label: string; ok: boolean; detail?: string}
export type Readiness = {
  contract: string; state: 'ready' | 'no_data' | 'unconfigured'; summary: string; checks: ReadinessCheck[]
  next_action: {label: string; route: string; permission: string} | null
}
export type OnlineCoverage = {pending: number; dropped: number; offered?: number; stored?: number; discarded?: number; max_pending?: number}
export type Catalogue = {contract: string; metrics: Metric[]; online?: OnlineCoverage; insights?: Readiness}
export const scale = (metric: Pick<Metric, 'scale_min' | 'scale_max'>) =>
  metric.scale_min == null && metric.scale_max == null ? '' : `${metric.scale_min ?? '−∞'}–${metric.scale_max ?? '∞'}`
export type Run = {
  id: string; definition_id: string; definition: Definition
  status: 'queued' | 'running' | 'completed' | 'cancelled' | 'error'
  created_at: string; processed: number; skipped: number; error: string | null
  metric_versions?: Record<string, string>
  selection: {selected: number; scanned: number; matched: number; skipped: number; truncated: boolean; capped: boolean} | null
  results?: {tenant_id: string; conversation_id: string; scores: {metric_id: string; value: number | null; passed: boolean | null; error: string | null}[]}[]
}
export const active = (run: Run) => run.status === 'queued' || run.status === 'running'
export const newDefinition = (): Definition => ({
  name: '', filters: {annotations: {}, user_properties: {}, tools: [], user_id: null, agent_id: null,
    min_messages: 0, max_messages: null, sample_percent: 100, sample_seed: 'default', max_conversations: 100},
  metrics: [{id: 'messages', metric: 'message_count', minimum: null, maximum: null, text: ''}],
  online: false,
})
export function evaluationsApi(project: string) {
  const base = `/api/agents/${encodeURIComponent(project)}/evaluations`
  async function request<T>(path: string, method = 'GET', body?: unknown, signal?: AbortSignal): Promise<T> {
    const response = await fetch(base + path, {method, signal, credentials: 'same-origin',
      headers: body === undefined ? undefined : {'Content-Type': 'application/json'},
      body: body === undefined ? undefined : JSON.stringify(body)})
    if (!response.ok) {
      let detail = response.status === 404 ? 'Production evaluations are not enabled on this project.' : `Evaluation request failed (${response.status}).`
      try { const data = await response.json(); if (typeof data.detail === 'string') detail = data.detail.slice(0, 300) } catch { /* proxy refusal */ }
      throw new Error(detail)
    }
    return response.json()
  }
  const idPath = (id: string) => {
    if (!/^[a-f0-9]{32}$/.test(id)) throw new Error('Invalid evaluation id')
    return id
  }
  return {
    catalogue: (signal?: AbortSignal) => request<Catalogue>('', 'GET', undefined, signal),
    definitions: (signal?: AbortSignal) => request<Definition[]>('/definitions', 'GET', undefined, signal),
    save: (definition: Definition) => request<Definition>(`/definitions${definition.id ? '/' + idPath(definition.id) : ''}`, definition.id ? 'PUT' : 'POST',
      {name: definition.name, filters: definition.filters, metrics: definition.metrics, online: definition.online ?? false}),
    runs: (signal?: AbortSignal) => request<Run[]>('/runs', 'GET', undefined, signal),
    run: (id: string, signal?: AbortSignal) => request<Run>(`/runs/${idPath(id)}`, 'GET', undefined, signal),
    start: (id: string) => request<Run>('/runs', 'POST', {definition_id: idPath(id)}),
    cancel: (id: string) => request<Run>(`/runs/${idPath(id)}/cancel`, 'POST'),
  }
}
