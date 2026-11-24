import { readinessOf } from '../insights/contract'
import {
  isRunId,
  normalizeRun,
  SIMULATIONS_CONTRACT,
  type Run,
  type RunRequest,
  type SimulationCatalogue,
} from './types'

/**
 * A refused request. `unavailable` is the one refusal the page renders as a state rather than an
 * error: the project answered 404 for the feature's base route, which is what a project without
 * `app.use(simulations(...))` — or with the extension disabled — answers.
 */
export class SimulationApiError extends Error {
  constructor(
    message: string,
    readonly status: number,
  ) {
    super(message)
  }
  get unavailable(): boolean {
    return this.status === 404
  }
}

/** The longest refusal sentence shown; anything longer is a body nobody meant as a message. */
const MAX_DETAIL = 300

/**
 * The sentence to show for a refusal. FastAPI answers `{"detail": string | [{loc, msg}]}`; the
 * launcher answers plain text. An HTML error page or an over-long body is not shown verbatim.
 */
export function describeRefusal(status: number, body: string): string {
  let detail: unknown = body.trim()
  try {
    detail = (JSON.parse(body) as { detail?: unknown }).detail ?? ''
  } catch {
    // not JSON: the launcher's own plain-text refusal
  }
  if (Array.isArray(detail))
    detail = detail
      .map((item) => {
        const { loc, msg } = (item ?? {}) as { loc?: unknown[]; msg?: unknown }
        const field = Array.isArray(loc) ? loc.filter((p) => p !== 'body').join('.') : ''
        const text = typeof msg === 'string' ? msg : 'invalid'
        return field ? `${field}: ${text}` : text
      })
      .join('; ')
  let sentence = typeof detail === 'string' ? detail.trim() : ''
  if (sentence.startsWith('<') || sentence === 'Not Found') sentence = ''
  if (sentence.length > MAX_DETAIL) sentence = `${sentence.slice(0, MAX_DETAIL)}…`
  if (sentence) return sentence
  if (status === 404) return 'Simulations are not enabled on this project.'
  if (status === 401 || status === 403) return 'Your console permissions do not allow this simulation request.'
  if (status === 502 || status === 503 || status === 504) return 'The project is not answering. Start it and try again.'
  return `Request failed (${status}).`
}

type Fields = Record<string, unknown>
const record = (value: unknown): Fields | null =>
  value !== null && typeof value === 'object' && !Array.isArray(value) ? (value as Fields) : null

/**
 * A catalogue the page can trust, or a refusal naming what is wrong with it. Targets without a
 * string id are dropped; limits that are not positive integers fall back to the contract's
 * conservative reading (at most 30 turns, one run at a time).
 */
export function readCatalogue(wire: unknown): SimulationCatalogue {
  const value = record(wire) ?? {}
  if (value.contract !== SIMULATIONS_CONTRACT)
    throw new SimulationApiError(
      `This project serves an unsupported simulations contract (${typeof value.contract === 'string' ? value.contract.slice(0, 60) : 'none'}); the console expects ${SIMULATIONS_CONTRACT}.`,
      0,
    )
  const limits = record(value.limits) ?? {}
  const whole = (n: unknown, fallback: number) => (Number.isInteger(n) && (n as number) > 0 ? (n as number) : fallback)
  return {
    contract: SIMULATIONS_CONTRACT,
    targets: Array.isArray(value.targets)
      ? value.targets.flatMap((entry) => {
          const t = record(entry)
          if (!t || typeof t.id !== 'string' || !t.id) return []
          return [
            {
              id: t.id,
              title: typeof t.title === 'string' && t.title ? t.title : t.id,
              description: typeof t.description === 'string' ? t.description : '',
              // Absent on a project older than readiness probes: such a target was always runnable.
              available: t.available !== false,
              detail: t.available === false && typeof t.detail === 'string' && t.detail ? t.detail.slice(0, 500) : null,
            },
          ]
        })
      : [],
    limits: {
      max_turns: Math.min(30, whole(limits.max_turns, 30)),
      max_concurrent: whole(limits.max_concurrent, 1),
    },
    insights: readinessOf(value),
  }
}

export interface SimulationsApi {
  catalogue(signal?: AbortSignal): Promise<SimulationCatalogue>
  runs(signal?: AbortSignal): Promise<Run[]>
  run(id: string, signal?: AbortSignal): Promise<Run>
  start(request: RunRequest, signal?: AbortSignal): Promise<Run>
  cancel(id: string, signal?: AbortSignal): Promise<Run>
}

/** The launcher's fixed simulation routes for one project. */
export function simulationsApi(project: string): SimulationsApi {
  const base = `/api/agents/${encodeURIComponent(project)}/simulations`
  async function request<T>(path: string, method: string, signal?: AbortSignal, body?: unknown): Promise<T> {
    const response = await fetch(base + path, {
      method,
      signal,
      credentials: 'same-origin',
      headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
      body: body === undefined ? undefined : JSON.stringify(body),
    })
    if (!response.ok) throw new SimulationApiError(describeRefusal(response.status, await response.text()), response.status)
    return response.json() as Promise<T>
  }
  const runPath = (id: string) => {
    if (!isRunId(id)) throw new SimulationApiError('Not a simulation run id.', 0)
    return `/runs/${id}`
  }
  const one = (wire: unknown): Run => {
    const run = normalizeRun(wire)
    if (!run) throw new SimulationApiError('The project returned a malformed run.', 0)
    return run
  }
  return {
    catalogue: async (signal) => readCatalogue(await request<unknown>('', 'GET', signal)),
    runs: async (signal) => {
      const listed = await request<unknown>('/runs?limit=20', 'GET', signal)
      if (!Array.isArray(listed)) throw new SimulationApiError('The project returned a malformed run list.', 0)
      // A malformed entry is left out rather than failing the whole history.
      return listed.map(normalizeRun).filter((run): run is Run => run !== null)
    },
    run: async (id, signal) => one(await request<unknown>(runPath(id), 'GET', signal)),
    start: async (body, signal) => one(await request<unknown>('/runs', 'POST', signal, body)),
    cancel: async (id, signal) => one(await request<unknown>(`${runPath(id)}/cancel`, 'POST', signal)),
  }
}
