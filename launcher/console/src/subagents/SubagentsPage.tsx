/**
 * A project's registered sub-agents: what each one does, takes and returns, and a way to run it.
 *
 * Listing needs `subagents.read` for the project; running needs `subagents.run`. A run drives the
 * sub-agent for real, as the operator: it spends the project's model budget and reaches the tools the
 * sub-agent calls. The input is typed in a form drawn from the sub-agent's input schema, or as JSON
 * for shapes a form draws poorly; the project validates it again either way. The run streams
 * (ADR 0252): its trace — its AG-UI events folded and drawn by the same `ConversationView` the chat
 * and the conversation page use, so a nested sub-agent shows as it does there — fills in while it
 * runs, and the structured output follows when it ends. Stop, leaving the page or picking another
 * sub-agent cancels the run.
 */
import { useCallback, useEffect, useMemo, useRef, useState, type FormEvent } from 'react'
import { foldLog, replayEntries, type AguiEvent } from '@ragbits/agui'
import { AguiProvider, ConversationView } from '@ragbits/agui-react'

import { I } from '../console/Icons'
import { SUBAGENTS_READ, SUBAGENTS_RUN, allows, type Permissions } from '../permissions'
import { ConfigForm } from '../workflows/ConfigForm'
import '../workflows/workflows.css'
import '@ragbits/agui-react/styles/base.css'
import '../tools/tools.css'
import {
  filterSubagents,
  parseInput,
  subagentApi,
  subagentTitle,
  type ConsoleSubagent,
  type SubagentOutcome,
  type SubagentStreamEnd,
} from './api'
import './subagents.css'

const FORM_ID = 'subagentInput'

type Mode = 'form' | 'json'

const FRAMEWORKS: Record<string, string> = { pydantic_ai: 'Pydantic AI', openai_agents: 'OpenAI Agents' }

/** The SDK a sub-agent is built on, as a person reads it. */
const frameworkLabel = (framework: string): string => FRAMEWORKS[framework] ?? framework

/** A value as text: a string as itself, anything else as indented JSON. */
const formatValue = (value: unknown): string =>
  typeof value === 'string' ? value : (JSON.stringify(value, null, 2) ?? 'null')

const isPlainObject = (value: unknown): value is Record<string, unknown> =>
  value !== null && typeof value === 'object' && !Array.isArray(value)

const takesInput = (subagent: ConsoleSubagent): boolean =>
  Object.keys((subagent.input_schema.properties as Record<string, unknown> | undefined) ?? {}).length > 0

/** A run that ended without its outcome, in a sentence. */
const endedWithout = (end: Exclude<SubagentStreamEnd, { kind: 'outcome' }>): string =>
  end.kind === 'interrupted' ? end.detail : "The run's stream ended before its result came."

export function SubagentsPage({ project, permissions }: { project: string; permissions?: Permissions }) {
  const read = allows(permissions, SUBAGENTS_READ)
  const run = allows(permissions, SUBAGENTS_RUN)
  const api = useMemo(() => subagentApi(project), [project])
  const [subagents, setSubagents] = useState<ConsoleSubagent[] | null>(null)
  const [loadError, setLoadError] = useState('')
  const [query, setQuery] = useState('')
  const [selected, setSelected] = useState('')
  const [mode, setMode] = useState<Mode>('form')
  const [input, setInput] = useState<Record<string, unknown>>({})
  const [json, setJson] = useState('{}')
  const [busy, setBusy] = useState(false)
  /** The streamed run's events so far; `null` before the first run. */
  const [events, setEvents] = useState<AguiEvent[] | null>(null)
  const [outcome, setOutcome] = useState<SubagentOutcome | null>(null)
  /** Why the run ended without an outcome: stopped, interrupted by the launcher, or cut short. */
  const [ended, setEnded] = useState('')
  const [runError, setRunError] = useState('')
  /** The run on screen. Stop aborts it and says so; leaving it (another sub-agent, another page) discards it too. */
  const running = useRef<AbortController | null>(null)
  const stop = () => running.current?.abort()
  const discard = useCallback(() => {
    running.current?.abort()
    running.current = null
  }, [])
  useEffect(() => discard, [discard])

  const load = useCallback(async () => {
    setLoadError('')
    try {
      const listed = await api.list()
      setSubagents(listed)
      setSelected((current) =>
        listed.some((subagent) => subagent.name === current) ? current : (filterSubagents(listed)[0]?.name ?? ''),
      )
    } catch (cause) {
      setSubagents([])
      setLoadError(cause instanceof Error ? cause.message : String(cause))
    }
  }, [api])
  useEffect(() => {
    if (read) void load()
  }, [load, read])

  const subagent = subagents?.find((candidate) => candidate.name === selected) ?? null
  const shown = useMemo(() => filterSubagents(subagents ?? [], query), [subagents, query])
  const trace = useMemo(() => (events ? foldLog(replayEntries([{ events }])).items : []), [events])

  const select = (name: string) => {
    discard()
    setBusy(false)
    setSelected(name)
    setInput({})
    setJson('{}')
    setEvents(null)
    setOutcome(null)
    setEnded('')
    setRunError('')
  }
  const switchMode = (next: Mode) => {
    if (next === mode) return
    if (next === 'json') setJson(JSON.stringify(input, null, 2))
    else {
      const parsed = parseInput(json)
      if (typeof parsed === 'string') return setRunError(parsed)
      setInput(parsed)
    }
    setRunError('')
    setMode(next)
  }

  const submit = async () => {
    if (!subagent || !run) return
    const payload = mode === 'json' ? parseInput(json) : input
    if (typeof payload === 'string') return setRunError(payload)
    discard()
    const controller = new AbortController()
    running.current = controller
    const shown = () => running.current === controller
    setRunError('')
    setBusy(true)
    setEvents([])
    setOutcome(null)
    setEnded('')
    try {
      const end = await api.stream(
        subagent.name,
        payload,
        (arrived) => {
          if (shown()) setEvents((current) => [...(current ?? []), ...arrived])
        },
        controller.signal,
      )
      if (!shown()) return
      if (end.kind === 'outcome') setOutcome(end.outcome)
      else setEnded(controller.signal.aborted ? 'Stopped. The run was cancelled.' : endedWithout(end))
    } catch (cause) {
      if (!shown()) return
      if (controller.signal.aborted) setEnded('Stopped. The run was cancelled.')
      else {
        setEvents(null)
        setRunError(cause instanceof Error ? cause.message : String(cause))
      }
    } finally {
      if (shown()) {
        running.current = null
        setBusy(false)
      }
    }
  }

  if (!read)
    return (
      <main>
        <p className="error">Sub-agent access is required to list a project's sub-agents.</p>
      </main>
    )

  return (
    <main className="toolsPage subagentsPage">
      <header>
        <div>
          <p className="eyebrow">Project · Sub-agents</p>
          <h1>Sub-agents</h1>
          <p>
            The sub-agents <b>{project}</b> registers for its agents to delegate to. Pick one to read its contract and
            run it with your own input — as yourself, against its live model and tools.
          </p>
        </div>
        <div className="headActions">
          <button type="button" className="btn" onClick={() => void load()}>
            <I name="reload" size={15} /> Reload
          </button>
        </div>
      </header>
      {loadError && (
        <p role="alert" className="error toolsGap">
          {loadError}
        </p>
      )}
      <div className="toolsGrid">
        <section className="panel toolList" aria-label="Registered sub-agents">
          <div className="panelHead">
            <div>
              <h2>Registered</h2>
              <p>
                {subagents ? `${subagents.length} sub-agent${subagents.length === 1 ? '' : 's'}` : 'Loading…'}
              </p>
            </div>
          </div>
          <input
            type="search"
            className="toolSearch"
            placeholder="Filter sub-agents"
            aria-label="Filter sub-agents"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
          {shown.length ? (
            <div className="toolGroup">
              {shown.map((entry) => (
                <button
                  type="button"
                  key={entry.name}
                  className="toolItem"
                  aria-pressed={entry.name === selected}
                  onClick={() => select(entry.name)}
                >
                  <span>
                    <b>{subagentTitle(entry)}</b>
                    <span className="pill">{frameworkLabel(entry.framework)}</span>
                  </span>
                  <code>{entry.name}</code>
                  {entry.description && <small className="subagentSummary">{entry.description}</small>}
                </button>
              ))}
            </div>
          ) : (
            <div className="empty">
              {subagents?.length ? 'No sub-agent matches the filter.' : 'No sub-agents to show.'}
            </div>
          )}
        </section>
        {subagent ? (
          <div className="toolDetail">
            <section className="panel">
              <div className="panelHead">
                <div>
                  <p className="eyebrow">Sub-agent</p>
                  <h2>{subagentTitle(subagent)}</h2>
                  <code className="mono">{subagent.name}</code>
                </div>
                <span className="pill">{frameworkLabel(subagent.framework)}</span>
              </div>
              <p className="toolDescription">{subagent.description}</p>
              <div className="toolArgsHead">
                <h3>Input</h3>
                <div className="segments" role="group" aria-label="Input editor">
                  <button type="button" aria-pressed={mode === 'form'} onClick={() => switchMode('form')}>
                    Form
                  </button>
                  <button type="button" aria-pressed={mode === 'json'} onClick={() => switchMode('json')}>
                    JSON
                  </button>
                </div>
              </div>
              {mode === 'form' ? (
                takesInput(subagent) ? (
                  <ConfigForm
                    id={FORM_ID}
                    schema={subagent.input_schema}
                    formData={input}
                    onChange={setInput}
                    onSubmit={() => void submit()}
                    disabled={busy || !run}
                  />
                ) : (
                  <form
                    id={FORM_ID}
                    onSubmit={(event: FormEvent) => {
                      event.preventDefault()
                      void submit()
                    }}
                  >
                    <p className="toolNote">This sub-agent takes no input.</p>
                  </form>
                )
              ) : (
                <form
                  id={FORM_ID}
                  onSubmit={(event: FormEvent) => {
                    event.preventDefault()
                    void submit()
                  }}
                >
                  <textarea
                    className="toolJsonInput"
                    aria-label="Input as JSON"
                    spellCheck={false}
                    rows={10}
                    value={json}
                    disabled={busy || !run}
                    onChange={(event) => setJson(event.target.value)}
                  />
                </form>
              )}
              {runError && (
                <p role="alert" className="error toolsGap">
                  {runError}
                </p>
              )}
              <div className="editorActions">
                {!run && <span className="toolNote">Running needs the subagents.run permission.</span>}
                {run && busy && (
                  <button type="button" className="btn" onClick={stop}>
                    Stop
                  </button>
                )}
                {run && (
                  <button type="submit" form={FORM_ID} className="btn primary" disabled={busy}>
                    <I name="play" size={14} /> {busy ? 'Running…' : 'Run'}
                  </button>
                )}
              </div>
            </section>
            {(busy || outcome || ended) && (
              <section className="panel" aria-live="polite" aria-label="Result">
                <div className="panelHead">
                  <div>
                    <h2>Result</h2>
                    {outcome && <p>{outcome.duration_ms} ms</p>}
                  </div>
                  {outcome ? (
                    <span className={`pill ${outcome.ok ? 'ok' : 'bad'}`}>{outcome.ok ? 'Succeeded' : 'Failed'}</span>
                  ) : (
                    <span className={`pill ${busy ? '' : 'bad'}`}>{busy ? 'Running' : 'Ended'}</span>
                  )}
                </div>
                {outcome ? (
                  outcome.ok ? (
                    <Output value={outcome.output} />
                  ) : (
                    <p className="error">
                      <b>{outcome.error.type}</b>
                      {outcome.error.message ? `: ${outcome.error.message}` : ''}
                    </p>
                  )
                ) : busy ? (
                  <p className="toolNote">Running — the trace below fills in as the sub-agent works.</p>
                ) : (
                  <p className="error">{ended}</p>
                )}
              </section>
            )}
            {events && (
              <section className="panel" aria-label="Run trace">
                <div className="panelHead">
                  <div>
                    <h2>Trace</h2>
                    <p>
                      {events.length} event{events.length === 1 ? '' : 's'}
                      {busy ? ' so far' : ''}
                    </p>
                  </div>
                </div>
                {trace.length ? (
                  <div className="subagentTrace">
                    <AguiProvider>
                      <ConversationView items={trace} />
                    </AguiProvider>
                  </div>
                ) : (
                  <p className="toolNote">{busy ? 'Waiting for the first event…' : 'The run left nothing to show.'}</p>
                )}
              </section>
            )}
            <section className="panel">
              <details className="toolSchema">
                <summary>Input schema</summary>
                <pre className="toolJson">{formatValue(subagent.input_schema)}</pre>
              </details>
              <details className="toolSchema">
                <summary>Output schema</summary>
                <pre className="toolJson">
                  {subagent.output_schema ? formatValue(subagent.output_schema) : 'Not declared.'}
                </pre>
              </details>
            </section>
          </div>
        ) : (
          <section className="panel">
            <div className="empty">{subagents === null ? 'Loading…' : 'Pick a sub-agent to read and run it.'}</div>
          </section>
        )}
      </div>
    </main>
  )
}

/** The structured output: a plain object as its fields, anything else as JSON. */
function Output({ value }: { value: unknown }) {
  if (!isPlainObject(value) || !Object.keys(value).length) return <pre className="toolJson">{formatValue(value)}</pre>
  return (
    <dl className="subagentOutput">
      {Object.entries(value).map(([key, field]) => (
        <div key={key}>
          <dt>{key}</dt>
          <dd>
            {isPlainObject(field) || Array.isArray(field) ? (
              <pre className="toolJson">{formatValue(field)}</pre>
            ) : (
              <span>{field === null ? 'null' : String(field)}</span>
            )}
          </dd>
        </div>
      ))}
    </dl>
  )
}
