import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import { WorkflowsPage } from './WorkflowsPage'
import type { BotSummary } from './types'

const bot: BotSummary = {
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
let sent: { url: string; method: string; body: any }[], refuseSave: boolean
beforeEach(() => {
  sent = []
  refuseSave = false
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET',
        body = init?.body ? JSON.parse(String(init.body)) : undefined
      sent.push({ url, method, body })
      const response = (data: unknown, status = 200) =>
        new Response(JSON.stringify(data), { status })
      if (url.endsWith('/workflows')) return response([bot])
      if (url.includes('/timeseries'))
        return response({ range: '7d', bucket_seconds: 86400, buckets: [] })
      if (url.includes('/runs?'))
        return response([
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
              config: { text: 'old', fixed: 'original' },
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
  mount('workflows.read')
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
  mount('workflows.read', 'workflows.manage')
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

it('runs once and shows the result in the dialog', async () => {
  mount('workflows.read', 'workflows.run')
  fireEvent.click(await screen.findByRole('button', { name: 'Run Demo' }))
  fireEvent.change(screen.getByLabelText('Message'), {
    target: { value: 'hello' },
  })
  fireEvent.click(screen.getByRole('button', { name: 'Run now' }))
  expect(await screen.findByText('Finished once')).toBeInTheDocument()
  expect(sent.filter((s) => s.method === 'POST')).toEqual([
    {
      url: '/ragbits/api/agents/hostapp/workflows/demo/run',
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
