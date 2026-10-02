import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import Form from '@rjsf/core'
import validator from '@rjsf/validator-ajv8'
import {
  allows,
  WORKFLOWS_MANAGE,
  WORKFLOWS_READ,
  WORKFLOWS_RUN,
  type Permissions,
} from '../permissions'
import { useDialogFocus } from '../console/useDialogFocus'
import { I } from '../console/Icons'
import { workflowApi } from './api'
import { ConfigForm, editableSchema, fixedBindings } from './ConfigForm'
import {
  isPending,
  normalizeWorkflow,
  runBlockedWhileDisabled,
  type RunResult,
  type TimeseriesResponse,
  type Workflow,
  type WorkflowConfig,
  type WorkflowDescriptor,
  type WorkflowRun,
} from './types'
import {
  aggregateWindow,
  countFailing,
  formatRate,
  rateColor,
  relativeTime,
  successRate,
} from './format'
import './workflows.css'

const message = (e: unknown) => (e instanceof Error ? e.message : String(e))
/** How often a background run the dialog started is asked for its status. */
const POLL_MS = 2_000
/** How often an open Runs tab re-reads the history, so runs started elsewhere show up. */
export const RUNS_REFRESH_MS = 10_000

export function WorkflowsPage({
  projects,
  project: preferred,
  permissions,
  pollMs = POLL_MS,
}: {
  projects: string[]
  /** The console's current project; the picker only appears when several are eligible. */
  project?: string
  permissions?: Permissions
  pollMs?: number
}) {
  const eligible = projects.filter((p) =>
    allows(permissions, WORKFLOWS_READ, p),
  )
  const [selected, setSelected] = useState(
    () => new URLSearchParams(location.search).get('project') ?? '',
  )
  const [refresh, setRefresh] = useState(0)
  const project = eligible.includes(selected) ? selected : preferred && eligible.includes(preferred) ? preferred : (eligible[0] ?? '')
  return (
    <main className="workflowsPage">
      <header>
        <div>
          <p className="eyebrow">Project · Workflows</p>
          <h1>Workflows</h1>
          <p>
            Automations this project runs: configure them, inspect their runs,
            and start the manual ones.
          </p>
        </div>
        <div className="headActions">
          <button className="btn" onClick={() => setRefresh((n) => n + 1)}>
            <I name="reload" size={16} /> Refresh
          </button>
          {eligible.length > 1 && (
            <select
              aria-label="Workflow project"
              value={project}
              onChange={(e) => setSelected(e.target.value)}
            >
              {eligible.map((p) => (
                <option key={p}>{p}</option>
              ))}
            </select>
          )}
        </div>
      </header>
      {project ? (
        <WorkflowList
          key={project}
          project={project}
          refresh={refresh}
          manage={allows(permissions, WORKFLOWS_MANAGE, project)}
          run={allows(permissions, WORKFLOWS_RUN, project)}
          pollMs={pollMs}
        />
      ) : (
        <p className="empty">No projects with workflow access.</p>
      )}
    </main>
  )
}

type Sort = 'name' | 'last_run' | 'rate24' | 'rate7'

export function workflowRows(
  workflows: Workflow[],
  query: string,
  filter: string,
  sort: Sort,
  descending: boolean,
): Workflow[] {
  const q = query.trim().toLowerCase()
  const value = (b: Workflow) =>
    sort === 'name'
      ? b.title.toLowerCase()
      : sort === 'last_run'
        ? Date.parse(b.stats.last_run_at ?? '') || 0
        : (successRate(b.stats[sort === 'rate24' ? 'window_24h' : 'window_7d'])
            .rate ?? -1)
  return workflows
    .filter(
      (b) =>
        !q ||
        `${b.title} ${b.description} ${b.triggers.join(' ')}`
          .toLowerCase()
          .includes(q),
    )
    .filter((b) =>
      filter === 'enabled'
        ? b.enabled
        : filter === 'disabled'
          ? !b.enabled
          : filter === 'failing'
            ? (successRate(b.stats.window_24h).rate ?? 1) < 0.7
            : true,
    )
    .sort(
      (a, b) =>
        (value(a) < value(b) ? -1 : value(a) > value(b) ? 1 : 0) *
        (descending ? -1 : 1),
    )
}

/** Pill tone for a rate band or a run status; '' is the neutral grey pill. */
const TONE: Record<string, string> = {
  success: 'ok',
  approved: 'ok',
  warning: 'warn',
  pending: 'warn',
  rejected_by_user: 'warn',
  queued: 'warn',
  running: 'warn',
  danger: 'bad',
  failed: 'bad',
}
const tone = (key: string | null | undefined) => TONE[key ?? ''] ?? ''

const RANGES = ['24h', '7d', '30d'] as const
const FILTERS = [
  ['all', 'All'],
  ['enabled', 'Enabled'],
  ['disabled', 'Disabled'],
  ['failing', 'Failing'],
] as const
const COLUMNS = [
  ['name', 'Workflow'],
  ['triggers', 'Triggers'],
  ['enabled', 'Enabled'],
  ['status', 'Last status'],
  ['last_run', 'Last run'],
  ['rate24', '24h'],
  ['rate7', '7d'],
  ['actions', ''],
] as const
const SORTABLE: readonly string[] = ['name', 'last_run', 'rate24', 'rate7']

function WorkflowList({
  project,
  refresh,
  manage,
  run,
  pollMs,
}: {
  project: string
  refresh: number
  manage: boolean
  run: boolean
  pollMs: number
}) {
  const api = useMemo(() => workflowApi(project), [project])
  const [workflows, setWorkflows] = useState<Workflow[] | null>(null),
    [error, setError] = useState(''),
    [reload, setReload] = useState(0)
  const [query, setQuery] = useState(''),
    [filter, setFilter] = useState('all'),
    [sort, setSort] = useState<Sort>('name'),
    [descending, setDescending] = useState(false)
  const [range, setRange] = useState<(typeof RANGES)[number]>('7d'),
    [series, setSeries] = useState<TimeseriesResponse | null>(null),
    [trendError, setTrendError] = useState('')
  const [editor, setEditor] = useState<{
      workflow: Workflow
      mode: 'config' | 'run'
    } | null>(null),
    [pending, setPending] = useState<string[]>([])
  useEffect(() => {
    const controller = new AbortController()
    const load = () =>
      api<WorkflowDescriptor[]>('', 'GET', undefined, controller.signal)
        .then((listed) => {
          setWorkflows(listed.map(normalizeWorkflow))
          setError('')
        })
        .catch((e) => {
          if (!controller.signal.aborted) setError(message(e))
        })
    void load()
    const timer = setInterval(load, 30_000)
    return () => {
      controller.abort()
      clearInterval(timer)
    }
  }, [api, refresh, reload])
  useEffect(() => {
    const controller = new AbortController()
    const load = () =>
      api<TimeseriesResponse>(
        `/timeseries?range=${range}`,
        'GET',
        undefined,
        controller.signal,
      )
        .then((s) => {
          setSeries(s)
          setTrendError('')
        })
        .catch((e) => {
          if (!controller.signal.aborted) setTrendError(message(e))
        })
    setSeries(null)
    void load()
    const timer = setInterval(load, 30_000)
    return () => {
      controller.abort()
      clearInterval(timer)
    }
  }, [api, range, refresh, reload])
  const toggle = async (workflow: Workflow) => {
    setPending((p) => [...p, workflow.id])
    try {
      await api(`/${encodeURIComponent(workflow.id)}/enabled`, 'PUT', {
        enabled: !workflow.enabled,
      })
      setReload((n) => n + 1)
    } catch (e) {
      setError(message(e))
    } finally {
      setPending((p) => p.filter((id) => id !== workflow.id))
    }
  }
  const sorted = workflowRows(workflows ?? [], query, filter, sort, descending)
  const sortBy = (key: Sort) => {
    if (sort === key) setDescending((d) => !d)
    else {
      setSort(key)
      setDescending(false)
    }
  }
  const enabled = workflows?.filter((b) => b.enabled).length ?? 0
  const day = workflows
    ? successRate(aggregateWindow(workflows, 'window_24h'))
    : null
  const week = workflows
    ? successRate(aggregateWindow(workflows, 'window_7d'))
    : null
  const percent = (r: { rate: number | null } | null) =>
    r?.rate == null ? '—' : `${Math.round(r.rate * 100)}%`
  return (
    <>
      {error && (
        <p role="alert" className="error">
          {error}
        </p>
      )}
      <div className="metrics">
        <article>
          <small>Workflows</small>
          <b>{workflows ? workflows.length : '—'}</b>
          <span>registered by the project</span>
        </article>
        <article>
          <small>Enabled</small>
          <b>{workflows ? enabled : '—'}</b>
          <span>
            {workflows ? `${workflows.length - enabled} switched off` : ' '}
          </span>
        </article>
        <article>
          <small>Failing</small>
          <b>{workflows ? countFailing(workflows) : '—'}</b>
          <span>under 70% success in 24h</span>
        </article>
        <article>
          <small>24h success</small>
          <b>{percent(day)}</b>
          <span>{day ? `${day.volume} runs` : ' '}</span>
        </article>
        <article>
          <small>7d success</small>
          <b>{percent(week)}</b>
          <span>{week ? `${week.volume} runs` : ' '}</span>
        </article>
      </div>
      <section className="panel">
        <div className="panelHead">
          <div>
            <h2>Success rate</h2>
            <p>Share of runs that succeeded, per bucket.</p>
          </div>
          <div className="segments" role="group" aria-label="Trend range">
            {RANGES.map((r) => (
              <button
                key={r}
                type="button"
                aria-pressed={range === r}
                onClick={() => setRange(r)}
              >
                {r}
              </button>
            ))}
          </div>
        </div>
        {trendError && (
          <p role="alert" className="error">
            {trendError}
          </p>
        )}
        {series && (
          <div
            className="workflowTrend"
            aria-label="Workflow success rate trend"
          >
            <TrendChart series={series} />
            {series.buckets.every((b) => b.successful + b.failed === 0) && (
              <p>No runs in this period.</p>
            )}
          </div>
        )}
      </section>
      <section className="panel">
        <div className="panelHead">
          <div>
            <h2>All workflows</h2>
          </div>
          <div className="workflowFilters">
            <input
              type="search"
              aria-label="Search workflows"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search workflows…"
            />
            <div className="chips" role="group" aria-label="Status">
              {FILTERS.map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  className="chip"
                  aria-pressed={filter === key}
                  onClick={() => setFilter(key)}
                >
                  {label}
                </button>
              ))}
            </div>
          </div>
        </div>
        {!workflows ? (
          <p role="status" className="workflowNote">
            {error
              ? 'Unable to load workflows. Use Refresh to retry.'
              : 'Loading workflows…'}
          </p>
        ) : (
          <div className="workflowTable">
            <table>
              <thead>
                <tr>
                  {COLUMNS.map(([key, label]) => (
                    <th
                      key={key}
                      className={key === 'actions' ? 'actions' : undefined}
                      aria-sort={
                        sort === key
                          ? descending
                            ? 'descending'
                            : 'ascending'
                          : undefined
                      }
                    >
                      {SORTABLE.includes(key) ? (
                        <button
                          type="button"
                          className="sortButton"
                          onClick={() => sortBy(key as Sort)}
                        >
                          {label}
                          {sort === key && (
                            <span aria-hidden="true">
                              {descending ? '↓' : '↑'}
                            </span>
                          )}
                        </button>
                      ) : key === 'actions' ? (
                        <span className="visuallyHidden">Actions</span>
                      ) : (
                        label
                      )}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {sorted.map((workflow) => (
                  <tr key={workflow.id}>
                    <td className="nameCell">
                      <div>
                        <b>{workflow.title}</b>
                        {workflow.production !== null && (
                          <span
                            className={`pill ${workflow.production ? 'ok' : ''}`}
                          >
                            {workflow.production ? 'Production' : 'Test'}
                          </span>
                        )}
                        {workflow.capabilities.execution === 'background' && (
                          <span className="pill">Background</span>
                        )}
                      </div>
                      {workflow.description && <p>{workflow.description}</p>}
                    </td>
                    <td>
                      <div className="triggers">
                        {workflow.triggers.map((t) => (
                          <span key={t} className="trigger">
                            {t}
                          </span>
                        ))}
                      </div>
                    </td>
                    <td>
                      <input
                        type="checkbox"
                        className="switch"
                        aria-label={`Enable ${workflow.title}`}
                        checked={workflow.enabled}
                        disabled={!manage || pending.includes(workflow.id)}
                        onChange={() => void toggle(workflow)}
                      />
                    </td>
                    <td>
                      <span
                        className={`pill ${tone(workflow.stats.last_status)}`}
                      >
                        {workflow.stats.last_status ?? '—'}
                      </span>
                    </td>
                    <td
                      className="lastRun"
                      title={workflow.stats.last_run_at ?? 'Never run'}
                    >
                      {relativeTime(workflow.stats.last_run_at)}
                    </td>
                    {(['window_24h', 'window_7d'] as const).map((w) => (
                      <td key={w}>
                        <span
                          className={`pill ${tone(rateColor(successRate(workflow.stats[w]).rate))}`}
                        >
                          {formatRate(successRate(workflow.stats[w]))}
                        </span>
                      </td>
                    ))}
                    <td className="actions">
                      <div>
                        <button
                          type="button"
                          className="btn small"
                          onClick={() => setEditor({ workflow, mode: 'config' })}
                        >
                          {manage ? 'Configure' : 'View'}{' '}
                          <span className="visuallyHidden">
                            {workflow.title}
                          </span>
                        </button>
                        <button
                          type="button"
                          className="btn small"
                          disabled={
                            !run ||
                            !workflow.capabilities.manual_run ||
                            runBlockedWhileDisabled(workflow)
                          }
                          title={
                            !workflow.capabilities.manual_run
                              ? 'Runs from its trigger; cannot be run manually'
                              : !run
                                ? 'Workflow run permission required'
                                : runBlockedWhileDisabled(workflow)
                                  ? 'Enable the workflow to run it'
                                  : 'Run now'
                          }
                          onClick={() => setEditor({ workflow, mode: 'run' })}
                        >
                          Run{' '}
                          <span className="visuallyHidden">
                            {workflow.title}
                          </span>
                        </button>
                      </div>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            {sorted.length === 0 && (
              <p className="workflowNote">No workflows match.</p>
            )}
          </div>
        )}
      </section>
      {editor && (
        <WorkflowEditor
          key={`${editor.workflow.id}:${editor.mode}`}
          project={project}
          {...editor}
          manage={manage}
          run={run}
          pollMs={pollMs}
          close={() => setEditor(null)}
          saved={() => setReload((n) => n + 1)}
        />
      )}
    </>
  )
}

const CHART_H = 150,
  CHART_TOP = 8,
  CHART_BASE = 128,
  LABEL_Y = 144

/** Success rate per bucket as thin bars; a bucket without runs is drawn as a stub. */
function TrendChart({ series }: { series: TimeseriesResponse }) {
  const host = useRef<HTMLDivElement>(null)
  const [width, setWidth] = useState(1000)
  useEffect(() => {
    const el = host.current
    if (!el || typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(([entry]) => {
      const w = Math.floor(entry.contentRect.width)
      if (w > 0) setWidth(w)
    })
    observer.observe(el)
    return () => observer.disconnect()
  }, [])
  const buckets = series.buckets,
    n = buckets.length
  const gap = n > 40 ? 3 : n > 20 ? 6 : 10
  const bar = n ? Math.max(2, (width - gap * (n - 1)) / n) : 0
  const step = n <= 8 ? 1 : Math.ceil(n / 6)
  const labelled = (i: number) => i === 0 || i === n - 1 || i % step === 0
  const label = (iso: string) =>
    series.bucket_seconds < 86_400
      ? new Date(iso).toLocaleTimeString([], {
          hour: '2-digit',
          minute: '2-digit',
        })
      : new Date(iso).toLocaleDateString(undefined, {
          month: 'short',
          day: 'numeric',
        })
  const plot = CHART_BASE - CHART_TOP
  return (
    <div ref={host} className="trendChart">
      <svg
        width={width}
        height={CHART_H}
        viewBox={`0 0 ${width} ${CHART_H}`}
        role="img"
        aria-hidden={n === 0}
      >
        {[0.25, 0.5, 0.75, 1].map((p) => (
          <line
            key={p}
            className="grid"
            x1={0}
            x2={width}
            y1={CHART_BASE - p * plot}
            y2={CHART_BASE - p * plot}
          />
        ))}
        {buckets.map((b, i) => {
          const { rate, volume } = successRate(b)
          const x = i * (bar + gap)
          const h = rate === null ? 0 : Math.max(2, rate * plot)
          const title = `${new Date(b.start).toLocaleString()}: ${formatRate({ rate, volume })}`
          return (
            <g key={b.start}>
              {rate === null ? (
                <rect
                  className="stub"
                  x={x}
                  y={CHART_BASE - 2}
                  width={bar}
                  height={2}
                  rx={1}
                >
                  <title>{title}</title>
                </rect>
              ) : (
                <rect
                  className="bar"
                  x={x}
                  y={CHART_BASE - h}
                  width={bar}
                  height={h}
                  rx={Math.min(4, bar / 2)}
                >
                  <title>{title}</title>
                </rect>
              )}
              {labelled(i) && (
                <text
                  className="label"
                  x={x + bar / 2}
                  y={LABEL_Y}
                  textAnchor={
                    n > 1 && i === n - 1
                      ? 'end'
                      : n > 1 && i === 0
                        ? 'start'
                        : 'middle'
                  }
                >
                  {label(b.start)}
                </text>
              )}
            </g>
          )
        })}
      </svg>
    </div>
  )
}

function WorkflowEditor({
  project,
  workflow,
  mode,
  manage,
  run,
  pollMs,
  close,
  saved,
}: {
  project: string
  workflow: Workflow
  mode: 'config' | 'run'
  manage: boolean
  run: boolean
  pollMs: number
  close: () => void
  saved: () => void
}) {
  const api = useMemo(() => workflowApi(project), [project]),
    base = `/${encodeURIComponent(workflow.id)}`
  const [config, setConfig] = useState<WorkflowConfig | null>(null),
    [savedConfig, setSavedConfig] = useState<WorkflowConfig | null>(null),
    [runs, setRuns] = useState<WorkflowRun[] | null>(null),
    [tab, setTab] = useState('configuration'),
    [fixedOpen, setFixedOpen] = useState(false)
  const [params, setParams] = useState<Record<string, unknown>>({}),
    [result, setResult] = useState<RunResult | null>(null),
    [error, setError] = useState(''),
    [runsError, setRunsError] = useState(''),
    [pollError, setPollError] = useState(''),
    [poll, setPoll] = useState(0),
    [cancelling, setCancelling] = useState(''),
    [busy, setBusy] = useState(false)
  const focus = useDialogFocus(true)
  // Every edit lands in the draft; nothing persists until Save. The indicator, Reset and the
  // close guard all read this one comparison against the last persisted values.
  const dirty =
    config !== null && JSON.stringify(config) !== JSON.stringify(savedConfig)
  const dismiss = useCallback(() => {
    if (busy) return
    if (dirty && !window.confirm('Discard unsaved changes?')) return
    close()
  }, [busy, dirty, close])
  useEffect(() => {
    const escape = (e: KeyboardEvent) => {
      if (e.key === 'Escape') dismiss()
    }
    addEventListener('keydown', escape)
    return () => removeEventListener('keydown', escape)
  }, [dismiss])
  const loadRuns = useCallback(
    (signal?: AbortSignal) =>
      api<WorkflowRun[]>(`${base}/runs?limit=20`, 'GET', undefined, signal)
        .then((listed) => {
          setRuns(listed)
          setRunsError('')
        })
        .catch((e) => {
          if (!signal?.aborted) setRunsError(message(e))
        }),
    [api, base],
  )
  useEffect(() => {
    if (mode !== 'config') return
    const controller = new AbortController()
    api<WorkflowConfig>(`${base}/config`, 'GET', undefined, controller.signal)
      .then((loaded) => {
        setConfig(loaded)
        setSavedConfig(loaded)
      })
      .catch((e) => {
        if (!controller.signal.aborted) setError(message(e))
      })
    void loadRuns(controller.signal)
    return () => controller.abort()
  }, [api, base, mode, loadRuns])
  useEffect(() => {
    if (mode !== 'config' || tab !== 'runs') return
    const controller = new AbortController()
    void loadRuns(controller.signal)
    const timer = setInterval(() => void loadRuns(controller.signal), RUNS_REFRESH_MS)
    return () => {
      controller.abort()
      clearInterval(timer)
    }
  }, [mode, tab, loadRuns])
  useEffect(() => {
    if (!busy) return
    const leaving = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = '' }
    addEventListener('beforeunload', leaving)
    return () => removeEventListener('beforeunload', leaving)
  }, [busy])
  // A background run answers with a queued run: ask for its status until it is terminal. A failed
  // poll stops polling and says so; "Check status" resumes it.
  useEffect(() => {
    if (!result || !isPending(workflow, result)) return
    const controller = new AbortController()
    const timer = setTimeout(() => {
      api<WorkflowRun>(
        `${base}/runs/${encodeURIComponent(result.run_id)}`,
        'GET',
        undefined,
        controller.signal,
      )
        .then((latest) => {
          const next = { ...latest, run_id: latest.id }
          setPollError('')
          setResult(next)
          if (!isPending(workflow, next)) saved()
        })
        .catch((e) => {
          if (!controller.signal.aborted) setPollError(message(e))
        })
    }, pollMs)
    return () => {
      controller.abort()
      clearTimeout(timer)
    }
  }, [api, base, workflow, result, poll, pollMs, saved])
  const cancel = async (runId: string) => {
    setCancelling(runId)
    setError('')
    try {
      const latest = await api<WorkflowRun>(
        `${base}/runs/${encodeURIComponent(runId)}/cancel`,
        'POST',
      )
      if (result?.run_id === runId) setResult({ ...latest, run_id: latest.id })
      if (mode === 'config') void loadRuns()
      saved()
    } catch (e) {
      setError(message(e))
    } finally {
      setCancelling('')
    }
  }
  const submit = async () => {
    if (busy || (mode === 'run' ? !run : !manage || !config)) return
    setBusy(true)
    setError('')
    try {
      if (mode === 'run')
        setResult(await api<RunResult>(`${base}/run`, 'POST', { params }))
      else {
        const editable = editableSchema(workflow.config_schema)
        await api(`${base}/config`, 'PUT', {
          ...config,
          config: Object.fromEntries(
            Object.entries(config!.config).filter(
              ([key]) => key in (editable.properties ?? {}),
            ),
          ),
        })
        close()
      }
      saved()
    } catch (e) {
      setError(
        mode === 'run'
          ? `Run request failed. Check Runs before retrying; the workflow may still be executing. ${message(e)}`
          : message(e),
      )
    } finally {
      setBusy(false)
    }
  }
  const pending = result !== null && isPending(workflow, result)
  const canCancel = (r: { cancellable?: boolean }) =>
    run && workflow.capabilities.cancel && r.cancellable !== false
  return (
    <div
      className="workflowOverlay"
      onClick={(e) => {
        if (e.target === e.currentTarget) dismiss()
      }}
    >
      <section
        ref={focus}
        tabIndex={-1}
        role="dialog"
        aria-modal="true"
        aria-label={`${mode === 'run' ? 'Run' : 'Configure'} ${workflow.title}`}
        className="workflowEditor"
      >
        <div className="editorHead">
          <div>
            <p className="eyebrow">{mode === 'run' ? 'Run workflow' : 'Workflow'}</p>
            <h2>
              {mode === 'run' ? 'Run' : 'Configure'} {workflow.title}
            </h2>
            {workflow.description && <p>{workflow.description}</p>}
          </div>
          <button type="button" className="btn" disabled={busy} onClick={dismiss}>
            Close
          </button>
        </div>
        {error && (
          <p role="alert" className="error">
            {error}
          </p>
        )}
        {busy && (
          <p role="status" className="workflowNote">
            {mode === 'run'
              ? workflow.capabilities.execution === 'background'
                ? 'Starting the workflow…'
                : 'Workflow is running. Waiting for its result…'
              : 'Saving…'}
          </p>
        )}
        {mode === 'run' ? (
          result ? (
            <section className="runResult">
              <h3>
                <span className={`pill ${tone(result.status)}`}>
                  {result.status}
                </span>
                Result
              </h3>
              <p>{result.summary}</p>
              {pending && (
                <p role="status" className="workflowNote">
                  Running in the background. Closing this dialog does not stop
                  the run; its outcome appears under Runs.
                </p>
              )}
              {pollError && (
                <p role="alert" className="error">
                  Status unavailable: {pollError}
                </p>
              )}
              {result.error && (
                <p role="alert" className="error">
                  {result.error}
                </p>
              )}
              {pending && (
                <div className="editorActions">
                  {pollError && (
                    <button
                      type="button"
                      className="btn"
                      onClick={() => setPoll((n) => n + 1)}
                    >
                      Check status
                    </button>
                  )}
                  {canCancel(result) && (
                    <button
                      type="button"
                      className="btn"
                      disabled={cancelling !== ''}
                      onClick={() => void cancel(result.run_id)}
                    >
                      {cancelling ? 'Cancelling…' : 'Cancel run'}
                    </button>
                  )}
                </div>
              )}
            </section>
          ) : (
            <Form
              schema={workflow.run_params_schema ?? { type: 'object' }}
              validator={validator}
              formData={params}
              onChange={(e) => setParams(e.formData ?? {})}
              onSubmit={() => void submit()}
              disabled={busy || !run}
            >
              <div className="editorActions">
                <button
                  type="submit"
                  className="btn primary"
                  disabled={busy || !run}
                >
                  Run now
                </button>
              </div>
            </Form>
          )
        ) : (
          <>
            <div className="editorTabs">
              <div role="group" aria-label="Section">
                <button
                  type="button"
                  className="tab"
                  aria-pressed={tab === 'configuration'}
                  onClick={() => setTab('configuration')}
                >
                  Configuration
                </button>
                <button
                  type="button"
                  className="tab"
                  aria-pressed={tab === 'runs'}
                  onClick={() => setTab('runs')}
                >
                  Runs
                </button>
              </div>
              {config && (
                <label className="switchRow">
                  <span data-on={config.enabled ? 'true' : undefined}>
                    {config.enabled ? 'Enabled' : 'Disabled'}
                  </span>
                  <input
                    type="checkbox"
                    role="switch"
                    className="switch"
                    aria-label="Enabled"
                    aria-checked={config.enabled}
                    checked={config.enabled}
                    disabled={!manage || busy}
                    onChange={(e) =>
                      setConfig({ ...config, enabled: e.target.checked })
                    }
                  />
                </label>
              )}
            </div>
            {tab === 'runs' ? (
              <div className="editorBody runList">
                {runsError && (
                  <p role="alert" className="error">
                    {runsError}
                  </p>
                )}
                {runs === null ? (
                  <p className="workflowNote">
                    {runsError ? 'Run history unavailable.' : 'Loading runs…'}
                  </p>
                ) : runs.length === 0 ? (
                  <p className="workflowNote">No runs yet.</p>
                ) : (
                  runs.map((r) => {
                    const heading = (
                      <>
                        <span className={`pill ${tone(r.status)}`}>
                          {r.status}
                        </span>
                        <span className="mono">
                          {new Date(r.started_at).toLocaleString()}
                        </span>
                      </>
                    )
                    // Nothing to expand into: a plain row, not a disclosure that opens onto nothing.
                    if (!r.summary && !r.error && !(r.cancellable && canCancel(r)))
                      return (
                        <div key={r.id} className="runRow plain">
                          <div className="runHeading">{heading}</div>
                        </div>
                      )
                    return (
                      <details key={r.id} className="runRow">
                        <summary>{heading}</summary>
                        {r.summary && <p>{r.summary}</p>}
                        {r.error && <p className="error">{r.error}</p>}
                        {r.cancellable && canCancel(r) && (
                          <button
                            type="button"
                            className="btn small"
                            disabled={cancelling !== ''}
                            onClick={() => void cancel(r.id)}
                          >
                            {cancelling === r.id ? 'Cancelling…' : 'Cancel run'}
                          </button>
                        )}
                      </details>
                    )
                  })
                )}
              </div>
            ) : config ? (
              <>
                <div className="editorBody">
                  {workflow.config_schema.title && (
                    <div className="configIdentity">
                      <h3>{workflow.config_schema.title}</h3>
                      {workflow.config_schema.description && (
                        <p>{workflow.config_schema.description}</p>
                      )}
                    </div>
                  )}
                  <ConfigForm
                    id="workflowConfig"
                    schema={workflow.config_schema}
                    formData={config.config}
                    onChange={(data) => setConfig({ ...config, config: data })}
                    onSubmit={() => void submit()}
                    disabled={!manage || busy}
                  />
                  <FixedBindings
                    open={fixedOpen}
                    toggle={() => setFixedOpen((o) => !o)}
                    bindings={fixedBindings(workflow.config_schema, config.config)}
                  />
                </div>
                <div className="editorFoot">
                  <p role="status" aria-label="Draft state" data-dirty={dirty ? 'true' : undefined}>
                    {dirty ? 'Unsaved changes' : 'No changes'}
                  </p>
                  <button
                    type="button"
                    className="btn"
                    disabled={!manage || busy || !dirty}
                    onClick={() => setConfig(savedConfig)}
                  >
                    Reset
                  </button>
                  <button
                    type="submit"
                    form="workflowConfig"
                    className="btn primary"
                    disabled={!manage || busy}
                  >
                    Save configuration
                  </button>
                </div>
              </>
            ) : (
              <p className="workflowNote">
                {error
                  ? 'Configuration unavailable.'
                  : 'Loading configuration…'}
              </p>
            )}
          </>
        )}
      </section>
    </div>
  )
}

/** The `admin_editable: false` values, set in code: one disclosure, collapsed, no per-row tag. */
function FixedBindings({
  open,
  toggle,
  bindings,
}: {
  open: boolean
  toggle: () => void
  bindings: ReturnType<typeof fixedBindings>
}) {
  if (!bindings.length) return null
  return (
    <div className="fixedBindings">
      <button
        type="button"
        aria-expanded={open}
        aria-controls="fixedBindingsList"
        onClick={toggle}
      >
        <I name="chevron" size={14} />
        <h3>Fixed bindings</h3>
        <span>
          {bindings.length} {bindings.length === 1 ? 'value' : 'values'} set in code,
          read-only
        </span>
      </button>
      {open && (
        <dl id="fixedBindingsList">
          {bindings.map((binding) => (
            <div key={binding.key}>
              <dt>{binding.title}</dt>
              <dd aria-readonly="true">{binding.value}</dd>
            </div>
          ))}
        </dl>
      )}
    </div>
  )
}
