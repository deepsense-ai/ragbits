import {cleanup, fireEvent, render, screen, waitFor} from '@testing-library/react'
import {afterEach, beforeEach, expect, it, vi} from 'vitest'
import {EvaluationsPage} from './EvaluationsPage'
import {newDefinition, type Run} from './api'
import type {Permissions} from '../permissions'

const id = 'a'.repeat(32)
const runId = 'b'.repeat(32)
const saved = {...newDefinition(), name: 'Production quality', id}
const permissions = (...ids: string[]): Permissions => ({allow: ids.map(permission => ({permission})), deny: []})
const reader = permissions('admin:evaluations:read', 'admin:conversations:read')
const admin = permissions('admin:*')
const judge = {model: 'openai:gpt-4.1-mini', rubric: 'Score how well every claim is grounded.', credential: 'set' as const,
  timeout_s: 20, retries: 1, concurrency: 4, max_input_chars: 60000, ready: true, detail: null}
let catalogue: any
const baseCatalogue = {contract: 'ragbits.evaluations.v1', metrics: [{id: 'message_count', title: 'Message count', version: '1'}]}
const run: Run = {id: runId, definition_id: id, definition: saved, created_at: '2026-11-07T00:00:00Z', status: 'queued',
  processed: 0, skipped: 0, selection: null, error: null}
let calls: {path: string; method: string; body: any}[]
let runs: Run[]
let defs: typeof saved[]
let fail: boolean
beforeEach(() => {
  calls = []; runs = []; defs = [saved]; fail = false; catalogue = baseCatalogue
  vi.stubGlobal('fetch', vi.fn(async (path: string, options?: RequestInit) => {
    const method = options?.method ?? 'GET'
    const body = options?.body ? JSON.parse(String(options.body)) : undefined
    calls.push({path, method, body})
    if (fail) return new Response(JSON.stringify({detail: 'Queue is full'}), {status: 429})
    const prefix = '/api/agents/project/evaluations'
    let value: unknown
    if (path === prefix) value = catalogue
    else if (path.endsWith('/definitions') && method === 'GET') value = defs
    else if (path.endsWith('/definitions') || path.endsWith('/definitions/' + id)) value = {...body, id}
    else if (path.endsWith('/runs') && method === 'POST') { runs = [run]; value = run }
    else if (path.endsWith('/runs')) value = runs
    else if (path.endsWith('/cancel')) { runs = [{...run, status: 'cancelled'}]; value = runs[0] }
    else value = runs[0]
    return new Response(JSON.stringify(value), {status: 200})
  }))
})
afterEach(() => {cleanup(); vi.unstubAllGlobals()})

it('requires both evaluation and conversation access before making requests', () => {
  render(<EvaluationsPage project="project" permissions={permissions('admin:evaluations:read')}/>)
  expect(screen.getByRole('alert').textContent).toContain('conversation read access')
  expect(calls).toHaveLength(0)
})

it('read-only operators cannot save or queue', async () => {
  render(<EvaluationsPage project="project" permissions={reader}/>)
  await screen.findByRole('button', {name: 'Production quality'})
  expect(screen.queryByRole('button', {name: 'Queue run'})).toBeNull()
  expect(screen.queryByRole('button', {name: 'Save definition'})).toBeNull()
})

it('saves combined filters and a metric threshold', async () => {
  render(<EvaluationsPage project="project" permissions={admin}/>)
  await screen.findByRole('button', {name: 'Save definition'})
  fireEvent.change(screen.getByLabelText('Name'), {target: {value: 'Billing sample'}})
  fireEvent.change(screen.getByLabelText('Sample percentage'), {target: {value: '25'}})
  fireEvent.change(screen.getByLabelText('Annotation labels'), {target: {value: 'topic=billing, refund'}})
  fireEvent.change(screen.getByLabelText('User properties'), {target: {value: 'disabled=false\nprovider="google"'}})
  fireEvent.change(screen.getByLabelText('Tools called'), {target: {value: 'search, lookup'}})
  fireEvent.change(screen.getByLabelText('Minimum score'), {target: {value: '2'}})
  fireEvent.click(screen.getByRole('button', {name: 'Save definition'}))
  await waitFor(() => expect(calls.some(c => c.method === 'POST' && c.path.endsWith('/definitions'))).toBe(true))
  const body = calls.find(c => c.method === 'POST')!.body
  expect(body.filters).toMatchObject({sample_percent: 25, annotations: {topic: ['billing', 'refund']}, user_properties: {disabled: false, provider: 'google'}, tools: ['search', 'lookup']})
  expect(body.metrics[0].minimum).toBe(2)
  expect(body.online).toBe(false)
})

it('marks online definitions and saves the live-scoring switch', async () => {
  defs = [{...saved, online: true}]
  render(<EvaluationsPage project="project" permissions={admin}/>)
  expect(await screen.findByText('online')).toBeTruthy()
  fireEvent.click(screen.getByRole('button', {name: 'Production quality'}))
  const box = screen.getByLabelText('Score live conversations') as HTMLInputElement
  expect(box.checked).toBe(true)
  fireEvent.click(box)
  fireEvent.click(screen.getByRole('button', {name: 'Save definition'}))
  await waitFor(() => expect(calls.some(c => c.method === 'PUT')).toBe(true))
  expect(calls.find(c => c.method === 'PUT')!.body.online).toBe(false)
})

it('queues a saved definition and cancels its run', async () => {
  render(<EvaluationsPage project="project" permissions={admin}/>)
  fireEvent.click(await screen.findByRole('button', {name: 'Queue run'}))
  const cancel = await screen.findByRole('button', {name: 'Cancel run'})
  expect(calls.find(c => c.method === 'POST' && c.path.endsWith('/runs'))?.body).toEqual({definition_id: id})
  fireEvent.click(cancel)
  await waitFor(() => expect(calls.some(c => c.path.endsWith('/cancel'))).toBe(true))
  await waitFor(() => expect(screen.queryByRole('button', {name: 'Cancel run'})).toBeNull())
})

it('shows explicit failed and errored scores and partial coverage', async () => {
  runs = [{...run, status: 'completed', processed: 1,
    selection: {selected: 1, scanned: 10, matched: 2, skipped: 0, truncated: true, capped: true},
    results: [{tenant_id: 'tenant', conversation_id: 'conversation', scores: [
      {metric_id: 'quality', value: 0, passed: false, error: null},
      {metric_id: 'judge', value: null, passed: null, error: 'Metric raised ValueError'},
    ]}]}]
  render(<EvaluationsPage project="project" permissions={reader}/>)
  fireEvent.click(await screen.findByRole('button', {name: /Production quality · completed/}))
  await screen.findByText('Failed')
  expect(screen.getByText('Metric raised ValueError')).toBeTruthy()
  expect(screen.getByText(/Partial scan/)).toBeTruthy()
})

it('surfaces errors without treating them as an empty result', async () => {
  fail = true
  render(<EvaluationsPage project="project" permissions={admin}/>)
  expect((await screen.findByRole('alert')).textContent).toContain('Queue is full')
})

it('lists server-configured judges read-only with their rubric, version and readiness', async () => {
  catalogue = {contract: 'ragbits.evaluations.v1',
    metrics: [{id: 'message_count', title: 'Message count', version: '1', kind: 'builtin', scale_min: 0, scale_max: null},
      {id: 'llm_judge.groundedness', title: 'Groundedness judge', version: 'groundedness@2', kind: 'llm_judge', scale_min: 1, scale_max: 5, judge},
      {id: 'llm_judge.tone', title: 'Tone judge', version: '1', kind: 'llm_judge', scale_min: 0, scale_max: 1,
        judge: {...judge, credential: 'missing', ready: false, detail: 'Judge model credential is not set on the server'}}],
    online: {pending: 2, dropped: 7, discarded: 1},
    insights: {contract: 'ragbits.insights.v1', state: 'no_data', summary: '1 evaluations saved (0 online), no scores yet',
      checks: [{id: 'metric.llm_judge.tone', label: 'Tone judge', ok: false, detail: 'Judge model credential is not set on the server'}],
      next_action: {label: 'Queue a run', route: 'evaluations', permission: 'admin:evaluations:run'}}}
  render(<EvaluationsPage project="project" permissions={admin}/>)
  expect(await screen.findByText('No scores yet')).toBeTruthy()
  expect(screen.getByText(/7 dropped/)).toBeTruthy()
  expect(screen.getByText('Tone judge: Judge model credential is not set on the server')).toBeTruthy()
  expect(screen.getAllByText('Score how well every claim is grounded.')).toHaveLength(2)
  // The judge is selectable by metric id; no rubric, model or credential field is editable here.
  const select = screen.getByLabelText('Measurement') as HTMLSelectElement
  expect([...select.options].map(o => o.text)).toContain('Tone judge · v1 (not ready)')
  fireEvent.change(select, {target: {value: 'llm_judge.groundedness'}})
  expect(screen.getByText(/Scale 1–5\. LLM judge on openai:gpt-4.1-mini/)).toBeTruthy()
  expect(screen.queryByLabelText(/rubric|credential|api key/i)).toBeNull()
  fireEvent.change(screen.getByLabelText('Name'), {target: {value: 'Grounded answers'}})
  fireEvent.click(screen.getByRole('button', {name: 'Save definition'}))
  await waitFor(() => expect(calls.some(c => c.method === 'POST' && c.path.endsWith('/definitions'))).toBe(true))
  expect(calls.find(c => c.method === 'POST')!.body.metrics[0]).toEqual({id: 'messages', metric: 'llm_judge.groundedness', minimum: null, maximum: null, text: ''})
})

it('summarises scored and errored judge checks and explains a cancelled run', async () => {
  const definition = {...saved, metrics: [{id: 'grounded', metric: 'llm_judge.groundedness', minimum: 3, maximum: null, text: ''}]}
  runs = [{...run, definition, status: 'cancelled', processed: 1, metric_versions: {'llm_judge.groundedness': 'groundedness@2'},
    selection: {selected: 2, scanned: 2, matched: 2, skipped: 0, truncated: false, capped: false},
    results: [{tenant_id: 'tenant', conversation_id: 'c1', scores: [{metric_id: 'grounded', value: null, passed: null, error: 'Judge returned invalid output'}]}]}]
  render(<EvaluationsPage project="project" permissions={reader}/>)
  fireEvent.click(await screen.findByRole('button', {name: /Production quality · cancelled/}))
  expect(await screen.findByText('0 scored · 1 errored')).toBeTruthy()
  expect(screen.getByText('Judge returned invalid output')).toBeTruthy()
  expect(screen.getByText('llm_judge.groundedness · vgroundedness@2')).toBeTruthy()
  expect(screen.getByText(/Cancelled: scores stored before cancellation are kept/)).toBeTruthy()
})
