/**
 * A project's declared tools (ADR 0169): what each one does and takes, and a way to call it.
 *
 * Listing needs `tools.read` for the project; calling needs `tools.run`. A call runs the tool for
 * real, as the operator: a tool that sends, writes or buys does so. Those the application marks
 * `confirm` (or whose annotations claim `destructive`) take a second click; a tool that claims to be
 * read-only says so, and one gated on a scope names it. Arguments are typed in a form drawn from the tool's input schema,
 * or as JSON for shapes a form draws poorly; the project validates them against the declaration
 * again either way.
 */
import { useCallback, useEffect, useMemo, useState, type FormEvent } from 'react'

import { I } from '../console/Icons'
import { TOOLS_READ, TOOLS_RUN, allows, type Permissions } from '../permissions'
import { ConfigForm } from '../workflows/ConfigForm'
import '../workflows/workflows.css'
import { groupTools, parseArguments, toolApi, type ConsoleTool, type ToolCallResult } from './api'
import './tools.css'

const FORM_ID = 'toolArguments'

type Mode = 'form' | 'json'

/** A result as text: a string as itself, anything else as indented JSON. */
export const formatResult = (value: unknown): string =>
  typeof value === 'string' ? value : JSON.stringify(value, null, 2) ?? 'null'

const hasArguments = (tool: ConsoleTool): boolean =>
  Object.keys((tool.input_schema.properties as Record<string, unknown> | undefined) ?? {}).length > 0

export function ToolsPage({ project, permissions }: { project: string; permissions?: Permissions }) {
  const read = allows(permissions, TOOLS_READ)
  const run = allows(permissions, TOOLS_RUN)
  const api = useMemo(() => toolApi(project), [project])
  const [tools, setTools] = useState<ConsoleTool[] | null>(null)
  const [loadError, setLoadError] = useState('')
  const [query, setQuery] = useState('')
  const [selected, setSelected] = useState('')
  const [mode, setMode] = useState<Mode>('form')
  const [args, setArgs] = useState<Record<string, unknown>>({})
  const [json, setJson] = useState('{}')
  const [armed, setArmed] = useState(false)
  const [busy, setBusy] = useState(false)
  const [result, setResult] = useState<ToolCallResult | null>(null)
  const [callError, setCallError] = useState('')

  const load = useCallback(async () => {
    setLoadError('')
    try {
      const listed = await api.list()
      setTools(listed)
      setSelected((current) => (listed.some((tool) => tool.name === current) ? current : (listed[0]?.name ?? '')))
    } catch (cause) {
      setTools([])
      setLoadError(cause instanceof Error ? cause.message : String(cause))
    }
  }, [api])
  useEffect(() => {
    if (read) void load()
  }, [load, read])

  const tool = tools?.find((candidate) => candidate.name === selected) ?? null
  const groups = useMemo(() => groupTools(tools ?? [], query), [tools, query])

  const reset = () => {
    setArgs({})
    setJson('{}')
    setArmed(false)
    setResult(null)
    setCallError('')
  }
  const select = (name: string) => {
    setSelected(name)
    reset()
  }
  const switchMode = (next: Mode) => {
    if (next === mode) return
    if (next === 'json') setJson(JSON.stringify(args, null, 2))
    else {
      const parsed = parseArguments(json)
      if (typeof parsed === 'string') return setCallError(parsed)
      setArgs(parsed)
    }
    setCallError('')
    setMode(next)
  }

  const submit = async () => {
    if (!tool || !run) return
    const payload = mode === 'json' ? parseArguments(json) : args
    if (typeof payload === 'string') return setCallError(payload)
    setCallError('')
    if (tool.confirm && !armed) return setArmed(true)
    setBusy(true)
    setResult(null)
    try {
      setResult(await api.call(tool.name, payload))
    } catch (cause) {
      setCallError(cause instanceof Error ? cause.message : String(cause))
    } finally {
      setBusy(false)
      setArmed(false)
    }
  }

  if (!read)
    return (
      <main>
        <p className="error">Tool access is required to list a project's tools.</p>
      </main>
    )

  return (
    <main className="toolsPage">
      <header>
        <div>
          <p className="eyebrow">Project · Tools</p>
          <h1>Tools</h1>
          <p>
            The tools <b>{project}</b> declares to its agents. Pick one to read its contract and call it with your own
            arguments — as yourself, against its live integrations.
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
        <section className="panel toolList" aria-label="Declared tools">
          <div className="panelHead">
            <div>
              <h2>Declared</h2>
              <p>{tools ? `${tools.length} tool${tools.length === 1 ? '' : 's'}` : 'Loading…'}</p>
            </div>
          </div>
          <input
            type="search"
            className="toolSearch"
            placeholder="Filter tools"
            aria-label="Filter tools"
            value={query}
            onChange={(event) => setQuery(event.target.value)}
          />
          {groups.length ? (
            groups.map(([group, list]) => (
              <div className="toolGroup" key={group || '-'}>
                <p className="cap">{group || 'Other'}</p>
                {list.map((entry) => (
                  <button
                    type="button"
                    key={entry.name}
                    className="toolItem"
                    aria-pressed={entry.name === selected}
                    onClick={() => select(entry.name)}
                  >
                    <span>
                      <b>{entry.title}</b>
                      {entry.confirm && <span className="pill warn">acts</span>}
                      {entry.read_only && <span className="pill ok">reads</span>}
                    </span>
                    <code>{entry.name}</code>
                  </button>
                ))}
              </div>
            ))
          ) : (
            <div className="empty">{tools?.length ? 'No tool matches the filter.' : 'No tools to show.'}</div>
          )}
        </section>
        {tool ? (
          <div className="toolDetail">
            <section className="panel">
              <div className="panelHead">
                <div>
                  <p className="eyebrow">{tool.group ?? 'Tool'}</p>
                  <h2>{tool.title}</h2>
                  <code className="mono">{tool.name}</code>
                </div>
                {tool.confirm && <span className="pill warn">Acts — asks before calling</span>}
                {tool.read_only && !tool.confirm && <span className="pill ok">Read-only</span>}
              </div>
              <p className="toolDescription">{tool.description}</p>
              {tool.scope && (
                <p className="toolNote toolScope">
                  Gated on the scope <code>{tool.scope}</code>
                </p>
              )}
              <div className="toolArgsHead">
                <h3>Arguments</h3>
                <div className="segments" role="group" aria-label="Argument editor">
                  <button type="button" aria-pressed={mode === 'form'} onClick={() => switchMode('form')}>
                    Form
                  </button>
                  <button type="button" aria-pressed={mode === 'json'} onClick={() => switchMode('json')}>
                    JSON
                  </button>
                </div>
              </div>
              {mode === 'form' ? (
                hasArguments(tool) ? (
                  <ConfigForm
                    id={FORM_ID}
                    schema={tool.input_schema}
                    formData={args}
                    onChange={(data) => {
                      setArgs(data)
                      setArmed(false)
                    }}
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
                    <p className="toolNote">This tool takes no arguments.</p>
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
                    aria-label="Arguments as JSON"
                    spellCheck={false}
                    rows={10}
                    value={json}
                    disabled={busy || !run}
                    onChange={(event) => {
                      setJson(event.target.value)
                      setArmed(false)
                    }}
                  />
                </form>
              )}
              {callError && (
                <p role="alert" className="error toolsGap">
                  {callError}
                </p>
              )}
              {armed && (
                <p role="alert" className="toolConfirm">
                  <b>{tool.title}</b> acts for real — it can send, write or spend, as you. Call again to confirm.
                </p>
              )}
              <div className="editorActions">
                {!run && <span className="toolNote">Calling needs the tools.run permission.</span>}
                {armed && (
                  <button type="button" className="btn" onClick={() => setArmed(false)}>
                    Cancel
                  </button>
                )}
                <button type="submit" form={FORM_ID} className={`btn ${armed ? 'danger' : 'primary'}`} disabled={busy || !run}>
                  <I name="play" size={14} /> {busy ? 'Calling…' : armed ? 'Confirm call' : 'Call tool'}
                </button>
              </div>
            </section>
            {result && (
              <section className="panel" aria-live="polite" aria-label="Result">
                <div className="panelHead">
                  <div>
                    <h2>Result</h2>
                    <p>{result.elapsed_ms} ms</p>
                  </div>
                  <span className={`pill ${result.ok ? 'ok' : 'bad'}`}>{result.ok ? 'Succeeded' : 'Failed'}</span>
                </div>
                {result.ok ? (
                  <pre className="toolJson">{formatResult(result.result)}</pre>
                ) : (
                  <p className="error">
                    <b>{result.error.type}</b>
                    {result.error.message ? `: ${result.error.message}` : ''}
                  </p>
                )}
              </section>
            )}
            <section className="panel">
              <details className="toolSchema">
                <summary>Input schema</summary>
                <pre className="toolJson">{formatResult(tool.input_schema)}</pre>
              </details>
              <details className="toolSchema">
                <summary>Output schema</summary>
                <pre className="toolJson">{tool.output_schema ? formatResult(tool.output_schema) : 'Not declared.'}</pre>
              </details>
            </section>
          </div>
        ) : (
          <section className="panel">
            <div className="empty">{tools === null ? 'Loading…' : 'Pick a tool to read and call it.'}</div>
          </section>
        )}
      </div>
    </main>
  )
}
