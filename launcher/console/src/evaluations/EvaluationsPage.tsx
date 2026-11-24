import {useEffect, useMemo, useState, type FormEvent} from 'react'
import {allows, CONVERSATIONS_READ, EVALUATIONS_READ, EVALUATIONS_MANAGE, EVALUATIONS_RUN, type Permissions} from '../permissions'
import {active, evaluationsApi, newDefinition, scale, type Catalogue, type Definition, type Filters, type Metric, type Run} from './api'
import './evaluations.css'

const message = (error: unknown) => error instanceof Error ? error.message : String(error)
const pairs = (value: string) => value.split('\n').map(line => line.trim()).filter(Boolean).map(line => {
  const index = line.indexOf('=')
  if (index < 1 || !line.slice(index + 1).trim()) throw new Error('Use one property=value per line.')
  return [line.slice(0, index).trim(), line.slice(index + 1).trim()] as const
})

export function EvaluationsPage({project, permissions}: {project: string; permissions?: Permissions}) {
  const canRead = allows(permissions, CONVERSATIONS_READ) && allows(permissions, EVALUATIONS_READ)
  return <main className="evaluationsPage">
    <header><p className="eyebrow">Project · Production quality</p><h1>Evaluations</h1>
      <p>Choose recorded conversations, define metric checks, and queue an evaluation in the background.</p></header>
    {!project ? <p>No project selected.</p> : !canRead ? <p role="alert">Evaluation and conversation read access are required.</p> :
      <Workspace key={project} project={project} canManage={allows(permissions, EVALUATIONS_MANAGE)} canRun={allows(permissions, EVALUATIONS_RUN)}/>}
  </main>
}

function Workspace({project, canManage, canRun}: {project: string; canManage: boolean; canRun: boolean}) {
  const api = useMemo(() => evaluationsApi(project), [project])
  const [definitions, setDefinitions] = useState<Definition[]>([])
  const [metrics, setMetrics] = useState<Metric[]>([])
  const [status, setStatus] = useState<Pick<Catalogue, 'online' | 'insights'>>({})
  const [runs, setRuns] = useState<Run[]>([])
  const [draft, setDraft] = useState<Definition>(newDefinition)
  const [annotations, setAnnotations] = useState('')
  const [properties, setProperties] = useState('')
  const [tools, setTools] = useState('')
  const [selected, setSelected] = useState('')
  const [detail, setDetail] = useState<Run | null>(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [refresh, setRefresh] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    let timer: ReturnType<typeof setTimeout>
    async function load(initial: boolean) {
      try {
        if (initial) {
          const [catalogue, defs] = await Promise.all([api.catalogue(controller.signal), api.definitions(controller.signal)])
          if (catalogue.contract !== 'ragbits.evaluations.v1') throw new Error('Unsupported evaluations contract.')
          if (controller.signal.aborted) return
          setMetrics(catalogue.metrics); setDefinitions(defs); setStatus({online: catalogue.online, insights: catalogue.insights})
        }
        const [recent, found] = await Promise.all([api.runs(controller.signal), selected ? api.run(selected, controller.signal) : Promise.resolve(null)])
        if (controller.signal.aborted) return
        setRuns(recent); setDetail(found); setError('')
        if (recent.some(active) || (found && active(found))) timer = setTimeout(() => void load(false), 2000)
      } catch (e) { if (!controller.signal.aborted) setError(message(e)) }
      finally { if (!controller.signal.aborted) setLoading(false) }
    }
    void load(true)
    return () => { controller.abort(); clearTimeout(timer) }
  }, [api, selected, refresh])

  function edit(definition: Definition) {
    setDraft(structuredClone(definition))
    setAnnotations(Object.entries(definition.filters.annotations).map(([key, labels]) => `${key}=${labels.join(', ')}`).join('\n'))
    setProperties(Object.entries(definition.filters.user_properties).map(([key, value]) => `${key}=${JSON.stringify(value)}`).join('\n'))
    setTools(definition.filters.tools.join(', '))
  }
  function filter<K extends keyof Filters>(key: K, value: Filters[K]) { setDraft(d => ({...d, filters: {...d.filters, [key]: value}})) }
  async function action(operation: () => Promise<void>) {
    setBusy(true); setError('')
    try { await operation(); setRefresh(n => n + 1) } catch (e) { setError(message(e)) } finally { setBusy(false) }
  }
  function save(event: FormEvent) {
    event.preventDefault()
    void action(async () => {
      const userProperties = Object.fromEntries(pairs(properties).map(([key, raw]) => {
        let value: unknown = raw
        try { value = JSON.parse(raw) } catch { /* unquoted strings are accepted */ }
        if (typeof value === 'object' && value !== null) throw new Error('User properties must be text, numbers, booleans or null.')
        return [key, value]
      })) as Filters['user_properties']
      const saved = await api.save({...draft, filters: {...draft.filters,
        annotations: Object.fromEntries(pairs(annotations).map(([key, raw]) => [key, raw.split(',').map(v => v.trim()).filter(Boolean)])),
        user_properties: userProperties, tools: tools.split(',').map(v => v.trim()).filter(Boolean)}})
      edit(saved)
    })
  }
  const byId = new Map(metrics.map(m => [m.id, m]))
  const judges = metrics.filter(m => m.kind === 'llm_judge')
  const queue = (id: string) => void action(async () => { const run = await api.start(id); setSelected(run.id); setDetail(run) })

  return <>
    {error && <p role="alert" className="error">{error} <button className="btn" onClick={() => setRefresh(n => n + 1)}>Retry</button></p>}
    {loading ? <p role="status">Loading evaluations…</p> : <>
    <Status status={status}/>
    <div className="evaluationColumns">
      <section className="evaluationCard"><h2>Saved evaluations</h2>
        {definitions.length === 0 && <p>No evaluation definitions yet.</p>}
        {definitions.map(def => <div className="evaluationSaved" key={def.id}>
          <button className="btn" onClick={() => edit(def)}>{def.name}</button>
          {def.online && <span className="pill ok" title="Scores live conversations after each turn">online</span>}
          {canRun && <button className="btn" disabled={busy} onClick={() => queue(def.id!)}>Queue run</button>}
        </div>)}
        {canManage && <button className="btn" onClick={() => edit(newDefinition())}>New evaluation</button>}
        <h2>LLM judges</h2>
        {judges.length === 0 ? <p className="evaluationHint">No LLM judge is configured on this server. Judges are declared by the application with <code>llm_judge(...)</code>.</p> :
          judges.map(m => <JudgeCard key={m.id} metric={m}/>)}
      </section>
      <section className="evaluationCard"><h2>{draft.id ? 'Evaluation definition' : 'New evaluation'}</h2>
        <form onSubmit={save}><fieldset disabled={!canManage || busy}>
          <label>Name<input required maxLength={200} value={draft.name} onChange={e => setDraft(d => ({...d, name: e.target.value}))}/></label>
          <label className="evaluationCheck"><input type="checkbox" checked={draft.online ?? false} onChange={e => setDraft(d => ({...d, online: e.target.checked}))}/>Score live conversations</label>
          <p className="evaluationHint">After each turn, conversations matching the filters are scored with these metrics and the scores appear in Analytics as the <code>evaluations.scores</code> dataset.</p>
          <h3>Conversation selection</h3><p className="evaluationHint">All filters must match. Leave a field empty to include every value.</p>
          <div className="evaluationFields">
            <label>Sample percentage<input type="number" min="0" max="100" step="any" required value={draft.filters.sample_percent} onChange={e => filter('sample_percent', Number(e.target.value))}/></label>
            <label>Maximum conversations<input type="number" min="1" max="1000" required value={draft.filters.max_conversations} onChange={e => filter('max_conversations', Number(e.target.value))}/></label>
            <label>Minimum messages<input type="number" min="0" max="20000" required value={draft.filters.min_messages} onChange={e => filter('min_messages', Number(e.target.value))}/></label>
            <label>Maximum messages<input type="number" min={draft.filters.min_messages} max="20000" value={draft.filters.max_messages ?? ''} onChange={e => filter('max_messages', e.target.value === '' ? null : Number(e.target.value))}/></label>
            <label>User ID<input value={draft.filters.user_id ?? ''} onChange={e => filter('user_id', e.target.value || null)}/></label>
            <label>Agent ID<input value={draft.filters.agent_id ?? ''} onChange={e => filter('agent_id', e.target.value || null)}/></label>
          </div>
          <label>Annotation labels<textarea placeholder={'topic=refund, billing\nlanguage=en'} value={annotations} onChange={e => setAnnotations(e.target.value)}/></label>
          <p className="evaluationHint">One dimension per line; comma-separated labels match any current label in that dimension.</p>
          <label>User properties<textarea placeholder={'provider="google"'} value={properties} onChange={e => setProperties(e.target.value)}/></label>
          <p className="evaluationHint">One property=value per line. Use a JSON value for a number, boolean or null.</p>
          <label>Tools called<input placeholder="search, create_ticket" value={tools} onChange={e => setTools(e.target.value)}/></label>
          <label>Sample seed<input required maxLength={128} value={draft.filters.sample_seed} onChange={e => filter('sample_seed', e.target.value)}/></label>
          <p className="evaluationHint">The same seed keeps the percentage sample stable. Change it to draw another sample.</p>
          <h3>Metrics</h3>
          {draft.metrics.map((check, index) => {
            const update = (patch: Partial<typeof check>) => setDraft(d => ({...d, metrics: d.metrics.map((m, i) => i === index ? {...m, ...patch} : m)}))
            return <div className="evaluationMetric" key={index}>
              <label>Check name<input required pattern="[a-zA-Z0-9_.-]+" value={check.id} onChange={e => update({id: e.target.value})}/></label>
              <label>Measurement<select value={check.metric} onChange={e => update({metric: e.target.value, text: ''})}>
                <optgroup label="Measurements">{metrics.filter(m => m.kind !== 'llm_judge').map(m => <option key={m.id} value={m.id}>{m.title} · v{m.version}</option>)}</optgroup>
                {judges.length > 0 && <optgroup label="LLM judges">{judges.map(m => <option key={m.id} value={m.id}>{m.title} · v{m.version}{m.judge?.ready ? '' : ' (not ready)'}</option>)}</optgroup>}
              </select></label>
              <MetricNote metric={byId.get(check.metric)}/>
              {check.metric === 'assistant_contains' && <label>Expected text<input required value={check.text} onChange={e => update({text: e.target.value})}/></label>}
              <div className="evaluationFields"><label>Minimum score<input type="number" step="any" value={check.minimum ?? ''} onChange={e => update({minimum: e.target.value === '' ? null : Number(e.target.value)})}/></label>
                <label>Maximum score<input type="number" step="any" min={check.minimum ?? undefined} value={check.maximum ?? ''} onChange={e => update({maximum: e.target.value === '' ? null : Number(e.target.value)})}/></label></div>
              <button type="button" className="btn" disabled={draft.metrics.length === 1} onClick={() => setDraft(d => ({...d, metrics: d.metrics.filter((_, i) => i !== index)}))}>Remove metric</button>
            </div>
          })}
          <p className="evaluationHint">Bounds are inclusive. Leave both empty to record a measurement without pass/fail.</p>
          <button type="button" className="btn" disabled={draft.metrics.length >= 20} onClick={() => setDraft(d => ({...d, metrics: [...d.metrics, {id: `check_${Date.now()}`, metric: 'message_count', minimum: null, maximum: null, text: ''}]}))}>Add metric</button>
          {canManage && <button className="btn primary" type="submit">{busy ? 'Saving…' : 'Save definition'}</button>}
        </fieldset></form>
      </section>
      <section className="evaluationCard evaluationHistory"><h2>Run history</h2>
        <button className="btn" onClick={() => setRefresh(n => n + 1)}>Refresh runs</button>
        {!runs.length && <p>No runs yet. Queue a saved evaluation to begin.</p>}
        {runs.map(run => <div className="evaluationSaved" key={run.id}>
          <button className="btn" onClick={() => {setSelected(run.id); setDetail(null)}}>{run.definition.name} · {run.status} · {run.processed}/{run.selection?.selected ?? '…'} · {new Date(run.created_at).toLocaleString()}</button>
          {canRun && active(run) && <button className="btn" disabled={busy} onClick={() => void action(async () => {await api.cancel(run.id)})}>Cancel run</button>}
        </div>)}
        {detail && <RunDetail run={detail}/>}
      </section>
    </div></>}
  </>
}

const STATE_LABEL = {ready: 'Ready', no_data: 'No scores yet', unconfigured: 'Not configured'} as const

function Status({status}: {status: Pick<Catalogue, 'online' | 'insights'>}) {
  const {insights, online} = status
  if (!insights && !online) return null
  const failing = insights?.checks.filter(check => !check.ok) ?? []
  return <section className="evaluationStatus" aria-label="Evaluation readiness">
    {insights && <p><span className={`pill ${insights.state === 'ready' ? 'ok' : 'warn'}`}>{STATE_LABEL[insights.state]}</span> {insights.summary}</p>}
    {failing.map(check => <p key={check.id} role="note" className="evaluationWarning">{check.label}: {check.detail ?? 'not ready'}</p>)}
    {online && <p className="evaluationHint">Online scoring in this process: {online.pending} waiting · {online.dropped} dropped{online.discarded ? ` · ${online.discarded} obsolete results discarded` : ''}. Offers are process-local and are not retried after a restart.</p>}
  </section>
}

function JudgeCard({metric}: {metric: Metric}) {
  const judge = metric.judge
  return <details className="evaluationJudge">
    <summary>{metric.title} · v{metric.version} <span className={`pill ${judge?.ready ? 'ok' : 'warn'}`}>{judge?.ready ? 'ready' : 'not ready'}</span></summary>
    {judge && <dl>
      <dt>Metric</dt><dd><code>{metric.id}</code></dd>
      <dt>Scale</dt><dd>{scale(metric) || '—'}</dd>
      <dt>Model</dt><dd>{judge.model}</dd>
      <dt>Credential</dt><dd>{judge.credential}</dd>
      <dt>Limits</dt><dd>{judge.timeout_s}s per attempt · {judge.retries} retries · {judge.concurrency} at once · {judge.max_input_chars.toLocaleString()} characters</dd>
      {judge.detail && <><dt>Problem</dt><dd role="note">{judge.detail}</dd></>}
      <dt>Rubric</dt><dd><pre>{judge.rubric}</pre></dd>
    </dl>}
    <p className="evaluationHint">Configured by the application on the server; it cannot be edited here.</p>
  </details>
}

function MetricNote({metric}: {metric?: Metric}) {
  if (!metric || (!metric.judge && !scale(metric))) return null
  return <p className="evaluationHint">
    {scale(metric) && <>Scale {scale(metric)}. </>}
    {metric.judge && (metric.judge.ready ? `LLM judge on ${metric.judge.model}; errors are recorded without a score.` : `This judge is not ready: ${metric.judge.detail}. Its checks will record errors until the server is configured.`)}
  </p>
}

function RunDetail({run}: {run: Run}) {
  const all = run.results?.flatMap(result => result.scores) ?? []
  const errors = all.filter(score => score.error !== null || score.value === null).length
  const metricOf = new Map(run.definition.metrics.map(check => [check.id, check.metric]))
  return <div className="evaluationDetail"><h3>{run.definition.name} · {run.status}</h3>
    {run.error && <p role="alert">{run.error}</p>}
    {run.status === 'cancelled' && <p role="status">Cancelled: scores stored before cancellation are kept; nothing after it was measured.</p>}
    {run.results && run.results.length > 0 && <p>{all.length - errors} scored · {errors} errored{active(run) && ` · in progress (${run.processed}/${run.selection?.selected ?? '…'})`}</p>}
    {run.selection && <p>Scanned {run.selection.scanned} · Matched sample {run.selection.matched} · Selected {run.selection.selected} · Processed {run.processed} · Skipped {run.skipped + run.selection.skipped}
      {run.selection.truncated && ' · Partial scan: scan limit reached'}{run.selection.capped && ' · Conversation cap applied'}</p>}
    {run.results?.length === 0 && !active(run) && <p>No scores to display. The sample may be empty or its conversations unavailable.</p>}
    <div className="evaluationTable"><table><thead><tr><th>Conversation</th><th>Metric</th><th>Score</th><th>Outcome</th></tr></thead><tbody>
      {run.results?.flatMap(result => result.scores.map(score => <tr key={`${result.tenant_id}/${result.conversation_id}/${score.metric_id}`}>
        <td>{result.conversation_id}<small>{result.tenant_id}</small></td>
        <td>{score.metric_id}{metricOf.get(score.metric_id) && <small>{metricOf.get(score.metric_id)} · v{run.metric_versions?.[metricOf.get(score.metric_id)!] ?? '1'}</small>}</td><td>{score.value ?? '—'}</td>
        <td>{score.error ?? (score.passed === null ? 'Measured' : score.passed ? 'Passed' : 'Failed')}</td>
      </tr>))}
    </tbody></table></div>
  </div>
}
