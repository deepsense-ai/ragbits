import { useCallback, useEffect, useMemo, useState } from 'react'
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
  permissions,
}: {
  projects: string[]
  permissions?: Permissions
}) {
  const eligible = projects.filter((p) =>
    allows(permissions, WORKFLOWS_READ, p),
  )
  const [selected, setSelected] = useState(
    () => new URLSearchParams(location.search).get('project') ?? '',
  )
  const project = eligible.includes(selected) ? selected : (eligible[0] ?? '')
  return (
    <main className="workflowsPage">
      <header>
        <div>
          <p className="eyebrow">PROJECT OPERATIONS</p>
          <h1>Workflows</h1>
          <p>
            Configure automations, inspect results, and run manual workflows.
          </p>
        </div>
        <label>
          Project{' '}
          <select
            aria-label="Workflow project"
            value={project}
            onChange={(e) => setSelected(e.target.value)}
          >
            {eligible.map((p) => (
              <option key={p}>{p}</option>
            ))}
          </select>
        </label>
      </header>
      {project ? (
        <WorkflowList
          key={project}
          project={project}
          manage={allows(permissions, WORKFLOWS_MANAGE, project)}
          run={allows(permissions, WORKFLOWS_RUN, project)}
        />
      ) : (
        <p>No projects with workflow access.</p>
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

function WorkflowList({
  project,
  manage,
  run,
}: {
  project: string
  manage: boolean
  run: boolean
}) {
  const api = useMemo(() => workflowApi(project), [project])
  const [bots, setBots] = useState<BotSummary[] | null>(null),
    [error, setError] = useState(''),
    [refresh, setRefresh] = useState(0)
  const [query, setQuery] = useState(''),
    [filter, setFilter] = useState('all'),
    [sort, setSort] = useState<Sort>('name'),
    [descending, setDescending] = useState(false)
  const [range, setRange] = useState('7d'),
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
  }, [api, refresh])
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
  }, [api, range, refresh])
  const toggle = async (bot: BotSummary) => {
    setPending((p) => [...p, bot.id])
    try {
      await api(`/${encodeURIComponent(bot.id)}/enabled`, 'PUT', {
        enabled: !bot.enabled,
      })
      setRefresh((n) => n + 1)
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
  return (
    <>
      {error && (
        <p role="alert" className="error">
          {error}
        </p>
      )}
      <section className="panel">
        <div className="panelHead">
          <h2>Overview</h2>
          <button onClick={() => setRefresh((n) => n + 1)}>Refresh</button>
        </div>
        {bots && (
          <div className="workflowMetrics">
            <span>
              <b>{bots.length}</b> workflows
            </span>
            <span>
              <b>{bots.filter((b) => b.enabled).length}</b> enabled
            </span>
            <span>
              <b>{countFailing(bots)}</b> failing
            </span>
            {(['window_24h', 'window_7d'] as const).map((w) => (
              <span key={w}>
                {w === 'window_24h' ? '24h' : '7d'} success{' '}
                <b>{formatRate(successRate(aggregateWindow(bots, w)))}</b>
              </span>
            ))}
          </div>
        )}
        <label>
          Trend range{' '}
          <select value={range} onChange={(e) => setRange(e.target.value)}>
            {['24h', '7d', '30d'].map((r) => (
              <option key={r}>{r}</option>
            ))}
          </select>
        </label>
        {trendError && <p role="alert">{trendError}</p>}
        {series && (
          <div
            className="workflowTrend"
            aria-label="Workflow success rate trend"
          >
            {series.buckets.map((b) => {
              const { rate, volume } = successRate(b)
              return (
                <div
                  key={b.start}
                  title={`${new Date(b.start).toLocaleString()}: ${formatRate({ rate, volume })}`}
                >
                  <span
                    style={{ height: `${(rate ?? 0) * 100}%` }}
                    className={rateColor(rate)}
                  />
                  <small>{new Date(b.start).toLocaleDateString()}</small>
                </div>
              )
            })}
            {series.buckets.every((b) => b.successful + b.failed === 0) && (
              <p>No runs in this period.</p>
            )}
          </div>
        )}
      </section>
      <section className="panel">
        <div className="workflowFilters">
          <label>
            Search{' '}
            <input
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search workflows…"
            />
          </label>
          <label>
            Status{' '}
            <select value={filter} onChange={(e) => setFilter(e.target.value)}>
              {['all', 'enabled', 'disabled', 'failing'].map((s) => (
                <option key={s}>{s}</option>
              ))}
            </select>
          </label>
        </div>
        {!bots ? (
          <p role="status">
            {error
              ? 'Unable to load workflows. Use Refresh to retry.'
              : 'Loading workflows…'}
          </p>
        ) : (
          <div className="workflowTable">
            <table>
              <thead>
                <tr>
                  {(
                    [
                      'name',
                      'triggers',
                      'enabled',
                      'status',
                      'last_run',
                      'rate24',
                      'rate7',
                      'actions',
                    ] as const
                  ).map((key) => (
                    <th
                      key={key}
                      aria-sort={
                        sort === key
                          ? descending
                            ? 'descending'
                            : 'ascending'
                          : undefined
                      }
                    >
                      {['name', 'last_run', 'rate24', 'rate7'].includes(key) ? (
                        <button onClick={() => sortBy(key as Sort)}>
                          {
                            (
                              {
                                name: 'Name',
                                last_run: 'Last run',
                                rate24: '24h',
                                rate7: '7d',
                              } as Record<string, string>
                            )[key]
                          }
                        </button>
                      ) : (
                        key
                      )}
                    </th>
                  ))}
                </tr>
              </thead>
              <tbody>
                {sorted.map((bot) => (
                  <tr key={bot.id}>
                    <td>
                      <strong>{bot.name}</strong>{' '}
                      <span className="workflowBadge">
                        {bot.production ? 'Production' : 'Test'}
                      </span>
                      <p>{bot.description}</p>
                    </td>
                    <td>{bot.triggers.join(', ')}</td>
                    <td>
                      <input
                        type="checkbox"
                        aria-label={`Enable ${bot.name}`}
                        checked={bot.enabled}
                        disabled={!manage || pending.includes(bot.id)}
                        onChange={() => void toggle(bot)}
                      />
                    </td>
                    <td><span className={`workflowBadge ${{ success: 'success', approved: 'success', pending: 'warning', rejected_by_user: 'warning', failed: 'danger' }[bot.stats.last_status ?? ''] ?? 'default'}`}>{bot.stats.last_status ?? '—'}</span></td>
                    <td title={bot.stats.last_run_at ?? 'Never run'}>
                      {relativeTime(bot.stats.last_run_at)}
                    </td>
                    {(['window_24h', 'window_7d'] as const).map((w) => (
                      <td key={w}>
                        <span
                          className={`workflowBadge ${rateColor(successRate(bot.stats[w]).rate)}`}
                        >
                          {formatRate(successRate(bot.stats[w]))}
                        </span>
                      </td>
                    ))}
                    <td>
                      <button
                        onClick={() => setEditor({ bot, mode: 'config' })}
                      >
                        {manage ? 'Configure' : 'View'} {bot.name}
                      </button>
                      <button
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
                        Run {bot.name}
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
            {sorted.length === 0 && <p>No workflows match.</p>}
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
          saved={() => setRefresh((n) => n + 1)}
        />
      )}
    </>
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
        <div className="panelHead">
          <h2>
            {mode === 'run' ? 'Run' : 'Configure'} {bot.name}
          </h2>
          <button disabled={busy} onClick={close}>
            Close
          </button>
        </div>
        <p>{bot.description}</p>
        {error && (
          <p role="alert" className="error">
            {error}
          </p>
        )}
        {busy && (
          <p role="status">
            {mode === 'run'
              ? 'Workflow is running. Waiting for its result…'
              : 'Saving…'}
          </p>
        )}
        {mode === 'run' ? (
          result ? (
            <section>
              <h3>Result: {result.status}</h3>
              <p>{result.summary}</p>
              {result.error && <p role="alert">{result.error}</p>}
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
              <button type="submit" disabled={busy || !run}>
                Run now
              </button>
            </Form>
          )
        ) : (
          <>
            <div className="workflowFilters">
              <button
                aria-pressed={tab === 'configuration'}
                onClick={() => setTab('configuration')}
              >
                Configuration
              </button>
              <button
                aria-pressed={tab === 'runs'}
                onClick={() => setTab('runs')}
              >
                Runs
              </button>
            </div>
            {tab === 'runs' ? (
              <>
                {runsError && <p role="alert">{runsError}</p>}
                {runs === null ? (
                  <p>
                    {runsError ? 'Run history unavailable.' : 'Loading runs…'}
                  </p>
                ) : runs.length === 0 ? (
                  <p>No runs yet.</p>
                ) : (
                  runs.map((r) => (
                    <details key={r.id}>
                      <summary>
                        {r.status} · {new Date(r.started_at).toLocaleString()}
                      </summary>
                      <p>{r.summary || '(no summary)'}</p>
                      {r.error && <p className="error">{r.error}</p>}
                    </details>
                  ))
                )}
              </>
            ) : config ? (
              <>
                <label>
                  <input
                    type="checkbox"
                    checked={config.enabled}
                    disabled={!manage || busy}
                    onChange={(e) =>
                      setConfig({ ...config, enabled: e.target.checked })
                    }
                  />{' '}
                  Enabled
                </label>
                {Object.entries(bot.config_schema.properties ?? {})
                  .filter(
                    ([, p]) =>
                      p &&
                      typeof p === 'object' &&
                      Reflect.get(p, 'admin_editable') === false,
                  )
                  .map(([key, prop]) => (
                    <p key={key}>
                      <strong>
                        {prop && typeof prop === 'object'
                          ? (Reflect.get(prop, 'title') ?? key)
                          : key}
                      </strong>
                      :{' '}
                      {JSON.stringify(
                        config.config[key] ??
                          (prop && typeof prop === 'object'
                            ? Reflect.get(prop, 'default')
                            : null) ??
                          '—',
                      )}{' '}
                      (fixed)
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
                  <button type="submit" disabled={!manage || busy}>
                    Save configuration
                  </button>
                </Form>
              </>
            ) : (
              <p>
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
