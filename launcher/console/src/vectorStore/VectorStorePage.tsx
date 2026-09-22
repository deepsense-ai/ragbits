import { useEffect, useMemo, useState, type FormEvent } from 'react'
import { allows, VECTOR_STORE_READ, VECTOR_STORE_MANAGE, type Permissions } from '../permissions'
import { vectorApi, type IndexInfo, type IndexListing, type RecordPage, type SearchHit } from './api'
import './vectorStore.css'

const message = (error: unknown) => error instanceof Error ? error.message : String(error)

export function VectorStorePage({ project, permissions }: { project: string; permissions?: Permissions }) {
  const canRead = allows(permissions, VECTOR_STORE_READ, project)
  const canManage = allows(permissions, VECTOR_STORE_MANAGE, project)
  return <main className="vectorPage">
    <header><div><p className="eyebrow">Project · Data</p><h1>Vector store</h1>
      <p>Manage indexes, browse stored records and find the nearest vectors.</p></div></header>
    {!project ? <p className="empty">No project selected.</p> : !canRead ?
      <p role="alert">You do not have permission to read vector indexes.</p> :
      <Store key={project} project={project} canManage={canManage} />}
  </main>
}

function Store({ project, canManage }: { project: string; canManage: boolean }) {
  const api = useMemo(() => vectorApi(project), [project])
  const [tenants, setTenants] = useState<string[]>([])
  const [tenant, setTenant] = useState('')
  const [error, setError] = useState('')
  useEffect(() => {
    const controller = new AbortController()
    api<{ contract: string; tenants: string[] }>('', 'GET', undefined, controller.signal).then(data => {
      if (data.contract !== 'ragbits.vector-store.v1') throw new Error('This vector store contract is not supported.')
      setTenants(data.tenants); setTenant(data.tenants[0] ?? '')
    }).catch(error => { if (!controller.signal.aborted) setError(message(error)) })
    return () => controller.abort()
  }, [api])
  return <>
    {error && <p role="alert" className="error">{error}</p>}
    {!tenant && !error && <p role="status">Loading vector store…</p>}
    {tenants.length > 0 && <label className="vectorTenant">Tenant <select value={tenant} onChange={e => setTenant(e.target.value)}>
      {tenants.map(t => <option key={t}>{t}</option>)}
    </select></label>}
    {tenant && <Indexes key={tenant} api={api} tenant={tenant} canManage={canManage} />}
  </>
}

type Api = ReturnType<typeof vectorApi>
function Indexes({ api, tenant, canManage }: { api: Api; tenant: string; canManage: boolean }) {
  const query = `?tenant=${encodeURIComponent(tenant)}`
  const [listing, setListing] = useState<IndexListing | null>(null)
  const [selected, setSelected] = useState('')
  const [revision, setRevision] = useState(0)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  useEffect(() => {
    const controller = new AbortController()
    setError('')
    api<IndexListing>('/indexes' + query, 'GET', undefined, controller.signal).then(data => {
      setListing(data)
      setSelected(current => data.indexes.some(i => i.id === current) ? current : (data.indexes[0]?.id ?? ''))
    }).catch(error => { if (!controller.signal.aborted) setError(message(error)) })
    return () => controller.abort()
  }, [api, query, revision])
  async function create(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const form = event.currentTarget
    const data = new FormData(form)
    setBusy(true); setError('')
    try {
      const created = await api<IndexInfo>('/indexes' + query, 'POST', {
        id: data.get('id'), dimensions: Number(data.get('dimensions')), metric: data.get('metric'), description: data.get('description'),
      })
      form.reset(); setSelected(created.id); setRevision(n => n + 1)
    } catch (error) { setError(message(error)) } finally { setBusy(false) }
  }
  const current = listing?.indexes.find(i => i.id === selected)
  return <>
    <div className="vectorSummary"><p>{listing ? `${listing.index_count} indexes · ${listing.record_count} records` : 'Loading indexes…'}</p>
      <button className="btn" onClick={() => setRevision(n => n + 1)}>Refresh</button></div>
    {error && <p role="alert" className="error">{error}</p>}
    {canManage && <details className="panel vectorCreate"><summary>Create index</summary>
      <form onSubmit={create} className="vectorForm">
        <label>Index ID<input name="id" required maxLength={128} pattern="[a-zA-Z0-9][a-zA-Z0-9_.\-]*" placeholder="knowledge" /></label>
        <label>Dimensions<input name="dimensions" type="number" required min={1} max={16384} placeholder="1536" /></label>
        <label>Metric<select name="metric"><option value="cosine">Cosine similarity</option><option value="dot">Dot product</option><option value="euclidean">Euclidean distance</option></select></label>
        <label>Description<input name="description" maxLength={1000} /></label>
        <button className="btn primary" disabled={busy}>Create index</button>
      </form>
    </details>}
    {listing && listing.index_count === 0 && <p className="empty">No indexes yet. {canManage ? 'Create an index to store your first vectors.' : 'Ask a project administrator to create an index.'}</p>}
    {!!listing?.indexes.length && <div className="vectorLayout"><nav aria-label="Vector indexes" className="panel vectorIndexes">
      {listing.indexes.map(index => <button key={index.id} aria-current={index.id === selected} onClick={() => setSelected(index.id)}>
        <strong>{index.id}</strong><small>{index.count} records · {index.dimensions} dimensions · {index.metric}</small>
      </button>)}
    </nav>{current && <IndexDetail key={`${current.id}:${revision}`} api={api} query={query} index={current} canManage={canManage} onChange={() => setRevision(n => n + 1)} />}</div>}
  </>
}

function IndexDetail({ api, query, index, canManage, onChange }: { api: Api; query: string; index: IndexInfo; canManage: boolean; onChange: () => void }) {
  const path = `/indexes/${encodeURIComponent(index.id)}`
  const [page, setPage] = useState<RecordPage | null>(null)
  const [cursor, setCursor] = useState<string | null>(null)
  const [hits, setHits] = useState<SearchHit[] | null>(null)
  const [error, setError] = useState('')
  const [busy, setBusy] = useState(false)
  const [confirmation, setConfirmation] = useState(false)
  useEffect(() => {
    const controller = new AbortController()
    setPage(null); setError('')
    api<RecordPage>(path + '/records' + query + (cursor ? `&cursor=${encodeURIComponent(cursor)}` : ''), 'GET', undefined, controller.signal)
      .then(setPage).catch(error => { if (!controller.signal.aborted) setError(message(error)) })
    return () => controller.abort()
  }, [api, path, query, cursor])
  // Unmounting on tenant/index changes makes an outstanding request unable to populate another index.
  async function action(operation: () => Promise<void>) {
    setBusy(true); setError('')
    try { await operation() } catch (error) { setError(message(error)) } finally { setBusy(false) }
  }
  async function search(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    setHits(null)
    await action(async () => {
      const result = await api<{ hits: SearchHit[] }>(path + '/search' + query, 'POST', {
        vector: JSON.parse(String(data.get('vector'))), limit: Number(data.get('limit')),
        metadata: JSON.parse(String(data.get('filter')) || '{}'),
      })
      setHits(result.hits)
    })
  }
  async function upsert(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    const data = new FormData(event.currentTarget)
    await action(async () => {
      await api(path + '/records' + query, 'PUT', { records: JSON.parse(String(data.get('records'))) })
      onChange()
    })
  }
  const records = hits === null ? page?.records : hits.map(h => h.record)
  return <section className="panel vectorDetail">
    <h2>{index.id}</h2><p>{index.description || `${index.dimensions} dimensions · ${index.metric}`}</p>
    {error && <p role="alert" className="error">{error}</p>}
    <form onSubmit={search} className="vectorForm">
      <label>Query vector (JSON array)<textarea name="vector" required rows={3} placeholder="[0.1, 0.2, 0.3]" /></label>
      <label>Metadata filter (JSON object)<input name="filter" placeholder='{"category":"guide"}' /></label>
      <label>Results<input type="number" name="limit" min={1} max={100} defaultValue={10} required /></label>
      <div className="vectorActions"><button className="btn primary" disabled={busy}>Search</button>
        {hits !== null && <button type="button" className="btn" onClick={() => setHits(null)}>Back to browsing</button>}</div>
    </form>
    {canManage && <details><summary>Store records</summary><form onSubmit={upsert} className="vectorForm">
      <p>Supply up to 100 records. Existing IDs are replaced. Vectors must have {index.dimensions} dimensions.</p>
      <label>Records (JSON array)<textarea name="records" rows={6} required placeholder='[{"id":"doc-1","vector":[0.1,0.2],"text":"Example","metadata":{}}]' /></label>
      <button className="btn" disabled={busy}>Store records</button>
    </form></details>}
    <h3>{hits === null ? 'Stored records' : 'Search results'}</h3>
    {!records ? <p role="status">Loading records…</p> : records.length === 0 ? <p className="empty">{hits === null ? 'This index has no records.' : 'No matching records.'}</p> :
      <div className="vectorRecords">{records.map((record, n) => <article key={record.id}>
        <div className="vectorSummary"><strong>{record.id}</strong>{hits !== null && <span>Score {hits[n].score.toPrecision(5)}</span>}</div>
        {record.text && <p>{record.text}</p>}
        <details><summary>Metadata and vector</summary><pre>{JSON.stringify({ metadata: record.metadata, vector: record.vector }, null, 2)}</pre></details>
        {canManage && <button className="btn" disabled={busy} onClick={() => void action(async () => {
          await api(path + '/records/' + encodeURIComponent(record.id) + query, 'DELETE'); onChange()
        })}>Delete record {record.id}</button>}
      </article>)}</div>}
    {hits === null && <div className="vectorActions">
      {cursor && <button className="btn" onClick={() => setCursor(null)}>First page</button>}
      {page?.next_cursor && <button className="btn" onClick={() => setCursor(page.next_cursor)}>Next page</button>}
    </div>}
    {canManage && <div className="vectorDelete">{!confirmation ? <button className="btn" onClick={() => setConfirmation(true)}>Delete index</button> :
      <><p>Delete {index.id} and all {index.count} records? This cannot be undone.</p>
        <button className="btn" disabled={busy} onClick={() => void action(async () => { await api(path + query, 'DELETE'); onChange() })}>Confirm delete index</button>
        <button className="btn" onClick={() => setConfirmation(false)}>Cancel</button></>}
    </div>}
  </section>
}
