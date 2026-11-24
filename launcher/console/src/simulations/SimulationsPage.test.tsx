import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type { Permissions } from '../permissions'
import { SimulationsPage } from './SimulationsPage'

const RUN_ID = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
const NEW_ID = 'bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb'
const readOnly: Permissions = { allow: [{ permission: 'admin:simulations:read' }], deny: [] }
const operator: Permissions = {
  allow: [{ permission: 'admin:simulations:read' }, { permission: 'admin:simulations:run' }],
  deny: [],
}
const catalogue = {
  contract: 'ragbits.simulations.v1',
  targets: [{ id: 'travel-test', title: 'Travel test agent', description: 'Sandboxed fixtures only' }],
  limits: { max_turns: 30, max_concurrent: 2 },
}
const finished = {
  id: RUN_ID,
  target_id: 'travel-test',
  scenario: { name: 'Refund request', persona: 'Impatient traveller', tasks: [{ goal: 'Ask for a refund', expected: 'refund' }] },
  max_turns: 4,
  status: 'passed',
  created_at: '2026-09-14T09:00:00Z',
  finished_at: '2026-09-14T09:00:05Z',
  turns: [
    {
      index: 0,
      task_index: 0,
      user: 'I want my money back',
      assistant: 'Your refund is on its way',
      passed: true,
      latency_ms: 850,
      input_tokens: null,
      output_tokens: null,
      tool_calls: [{ name: 'issue_refund' }],
    },
  ],
  error: null,
}

type Handler = (url: string, method: string, body: any) => Response | Promise<Response> | undefined
let sent: { url: string; method: string; body: any }[]
let handler: Handler
const json = (data: unknown, status = 200) => new Response(JSON.stringify(data), { status })

beforeEach(() => {
  sent = []
  handler = () => undefined
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET'
      const body = init?.body ? JSON.parse(String(init.body)) : undefined
      sent.push({ url, method, body })
      if (init?.signal?.aborted) throw new DOMException('aborted', 'AbortError')
      return (await handler(url, method, body)) ?? new Response('unexpected', { status: 500 })
    }),
  )
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

it('renders nothing but a refusal without read permission', () => {
  render(<SimulationsPage project="travel" permissions={{ allow: [{ permission: 'admin:simulations:run' }], deny: [] }} />)
  expect(screen.getByRole('alert')).toHaveTextContent('Simulation read access is required')
  expect(sent).toEqual([])
})

it('says the extension is not enabled rather than inventing data', async () => {
  handler = () => new Response('{"detail":"Not Found"}', { status: 404 })
  render(<SimulationsPage project="travel" permissions={operator} />)
  expect(await screen.findByRole('heading', { name: 'Simulations are not enabled on this project' })).toBeInTheDocument()
  expect(screen.queryByRole('button', { name: /Start run/ })).not.toBeInTheDocument()
  expect(sent.map((s) => s.url)).toEqual(['/api/agents/travel/simulations'])
})

it('lets a read-only operator browse history and transcripts without run controls', async () => {
  handler = (url) => {
    if (url.endsWith('/simulations')) return json(catalogue)
    if (url.includes('/runs?limit=20')) return json([finished])
    if (url.endsWith(`/runs/${RUN_ID}`)) return json(finished)
  }
  render(<SimulationsPage project="shop" permissions={readOnly} />)
  const history = await screen.findByRole('region', { name: 'Run history' })
  expect(screen.getByRole('button', { name: /Start run/ })).toBeDisabled()
  expect(screen.getByText(/needs the simulation run permission/)).toBeInTheDocument()
  expect(screen.getByLabelText('Scenario name')).toBeDisabled()
  fireEvent.click(within(history).getByRole('button', { name: /Refund request/ }))
  const detail = await screen.findByRole('region', { name: /Refund request/ })
  expect(within(detail).getByText('Your refund is on its way')).toBeInTheDocument()
  expect(within(detail).getByText('issue_refund')).toBeInTheDocument()
  expect(within(detail).getByText('not reported by the target')).toBeInTheDocument()
  expect(within(detail).getByText(/target 850 ms · in Unknown · out Unknown/)).toBeInTheDocument()
  expect(within(detail).getByText(/measure the target’s replies only/)).toHaveTextContent('not the run’s total spend')
  expect(within(detail).queryByRole('button', { name: /Cancel run/ })).not.toBeInTheDocument()
  expect(within(detail).queryByRole('button', { name: /Edit selected scenario as new/ })).not.toBeInTheDocument()
  expect(sent.every((s) => s.method === 'GET')).toBe(true)
})

it('validates the draft, starts a run and polls it until it finishes', async () => {
  let polls = 0
  const started = { ...finished, id: NEW_ID, status: 'queued', finished_at: null, turns: [], scenario: { name: 'Greeting', persona: 'Friendly', tasks: [{ goal: 'Say hello', expected: 'hello' }] }, max_turns: 3 }
  const current = () => (polls >= 2 ? { ...started, status: 'passed', finished_at: '2026-09-14T10:00:00Z', turns: finished.turns } : { ...started, status: 'running' })
  let listed: unknown[] = []
  handler = (url, method) => {
    if (url.endsWith('/simulations')) return json(catalogue)
    if (url.endsWith('/runs') && method === 'POST') {
      listed = [started]
      return json(started, 202)
    }
    if (url.includes('/runs?limit=20')) {
      if (listed.length) polls += 1
      return json(listed.length ? [current()] : [])
    }
    if (url.endsWith(`/runs/${NEW_ID}`)) return json(current())
  }
  render(<SimulationsPage project="travel" permissions={operator} pollMs={5} />)
  expect(await screen.findByText('No runs yet on this project.')).toBeInTheDocument()
  expect(screen.getByText('Sandboxed fixtures only')).toBeInTheDocument()

  fireEvent.change(screen.getByLabelText('Scenario name'), { target: { value: 'Greeting' } })
  fireEvent.change(screen.getByLabelText('Persona'), { target: { value: 'Friendly' } })
  fireEvent.change(screen.getByLabelText('Goal'), { target: { value: 'Say hello' } })
  fireEvent.change(screen.getByLabelText('Max turns'), { target: { value: '3' } })
  fireEvent.click(screen.getByRole('button', { name: /Start run/ }))
  expect(screen.getByRole('list', { name: 'Fix before starting' })).toHaveTextContent('Task 1 needs expected text to check for.')
  expect(screen.getByLabelText('Expected text')).toHaveAttribute('aria-invalid', 'true')
  expect(sent.some((s) => s.method === 'POST')).toBe(false)

  fireEvent.change(screen.getByLabelText('Expected text'), { target: { value: 'hello' } })
  fireEvent.click(screen.getByRole('button', { name: /Start run/ }))
  await waitFor(() => expect(sent.find((s) => s.method === 'POST')).toBeDefined())
  expect(sent.find((s) => s.method === 'POST')).toEqual({
    url: '/api/agents/travel/simulations/runs',
    method: 'POST',
    body: { target_id: 'travel-test', scenario: { name: 'Greeting', persona: 'Friendly', tasks: [{ goal: 'Say hello', expected: 'hello' }] }, max_turns: 3 },
  })
  const detail = await screen.findByRole('region', { name: /Greeting/ })
  await waitFor(() => expect(within(detail).getByRole('heading', { name: 'Greeting Passed' })).toBeInTheDocument())
  // The run's status and its one task's outcome.
  expect(within(detail).getAllByText('Passed')).toHaveLength(2)
  expect(within(detail).getByText('Your refund is on its way')).toBeInTheDocument()
  // Terminal: no further status checks are scheduled.
  const after = sent.length
  await new Promise((resolve) => setTimeout(resolve, 40))
  expect(sent.length).toBe(after)
})

it('cancels an active run with run permission', async () => {
  const running = { ...finished, status: 'running', finished_at: null, turns: [] }
  let cancelled = false
  handler = (url, method) => {
    if (url.endsWith('/simulations')) return json(catalogue)
    if (url.endsWith('/cancel') && method === 'POST') {
      cancelled = true
      return json({ ...running, status: 'cancelled', finished_at: '2026-09-14T09:01:00Z' })
    }
    const now = cancelled ? { ...running, status: 'cancelled' } : running
    if (url.includes('/runs?limit=20')) return json([now])
    if (url.endsWith(`/runs/${RUN_ID}`)) return json(now)
  }
  render(<SimulationsPage project="travel" permissions={operator} pollMs={10_000} />)
  fireEvent.click(await screen.findByRole('button', { name: /Refund request/ }))
  const detail = await screen.findByRole('region', { name: /Refund request/ })
  fireEvent.click(within(detail).getByRole('button', { name: 'Cancel run' }))
  await waitFor(() => expect(within(detail).getByText('Cancelled')).toBeInTheDocument())
  expect(sent.filter((s) => s.method === 'POST').map((s) => s.url)).toEqual([`/api/agents/travel/simulations/runs/${RUN_ID}/cancel`])
  expect(within(detail).queryByRole('button', { name: 'Cancel run' })).not.toBeInTheDocument()
})

it('keeps a cancelled run cancelled when older running snapshots answer late', async () => {
  const running = { ...finished, status: 'running', finished_at: null, turns: [] }
  const held: (() => void)[] = []
  const late = () =>
    new Promise<Response>((resolve) => {
      held.push(() => resolve(json(running)))
    })
  const lateList = () =>
    new Promise<Response>((resolve) => {
      held.push(() => resolve(json([running])))
    })
  let listed = 0
  handler = (url, method) => {
    if (url.endsWith('/simulations')) return json(catalogue)
    if (url.endsWith('/cancel') && method === 'POST') return json({ ...running, status: 'cancelled', finished_at: '2026-09-14T09:01:00Z' })
    // The first list answers at once; every later status check is held until after the cancel.
    if (url.includes('/runs?limit=20')) return listed++ === 0 ? json([running]) : lateList()
    if (url.endsWith(`/runs/${RUN_ID}`)) return late()
  }
  // A fetch that ignores its abort signal once sent, as a response already on the wire would.
  const noAbort = vi.fn(async (url: string, init?: RequestInit) => {
    const method = init?.method ?? 'GET'
    sent.push({ url, method, body: undefined })
    return (await handler(url, method, undefined))!
  })
  vi.stubGlobal('fetch', noAbort)
  render(<SimulationsPage project="travel" permissions={operator} pollMs={5} />)
  fireEvent.click(await screen.findByRole('button', { name: /Refund request/ }))
  const detail = await screen.findByRole('region', { name: /Refund request/ })
  // The selected-run load and at least one poll round are in flight.
  await waitFor(() => expect(sent.filter((s) => s.url.includes('/runs?limit=20')).length).toBeGreaterThan(1))
  expect(held.length).toBeGreaterThan(1)
  fireEvent.click(within(detail).getByRole('button', { name: 'Cancel run' }))
  await waitFor(() => expect(within(detail).getByRole('heading', { name: 'Refund request Cancelled' })).toBeInTheDocument())
  held.splice(0).forEach((release) => release())
  await new Promise((resolve) => setTimeout(resolve, 30))
  expect(within(detail).getByRole('heading', { name: 'Refund request Cancelled' })).toBeInTheDocument()
  expect(within(detail).queryByRole('button', { name: 'Cancel run' })).not.toBeInTheDocument()
  expect(within(screen.getByRole('region', { name: 'Run history' })).getByText('Cancelled')).toBeInTheDocument()
  expect(screen.queryByText('Updating')).not.toBeInTheDocument()
})

it('stops polling at its bound and resumes on request', async () => {
  const running = { ...finished, status: 'running', finished_at: null }
  handler = (url) => {
    if (url.endsWith('/simulations')) return json(catalogue)
    if (url.includes('/runs?limit=20')) return json([running])
  }
  render(<SimulationsPage project="travel" permissions={readOnly} pollMs={5} maxPolls={2} />)
  expect(await screen.findByText(/Stopped checking for updates/)).toBeInTheDocument()
  const lists = () => sent.filter((s) => s.url.includes('/runs?limit=20')).length
  expect(lists()).toBe(3) // the initial load and two polls
  fireEvent.click(screen.getByRole('button', { name: 'Check status' }))
  await waitFor(() => expect(lists()).toBe(5))
  expect(await screen.findByText(/Stopped checking for updates/)).toBeInTheDocument()
})

it('drops a slow answer from the previous project after switching', async () => {
  let release: (r: Response) => void = () => {}
  handler = (url) => {
    if (url === '/api/agents/travel/simulations') return new Promise<Response>((resolve) => (release = resolve))
    if (url === '/api/agents/shop/simulations') return json({ ...catalogue, targets: [{ id: 'shop-test', title: 'Shop test agent', description: '' }] })
    if (url.includes('/shop/simulations/runs?limit=20')) return json([])
    if (url.includes('/travel/simulations/runs?limit=20')) return json([finished])
  }
  const view = render(<SimulationsPage project="travel" permissions={readOnly} />)
  view.rerender(<SimulationsPage project="shop" permissions={readOnly} />)
  expect(await screen.findByText('No runs yet on this project.')).toBeInTheDocument()
  release(json(catalogue))
  await new Promise((resolve) => setTimeout(resolve, 20))
  expect(screen.queryByText('Refund request')).not.toBeInTheDocument()
  expect(screen.getByRole('option', { name: 'Shop test agent' })).toBeInTheDocument()
  expect(sent.some((s) => s.url.includes('/travel/simulations/runs'))).toBe(false)
})

const analyst: Permissions = {
  allow: [{ permission: 'admin:simulations:read' }, { permission: 'admin:simulations:run' }, { permission: 'admin:analytics:read' }],
  deny: [],
}
const outOfTurns = { ...finished, status: 'failed', max_turns: 1, scenario_version: 'sha256:5f2a9c1e0b7d', rerun_of: null, outcome: 'turn_limit' }

it('shows a target that cannot run, its reason, and keeps it out of the draft', async () => {
  const blocked = {
    ...catalogue,
    targets: [{ id: 'staging', title: 'Staging agent', description: '', available: false, detail: 'STAGING_URL is not set' }],
    insights: {
      contract: 'ragbits.insights.v1',
      state: 'unconfigured',
      summary: '1 target registered, none can run',
      checks: [{ id: 'target.staging', label: 'Staging agent', ok: false, detail: 'STAGING_URL is not set' }],
      next_action: { label: 'See why no target can run', route: 'simulations', permission: 'admin:simulations:read' },
    },
  }
  handler = (url) => {
    if (url.endsWith('/simulations')) return json(blocked)
    if (url.includes('/runs?limit=20')) return json([])
  }
  render(<SimulationsPage project="travel" permissions={operator} />)
  const setup = await screen.findByRole('region', { name: /Setup/ })
  expect(setup).toHaveTextContent('No target can run')
  expect(setup).toHaveTextContent('1 target registered, none can run')
  expect(within(setup).getByText(/STAGING_URL is not set/)).toBeInTheDocument()
  expect(screen.getByText(/No registered test target can run right now/)).toBeInTheDocument()
  expect(screen.getByRole('option', { name: 'Staging agent (cannot run)' })).toBeDisabled()
  expect(screen.getByRole('button', { name: /Start run/ })).toBeDisabled()
})

it('labels a run out of turns apart from an error and reruns it from the recorded scenario', async () => {
  const rerun = { ...outOfTurns, id: NEW_ID, status: 'queued', finished_at: null, turns: [], rerun_of: RUN_ID }
  handler = (url, method) => {
    if (url.endsWith('/simulations')) return json(catalogue)
    if (url.includes('/runs?limit=20')) return json([outOfTurns])
    if (url.endsWith(`/runs/${RUN_ID}`)) return json(outOfTurns)
    if (url.endsWith('/runs') && method === 'POST') return json(rerun, 202)
    if (url.endsWith(`/runs/${NEW_ID}`)) return json(rerun)
  }
  render(<SimulationsPage project="travel" permissions={analyst} pollMs={60_000} />)
  const history = await screen.findByRole('region', { name: 'Run history' })
  expect(within(history).getByText('Out of turns')).toBeInTheDocument()
  fireEvent.click(within(history).getByRole('button', { name: /Refund request/ }))
  const detail = await screen.findByRole('region', { name: /Refund request/ })
  expect(within(detail).getByRole('status')).toHaveTextContent('The turn budget of 1 ran out before every task passed')
  expect(within(detail).queryByRole('alert')).not.toBeInTheDocument()
  expect(within(detail).getByText('sha256:5f2a9c1e0b7d')).toBeInTheDocument()
  expect(within(detail).getByText(/took 5.00 s/)).toBeInTheDocument()
  expect(within(detail).getByRole('link', { name: 'Target runs in Analytics' })).toHaveAttribute(
    'href',
    '/admin/analytics?dataset=simulations.runs&filter=%5B%22target_id%22%2C%22eq%22%2C%22travel-test%22%5D',
  )

  fireEvent.click(within(detail).getByRole('button', { name: /Rerun/ }))
  await waitFor(() => expect(sent.find((s) => s.method === 'POST')).toBeDefined())
  expect(sent.find((s) => s.method === 'POST')?.body).toEqual({
    target_id: 'travel-test',
    scenario: outOfTurns.scenario,
    max_turns: 1,
    rerun_of: RUN_ID,
  })
  const rerunDetail = await screen.findByRole('region', { name: /Refund request/ })
  expect(await within(rerunDetail).findByText(/Rerun of/)).toBeInTheDocument()
  expect(within(rerunDetail).getByRole('button', { name: RUN_ID.slice(0, 8) })).toBeInTheDocument()
})

it('offers no Analytics link without the Analytics permission', async () => {
  handler = (url) => {
    if (url.endsWith('/simulations')) return json(catalogue)
    if (url.includes('/runs?limit=20')) return json([outOfTurns])
    if (url.endsWith(`/runs/${RUN_ID}`)) return json(outOfTurns)
  }
  render(<SimulationsPage project="travel" permissions={operator} />)
  const history = await screen.findByRole('region', { name: 'Run history' })
  fireEvent.click(within(history).getByRole('button', { name: /Refund request/ }))
  const detail = await screen.findByRole('region', { name: /Refund request/ })
  expect(within(detail).queryByRole('link', { name: /Analytics/ })).not.toBeInTheDocument()
})
