/**
 * The project-side contract behind the Simulations page, relayed by the launcher from
 * `/api/console/simulations` (`ragbits.simulations.v1`). The page runs a scenario — a persona and
 * ordered tasks — against a test target the application registered explicitly, then reads back the
 * transcript. Nothing here is a model judge: a task passes when the assistant's reply contains its
 * expected text, compared case-insensitively, and the check runs on the project, not in the browser.
 */
import { analyticsHref, type ModuleReadiness } from '../insights/contract'

export const SIMULATIONS_CONTRACT = 'ragbits.simulations.v1'

export interface SimulationTarget {
  id: string
  title: string
  description: string
  /** Whether the target's readiness probe lets it run now; a project older than this field is read as available. */
  available: boolean
  /** Why the target cannot run, as the project's probe reported it. */
  detail: string | null
}

export interface SimulationLimits {
  max_turns: number
  max_concurrent: number
}

/** `GET /` — the target catalogue and the project's execution limits. */
export interface SimulationCatalogue {
  contract: string
  targets: SimulationTarget[]
  limits: SimulationLimits
  /** The `ragbits.insights.v1` readiness block, when the project reports one. */
  insights: ModuleReadiness | null
}

export interface SimulationTask {
  goal: string
  expected: string
}

export interface Scenario {
  name: string
  persona: string
  tasks: SimulationTask[]
}

/** `POST /runs`. */
export interface RunRequest {
  target_id: string
  scenario: Scenario
  max_turns: number
  /** The recorded run this one repeats; the project refuses a body that differs from it. */
  rerun_of?: string
}

export type RunStatus = 'queued' | 'running' | 'passed' | 'failed' | 'cancelled' | 'error'

/**
 * How a run ended (`ragbits.insights.v1`): a run whose turn budget ran out is stored `failed` and
 * reads as `turn_limit`, so it is never shown as an error; queued and running are `in_progress`.
 */
export type RunOutcome = 'in_progress' | 'passed' | 'turn_limit' | 'cancelled' | 'error'

const OUTCOMES: Record<RunStatus, RunOutcome> = {
  queued: 'in_progress',
  running: 'in_progress',
  passed: 'passed',
  failed: 'turn_limit',
  cancelled: 'cancelled',
  error: 'error',
}
export const outcomeOf = (status: RunStatus): RunOutcome => OUTCOMES[status]

export interface ToolCall {
  name: string
}

export interface Turn {
  index: number
  task_index: number
  user: string
  assistant: string
  passed: boolean
  /** The contract always sends it; null only after normalizing a malformed value. */
  latency_ms: number | null
  /** Null when the target did not report usage — unknown, never zero. */
  input_tokens: number | null
  output_tokens: number | null
  tool_calls: ToolCall[]
}

export interface Run {
  id: string
  target_id: string
  scenario: Scenario
  max_turns: number
  status: RunStatus
  created_at: string
  finished_at: string | null
  turns: Turn[]
  error: string | null
  /** Derived from `status`, which is authoritative. */
  outcome: RunOutcome
  /** Digest of the scenario snapshot the run executed; null from a project older than this field. */
  scenario_version: string | null
  /** The recorded run this one repeats. */
  rerun_of: string | null
}

const STATUSES: readonly RunStatus[] = ['queued', 'running', 'passed', 'failed', 'cancelled', 'error']
type Fields = Record<string, unknown>
const record = (value: unknown): Fields | null =>
  value !== null && typeof value === 'object' && !Array.isArray(value) ? (value as Fields) : null
const text = (value: unknown): string => (typeof value === 'string' ? value : '')
const count = (value: unknown): number | null =>
  typeof value === 'number' && Number.isFinite(value) && value >= 0 ? value : null
const index = (value: unknown): number | null => (Number.isInteger(value) && (value as number) >= 0 ? (value as number) : null)

/** A turn the page can render, or null when the entry is not a turn at all. */
function normalizeTurn(wire: unknown): Turn | null {
  const turn = record(wire)
  if (!turn) return null
  const at = index(turn.index), task = index(turn.task_index)
  // Without its positions a turn cannot be placed in the transcript or credited to a task.
  if (at === null || task === null) return null
  return {
    index: at,
    task_index: task,
    user: text(turn.user),
    assistant: text(turn.assistant),
    passed: turn.passed === true,
    latency_ms: count(turn.latency_ms),
    input_tokens: count(turn.input_tokens),
    output_tokens: count(turn.output_tokens),
    tool_calls: Array.isArray(turn.tool_calls)
      ? turn.tool_calls.flatMap((c) => {
          const name = text(record(c)?.name)
          return name ? [{ name }] : []
        })
      : [],
  }
}

/**
 * A run as the page renders it, or null when the entry is not a run: not an object, or without a
 * contract run id (which is what a URL would be built from). Within an accepted run, malformed
 * turns and tool calls are dropped; tasks keep their positions, because turns credit tasks by
 * index. An absent token count or latency stays unknown (null) rather than becoming zero, and an
 * unrecognised status reads as `error` — never as a pass.
 */
export function normalizeRun(wire: unknown): Run | null {
  const run = record(wire)
  if (!run || !isRunId(run.id)) return null
  const scenario = record(run.scenario) ?? {}
  const known = STATUSES.includes(run.status as RunStatus)
  const status: RunStatus = known ? (run.status as RunStatus) : 'error'
  return {
    id: run.id,
    target_id: text(run.target_id),
    scenario: {
      name: text(scenario.name),
      persona: text(scenario.persona),
      tasks: Array.isArray(scenario.tasks)
        ? scenario.tasks.map((t) => ({ goal: text(record(t)?.goal), expected: text(record(t)?.expected) }))
        : [],
    },
    max_turns: index(run.max_turns) ?? 0,
    status,
    created_at: text(run.created_at),
    finished_at: typeof run.finished_at === 'string' ? run.finished_at : null,
    turns: Array.isArray(run.turns) ? run.turns.map(normalizeTurn).filter((t): t is Turn => t !== null) : [],
    error:
      typeof run.error === 'string' && run.error
        ? run.error
        : known
          ? null
          : 'The project reported an unrecognised run status.',
    outcome: outcomeOf(status),
    scenario_version: typeof run.scenario_version === 'string' && run.scenario_version ? run.scenario_version : null,
    rerun_of: isRunId(run.rerun_of) ? run.rerun_of : null,
  }
}

export const TERMINAL: readonly RunStatus[] = ['passed', 'failed', 'cancelled', 'error']
export const isTerminal = (run: Pick<Run, 'status'>): boolean => TERMINAL.includes(run.status)

/**
 * Which of two snapshots of one run to show. The project's first terminal status wins, so the page
 * holds to it too: a slower response that left before a cancel (or a finish) and still says
 * `running`, or names another terminal status, never replaces the terminal snapshot already seen.
 * A later snapshot with the same terminal status is taken, as it may carry more of the transcript.
 */
export function preferSettled(seen: Run | undefined, next: Run): Run {
  if (seen && isTerminal(seen) && next.status !== seen.status) return seen
  return next
}

/** The contract's run id: 32 lowercase hex characters. Anything else is never put in a URL. */
export const isRunId = (id: unknown): id is string => typeof id === 'string' && /^[0-9a-f]{32}$/.test(id)

/**
 * The console's own ceilings on what it sends. The project validates authoritatively and answers
 * 422 past its own bounds; these only keep an operator from typing a request no project accepts.
 */
export const DRAFT_LIMITS = {
  name: 120,
  persona: 2_000,
  goal: 1_000,
  expected: 500,
  tasks: 10,
} as const
/** Polling a run stops after this many status checks; "Check status" resumes it. */
export const MAX_POLLS = 450

export interface Draft {
  targetId: string
  name: string
  persona: string
  tasks: SimulationTask[]
  maxTurns: number
}

export const emptyTask = (): SimulationTask => ({ goal: '', expected: '' })

export const emptyDraft = (catalogue?: SimulationCatalogue | null): Draft => ({
  targetId: (catalogue?.targets.find((t) => t.available) ?? catalogue?.targets[0])?.id ?? '',
  name: '',
  persona: '',
  tasks: [emptyTask()],
  maxTurns: Math.min(10, catalogue?.limits.max_turns ?? 10),
})

/**
 * Every reason the draft cannot be sent yet, in form order. An empty list means the request is
 * well-formed. Missing expected text is a problem, not a pass: a task with nothing to check would
 * otherwise read as satisfied.
 */
export function draftProblems(draft: Draft, catalogue: SimulationCatalogue): string[] {
  const problems: string[] = []
  const maxTurns = Math.min(30, catalogue.limits.max_turns)
  const target = catalogue.targets.find((t) => t.id === draft.targetId)
  if (!target) problems.push('Choose a test target.')
  else if (!target.available) problems.push(`${target.title} cannot run now${target.detail ? `: ${target.detail}` : '.'}`)
  if (!draft.name.trim()) problems.push('Name the scenario.')
  else if (draft.name.length > DRAFT_LIMITS.name) problems.push(`Scenario name is longer than ${DRAFT_LIMITS.name} characters.`)
  if (!draft.persona.trim()) problems.push('Describe the simulated user’s persona.')
  else if (draft.persona.length > DRAFT_LIMITS.persona) problems.push(`Persona is longer than ${DRAFT_LIMITS.persona} characters.`)
  if (draft.tasks.length === 0) problems.push('Add at least one task.')
  if (draft.tasks.length > DRAFT_LIMITS.tasks) problems.push(`A scenario holds at most ${DRAFT_LIMITS.tasks} tasks.`)
  draft.tasks.forEach((task, i) => {
    const n = i + 1
    if (!task.goal.trim()) problems.push(`Task ${n} needs a goal.`)
    else if (task.goal.length > DRAFT_LIMITS.goal) problems.push(`Task ${n} goal is longer than ${DRAFT_LIMITS.goal} characters.`)
    if (!task.expected.trim()) problems.push(`Task ${n} needs expected text to check for.`)
    else if (task.expected.length > DRAFT_LIMITS.expected) problems.push(`Task ${n} expected text is longer than ${DRAFT_LIMITS.expected} characters.`)
  })
  if (!Number.isInteger(draft.maxTurns) || draft.maxTurns < 1 || draft.maxTurns > maxTurns)
    problems.push(`Max turns must be a whole number from 1 to ${maxTurns}.`)
  else if (draft.maxTurns < draft.tasks.length)
    problems.push(`Max turns must be at least the number of tasks (${draft.tasks.length}).`)
  return problems
}

/** The wire body for a well-formed draft: trimmed text, exactly the contract's fields. */
export function runRequest(draft: Draft): RunRequest {
  return {
    target_id: draft.targetId,
    scenario: {
      name: draft.name.trim(),
      persona: draft.persona.trim(),
      tasks: draft.tasks.map((t) => ({ goal: t.goal.trim(), expected: t.expected.trim() })),
    },
    max_turns: draft.maxTurns,
  }
}

/**
 * The body that reruns `run` from its recorded scenario: the recorded target, scenario and turn
 * budget exactly as the project returned them, linked by `rerun_of`.
 */
export const rerunRequest = (run: Run): RunRequest => ({
  target_id: run.target_id,
  scenario: { name: run.scenario.name, persona: run.scenario.persona, tasks: run.scenario.tasks.map((t) => ({ ...t })) },
  max_turns: run.max_turns,
  rerun_of: run.id,
})

/** The Analytics dataset every simulation run is published to (`ragbits.insights.v1`). */
export const RUNS_DATASET = 'simulations.runs'

/** Analytics opened on the simulation runs, optionally narrowed to one target. */
export const runsInAnalytics = (targetId?: string): string =>
  analyticsHref({ dataset: RUNS_DATASET, filters: targetId ? [['target_id', 'eq', targetId]] : [] })

/** A finished run's scenario as a fresh draft, so an operator can adjust and run it again. */
export const draftFromRun = (run: Run): Draft => ({
  targetId: run.target_id,
  name: run.scenario.name,
  persona: run.scenario.persona,
  tasks: run.scenario.tasks.length ? run.scenario.tasks.map((t) => ({ ...t })) : [emptyTask()],
  maxTurns: Math.max(1, run.max_turns),
})

export type TaskOutcome = 'passed' | 'unmet' | 'not_reached'

/** Per task: passed when one of its turns passed; unmet when it was tried and never passed. */
export function taskOutcomes(run: Run): TaskOutcome[] {
  return run.scenario.tasks.map((_, i) => {
    const turns = run.turns.filter((t) => t.task_index === i)
    if (turns.some((t) => t.passed)) return 'passed'
    return turns.length ? 'unmet' : 'not_reached'
  })
}

export interface RunMetrics {
  turns: number
  tasksPassed: number
  tasks: number
  /** Over the turns that carry a latency; null when none does. */
  totalLatencyMs: number | null
  meanLatencyMs: number | null
  /** Null when no turn reported the count; partial when only some did. */
  inputTokens: number | null
  outputTokens: number | null
  tokensPartial: boolean
  toolCalls: number
}

const sumKnown = (values: (number | null)[]): number | null =>
  values.some((v) => v !== null) ? values.reduce<number>((a, v) => a + (v ?? 0), 0) : null

export function runMetrics(run: Run): RunMetrics {
  const turns = run.turns
  const timed = turns.flatMap((t) => (t.latency_ms === null ? [] : [t.latency_ms]))
  const total = timed.length ? timed.reduce((a, ms) => a + ms, 0) : null
  return {
    turns: turns.length,
    tasksPassed: taskOutcomes(run).filter((o) => o === 'passed').length,
    tasks: run.scenario.tasks.length,
    totalLatencyMs: total,
    meanLatencyMs: total === null ? null : total / timed.length,
    inputTokens: sumKnown(turns.map((t) => t.input_tokens)),
    outputTokens: sumKnown(turns.map((t) => t.output_tokens)),
    tokensPartial: turns.some((t) => t.input_tokens === null || t.output_tokens === null) &&
      turns.some((t) => t.input_tokens !== null || t.output_tokens !== null),
    toolCalls: turns.reduce((a, t) => a + t.tool_calls.length, 0),
  }
}

export function formatLatency(ms: number | null): string {
  if (ms === null) return '—'
  if (ms < 1000) return `${Math.round(ms)} ms`
  return `${(ms / 1000).toFixed(ms < 10_000 ? 2 : 1)} s`
}
