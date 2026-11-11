import {useEffect, useMemo, useState, type FormEvent} from 'react'
import {allows, EXPERIMENTS_MANAGE, EXPERIMENTS_READ, type Permissions} from '../permissions'
import {CONTRACT, experimentsApi, newExperiment, VARIANT_ID, type Experiment, type ExperimentInput, type Scalar, type Status, type Summary, type Variant} from './api'
import '../evaluations/evaluations.css'
import './experiments.css'

const message = (error: unknown) => error instanceof Error ? error.message : String(error)
const list = (value: string) => value.split(/[\n,]/).map(item => item.trim()).filter(Boolean)
const STATUS_TONE: Record<Status, string> = {draft: '', running: 'ok', stopped: 'warn'}
type Row = {key: string; value: string}

export function ExperimentsPage({project, permissions}: {project: string; permissions?: Permissions}) {
  return <main className="evaluationsPage experimentsPage">
    <header><p className="eyebrow">Project · Insights</p><h1>Experiments</h1>
      <p>Split a base agent's new conversations across variant agents for a segment of users. Each user keeps the variant they were first given.</p></header>
    {!project ? <p>No project selected.</p> : !allows(permissions, EXPERIMENTS_READ) ? <p role="alert">Experiment read access is required.</p> :
      <Workspace key={project} project={project} canManage={allows(permissions, EXPERIMENTS_MANAGE)}/>}
  </main>
}

function Workspace({project, canManage}: {project: string; canManage: boolean}) {
  const api = useMemo(() => experimentsApi(project), [project])
  const [experiments, setExperiments] = useState<Experiment[]>([])
  const [agents, setAgents] = useState<string[]>([])
  const [draft, setDraft] = useState<ExperimentInput | null>(null)
  const [editing, setEditing] = useState<string | undefined>()
  const [users, setUsers] = useState('')
  const [roles, setRoles] = useState('')
  const [members, setMembers] = useState<Row[]>([])
  const [properties, setProperties] = useState<Row[]>([])
  const [selected, setSelected] = useState('')
  const [summary, setSummary] = useState<Summary | null>(null)
  const [error, setError] = useState('')
  const [loading, setLoading] = useState(true)
  const [busy, setBusy] = useState(false)
  const [refresh, setRefresh] = useState(0)

  useEffect(() => {
    const controller = new AbortController()
    async function load() {
      try {
        const [listing, found] = await Promise.all([api.list(controller.signal), selected ? api.summary(selected, controller.signal) : Promise.resolve(null)])
        if (listing.contract !== CONTRACT) throw new Error('Unsupported experiments contract.')
        if (controller.signal.aborted) return
        setExperiments(listing.experiments); setAgents(listing.agents); setSummary(found); setError('')
      } catch (e) { if (!controller.signal.aborted) setError(message(e)) }
      finally { if (!controller.signal.aborted) setLoading(false) }
    }
    void load()
    return () => controller.abort()
  }, [api, selected, refresh])

  function edit(experiment: ExperimentInput, id?: string) {
    setDraft(structuredClone(experiment)); setEditing(id)
    setUsers(experiment.segment.users.join('\n'))
    setRoles(experiment.segment.roles.join(', '))
    setMembers(Object.entries(experiment.segment.members).map(([key, value]) => ({key, value})))
    setProperties(Object.entries(experiment.segment.user_properties).map(([key, value]) => ({key, value: typeof value === 'string' ? value : JSON.stringify(value)})))
  }
  async function action(operation: () => Promise<void>) {
    setBusy(true); setError('')
    try { await operation(); setRefresh(n => n + 1) } catch (e) { setError(message(e)) } finally { setBusy(false) }
  }
  function save(event: FormEvent) {
    event.preventDefault()
    if (!draft) return
    void action(async () => {
      const ids = draft.variants.map(v => v.id)
      if (ids.some(id => !VARIANT_ID.test(id))) throw new Error('Variant names use letters, digits, ".", "_" or "-" (at most 64).')
      if (new Set(ids).size !== ids.length) throw new Error('Variant names must be unique.')
      if (!draft.variants.some(v => v.weight > 0)) throw new Error('At least one variant needs a weight above zero.')
      const pinned = members.filter(row => row.key.trim())
      if (pinned.some(row => !ids.includes(row.value))) throw new Error('Every pinned member needs one of this experiment\'s variants.')
      const userProperties: Record<string, Scalar> = {}
      for (const row of properties) {
        const key = row.key.trim()
        if (!key) continue
        let value: unknown = row.value
        try { value = JSON.parse(row.value) } catch { /* unquoted strings are accepted */ }
        if (typeof value === 'object' && value !== null) throw new Error('User properties must be text, numbers, booleans or null.')
        userProperties[key] = value as Scalar
      }
      const body: ExperimentInput = {...draft, segment: {...draft.segment, users: list(users), roles: list(roles),
        members: Object.fromEntries(pinned.map(row => [row.key.trim(), row.value])), user_properties: userProperties}}
      const saved = await api.save(body, editing)
      edit(saved, saved.id)
    })
  }
  const setStatus = (experiment: Experiment, status: Status) => void action(async () => {
    const saved = await api.save({...experiment, status}, experiment.id)
    if (editing === experiment.id) edit(saved, saved.id)
  })
  const remove = (experiment: Experiment) => {
    if (!window.confirm(`Delete the experiment "${experiment.name}"?\n\nIts assignments are forgotten: users go back to the base agent for new conversations. Existing conversations stay on their agent.`)) return
    void action(async () => {
      await api.remove(experiment.id)
      if (editing === experiment.id) setDraft(null)
      if (selected === experiment.id) { setSelected(''); setSummary(null) }
    })
  }
  const variant = (index: number, patch: Partial<Variant>) => setDraft(d => d && ({...d, variants: d.variants.map((v, i) => i === index ? {...v, ...patch} : v)}))
  const agentOptions = (current: string) => (agents.includes(current) || !current ? agents : [current, ...agents]).map(a => <option key={a} value={a}>{a}</option>)
  const totalWeight = draft?.variants.reduce((sum, v) => sum + (v.weight || 0), 0) ?? 0

  return <>
    {error && <p role="alert" className="error">{error} <button className="btn" onClick={() => setRefresh(n => n + 1)}>Retry</button></p>}
    {loading ? <p role="status">Loading experiments…</p> : <div className="evaluationColumns">
      <section className="evaluationCard"><h2>Experiments</h2>
        {experiments.length === 0 && <p>No experiments yet.</p>}
        {experiments.map(experiment => <div className="experimentItem" key={experiment.id}>
          <div className="experimentHead"><b>{experiment.name}</b><span className={`pill ${STATUS_TONE[experiment.status]}`}>{experiment.status}</span></div>
          <p className="evaluationHint">Base agent <code>{experiment.agent}</code> · {experiment.segment.traffic_percent}% of the segment</p>
          <ul className="experimentVariants">{experiment.variants.map(v => <li key={v.id}><code>{v.id}</code> → {v.agent} · weight {v.weight}</li>)}</ul>
          <div className="evaluationSaved">
            <button className="btn" onClick={() => edit(experiment, experiment.id)} aria-label={`${canManage ? 'Edit' : 'View'} ${experiment.name}`}>{canManage ? 'Edit' : 'View'}</button>
            <button className="btn" onClick={() => { setSelected(experiment.id); setSummary(null) }} aria-label={`Summary of ${experiment.name}`}>Summary</button>
            {canManage && experiment.status !== 'running' && <button className="btn" disabled={busy} onClick={() => setStatus(experiment, 'running')} aria-label={`Start ${experiment.name}`}>Start</button>}
            {canManage && experiment.status === 'running' && <button className="btn" disabled={busy} onClick={() => setStatus(experiment, 'stopped')} aria-label={`Stop ${experiment.name}`}>Stop</button>}
            {canManage && <button className="btn" disabled={busy} onClick={() => remove(experiment)} aria-label={`Delete ${experiment.name}`}>Delete</button>}
          </div>
        </div>)}
        {canManage && <button className="btn" onClick={() => edit(newExperiment(agents))}>New experiment</button>}
      </section>
      <section className="evaluationCard">{!draft ? <><h2>Experiment</h2><p>Select an experiment to {canManage ? 'edit' : 'view'} it{canManage ? ', or create a new one' : ''}.</p><SegmentHelp/></> :
        <><h2>{editing ? 'Experiment' : 'New experiment'}</h2>
        <form onSubmit={save}><fieldset disabled={!canManage || busy}>
          <label>Name<input required maxLength={200} value={draft.name} onChange={e => setDraft(d => d && ({...d, name: e.target.value}))}/></label>
          <label>Description<textarea maxLength={2000} value={draft.description} onChange={e => setDraft(d => d && ({...d, description: e.target.value}))}/></label>
          <div className="evaluationFields">
            <label>Base agent<select required value={draft.agent} onChange={e => setDraft(d => d && ({...d, agent: e.target.value}))}>{agentOptions(draft.agent)}</select></label>
            <label>Status<select value={draft.status} onChange={e => setDraft(d => d && ({...d, status: e.target.value as Status}))}>
              <option value="draft">Draft</option><option value="running">Running</option><option value="stopped">Stopped</option></select></label>
          </div>
          <p className="evaluationHint">New conversations that would go to the base agent are split across the variants. Only one experiment per base agent can run at a time.</p>
          <h3>Variants</h3>
          {draft.variants.map((v, index) => <div className="evaluationMetric experimentVariantRow" key={index}>
            <label>Variant name<input required pattern="[a-zA-Z0-9_.\-]{1,64}" value={v.id} onChange={e => variant(index, {id: e.target.value})}/></label>
            <label>Agent<select required value={v.agent} onChange={e => variant(index, {agent: e.target.value})}>{agentOptions(v.agent)}</select></label>
            <label>Weight<input type="number" min="0" max="100" step="1" required value={v.weight} onChange={e => variant(index, {weight: Number(e.target.value)})}/></label>
            <span className="evaluationHint">{totalWeight > 0 ? `${Math.round(v.weight / totalWeight * 1000) / 10}%` : '—'}</span>
            <button type="button" className="btn" disabled={draft.variants.length <= 2} onClick={() => setDraft(d => d && ({...d, variants: d.variants.filter((_, i) => i !== index)}))}>Remove variant</button>
          </div>)}
          <button type="button" className="btn" disabled={draft.variants.length >= 10} onClick={() => setDraft(d => d && ({...d, variants: [...d.variants, {id: `variant_${d.variants.length + 1}`, agent: agents[0] ?? '', weight: 0}]}))}>Add variant</button>
          <h3>Segment</h3>
          <SegmentHelp/>
          <label>Enrolled users<textarea placeholder={'user-1\nuser-2'} value={users} onChange={e => setUsers(e.target.value)}/></label>
          <p className="evaluationHint">One user ID per line (or comma-separated), up to 1000. Listed users are always enrolled.</p>
          <label>Roles<input placeholder="beta, staff" value={roles} onChange={e => setRoles(e.target.value)}/></label>
          <p className="evaluationHint">Comma-separated; a user holding any of them matches.</p>
          <h4>Pinned members</h4>
          {members.map((row, index) => <div className="experimentPair" key={index}>
            <label>User ID<input value={row.key} onChange={e => setMembers(rows => rows.map((r, i) => i === index ? {...r, key: e.target.value} : r))}/></label>
            <label>Variant<select value={row.value} onChange={e => setMembers(rows => rows.map((r, i) => i === index ? {...r, value: e.target.value} : r))}>
              {draft.variants.map(v => <option key={v.id} value={v.id}>{v.id}</option>)}</select></label>
            <button type="button" className="btn" onClick={() => setMembers(rows => rows.filter((_, i) => i !== index))}>Remove member</button>
          </div>)}
          <button type="button" className="btn" disabled={members.length >= 1000} onClick={() => setMembers(rows => [...rows, {key: '', value: draft.variants[0]?.id ?? ''}])}>Add pinned member</button>
          <h4>User properties</h4>
          {properties.map((row, index) => <div className="experimentPair" key={index}>
            <label>Property<input placeholder="profile.plan" value={row.key} onChange={e => setProperties(rows => rows.map((r, i) => i === index ? {...r, key: e.target.value} : r))}/></label>
            <label>Value<input placeholder="pro" value={row.value} onChange={e => setProperties(rows => rows.map((r, i) => i === index ? {...r, value: e.target.value} : r))}/></label>
            <button type="button" className="btn" onClick={() => setProperties(rows => rows.filter((_, i) => i !== index))}>Remove property</button>
          </div>)}
          <button type="button" className="btn" disabled={properties.length >= 20} onClick={() => setProperties(rows => [...rows, {key: '', value: ''}])}>Add user property</button>
          <p className="evaluationHint">A dot path into the user's directory record, matched exactly. Use a JSON value for a number, boolean or null.</p>
          <label>Traffic percentage<input type="number" min="0" max="100" step="any" required value={draft.segment.traffic_percent}
            onChange={e => setDraft(d => d && ({...d, segment: {...d.segment, traffic_percent: Number(e.target.value)}}))}/></label>
          {canManage && <button className="btn primary" type="submit">{busy ? 'Saving…' : 'Save experiment'}</button>}
        </fieldset></form></>}
      </section>
      <section className="evaluationCard evaluationHistory"><h2>Summary</h2>
        {!selected && <p>Choose an experiment's summary to see how its users and conversations split.</p>}
        {selected && !summary && !error && <p role="status">Loading summary…</p>}
        {summary && <SummaryView summary={summary}/>}
        <p className="evaluationHint">Full results are in Analytics, as the datasets <code>experiments.assignments</code>, <code>experiments.conversations</code> and <code>experiments.scores</code>.</p>
      </section>
    </div>}
  </>
}

function SegmentHelp() {
  return <p className="evaluationHint">Pinned members always get their variant, and listed users are always enrolled. Anyone else must match the roles and user properties when
    any are given (with only a user list, only those users are enrolled); the traffic percentage then samples the rest. A variant is picked by weight from a stable hash
    and remembered per user. Only new conversations are affected — existing ones stay on their agent.</p>
}

function SummaryView({summary}: {summary: Summary}) {
  const {experiment} = summary
  return <div className="evaluationDetail"><h3>{experiment.name} · {experiment.status}</h3>
    <p>Base agent <code>{experiment.agent}</code>{experiment.started_at && <> · started {new Date(experiment.started_at).toLocaleString()}</>} · Unassigned conversations {summary.unassigned_conversations}</p>
    <div className="evaluationTable"><table><thead><tr><th>Variant</th><th>Agent</th><th>Users</th><th>Conversations</th></tr></thead><tbody>
      {summary.variants.map(v => <tr key={v.id}><td>{v.id}</td><td>{v.agent}</td><td>{v.users}</td><td>{v.conversations}</td></tr>)}
    </tbody></table></div>
  </div>
}
