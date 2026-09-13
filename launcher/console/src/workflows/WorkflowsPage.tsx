import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import Form from '@rjsf/core'
import validator from '@rjsf/validator-ajv8'
import type { RJSFSchema } from '@rjsf/utils'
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
import type {
  BotConfig,
  BotRun,
  BotSummary,
  RunResult,
  TimeseriesResponse,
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

export function WorkflowsPage({
  projects,
  project: preferred,
  permissions,
}: {
  projects: string[]
  /** The console's current project; the picker only appears when several are eligible. */
  project?: string
  permissions?: Permissions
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
        />
      ) : (
        <p className="empty">No projects with workflow access.</p>
      )}
    </main>
  )
}

export function editableSchema(schema: RJSFSchema): RJSFSchema {
  const properties = Object.fromEntries(
    Object.entries(schema.properties ?? {}).filter(
      ([, property]) =>
        !property ||
        typeof property !== 'object' ||
        Reflect.get(property, 'admin_editable') !== false,
    ),
  )
  return {
    ...schema,
    properties,
    required: schema.required?.filter((key: string) => key in properties),
  }
}

type Sort = 'name' | 'last_run' | 'rate24' | 'rate7'
export function workflowRows(
  bots: BotSummary[],
  query: string,
  filter: string,
  sort: Sort,
  descending: boolean,
): BotSummary[] {
  const q = query.trim().toLowerCase()
  const value = (b: BotSummary) =>
    sort === 'name'
      ? b.name.toLowerCase()
      : sort === 'last_run'
        ? Date.parse(b.stats.last_run_at ?? '') || 0
        : (successRate(b.stats[sort === 'rate24' ? 'window_24h' : 'window_7d'])
            .rate ?? -1)
  return bots
    .filter(
      (b) =>
        !q ||
        `${b.name} ${b.description} ${b.triggers.join(' ')}`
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
}: {
  project: string
  refresh: number
  manage: boolean
  run: boolean
}) {
  const api = useMemo(() => workflowApi(project), [project])
  const [bots, setBots] = useState<BotSummary[] | null>(null),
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
      bot: BotSummary
      mode: 'config' | 'run'
    } | null>(null),
    [pending, setPending] = useState<string[]>([])
  useEffect(() => {
    const controller = new AbortController()
    const load = () =>
      api<BotSummary[]>('', 'GET', undefined, controller.signal)
        .then((b) => {
          setBots(b)
          setError('')
        })
        .catch((e) => {
          if (!controller.signal.aborted) setError(String(e))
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
          if (!controller.signal.aborted) setTrendError(String(e))
        })
    setSeries(null)
    void load()
    const timer = setInterval(load, 30_000)
    return () => {
      controller.abort()
      clearInterval(timer)
    }
  }, [api, range, refresh, reload])
  const toggle = async (bot: BotSummary) => {
    setPending((p) => [...p, bot.id])
    try {
      await api(`/${encodeURIComponent(bot.id)}/enabled`, 'PUT', {
        enabled: !bot.enabled,
      })
      setReload((n) => n + 1)
    } catch (e) {
      setError(String(e))
    } finally {
      setPending((p) => p.filter((id) => id !== bot.id))
    }
  }
  const sorted = workflowRows(bots ?? [], query, filter, sort, descending)
  const sortBy = (key: Sort) => {
    if (sort === key) setDescending((d) => !d)
    else {
      setSort(key)
      setDescending(false)
    }
  }
  const enabled = bots?.filter((b) => b.enabled).length ?? 0
  const day = bots ? successRate(aggregateWindow(bots, 'window_24h')) : null
  const week = bots ? successRate(aggregateWindow(bots, 'window_7d')) : null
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
          <b>{bots ? bots.length : '—'}</b>
          <span>registered by the project</span>
        </article>
        <article>
          <small>Enabled</small>
          <b>{bots ? enabled : '—'}</b>
          <span>{bots ? `${bots.length - enabled} switched off` : ' '}</span>
        </article>
        <article>
          <small>Failing</small>
          <b>{bots ? countFailing(bots) : '—'}</b>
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
        {!bots ? (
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
                {sorted.map((bot) => (
                  <tr key={bot.id}>
                    <td className="nameCell">
                      <div>
                        <b>{bot.name}</b>
                        <span className={`pill ${bot.production ? 'ok' : ''}`}>
                          {bot.production ? 'Production' : 'Test'}
                        </span>
                      </div>
                      {bot.description && <p>{bot.description}</p>}
                    </td>
                    <td>
                      <div className="triggers">
                        {bot.triggers.map((t) => (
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
                        aria-label={`Enable ${bot.name}`}
                        checked={bot.enabled}
                        disabled={!manage || pending.includes(bot.id)}
                        onChange={() => void toggle(bot)}
                      />
                    </td>
                    <td>
                      <span className={`pill ${tone(bot.stats.last_status)}`}>
                        {bot.stats.last_status ?? '—'}
                      </span>
                    </td>
                    <td
                      className="lastRun"
                      title={bot.stats.last_run_at ?? 'Never run'}
                    >
                      {relativeTime(bot.stats.last_run_at)}
                    </td>
                    {(['window_24h', 'window_7d'] as const).map((w) => (
                      <td key={w}>
                        <span
                          className={`pill ${tone(rateColor(successRate(bot.stats[w]).rate))}`}
                        >
                          {formatRate(successRate(bot.stats[w]))}
                        </span>
                      </td>
                    ))}
                    <td className="actions">
                      <div>
                        <button
                          type="button"
                          className="btn small"
                          onClick={() => setEditor({ bot, mode: 'config' })}
                        >
                          {manage ? 'Configure' : 'View'}{' '}
                          <span className="visuallyHidden">{bot.name}</span>
                        </button>
                        <button
                          type="button"
                          className="btn small"
                          disabled={!run || bot.run_params_schema === null}
                          title={
                            bot.run_params_schema === null
                              ? 'Runs from its trigger; cannot be run manually'
                              : !run
                                ? 'Workflow run permission required'
                                : 'Run now'
                          }
                          onClick={() => setEditor({ bot, mode: 'run' })}
                        >
                          Run{' '}
                          <span className="visuallyHidden">{bot.name}</span>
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
          key={`${editor.bot.id}:${editor.mode}`}
          project={project}
          {...editor}
          manage={manage}
          run={run}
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
  bot,
  mode,
  manage,
  run,
  close,
  saved,
}: {
  project: string
  bot: BotSummary
  mode: 'config' | 'run'
  manage: boolean
  run: boolean
  close: () => void
  saved: () => void
}) {
  const api = useMemo(() => workflowApi(project), [project]),
    base = `/${encodeURIComponent(bot.id)}`
  const [config, setConfig] = useState<BotConfig | null>(null),
    [runs, setRuns] = useState<BotRun[] | null>(null),
    [tab, setTab] = useState('configuration')
  const [params, setParams] = useState<Record<string, unknown>>({}),
    [result, setResult] = useState<RunResult | null>(null),
    [error, setError] = useState(''),
    [runsError, setRunsError] = useState(''),
    [busy, setBusy] = useState(false)
  const focus = useDialogFocus(true)
  const dismiss = useCallback(() => {
    if (!busy) close()
  }, [busy, close])
  useEffect(() => {
    const escape = (e: KeyboardEvent) => {
      if (e.key === 'Escape') dismiss()
    }
    addEventListener('keydown', escape)
    return () => removeEventListener('keydown', escape)
  }, [dismiss])
  useEffect(() => {
    if (mode !== 'config') return
    const controller = new AbortController()
    api<BotConfig>(`${base}/config`, 'GET', undefined, controller.signal)
      .then(setConfig)
      .catch((e) => {
        if (!controller.signal.aborted) setError(String(e))
      })
    api<BotRun[]>(`${base}/runs?limit=20`, 'GET', undefined, controller.signal)
      .then(setRuns)
      .catch((e) => {
        if (!controller.signal.aborted) setRunsError(String(e))
      })
    return () => controller.abort()
  }, [api, base, mode])
  useEffect(() => {
    if (!busy) return
    const leaving = (event: BeforeUnloadEvent) => { event.preventDefault(); event.returnValue = '' }
    addEventListener('beforeunload', leaving)
    return () => removeEventListener('beforeunload', leaving)
  }, [busy])
  const submit = async () => {
    if (busy || (mode === 'run' ? !run : !manage || !config)) return
    setBusy(true)
    setError('')
    try {
      if (mode === 'run')
        setResult(await api<RunResult>(`${base}/run`, 'POST', { params }))
      else {
        const editable = editableSchema(bot.config_schema)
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
      setError(mode === 'run' ? `Run request failed. Check Runs before retrying; the workflow may still be executing. ${String(e)}` : String(e))
    } finally {
      setBusy(false)
    }
  }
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
        aria-label={`${mode === 'run' ? 'Run' : 'Configure'} ${bot.name}`}
        className="workflowEditor"
      >
        <div className="editorHead">
          <div>
            <p className="eyebrow">{mode === 'run' ? 'Run workflow' : 'Workflow'}</p>
            <h2>
              {mode === 'run' ? 'Run' : 'Configure'} {bot.name}
            </h2>
            {bot.description && <p>{bot.description}</p>}
          </div>
          <button type="button" className="btn" disabled={busy} onClick={close}>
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
              ? 'Workflow is running. Waiting for its result…'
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
              {result.error && (
                <p role="alert" className="error">
                  {result.error}
                </p>
              )}
            </section>
          ) : (
            <Form
              schema={bot.run_params_schema ?? { type: 'object' }}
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
            <div className="chips editorTabs" role="group" aria-label="Section">
              <button
                type="button"
                className="chip"
                aria-pressed={tab === 'configuration'}
                onClick={() => setTab('configuration')}
              >
                Configuration
              </button>
              <button
                type="button"
                className="chip"
                aria-pressed={tab === 'runs'}
                onClick={() => setTab('runs')}
              >
                Runs
              </button>
            </div>
            {tab === 'runs' ? (
              <div className="runList">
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
                  runs.map((r) => (
                    <details key={r.id} className="runRow">
                      <summary>
                        <span className={`pill ${tone(r.status)}`}>
                          {r.status}
                        </span>
                        <span className="mono">
                          {new Date(r.started_at).toLocaleString()}
                        </span>
                      </summary>
                      <p>{r.summary || '(no summary)'}</p>
                      {r.error && <p className="error">{r.error}</p>}
                    </details>
                  ))
                )}
              </div>
            ) : config ? (
              <>
                <label className="switchRow">
                  <input
                    type="checkbox"
                    className="switch"
                    checked={config.enabled}
                    disabled={!manage || busy}
                    onChange={(e) =>
                      setConfig({ ...config, enabled: e.target.checked })
                    }
                  />
                  <span>Enabled</span>
                </label>
                {Object.entries(bot.config_schema.properties ?? {})
                  .filter(
                    ([, p]) =>
                      p &&
                      typeof p === 'object' &&
                      Reflect.get(p, 'admin_editable') === false,
                  )
                  .map(([key, prop]) => (
                    <p key={key} className="fixedField">
                      <strong>
                        {prop && typeof prop === 'object'
                          ? (Reflect.get(prop, 'title') ?? key)
                          : key}
                      </strong>
                      <code>
                        {JSON.stringify(
                          config.config[key] ??
                            (prop && typeof prop === 'object'
                              ? Reflect.get(prop, 'default')
                              : null) ??
                            '—',
                        )}
                      </code>
                      <span className="pill">fixed</span>
                    </p>
                  ))}
                <Form
                  schema={editableSchema(bot.config_schema)}
                  validator={validator}
                  formData={config.config}
                  onChange={(e) =>
                    setConfig({ ...config, config: e.formData ?? {} })
                  }
                  onSubmit={() => void submit()}
                  disabled={!manage || busy}
                >
                  <div className="editorActions">
                    <button
                      type="submit"
                      className="btn primary"
                      disabled={!manage || busy}
                    >
                      Save configuration
                    </button>
                  </div>
                </Form>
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
