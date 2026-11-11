import {cleanup, fireEvent, render, screen, waitFor, within} from '@testing-library/react'
import {afterEach, beforeEach, expect, it, vi} from 'vitest'
import {ExperimentsPage} from './ExperimentsPage'
import {newExperiment, type Experiment, type Summary} from './api'
import type {Permissions} from '../permissions'

const id = 'a'.repeat(32)
const permissions = (...ids: string[]): Permissions => ({allow: ids.map(permission => ({permission})), deny: []})
const reader = permissions('admin:experiments:read')
const manager = permissions('admin:experiments:read', 'admin:experiments:manage')
const agents = ['support', 'support_warm']
const saved: Experiment = {...newExperiment(agents), name: 'Warm tone', id, status: 'draft',
  segment: {users: ['u1'], members: {u2: 'variant'}, roles: ['beta'], user_properties: {'profile.plan': 'pro'}, traffic_percent: 50},
  created_at: '2026-11-10T00:00:00Z', updated_at: '2026-11-10T00:00:00Z', started_at: null}
const summary: Summary = {experiment: {...saved, status: 'running', started_at: '2026-11-10T01:00:00Z'},
  variants: [{id: 'control', agent: 'support', users: 7, conversations: 12}, {id: 'variant', agent: 'support_warm', users: 5, conversations: 9}],
  unassigned_conversations: 3}
let calls: {path: string; method: string; body: any}[]
let experiments: Experiment[]
let fail: string | null
beforeEach(() => {
  calls = []; experiments = [saved]; fail = null
  vi.stubGlobal('fetch', vi.fn(async (path: string, options?: RequestInit) => {
    const method = options?.method ?? 'GET'
    const body = options?.body ? JSON.parse(String(options.body)) : undefined
    calls.push({path, method, body})
    if (fail) return new Response(JSON.stringify({detail: fail}), {status: 409})
    const prefix = '/api/agents/project/experiments'
    let value: unknown
    if (path === prefix && method === 'GET') value = {contract: 'ragbits.experiments.v1', agents, experiments}
    else if (path === prefix) { value = {...saved, ...body, id: 'b'.repeat(32)}; experiments = [...experiments, value as Experiment] }
    else if (path.endsWith('/summary')) value = summary
    else if (method === 'PUT') { value = {...saved, ...body}; experiments = [value as Experiment] }
    else if (method === 'DELETE') { experiments = []; value = {deleted: true} }
    return new Response(JSON.stringify(value), {status: method === 'POST' ? 201 : 200})
  }))
})
afterEach(() => {cleanup(); vi.unstubAllGlobals(); vi.restoreAllMocks()})

it('requires experiment read access before making requests', () => {
  render(<ExperimentsPage project="project" permissions={permissions('admin:conversations:read')}/>)
  expect(screen.getByRole('alert').textContent).toContain('Experiment read access')
  expect(calls).toHaveLength(0)
})

it('lists experiments with status, base agent and weighted variants, read-only without manage', async () => {
  render(<ExperimentsPage project="project" permissions={reader}/>)
  await screen.findByText('Warm tone')
  expect(screen.getByText('draft')).toBeTruthy()
  expect(screen.getByText(/support_warm · weight 50/)).toBeTruthy()
  expect(screen.queryByRole('button', {name: 'Start Warm tone'})).toBeNull()
  expect(screen.queryByRole('button', {name: 'Delete Warm tone'})).toBeNull()
  expect(screen.queryByRole('button', {name: 'New experiment'})).toBeNull()
  fireEvent.click(screen.getByRole('button', {name: 'View Warm tone'}))
  expect(screen.queryByRole('button', {name: 'Save experiment'})).toBeNull()
  expect(screen.getByLabelText('Name').matches(':disabled')).toBe(true)
})

it('creates an experiment with variants and a segment', async () => {
  render(<ExperimentsPage project="project" permissions={manager}/>)
  fireEvent.click(await screen.findByRole('button', {name: 'New experiment'}))
  fireEvent.change(screen.getByLabelText('Name'), {target: {value: 'Shorter answers'}})
  const weights = screen.getAllByLabelText('Weight')
  fireEvent.change(weights[0], {target: {value: '80'}})
  fireEvent.change(weights[1], {target: {value: '20'}})
  fireEvent.change(screen.getByLabelText('Enrolled users'), {target: {value: 'u1\nu2, u3'}})
  fireEvent.change(screen.getByLabelText('Roles'), {target: {value: 'beta, staff'}})
  fireEvent.click(screen.getByRole('button', {name: 'Add pinned member'}))
  fireEvent.change(screen.getByLabelText('User ID'), {target: {value: 'vip'}})
  fireEvent.change(screen.getByLabelText('Variant'), {target: {value: 'variant'}})
  fireEvent.click(screen.getByRole('button', {name: 'Add user property'}))
  fireEvent.change(screen.getByLabelText('Property'), {target: {value: 'profile.beta'}})
  fireEvent.change(screen.getByLabelText('Value'), {target: {value: 'true'}})
  fireEvent.change(screen.getByLabelText('Traffic percentage'), {target: {value: '25'}})
  fireEvent.click(screen.getByRole('button', {name: 'Save experiment'}))
  await waitFor(() => expect(calls.some(c => c.method === 'POST')).toBe(true))
  const body = calls.find(c => c.method === 'POST')!.body
  expect(body).toEqual({name: 'Shorter answers', description: '', agent: 'support', status: 'draft',
    variants: [{id: 'control', agent: 'support', weight: 80}, {id: 'variant', agent: 'support_warm', weight: 20}],
    segment: {users: ['u1', 'u2', 'u3'], members: {vip: 'variant'}, roles: ['beta', 'staff'], user_properties: {'profile.beta': true}, traffic_percent: 25}})
})

it('refuses duplicate variant names without a request', async () => {
  render(<ExperimentsPage project="project" permissions={manager}/>)
  fireEvent.click(await screen.findByRole('button', {name: 'New experiment'}))
  fireEvent.change(screen.getByLabelText('Name'), {target: {value: 'Dupes'}})
  const names = screen.getAllByLabelText('Variant name')
  fireEvent.change(names[1], {target: {value: 'control'}})
  fireEvent.click(screen.getByRole('button', {name: 'Save experiment'}))
  expect((await screen.findByRole('alert')).textContent).toContain('unique')
  expect(calls.some(c => c.method === 'POST')).toBe(false)
})

it('starts and stops an experiment by writing its status back', async () => {
  render(<ExperimentsPage project="project" permissions={manager}/>)
  fireEvent.click(await screen.findByRole('button', {name: 'Start Warm tone'}))
  await waitFor(() => expect(calls.some(c => c.method === 'PUT')).toBe(true))
  const put = calls.find(c => c.method === 'PUT')!
  expect(put.path).toBe(`/api/agents/project/experiments/${id}`)
  expect(put.body.status).toBe('running')
  expect(put.body).not.toHaveProperty('id')
  expect(put.body.segment).toEqual(saved.segment)
  fireEvent.click(await screen.findByRole('button', {name: 'Stop Warm tone'}))
  await waitFor(() => expect(calls.filter(c => c.method === 'PUT').at(-1)!.body.status).toBe('stopped'))
})

it('deletes only after confirmation', async () => {
  const confirm = vi.spyOn(window, 'confirm').mockReturnValueOnce(false).mockReturnValueOnce(true)
  render(<ExperimentsPage project="project" permissions={manager}/>)
  fireEvent.click(await screen.findByRole('button', {name: 'Delete Warm tone'}))
  expect(calls.some(c => c.method === 'DELETE')).toBe(false)
  fireEvent.click(screen.getByRole('button', {name: 'Delete Warm tone'}))
  await waitFor(() => expect(calls.some(c => c.method === 'DELETE' && c.path.endsWith(id))).toBe(true))
  expect(confirm).toHaveBeenCalledTimes(2)
  await screen.findByText('No experiments yet.')
})

it('shows the per-variant summary', async () => {
  render(<ExperimentsPage project="project" permissions={reader}/>)
  fireEvent.click(await screen.findByRole('button', {name: 'Summary of Warm tone'}))
  const table = await screen.findByRole('table')
  expect(within(table).getByText('12')).toBeTruthy()
  expect(within(table).getByText('support_warm')).toBeTruthy()
  expect(screen.getByText(/Unassigned conversations 3/)).toBeTruthy()
  expect(calls.some(c => c.path.endsWith(`${id}/summary`))).toBe(true)
})

it('surfaces a conflict from the instance', async () => {
  render(<ExperimentsPage project="project" permissions={manager}/>)
  await screen.findByText('Warm tone')
  fail = 'Another experiment is already running for agent support'
  fireEvent.click(screen.getByRole('button', {name: 'Start Warm tone'}))
  expect((await screen.findByRole('alert')).textContent).toContain('already running')
})
