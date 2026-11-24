import { useCallback, useEffect, useId, useMemo, useRef, useState, type FormEvent } from 'react'
import { allows, SIMULATIONS_READ, SIMULATIONS_RUN, type Permissions } from '../permissions'
import { I } from '../console/Icons'
import { relativeTime } from '../workflows/format'
import { INSIGHTS_FEATURES, type ModuleReadiness } from '../insights/contract'
import { SimulationApiError, simulationsApi } from './api'
import {
  DRAFT_LIMITS,
  MAX_POLLS,
  draftFromRun,
  draftProblems,
  emptyDraft,
  emptyTask,
  formatLatency,
  isTerminal,
  preferSettled,
  rerunRequest,
  runMetrics,
  runRequest,
  runsInAnalytics,
  taskOutcomes,
  type Draft,
  type Run,
  type RunStatus,
  type SimulationCatalogue,
  type TaskOutcome,
  type Turn,
} from './types'
import './simulations.css'

const message = (e: unknown) => (e instanceof Error ? e.message : String(e))
/** How often an active run is asked for its status. */
const POLL_MS = 2_000

const STATUS_LABEL: Record<RunStatus, string> = {
  queued: 'Queued',
  running: 'Running',
  passed: 'Passed',
  // Stored `failed` means one thing: the turn budget ran out before every task passed.
  failed: 'Out of turns',
  cancelled: 'Cancelled',
  error: 'Error',
}
const STATUS_TONE: Record<RunStatus, string> = {
  queued: 'warn',
  running: 'warn',
  passed: 'ok',
  failed: 'bad',
  cancelled: '',
  error: 'bad',
}
const OUTCOME: Record<TaskOutcome, [string, string]> = {
  passed: ['Passed', 'ok'],
  unmet: ['Not matched', 'bad'],
  not_reached: ['Not reached', ''],
}

const StatusPill = ({ status }: { status: RunStatus }) => (
  <span className={`pill ${STATUS_TONE[status]}`}>{STATUS_LABEL[status]}</span>
)

/** Who may open Analytics: the Analytics feature's own read permission. */
const ANALYTICS_READ = INSIGHTS_FEATURES.find((f) => f.id === 'analytics')!.permission

function formatDuration(run: Run): string | null {
  if (!run.finished_at || !run.created_at) return null
  const ms = Date.parse(run.finished_at) - Date.parse(run.created_at)
  return Number.isFinite(ms) && ms >= 0 ? formatLatency(ms) : null
}

/**
 * Simulations: run a scenario — a simulated user with a persona working through ordered tasks —
 * against a test target the project registered, and read back what happened. Read permission shows
 * the page and its history; run permission adds starting and cancelling. Nothing here is sample
 * data: a project without the extension says so.
 */
export function SimulationsPage({
  project,
  permissions,
  pollMs = POLL_MS,
  maxPolls = MAX_POLLS,
}: {
  project: string
  permissions?: Permissions
  pollMs?: number
  maxPolls?: number
}) {
  const [refresh, setRefresh] = useState(0)
  const canRead = allows(permissions, SIMULATIONS_READ)
  const canRun = canRead && allows(permissions, SIMULATIONS_RUN)
  const canAnalytics = canRead && allows(permissions, ANALYTICS_READ)
  return (
    <main className="simulationsPage">
      <header>
        <div>
          <p className="eyebrow">Project · Simulations</p>
          <h1>Simulations</h1>
          <p>
            Run a scripted scenario against a test target this project registered, then inspect
            the transcript, each task’s check and the target’s latency and token usage.
          </p>
        </div>
        {canRead && project && (
          <div className="headActions">
            <button type="button" className="btn" onClick={() => setRefresh((n) => n + 1)}>
              <I name="reload" size={16} /> Refresh
            </button>
          </div>
        )}
      </header>
      {!project ? (
        <div className="empty">No project selected.</div>
      ) : !canRead ? (
        <p role="alert" className="error simulationsGap">
          Simulation read access is required to view this project’s simulations.
        </p>
      ) : (
        <Workspace
          key={project}
          project={project}
          canRun={canRun}
          canAnalytics={canAnalytics}
          refresh={refresh}
          pollMs={pollMs}
          maxPolls={maxPolls}
        />
      )}
    </main>
  )
}

type CatalogueState =
  | { kind: 'loading' }
  | { kind: 'ready'; catalogue: SimulationCatalogue }
  | { kind: 'unavailable'; message: string }
  | { kind: 'error'; message: string }

/** Why polling stopped: a failed status check, or the bound on how long a page keeps asking. */
type PollHalt = { reason: 'error'; message: string } | { reason: 'limit' } | null

function Workspace({
  project,
  canRun,
  canAnalytics,
  refresh,
  pollMs,
  maxPolls,
}: {
  project: string
  canRun: boolean
  canAnalytics: boolean
  refresh: number
  pollMs: number
  maxPolls: number
}) {
  const api = useMemo(() => simulationsApi(project), [project])
  const [state, setState] = useState<CatalogueState>({ kind: 'loading' })
  const [runs, setRuns] = useState<Run[] | null>(null)
  const [runsError, setRunsError] = useState('')
  const [selectedId, setSelectedId] = useState<string | null>(null)
  const [detail, setDetail] = useState<Run | null>(null)
  const [detailError, setDetailError] = useState('')
  const [halt, setHalt] = useState<PollHalt>(null)
  const [cancelling, setCancelling] = useState('')
  const [rerunning, setRerunning] = useState('')
  const [actionError, setActionError] = useState('')
  const polls = useRef(0)
  // The first terminal snapshot seen of each run. Every response passes through `settle` as it
  // lands, so a list poll or detail load that left before a cancel cannot answer after it and put
  // the run back to `running` — whichever effect or action it came from.
  const settled = useRef(new Map<string, Run>())
  const settle = useCallback((run: Run): Run => {
    const shown = preferSettled(settled.current.get(run.id), run)
    if (isTerminal(shown)) settled.current.set(shown.id, shown)
    return shown
  }, [])
  // One controller for the workspace's lifetime: a start or cancel answered after the project
  // changed (this component is keyed by it) or the page closed is dropped, not applied.
  const life = useRef<AbortController | null>(null)
  useEffect(() => {
    const controller = new AbortController()
    life.current = controller
    return () => controller.abort()
  }, [])

  useEffect(() => {
    const controller = new AbortController()
    const { signal } = controller
    setRunsError('')
    api
      .catalogue(signal)
      .then((catalogue) => {
        if (signal.aborted) return
        setState({ kind: 'ready', catalogue })
        return api.runs(signal).then(
          (listed) => {
            if (signal.aborted) return
            setRuns(listed.map(settle))
            polls.current = 0
            setHalt(null)
          },
          (e) => {
            if (!signal.aborted) setRunsError(message(e))
          },
        )
      })
      .catch((e) => {
        if (signal.aborted) return
        setState(
          e instanceof SimulationApiError && e.unavailable
            ? { kind: 'unavailable', message: e.message }
            : { kind: 'error', message: message(e) },
        )
      })
    return () => controller.abort()
  }, [api, refresh, settle])

  // The selected run's full record. The list already carries transcripts, so this matters for a
  // run that has fallen out of the latest twenty and for the freshest status of the one in view.
  useEffect(() => {
    if (!selectedId) return
    const controller = new AbortController()
    setDetailError('')
    api
      .run(selectedId, controller.signal)
      .then((run) => {
        if (!controller.signal.aborted) setDetail(settle(run))
      })
      .catch((e) => {
        if (!controller.signal.aborted) setDetailError(message(e))
      })
    return () => controller.abort()
  }, [api, selectedId, refresh, settle])

  const selected = selectedId
    ? detail?.id === selectedId
      ? detail
      : (runs?.find((r) => r.id === selectedId) ?? null)
    : null
  const active = (runs ?? []).filter((r) => !isTerminal(r))
  const polling = state.kind === 'ready' && halt === null && (active.length > 0 || (selected !== null && !isTerminal(selected)))

  // Bounded polling while anything is still queued or running: one status round per interval, at
  // most `maxPolls` rounds, stopping on the first failure. "Check status" starts a fresh budget.
  useEffect(() => {
    if (!polling) return
    const controller = new AbortController()
    const { signal } = controller
    const timer = setTimeout(() => {
      if (polls.current >= maxPolls) {
        setHalt({ reason: 'limit' })
        return
      }
      polls.current += 1
      Promise.all([api.runs(signal), selectedId ? api.run(selectedId, signal) : Promise.resolve(null)])
        .then(([listed, latest]) => {
          if (signal.aborted) return
          setRuns(listed.map(settle))
          if (latest) setDetail(settle(latest))
          setRunsError('')
        })
        .catch((e) => {
          if (!signal.aborted) setHalt({ reason: 'error', message: message(e) })
        })
    }, pollMs)
    return () => {
      controller.abort()
      clearTimeout(timer)
    }
  }, [api, polling, runs, detail, selectedId, pollMs, maxPolls, settle])

  const resumePolling = () => {
    polls.current = 0
    setHalt(null)
  }

  /** A run a start or cancel answered with: replaced where it is listed, otherwise listed first. */
  const accept = useCallback(
    (answered: Run) => {
      const run = settle(answered)
      setRuns((listed) =>
        listed?.some((r) => r.id === run.id) ? listed.map((r) => (r.id === run.id ? run : r)) : [run, ...(listed ?? [])],
      )
      setDetail((current) => (current?.id === run.id ? run : current))
    },
    [settle],
  )

  const start = async (draft: Draft): Promise<string | null> => send(runRequest(draft))

  const send = async (body: ReturnType<typeof runRequest>): Promise<string | null> => {
    const signal = life.current?.signal
    try {
      const run = await api.start(body, signal)
      if (signal?.aborted) return null
      accept(run)
      setDetail(settle(run))
      setSelectedId(run.id)
      resumePolling()
      return null
    } catch (e) {
      if (signal?.aborted) return null
      const status = e instanceof SimulationApiError ? e.status : 0
      return status >= 400 && status < 500
        ? `The project refused the run: ${message(e)}`
        : `The start request failed (${message(e)}). The run may still have been accepted — refresh the history before trying again.`
    }
  }

  /** Start a new run from `run`'s recorded scenario, linked to it. */
  const rerun = async (run: Run) => {
    setRerunning(run.id)
    setActionError('')
    const refusal = await send(rerunRequest(run))
    if (life.current?.signal.aborted) return
    setRerunning('')
    if (refusal) setActionError(`Rerun refused: ${refusal}`)
  }

  const cancel = async (run: Run) => {
    const signal = life.current?.signal
    setCancelling(run.id)
    setActionError('')
    try {
      const latest = await api.cancel(run.id, signal)
      if (!signal?.aborted) accept(latest)
    } catch (e) {
      if (!signal?.aborted) setActionError(`Cancel failed: ${message(e)}`)
    } finally {
      if (!signal?.aborted) setCancelling('')
    }
  }

  if (state.kind === 'loading')
    return (
      <p role="status" className="simulationNote simulationsGap">
        Loading simulations…
      </p>
    )
  if (state.kind === 'unavailable')
    return (
      <section className="panel simulationsGap simulationState" aria-labelledby="sim-unavailable">
        <h2 id="sim-unavailable">Simulations are not enabled on this project</h2>
        <p>
          The project does not serve simulation routes. An application opts in with{' '}
          <code>app.use(simulations(...))</code> and registers the test targets it allows; a project that
          omits or disables the extension has no simulations to show.
        </p>
      </section>
    )
  if (state.kind === 'error')
    return (
      <div className="simulationsGap">
        <p role="alert" className="error">
          {state.message}
        </p>
        <p className="simulationNote">Simulations could not be loaded. Use Refresh to try again.</p>
      </div>
    )

  const { catalogue } = state
  return (
    <>
      <Readiness catalogue={catalogue} canAnalytics={canAnalytics} />
      <p className="simulationChecker simulationsGap">
        <b>How tasks are checked.</b> A task passes when the target’s reply contains its expected text, compared
        without regard to case. This is a deterministic substring check, not a model judging quality; a task with no
        expected text cannot pass.
      </p>
      {actionError && (
        <p role="alert" className="error">
          {actionError}
        </p>
      )}
      <div className="simulationsGrid">
        <ScenarioEditor
          catalogue={catalogue}
          canRun={canRun}
          activeCount={active.length}
          start={start}
          loaded={selected}
        />
        <RunHistory
          catalogue={catalogue}
          runs={runs}
          error={runsError}
          selectedId={selectedId}
          select={(id) => {
            setDetailError('')
            setSelectedId(id)
          }}
          polling={polling}
          halt={halt}
          resume={resumePolling}
        />
      </div>
      {selectedId && (
        <RunDetail
          run={selected}
          error={detailError}
          catalogue={catalogue}
          canRun={canRun}
          canAnalytics={canAnalytics}
          cancelling={cancelling === selectedId}
          cancel={cancel}
          rerunning={rerunning === selectedId}
          rerun={rerun}
          full={active.length >= catalogue.limits.max_concurrent}
          select={setSelectedId}
          close={() => setSelectedId(null)}
        />
      )}
    </>
  )
}

const READINESS_TONE: Record<ModuleReadiness['state'], string> = { ready: 'ok', no_data: '', unconfigured: 'bad' }
const READINESS_LABEL: Record<ModuleReadiness['state'], string> = {
  ready: 'Ready',
  no_data: 'No runs yet',
  unconfigured: 'No target can run',
}

/**
 * The project's own account of whether simulations can run: each registered target and, for one
 * that cannot, the reason its readiness probe gave. Targets are the application's configuration —
 * nothing here registers or enables one — so an unavailable target says what to fix on the server.
 */
function Readiness({ catalogue, canAnalytics }: { catalogue: SimulationCatalogue; canAnalytics: boolean }) {
  const block = catalogue.insights
  const blocked = catalogue.targets.filter((t) => !t.available)
  if (!block && blocked.length === 0) return null
  return (
    <section className="panel simulationsGap simulationReadiness" aria-labelledby="sim-readiness">
      <div className="panelHead">
        <div>
          <h2 id="sim-readiness">
            Setup {block && <span className={`pill ${READINESS_TONE[block.state]}`}>{READINESS_LABEL[block.state]}</span>}
          </h2>
          {block && <p>{block.summary}</p>}
        </div>
        {canAnalytics && block?.state === 'ready' && (
          <a className="btn small" href={runsInAnalytics()}>
            Open runs in Analytics
          </a>
        )}
      </div>
      <ul className="readinessChecks">
        {catalogue.targets.map((t) => (
          <li key={t.id}>
            <span className={`pill ${t.available ? 'ok' : 'bad'}`}>{t.available ? 'Can run' : 'Cannot run'}</span>{' '}
            <b>{t.title}</b> <span className="mono">{t.id}</span>
            {!t.available && <small className="help"> {t.detail ?? 'The project reported this target unavailable.'}</small>}
          </li>
        ))}
      </ul>
      {blocked.length > 0 && (
        <p className="simulationNote" role="note">
          A target that cannot run is fixed in the application, not here: set what its readiness check names (an
          endpoint, a credential) on the server and restart, then Refresh.
        </p>
      )}
    </section>
  )
}

function ScenarioEditor({
  catalogue,
  canRun,
  activeCount,
  start,
  loaded,
}: {
  catalogue: SimulationCatalogue
  canRun: boolean
  activeCount: number
  start: (draft: Draft) => Promise<string | null>
  loaded: Run | null
}) {
  const id = useId()
  const [draft, setDraft] = useState<Draft>(() => emptyDraft(catalogue))
  const [attempted, setAttempted] = useState(false)
  const [starting, setStarting] = useState(false)
  const [error, setError] = useState('')
  const problemsRef = useRef<HTMLUListElement>(null)
  const problems = draftProblems(draft, catalogue)
  const target = catalogue.targets.find((t) => t.id === draft.targetId)
  const full = activeCount >= catalogue.limits.max_concurrent
  const noTargets = catalogue.targets.length === 0 || catalogue.targets.every((t) => !t.available)
  const blocked = !canRun || starting || full || noTargets
  const set = (patch: Partial<Draft>) => setDraft((d) => ({ ...d, ...patch }))
  const setTask = (index: number, patch: Partial<Draft['tasks'][number]>) =>
    setDraft((d) => ({ ...d, tasks: d.tasks.map((t, i) => (i === index ? { ...t, ...patch } : t)) }))
  const invalid = (bad: boolean) => (attempted && bad ? true : undefined)

  const submit = async (e: FormEvent) => {
    e.preventDefault()
    if (blocked) return
    setAttempted(true)
    if (problems.length) {
      problemsRef.current?.focus()
      return
    }
    setStarting(true)
    setError('')
    const refusal = await start(draft)
    setStarting(false)
    if (refusal) setError(refusal)
    else setAttempted(false)
  }

  return (
    <section className="panel simulationEditor" aria-labelledby={`${id}-title`}>
      <div className="panelHead">
        <div>
          <h2 id={`${id}-title`}>New run</h2>
          <p>
            Scenarios are drafted here and kept only on this page; a run keeps the scenario it was started with, and
            Rerun on a run repeats exactly that recorded scenario.
          </p>
        </div>
        {canRun && loaded && (
          <button
            type="button"
            className="btn small"
            onClick={() => {
              setDraft(draftFromRun(loaded))
              setAttempted(false)
              setError('')
            }}
          >
            Edit selected scenario as new
          </button>
        )}
      </div>
      {!canRun && (
        <p className="simulationNote" role="note">
          You can browse runs. Starting or cancelling one needs the simulation run permission on this project.
        </p>
      )}
      {noTargets && (
        <p className="simulationNote" role="note">
          {catalogue.targets.length === 0
            ? 'This project registered no test targets. Targets are enabled explicitly by the application; none is exposed automatically.'
            : 'No registered test target can run right now — see Setup above for what each one is missing.'}
        </p>
      )}
      <form onSubmit={submit} noValidate>
        <fieldset disabled={!canRun || noTargets || starting}>
          <legend className="visuallyHidden">Scenario</legend>
          <div className="field">
            <label htmlFor={`${id}-target`}>Test target</label>
            <select
              id={`${id}-target`}
              value={draft.targetId}
              aria-invalid={invalid(!target)}
              aria-describedby={target?.description || target?.available === false ? `${id}-target-help` : undefined}
              onChange={(e) => set({ targetId: e.target.value })}
            >
              {!target && <option value="">Choose a target</option>}
              {catalogue.targets.map((t) => (
                <option key={t.id} value={t.id} disabled={!t.available}>
                  {t.available ? t.title : `${t.title} (cannot run)`}
                </option>
              ))}
            </select>
            {(target?.description || target?.available === false) && (
              <small id={`${id}-target-help`} className="help">
                {target.available ? target.description : `Cannot run: ${target.detail ?? 'unavailable'}`}
              </small>
            )}
          </div>
          <div className="fieldRow">
            <div className="field">
              <label htmlFor={`${id}-name`}>Scenario name</label>
              <input
                id={`${id}-name`}
                value={draft.name}
                maxLength={DRAFT_LIMITS.name}
                aria-invalid={invalid(!draft.name.trim())}
                onChange={(e) => set({ name: e.target.value })}
              />
            </div>
            <div className="field narrow">
              <label htmlFor={`${id}-turns`}>Max turns</label>
              <input
                id={`${id}-turns`}
                type="number"
                inputMode="numeric"
                min={1}
                max={catalogue.limits.max_turns}
                step={1}
                value={Number.isNaN(draft.maxTurns) ? '' : draft.maxTurns}
                aria-describedby={`${id}-turns-help`}
                aria-invalid={invalid(!Number.isInteger(draft.maxTurns) || draft.maxTurns < 1 || draft.maxTurns > catalogue.limits.max_turns)}
                onChange={(e) => set({ maxTurns: e.target.value === '' ? NaN : Number(e.target.value) })}
              />
              <small id={`${id}-turns-help`} className="help">
                1–{catalogue.limits.max_turns}, across all tasks
              </small>
            </div>
          </div>
          <div className="field">
            <label htmlFor={`${id}-persona`}>Persona</label>
            <textarea
              id={`${id}-persona`}
              rows={3}
              value={draft.persona}
              maxLength={DRAFT_LIMITS.persona}
              placeholder="Who the simulated user is and how they write"
              aria-invalid={invalid(!draft.persona.trim())}
              onChange={(e) => set({ persona: e.target.value })}
            />
          </div>
          <fieldset className="tasks">
            <legend>Tasks</legend>
            <ol>
              {draft.tasks.map((task, i) => (
                <li key={i} className="taskCard">
                  <div className="taskHead">
                    <b>Task {i + 1}</b>
                    <div>
                      <button
                        type="button"
                        className="btn small quiet"
                        disabled={i === 0}
                        aria-label={`Move task ${i + 1} up`}
                        onClick={() =>
                          setDraft((d) => {
                            const tasks = [...d.tasks]
                            ;[tasks[i - 1], tasks[i]] = [tasks[i], tasks[i - 1]]
                            return { ...d, tasks }
                          })
                        }
                      >
                        ↑
                      </button>
                      <button
                        type="button"
                        className="btn small quiet"
                        disabled={draft.tasks.length === 1}
                        aria-label={`Remove task ${i + 1}`}
                        onClick={() => setDraft((d) => ({ ...d, tasks: d.tasks.filter((_, j) => j !== i) }))}
                      >
                        Remove
                      </button>
                    </div>
                  </div>
                  <div className="field">
                    <label htmlFor={`${id}-goal-${i}`}>Goal</label>
                    <textarea
                      id={`${id}-goal-${i}`}
                      rows={2}
                      value={task.goal}
                      maxLength={DRAFT_LIMITS.goal}
                      placeholder="What the simulated user is trying to get done"
                      aria-invalid={invalid(!task.goal.trim())}
                      onChange={(e) => setTask(i, { goal: e.target.value })}
                    />
                  </div>
                  <div className="field">
                    <label htmlFor={`${id}-expected-${i}`}>Expected text</label>
                    <input
                      id={`${id}-expected-${i}`}
                      value={task.expected}
                      maxLength={DRAFT_LIMITS.expected}
                      placeholder="Text the reply must contain"
                      aria-invalid={invalid(!task.expected.trim())}
                      aria-describedby={`${id}-expected-help`}
                      onChange={(e) => setTask(i, { expected: e.target.value })}
                    />
                  </div>
                </li>
              ))}
            </ol>
            <small id={`${id}-expected-help`} className="help">
              Checked as a case-insensitive substring of the assistant’s reply.
            </small>
            <button
              type="button"
              className="btn small"
              disabled={draft.tasks.length >= DRAFT_LIMITS.tasks}
              onClick={() => setDraft((d) => ({ ...d, tasks: [...d.tasks, emptyTask()] }))}
            >
              <I name="plus" size={14} /> Add task
            </button>
          </fieldset>
        </fieldset>
        {attempted && problems.length > 0 && (
          <ul ref={problemsRef} tabIndex={-1} className="problems" id={`${id}-problems`} aria-label="Fix before starting">
            {problems.map((p) => (
              <li key={p}>{p}</li>
            ))}
          </ul>
        )}
        {error && (
          <p role="alert" className="error">
            {error}
          </p>
        )}
        <div className="editorFoot">
          {full && canRun && (
            <span className="simulationNote" role="status">
              {activeCount} of {catalogue.limits.max_concurrent} runs active — wait for one to finish.
            </span>
          )}
          <button
            type="submit"
            className="btn primary"
            disabled={blocked}
            aria-describedby={attempted && problems.length ? `${id}-problems` : undefined}
          >
            <I name="play" size={14} /> {starting ? 'Starting…' : 'Start run'}
          </button>
        </div>
      </form>
    </section>
  )
}

function RunHistory({
  catalogue,
  runs,
  error,
  selectedId,
  select,
  polling,
  halt,
  resume,
}: {
  catalogue: SimulationCatalogue
  runs: Run[] | null
  error: string
  selectedId: string | null
  select: (id: string) => void
  polling: boolean
  halt: PollHalt
  resume: () => void
}) {
  const titleOf = (targetId: string) => catalogue.targets.find((t) => t.id === targetId)?.title ?? targetId
  return (
    <section className="panel simulationHistory" aria-labelledby="sim-history">
      <div className="panelHead">
        <div>
          <h2 id="sim-history">Run history</h2>
          <p>The latest twenty runs on this project. Simulated traffic only — never counted with production conversations.</p>
        </div>
        {polling && (
          <span className="pill warn" role="status">
            Updating
          </span>
        )}
      </div>
      {halt && (
        <div className={halt.reason === 'error' ? 'error pollHalt' : 'simulationNote pollHalt'} role="alert">
          <span>
            {halt.reason === 'error'
              ? `Status updates stopped: ${halt.message}`
              : 'Stopped checking for updates after a long wait. Active runs may still be progressing.'}
          </span>
          <button type="button" className="btn small" onClick={resume}>
            Check status
          </button>
        </div>
      )}
      {error && (
        <p role="alert" className="error">
          {error}
        </p>
      )}
      {runs === null ? (
        <p className="simulationNote">{error ? 'Run history is unavailable.' : 'Loading runs…'}</p>
      ) : runs.length === 0 ? (
        <p className="simulationNote">No runs yet on this project.</p>
      ) : (
        <ul className="runHistory">
          {runs.map((run) => {
            const outcomes = taskOutcomes(run)
            return (
              <li key={run.id}>
                <button
                  type="button"
                  className="historyRow"
                  aria-current={run.id === selectedId ? 'true' : undefined}
                  onClick={() => select(run.id)}
                >
                  <span className="historyMain">
                    <b>{run.scenario.name || 'Untitled scenario'}</b>
                    <small>
                      {titleOf(run.target_id)} · {outcomes.filter((o) => o === 'passed').length}/{outcomes.length} tasks ·{' '}
                      {run.turns.length} turn{run.turns.length === 1 ? '' : 's'}
                      {run.rerun_of ? ' · rerun' : ''}
                    </small>
                  </span>
                  <span className="historyMeta">
                    <StatusPill status={run.status} />
                    <small title={run.created_at}>{relativeTime(run.created_at)}</small>
                  </span>
                </button>
              </li>
            )
          })}
        </ul>
      )}
    </section>
  )
}

function RunDetail({
  run,
  error,
  catalogue,
  canRun,
  canAnalytics,
  cancelling,
  cancel,
  rerunning,
  rerun,
  full,
  select,
  close,
}: {
  run: Run | null
  error: string
  catalogue: SimulationCatalogue
  canRun: boolean
  canAnalytics: boolean
  cancelling: boolean
  cancel: (run: Run) => void
  rerunning: boolean
  rerun: (run: Run) => void
  full: boolean
  select: (id: string) => void
  close: () => void
}) {
  const heading = useRef<HTMLHeadingElement>(null)
  const runId = run?.id
  useEffect(() => {
    heading.current?.focus()
  }, [runId])
  if (!run)
    return (
      <section className="panel simulationDetail" aria-label="Run detail">
        {error ? (
          <p role="alert" className="error">
            {error}
          </p>
        ) : (
          <p role="status" className="simulationNote">
            Loading run…
          </p>
        )}
      </section>
    )
  const metrics = runMetrics(run)
  const outcomes = taskOutcomes(run)
  const target = catalogue.targets.find((t) => t.id === run.target_id)
  const tokens = (n: number | null) => (n === null ? 'Unknown' : n.toLocaleString())
  const duration = formatDuration(run)
  const rerunBlocked = !target
    ? 'Its target is no longer registered.'
    : !target.available
      ? `${target.title} cannot run now.`
      : full
        ? 'Wait for an active run to finish.'
        : '' 
  return (
    <section className="panel simulationDetail" aria-labelledby="sim-detail">
      <div className="panelHead">
        <div>
          <p className="eyebrow">Run {run.id.slice(0, 8)}</p>
          <h2 id="sim-detail" ref={heading} tabIndex={-1}>
            {run.scenario.name || 'Untitled scenario'} <StatusPill status={run.status} />
          </h2>
          <p>
            {target ? target.title : <span className="mono">{run.target_id}</span>} · started{' '}
            {run.created_at ? new Date(run.created_at).toLocaleString() : '—'}
            {run.finished_at ? ` · finished ${new Date(run.finished_at).toLocaleString()}` : ''}
            {duration ? ` · took ${duration}` : ''}
          </p>
          <p className="runLineage">
            {run.scenario_version && (
              <span title="Digest of the scenario snapshot this run executed">
                Scenario version <span className="mono">{run.scenario_version}</span>
              </span>
            )}
            {run.rerun_of && (
              <span>
                {' '}
                · Rerun of{' '}
                <button type="button" className="linkButton mono" onClick={() => select(run.rerun_of!)}>
                  {run.rerun_of.slice(0, 8)}
                </button>
              </span>
            )}
          </p>
        </div>
        <div className="detailActions">
          {canRun && !isTerminal(run) && (
            <button type="button" className="btn danger small" disabled={cancelling} onClick={() => cancel(run)}>
              {cancelling ? 'Cancelling…' : 'Cancel run'}
            </button>
          )}
          {canRun && isTerminal(run) && (
            <button
              type="button"
              className="btn small"
              disabled={rerunning || rerunBlocked !== ''}
              title={rerunBlocked || 'Start a new run from this run’s recorded scenario'}
              onClick={() => rerun(run)}
            >
              <I name="reload" size={14} /> {rerunning ? 'Starting…' : 'Rerun'}
            </button>
          )}
          {canAnalytics && (
            <a className="btn small" href={runsInAnalytics(run.target_id)}>
              Target runs in Analytics
            </a>
          )}
          <button type="button" className="btn small" onClick={close}>
            Close
          </button>
        </div>
      </div>
      {error && (
        <p role="alert" className="error">
          Latest status unavailable: {error}
        </p>
      )}
      {run.status === 'error' && (
        <p role="alert" className="error">
          {run.error ?? 'The run ended with an error the project did not describe.'}
        </p>
      )}
      {run.status !== 'error' && run.error && <p className="error">{run.error}</p>}
      {run.outcome === 'turn_limit' && (
        <p role="status" className="simulationNote turnLimit">
          <b>Out of turns.</b> The turn budget of {run.max_turns} ran out before every task passed; the run did not
          error.
        </p>
      )}
      <div className="metrics simulationMetrics">
        <article>
          <small>Tasks passed</small>
          <b>
            {metrics.tasksPassed}/{metrics.tasks}
          </b>
          <span>by expected-text check</span>
        </article>
        <article>
          <small>Turns</small>
          <b>
            {metrics.turns}/{run.max_turns}
          </b>
          <span>used of the limit</span>
        </article>
        <article>
          <small>Target latency</small>
          <b>{formatLatency(metrics.meanLatencyMs)}</b>
          <span>
            {metrics.totalLatencyMs !== null
              ? `mean per reply · ${formatLatency(metrics.totalLatencyMs)} total`
              : metrics.turns
                ? 'not reported'
                : 'no turns yet'}
          </span>
        </article>
        <article>
          <small>Target tokens in / out</small>
          <b>
            {metrics.inputTokens === null ? '—' : metrics.inputTokens.toLocaleString()} /{' '}
            {metrics.outputTokens === null ? '—' : metrics.outputTokens.toLocaleString()}
          </b>
          <span>
            {metrics.inputTokens === null && metrics.outputTokens === null
              ? 'not reported by the target'
              : metrics.tokensPartial
                ? 'some turns unreported'
                : 'reported by the target'}
          </span>
        </article>
        <article>
          <small>Tool calls</small>
          <b>{metrics.toolCalls}</b>
          <span>made by the target</span>
        </article>
      </div>
      <p className="simulationNote metricsHelp">
        Latency and tokens measure the target’s replies only. Generating the simulated user’s messages can use a model
        too; those calls are not reported here, so this is not the run’s total spend.
      </p>
      <div className="detailGrid">
        <div>
          <h3>Tasks</h3>
          <ol className="outcomes">
            {run.scenario.tasks.map((task, i) => (
              <li key={i}>
                <div>
                  <b>
                    {i + 1}. {task.goal}
                  </b>
                  <small>
                    Expects <q>{task.expected}</q>
                  </small>
                </div>
                <span className={`pill ${OUTCOME[outcomes[i]][1]}`}>{OUTCOME[outcomes[i]][0]}</span>
              </li>
            ))}
          </ol>
          <h3>Persona</h3>
          <p className="persona">{run.scenario.persona || '—'}</p>
        </div>
        <div>
          <h3>Transcript</h3>
          {run.turns.length === 0 ? (
            <p className="simulationNote">{isTerminal(run) ? 'No turns were recorded.' : 'Waiting for the first turn…'}</p>
          ) : (
            <ol className="transcript">
              {run.turns.map((turn, i) => (
                <TurnView key={i} position={i + 1} turn={turn} tokens={tokens} />
              ))}
            </ol>
          )}
        </div>
      </div>
    </section>
  )
}

/** One exchange. Turns are numbered by their place in the transcript; `task_index` is zero-based. */
function TurnView({ position, turn, tokens }: { position: number; turn: Turn; tokens: (n: number | null) => string }) {
  return (
    <li className="turn">
      <div className="turnHead">
        <b>Turn {position}</b>
        <span className="mono">task {turn.task_index + 1}</span>
        <span className={`pill ${turn.passed ? 'ok' : ''}`}>{turn.passed ? 'Check passed' : 'Check not met'}</span>
        <span className="turnStats" title="Measured on the target’s reply only">
          target {formatLatency(turn.latency_ms)} · in {tokens(turn.input_tokens)} · out {tokens(turn.output_tokens)}
        </span>
      </div>
      <div className="message user">
        <small>Simulated user</small>
        <p>{turn.user}</p>
      </div>
      <div className="message assistant">
        <small>Target</small>
        <p>{turn.assistant}</p>
      </div>
      {turn.tool_calls.length > 0 && (
        <div className="tools" aria-label="Tool calls">
          {turn.tool_calls.map((call, i) => (
            <span key={i} className="toolChip">
              {call.name}
            </span>
          ))}
        </div>
      )}
    </li>
  )
}
