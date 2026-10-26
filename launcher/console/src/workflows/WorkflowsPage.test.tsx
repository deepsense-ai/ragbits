import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { RUNS_REFRESH_MS, WorkflowsPage } from './WorkflowsPage'
import { describeRefusal } from './api'
import type { WorkflowDescriptor } from './types'

/** The legacy shape an application's own router serves: no contract, title or capabilities. */
const legacy: WorkflowDescriptor = {
  id: 'demo',
  name: 'Demo',
  description: 'A test workflow',
  enabled: true,
  production: false,
  triggers: ['manual'],
  config_schema: {
    type: 'object',
    properties: {
      text: { type: 'string', title: 'Text' },
      fixed: { type: 'string', default: 'original', admin_editable: false },
    },
  },
  run_params_schema: {
    type: 'object',
    properties: { text: { type: 'string', title: 'Message' } },
  },
  stats: {
    last_run_at: null,
    last_status: null,
    window_24h: { successful: 2, failed: 8 },
    window_7d: { successful: 5, failed: 8 },
  },
}
/** The `ragbits.workflows/v1` shape `rb2-workflows` serves, for a cancellable background workflow. */
const background: WorkflowDescriptor = {
  contract: 'ragbits.workflows/v1',
  id: 'reindex',
  title: 'Search reindex',
  name: 'Search reindex',
  description: 'Rebuild one collection',
  enabled: true,
  production: true,
  triggers: ['manual'],
  config_schema: { type: 'object', properties: {} },
  run_params_schema: {
    type: 'object',
    properties: { batches: { type: 'integer', title: 'Batches' } },
  },
  capabilities: { manual_run: true, execution: 'background', cancel: true },
  stats: {
    last_run_at: null,
    last_status: null,
    window_24h: { successful: 0, failed: 0 },
    window_7d: { successful: 0, failed: 0 },
  },
}
let sent: { url: string; method: string; body: any }[],
  refuseSave: boolean,
  listed: WorkflowDescriptor[] | null,
  storedConfig: Record<string, unknown>,
  runReply: { status: number; data: unknown } | null,
  statusReplies: unknown[],
  runsReply: unknown[] | null
beforeEach(() => {
  sent = []
  refuseSave = false
  listed = [legacy]
  storedConfig = { text: 'old', fixed: 'original' }
  runReply = null
  statusReplies = []
  runsReply = null
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET',
        body = init?.body ? JSON.parse(String(init.body)) : undefined
      sent.push({ url, method, body })
      const response = (data: unknown, status = 200) =>
        new Response(JSON.stringify(data), { status })
      if (url.endsWith('/workflows'))
        return listed ? response(listed) : new Response('Not Found', { status: 404 })
      if (url.endsWith('/cancel'))
        return response({
          id: 'run1',
          status: 'cancelled',
          summary: 'Stopped after 1/5 batches',
          error: null,
          started_at: '2026-09-09T10:00:00Z',
          terminal: true,
          cancellable: false,
        })
      if (/\/runs\/run1$/.test(url))
        return response(statusReplies.shift() ?? statusReplies[0])
      if (url.endsWith('/run') && runReply)
        return response(runReply.data, runReply.status)
      if (url.includes('/timeseries'))
        return response({ range: '7d', bucket_seconds: 86400, buckets: [] })
      if (url.includes('/runs?'))
        return response(runsReply ?? [
          {
            id: 'r1',
            status: 'failed',
            started_at: '2026-09-09T10:00:00Z',
            summary: 'Failed attempt',
            error: 'Network unavailable',
          },
        ])
      if (url.endsWith('/config'))
        return method === 'GET'
          ? response({
              enabled: true,
              config: storedConfig,
            })
          : response({ status: 'ok' }, refuseSave ? 503 : 200)
      if (url.endsWith('/run'))
        return response({
          status: 'success',
          summary: 'Finished once',
          error: null,
        })
      return response({ status: 'ok' })
    }),
  )
})
afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})
const mount = (...permissions: string[]) =>
  render(
    <WorkflowsPage
      projects={['hostapp', 'secret']}
      permissions={{
        allow: permissions.map((permission) => ({
          permission,
          projects: ['hostapp'],
        })),
        deny: [],
      }}
    />,
  )

it('restricts the project picker and actions independently', async () => {
  mount('admin:workflows:read')
  expect(await screen.findByRole('button', { name: 'View Demo' })).toBeEnabled()
  expect(screen.getByRole('button', { name: 'Run Demo' })).toBeDisabled()
  expect(screen.getByRole('checkbox', { name: 'Enable Demo' })).toBeDisabled()
  expect(
    screen.queryByRole('option', { name: 'secret' }),
  ).not.toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'View Demo' }))
  expect(
    await screen.findByRole('button', { name: 'Save configuration' }),
  ).toBeDisabled()
  fireEvent.click(screen.getByRole('button', { name: 'Runs' }))
  expect(await screen.findByText('Failed attempt')).toBeInTheDocument()
  expect(sent.every((s) => s.method === 'GET')).toBe(true)
})

it('keeps the configuration draft after a failed save and excludes fixed properties', async () => {
  mount('admin:workflows:read', 'admin:workflows:manage')
  fireEvent.click(await screen.findByRole('button', { name: 'Configure Demo' }))
  const input = await screen.findByLabelText('Text')
  fireEvent.change(input, { target: { value: 'draft' } })
  refuseSave = true
  fireEvent.click(screen.getByRole('button', { name: 'Save configuration' }))
  expect(await screen.findByRole('alert')).toBeInTheDocument()
  expect(input).toHaveValue('draft')
  expect(sent.find((s) => s.method === 'PUT')?.body).toEqual({
    enabled: true,
    config: { text: 'draft' },
  })
  refuseSave = false
  fireEvent.click(screen.getByRole('button', { name: 'Save configuration' }))
  await waitFor(() =>
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument(),
  )
})

it('saves unrelated workflow edits while preserving inherited nullable configuration', async () => {
  listed = [{
    ...legacy,
    config_schema: {
      ...legacy.config_schema,
      properties: {
        ...legacy.config_schema.properties,
        command_channels: { anyOf: [{ type: 'array', items: { type: 'string' } }, { type: 'null' }], default: null },
        channel: { anyOf: [{ type: 'string' }, { type: 'null' }], default: null },
      },
    },
  }]
  storedConfig = { ...storedConfig, command_channels: null, channel: null }
  mount('admin:workflows:read', 'admin:workflows:manage')
  fireEvent.click(await screen.findByRole('button', { name: 'Configure Demo' }))
  const input = await screen.findByLabelText('Text')
  expect(screen.getByRole('status', { name: 'Draft state' })).toHaveTextContent('No changes')
  fireEvent.change(input, { target: { value: 'draft' } })
  fireEvent.click(screen.getByRole('button', { name: 'Save configuration' }))
  await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
  expect(sent.find((request) => request.method === 'PUT')?.body).toEqual({
    enabled: true,
    config: { text: 'draft', command_channels: null, channel: null },
  })
})

it('runs once and shows the result in the dialog', async () => {
  mount('admin:workflows:read', 'admin:workflows:run')
  fireEvent.click(await screen.findByRole('button', { name: 'Run Demo' }))
  fireEvent.change(screen.getByLabelText('Message'), {
    target: { value: 'hello' },
  })
  fireEvent.click(screen.getByRole('button', { name: 'Run now' }))
  expect(await screen.findByText('Finished once')).toBeInTheDocument()
  expect(sent.filter((s) => s.method === 'POST')).toEqual([
    {
      url: '/api/agents/hostapp/workflows/demo/run',
      method: 'POST',
      body: { params: { text: 'hello' } },
    },
  ])
  expect(
    within(screen.getByRole('dialog')).queryByRole('button', {
      name: 'Run now',
    }),
  ).not.toBeInTheDocument()
})

it('never polls after a legacy run: its result is final', async () => {
  mount('admin:workflows:read', 'admin:workflows:run')
  fireEvent.click(await screen.findByRole('button', { name: 'Run Demo' }))
  fireEvent.click(screen.getByRole('button', { name: 'Run now' }))
  expect(await screen.findByText('Finished once')).toBeInTheDocument()
  await new Promise((resolve) => setTimeout(resolve, 30))
  expect(sent.some((s) => s.url.includes('/runs/'))).toBe(false)
  expect(screen.queryByRole('button', { name: 'Cancel run' })).not.toBeInTheDocument()
})

const runner = (pollMs = 5) =>
  render(
    <WorkflowsPage
      projects={['hostapp']}
      pollMs={pollMs}
      permissions={{
        allow: ['admin:workflows:read', 'admin:workflows:run'].map((permission) => ({
          permission,
          projects: ['hostapp'],
        })),
        deny: [],
      }}
    />,
  )

it('polls a background run and cancels it because the workflow advertises cancellation', async () => {
  listed = [background]
  runReply = {
    status: 202,
    data: {
      id: 'run1',
      run_id: 'run1',
      status: 'queued',
      summary: '',
      error: null,
      terminal: false,
      cancellable: true,
    },
  }
  statusReplies = [
    {
      id: 'run1',
      status: 'running',
      summary: '1/5 batches',
      error: null,
      started_at: '2026-09-09T10:00:00Z',
      terminal: false,
      cancellable: true,
    },
  ]
  runner()
  expect(await screen.findByText('Background')).toBeInTheDocument()
  expect(screen.queryByText('Test')).not.toBeInTheDocument()
  fireEvent.click(
    await screen.findByRole('button', { name: 'Run Search reindex' }),
  )
  fireEvent.click(screen.getByRole('button', { name: 'Run now' }))
  expect(await screen.findByText('1/5 batches')).toBeInTheDocument()
  expect(screen.getByText(/Running in the background/)).toBeInTheDocument()
  fireEvent.click(screen.getByRole('button', { name: 'Cancel run' }))
  expect(
    await screen.findByText('Stopped after 1/5 batches'),
  ).toBeInTheDocument()
  expect(
    screen.queryByRole('button', { name: 'Cancel run' }),
  ).not.toBeInTheDocument()
  expect(sent.filter((s) => s.method === 'POST').map((s) => s.url)).toEqual([
    '/api/agents/hostapp/workflows/reindex/run',
    '/api/agents/hostapp/workflows/reindex/runs/run1/cancel',
  ])
})

it('offers no cancellation when the adapter cannot cancel', async () => {
  listed = [
    {
      ...background,
      capabilities: { manual_run: true, execution: 'background', cancel: false },
    },
  ]
  runReply = {
    status: 202,
    data: {
      id: 'run1',
      run_id: 'run1',
      status: 'queued',
      summary: 'Queued',
      error: null,
      terminal: false,
    },
  }
  statusReplies = [
    {
      id: 'run1',
      status: 'running',
      summary: 'Still going',
      error: null,
      started_at: '2026-09-09T10:00:00Z',
      terminal: false,
    },
  ]
  runner()
  fireEvent.click(
    await screen.findByRole('button', { name: 'Run Search reindex' }),
  )
  fireEvent.click(screen.getByRole('button', { name: 'Run now' }))
  expect(await screen.findByText('Still going')).toBeInTheDocument()
  expect(
    screen.queryByRole('button', { name: 'Cancel run' }),
  ).not.toBeInTheDocument()
})

it("shows the project's refusal and disables Run for a disabled workflow", async () => {
  listed = [{ ...legacy, enabled: false }, { ...background, enabled: false }]
  runReply = { status: 409, data: { detail: 'Workflow is disabled' } }
  runner()
  expect(
    await screen.findByRole('button', { name: 'Run Search reindex' }),
  ).toBeDisabled()
  // The legacy router ran a switched-off workflow manually; its button keeps that behaviour.
  expect(screen.getByRole('button', { name: 'Run Demo' })).toBeEnabled()
  fireEvent.click(screen.getByRole('button', { name: 'Run Demo' }))
  fireEvent.click(screen.getByRole('button', { name: 'Run now' }))
  expect(await screen.findByRole('alert')).toHaveTextContent(
    'Workflow is disabled',
  )
})

it('reports a project without the workflow feature as unavailable', async () => {
  listed = null
  mount('admin:workflows:read')
  expect(await screen.findByRole('alert')).toHaveTextContent(
    'Workflows are unavailable on this project.',
  )
})

it('turns validation refusals into sentences', () => {
  expect(
    describeRefusal(
      422,
      JSON.stringify({
        detail: [{ loc: ['max_items'], msg: 'Input should be greater than 0' }],
      }),
    ),
  ).toBe('max_items: Input should be greater than 0')
  expect(
    describeRefusal(
      409,
      JSON.stringify({
        detail: {
          message: 'Workflow configuration is invalid',
          errors: [{ loc: ['audience'], msg: 'Field required' }],
        },
      }),
    ),
  ).toBe('Workflow configuration is invalid: audience: Field required')
  expect(
    describeRefusal(404, JSON.stringify({ detail: 'Unknown workflow' })),
  ).toBe('Unknown workflow')
  expect(describeRefusal(503, 'project is not running\n')).toBe(
    'project is not running',
  )
})

it('tracks the draft: an unsaved indicator, Reset back to the saved values, and Close asks before discarding', async () => {
  const confirm = vi.fn(() => false)
  vi.stubGlobal('confirm', confirm)
  mount('admin:workflows:read', 'admin:workflows:manage')
  fireEvent.click(await screen.findByRole('button', { name: 'Configure Demo' }))
  const input = await screen.findByLabelText('Text')
  const indicator = screen.getByRole('status', { name: 'Draft state' })
  expect(indicator).toHaveTextContent('No changes')
  fireEvent.change(input, { target: { value: 'draft' } })
  expect(indicator).toHaveTextContent('Unsaved changes')
  fireEvent.click(screen.getByRole('button', { name: 'Reset' }))
  expect(input).toHaveValue('old')
  expect(indicator).toHaveTextContent('No changes')
  fireEvent.click(screen.getByRole('switch', { name: 'Enabled' }))
  expect(indicator).toHaveTextContent('Unsaved changes')
  fireEvent.click(screen.getByRole('button', { name: 'Close' }))
  expect(confirm).toHaveBeenCalledOnce()
  expect(screen.getByRole('dialog')).toBeInTheDocument()
  confirm.mockReturnValue(true)
  fireEvent.keyDown(window, { key: 'Escape' })
  await waitFor(() =>
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument(),
  )
  expect(sent.some((s) => s.method === 'PUT')).toBe(false)
})

it('keeps fixed bindings behind one collapsed disclosure', async () => {
  mount('admin:workflows:read', 'admin:workflows:manage')
  fireEvent.click(await screen.findByRole('button', { name: 'Configure Demo' }))
  await screen.findByLabelText('Text')
  const disclosure = screen.getByRole('button', { name: /Fixed bindings/ })
  expect(disclosure).toHaveAttribute('aria-expanded', 'false')
  expect(screen.queryByText('original')).toBeNull()
  fireEvent.click(disclosure)
  expect(disclosure).toHaveAttribute('aria-expanded', 'true')
  expect(screen.getByText('original')).toBeInTheDocument()
})

it('re-reads the run history only while the Runs tab is open', async () => {
  vi.useFakeTimers({ shouldAdvanceTime: true })
  try {
    mount('admin:workflows:read')
    fireEvent.click(await screen.findByRole('button', { name: 'View Demo' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Runs' }))
    expect(await screen.findByText('Failed attempt')).toBeInTheDocument()
    const reads = () => sent.filter((s) => s.url.includes('/runs?')).length
    const before = reads()
    await vi.advanceTimersByTimeAsync(RUNS_REFRESH_MS)
    await waitFor(() => expect(reads()).toBe(before + 1))
    fireEvent.click(screen.getByRole('button', { name: 'Configuration' }))
    const left = reads()
    await vi.advanceTimersByTimeAsync(RUNS_REFRESH_MS * 2)
    expect(reads()).toBe(left)
  } finally {
    vi.useRealTimers()
  }
})

it('shows a run with nothing to add as a plain row rather than a disclosure', async () => {
  runsReply = [{ id: 'r2', status: 'success', started_at: '2026-09-09T10:00:00Z', summary: '', error: null }]
  mount('admin:workflows:read')
  fireEvent.click(await screen.findByRole('button', { name: 'View Demo' }))
  fireEvent.click(await screen.findByRole('button', { name: 'Runs' }))
  const status = await screen.findByText('success')
  expect(status.closest('details')).toBeNull()
})
