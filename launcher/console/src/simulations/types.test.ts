import { describe, expect, it } from 'vitest'
import { parseAnalyticsLink } from '../insights/contract'
import {
  draftFromRun,
  draftProblems,
  emptyDraft,
  normalizeRun,
  preferSettled,
  runMetrics,
  rerunRequest,
  runRequest,
  runsInAnalytics,
  taskOutcomes,
  type Run,
  type SimulationCatalogue,
} from './types'

const ID = '0123456789abcdef0123456789abcdef'
const catalogue: SimulationCatalogue = {
  contract: 'ragbits.simulations.v1',
  targets: [{ id: 'echo', title: 'Echo', description: 'Test target', available: true, detail: null }],
  limits: { max_turns: 30, max_concurrent: 2 },
  insights: null,
}
const turn = (patch: Record<string, unknown> = {}) => ({
  index: 0,
  task_index: 0,
  user: 'hi',
  assistant: 'hello',
  passed: false,
  latency_ms: 120,
  input_tokens: 10,
  output_tokens: 4,
  tool_calls: [{ name: 'lookup' }],
  ...patch,
})
const wireRun = (patch: Record<string, unknown> = {}) => ({
  id: ID,
  target_id: 'echo',
  scenario: { name: 'Greeting', persona: 'Polite', tasks: [{ goal: 'Say hi', expected: 'hello' }, { goal: 'Leave', expected: 'bye' }] },
  max_turns: 5,
  status: 'running',
  created_at: '2026-09-14T10:00:00Z',
  finished_at: null,
  turns: [turn()],
  error: null,
  outcome: 'in_progress',
  scenario_version: 'sha256:5f2a9c1e0b7d',
  rerun_of: null,
  ...patch,
})

describe('normalizeRun', () => {
  it('accepts a contract run unchanged', () => {
    expect(normalizeRun(wireRun())).toEqual(wireRun())
  })

  it.each([null, undefined, 'run', 42, [], { id: 'ABC' }, { id: ID.toUpperCase() }, { id: `${ID}0` }, {}])(
    'rejects %j as not a run',
    (wire) => {
      expect(normalizeRun(wire)).toBeNull()
    },
  )

  it('drops malformed turns and tool calls but keeps task positions', () => {
    const run = normalizeRun(
      wireRun({
        scenario: { name: 'S', persona: 'P', tasks: [null, { goal: 'Two', expected: 'x' }] },
        turns: [null, 'turn', turn({ index: 'first' }), turn({ task_index: -1 }), turn({ index: 1, tool_calls: [null, { name: 3 }, { name: 'ok' }] })],
      }),
    )!
    expect(run.scenario.tasks).toEqual([{ goal: '', expected: '' }, { goal: 'Two', expected: 'x' }])
    expect(run.turns).toHaveLength(1)
    expect(run.turns[0].tool_calls).toEqual([{ name: 'ok' }])
  })

  it('keeps absent token counts and latency unknown, never zero', () => {
    const { input_tokens, output_tokens, latency_ms, ...bare } = turn()
    void input_tokens, void output_tokens, void latency_ms
    const run = normalizeRun(wireRun({ turns: [bare] }))!
    expect(run.turns[0]).toMatchObject({ input_tokens: null, output_tokens: null, latency_ms: null })
    expect(runMetrics(run)).toMatchObject({ inputTokens: null, outputTokens: null, totalLatencyMs: null, meanLatencyMs: null })
  })

  it('reads an unknown status as an error, never a pass', () => {
    const run = normalizeRun(wireRun({ status: 'succeeded' }))!
    expect(run.status).toBe('error')
    expect(run.error).toMatch(/unrecognised/)
  })

  it('tolerates a missing scenario', () => {
    const run = normalizeRun({ id: ID, status: 'queued' })!
    expect(run.scenario).toEqual({ name: '', persona: '', tasks: [] })
    expect(run.turns).toEqual([])
    expect(draftFromRun(run)).toMatchObject({ maxTurns: 1, tasks: [{ goal: '', expected: '' }] })
  })
})

describe('preferSettled', () => {
  const at = (status: string, turns: unknown[] = []) => normalizeRun(wireRun({ status, turns }))!
  it('holds the first terminal snapshot against a late non-terminal or different terminal one', () => {
    const cancelled = at('cancelled')
    expect(preferSettled(cancelled, at('running'))).toBe(cancelled)
    expect(preferSettled(cancelled, at('passed'))).toBe(cancelled)
  })
  it('takes any snapshot before a terminal one, and a fuller copy of the same terminal status', () => {
    const running = at('running')
    expect(preferSettled(undefined, running)).toBe(running)
    expect(preferSettled(at('queued'), running)).toBe(running)
    const fuller = at('passed', [turn()])
    expect(preferSettled(at('passed'), fuller)).toBe(fuller)
  })
})

describe('outcomes and metrics', () => {
  it('credits a task only when one of its turns passed', () => {
    const run = normalizeRun(wireRun({ turns: [turn(), turn({ index: 1, passed: true })] }))!
    expect(taskOutcomes(run)).toEqual(['passed', 'not_reached'])
    const unmet = normalizeRun(wireRun({ turns: [turn()] }))!
    expect(taskOutcomes(unmet)).toEqual(['unmet', 'not_reached'])
  })

  it('sums only reported tokens and flags partial reporting', () => {
    const run = normalizeRun(
      wireRun({ turns: [turn({ latency_ms: 100 }), turn({ index: 1, latency_ms: 300, input_tokens: null, output_tokens: null, tool_calls: [] })] }),
    )!
    expect(runMetrics(run)).toEqual({
      turns: 2,
      tasksPassed: 0,
      tasks: 2,
      totalLatencyMs: 400,
      meanLatencyMs: 200,
      inputTokens: 10,
      outputTokens: 4,
      tokensPartial: true,
      toolCalls: 1,
    })
  })
})

describe('draft', () => {
  const valid = { ...emptyDraft(catalogue), name: ' Greeting ', persona: 'Polite', tasks: [{ goal: ' Say hi ', expected: ' hello ' }], maxTurns: 3 }

  it('accepts a complete draft and trims the request body', () => {
    expect(draftProblems(valid, catalogue)).toEqual([])
    expect(runRequest(valid)).toEqual({
      target_id: 'echo',
      scenario: { name: 'Greeting', persona: 'Polite', tasks: [{ goal: 'Say hi', expected: 'hello' }] },
      max_turns: 3,
    })
  })

  it('refuses a task without expected text instead of letting it pass', () => {
    expect(draftProblems({ ...valid, tasks: [{ goal: 'Say hi', expected: '  ' }] }, catalogue)).toEqual([
      'Task 1 needs expected text to check for.',
    ])
  })

  it('bounds max turns by the contract and the catalogue', () => {
    expect(draftProblems({ ...valid, maxTurns: 31 }, catalogue)).toEqual(['Max turns must be a whole number from 1 to 30.'])
    expect(draftProblems({ ...valid, maxTurns: 0 }, catalogue)).toHaveLength(1)
    expect(draftProblems({ ...valid, maxTurns: 2.5 }, catalogue)).toHaveLength(1)
    expect(draftProblems({ ...valid, maxTurns: 6 }, { ...catalogue, limits: { max_turns: 5, max_concurrent: 1 } })).toEqual([
      'Max turns must be a whole number from 1 to 5.',
    ])
  })

  it('names every missing field and an unknown target', () => {
    expect(draftProblems({ ...emptyDraft(catalogue), targetId: 'gone' }, catalogue)).toEqual([
      'Choose a test target.',
      'Name the scenario.',
      'Describe the simulated user’s persona.',
      'Task 1 needs a goal.',
      'Task 1 needs expected text to check for.',
    ])
  })

  it('copies a run back into a draft', () => {
    const run = normalizeRun(wireRun())! as Run
    expect(draftFromRun(run)).toEqual({ targetId: 'echo', name: 'Greeting', persona: 'Polite', tasks: run.scenario.tasks, maxTurns: 5 })
  })
})

describe('outcomes, reruns and analytics', () => {
  it('reads a run out of turns as turn_limit, never as an error, and an unknown status as error', () => {
    expect(normalizeRun(wireRun({ status: 'failed' }))?.outcome).toBe('turn_limit')
    expect(normalizeRun(wireRun({ status: 'error', error: 'Target raised X' }))?.outcome).toBe('error')
    expect(normalizeRun(wireRun({ status: 'queued' }))?.outcome).toBe('in_progress')
    // The status is authoritative: a wire outcome that disagrees with it is not believed.
    expect(normalizeRun(wireRun({ status: 'cancelled', outcome: 'passed' }))?.outcome).toBe('cancelled')
    expect(normalizeRun(wireRun({ status: 'mystery' }))?.outcome).toBe('error')
  })

  it('keeps only a run id as rerun_of and tolerates a project without scenario versions', () => {
    const older = normalizeRun({ ...wireRun(), scenario_version: undefined, rerun_of: '../x' })
    expect(older?.scenario_version).toBeNull()
    expect(older?.rerun_of).toBeNull()
    expect(normalizeRun(wireRun({ rerun_of: ID }))?.rerun_of).toBe(ID)
  })

  it('reruns the recorded target, scenario and turn budget, linked to the run', () => {
    const run = normalizeRun(wireRun({ status: 'failed' }))!
    expect(rerunRequest(run)).toEqual({
      target_id: 'echo',
      scenario: run.scenario,
      max_turns: 5,
      rerun_of: ID,
    })
  })

  it('refuses a draft against a target that cannot run and starts on one that can', () => {
    const mixed: SimulationCatalogue = {
      ...catalogue,
      targets: [
        { id: 'staging', title: 'Staging', description: '', available: false, detail: 'No staging URL' },
        ...catalogue.targets,
      ],
    }
    expect(emptyDraft(mixed).targetId).toBe('echo')
    const draft = { ...emptyDraft(mixed), targetId: 'staging', name: 'n', persona: 'p', tasks: [{ goal: 'g', expected: 'e' }] }
    expect(draftProblems(draft, mixed)).toEqual(['Staging cannot run now: No staging URL'])
  })

  it('links the runs, optionally of one target, into Analytics', () => {
    expect(parseAnalyticsLink(runsInAnalytics().split('?')[1])).toEqual({ dataset: 'simulations.runs', filters: [] })
    expect(parseAnalyticsLink(runsInAnalytics('echo').split('?')[1])).toEqual({
      dataset: 'simulations.runs',
      filters: [['target_id', 'eq', 'echo']],
    })
  })
})
