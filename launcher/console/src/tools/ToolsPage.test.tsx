import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { TOOLS_READ, TOOLS_RUN, type Permissions } from '../permissions'
import { groupTools, parseArguments, type ConsoleTool } from './api'
import { ToolsPage } from './ToolsPage'

const permissions = (...ids: string[]): Permissions => ({
  allow: ids.map((permission) => ({ permission, projects: null })),
  deny: [],
})

const tool = (name: string, extra: Partial<ConsoleTool> = {}): ConsoleTool => ({
  name,
  title: name,
  description: `${name} does things.`,
  group: null,
  confirm: false,
  read_only: null,
  destructive: null,
  scope: null,
  input_schema: { type: 'object', properties: {} },
  output_schema: { type: 'string' },
  ...extra,
})

const TOOLS = [
  tool('get_current_date', { title: 'Current date', group: 'Utility', read_only: true, scope: 'calendar:read' }),
  tool('send_message', {
    title: 'Send message',
    group: 'Slack',
    confirm: true,
    input_schema: { type: 'object', properties: { text: { type: 'string', title: 'Text' } }, required: ['text'] },
  }),
]

let sent: { url: string; method: string; body: unknown }[]

beforeEach(() => {
  sent = []
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET'
      const body = init?.body ? JSON.parse(String(init.body)) : undefined
      sent.push({ url, method, body })
      if (method === 'POST') {
        const name = url.split('/').at(-2)
        return new Response(JSON.stringify({ name, ok: true, result: { echoed: body.arguments }, elapsed_ms: 7 }))
      }
      return new Response(JSON.stringify({ tools: TOOLS }))
    }),
  )
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

describe('tool helpers', () => {
  it('groups by name with the ungrouped last and filters on any text', () => {
    const grouped = groupTools([tool('b'), tool('a', { group: 'Z' }), tool('c', { group: 'A' })])
    expect(grouped.map(([group]) => group)).toEqual(['A', 'Z', ''])
    expect(groupTools(TOOLS, 'slack').map(([, list]) => list.map((entry) => entry.name))).toEqual([['send_message']])
  })

  it.each([
    ['', {}],
    ['{"a": 1}', { a: 1 }],
  ])('parses %j as arguments', (text, expected) => {
    expect(parseArguments(text)).toEqual(expected)
  })

  it.each(['[]', '1', '{'])('refuses %j as arguments', (text) => {
    expect(typeof parseArguments(text)).toBe('string')
  })
})

it('lists the declarations and calls a tool with JSON arguments', async () => {
  render(<ToolsPage project="travel" permissions={permissions(TOOLS_READ, TOOLS_RUN)} />)
  fireEvent.click(await screen.findByRole('button', { name: /Current date/ }))
  fireEvent.click(screen.getByRole('button', { name: 'JSON' }))
  fireEvent.change(screen.getByLabelText('Arguments as JSON'), { target: { value: '{"tz": "UTC"}' } })
  fireEvent.click(screen.getByRole('button', { name: /Call tool/ }))

  expect(await screen.findByText('Succeeded')).toBeTruthy()
  expect(sent.at(-1)).toEqual({
    url: '/api/agents/travel/tools/get_current_date/call',
    method: 'POST',
    body: { arguments: { tz: 'UTC' } },
  })
})

it('says which tools only read and the scope a tool is gated on', async () => {
  render(<ToolsPage project="travel" permissions={permissions(TOOLS_READ, TOOLS_RUN)} />)
  const item = await screen.findByRole('button', { name: /Current date/ })
  expect(item.textContent).toContain('reads')
  expect(screen.getByRole('button', { name: /Send message/ }).textContent).not.toContain('reads')

  fireEvent.click(item)
  expect(screen.getByText('Read-only')).toBeTruthy()
  expect(screen.getByText('calendar:read')).toBeTruthy()
})

it('asks before calling a tool that acts', async () => {
  render(<ToolsPage project="travel" permissions={permissions(TOOLS_READ, TOOLS_RUN)} />)
  fireEvent.click(await screen.findByRole('button', { name: /Send message/ }))
  fireEvent.click(screen.getByRole('button', { name: 'JSON' }))
  fireEvent.change(screen.getByLabelText('Arguments as JSON'), { target: { value: '{"text": "hi"}' } })
  fireEvent.click(screen.getByRole('button', { name: /Call tool/ }))

  expect(screen.getByRole('button', { name: /Confirm call/ })).toBeTruthy()
  expect(sent.filter((call) => call.method === 'POST')).toEqual([])

  fireEvent.click(screen.getByRole('button', { name: /Confirm call/ }))
  await waitFor(() => expect(sent.filter((call) => call.method === 'POST')).toHaveLength(1))
})

it('lists without calling when the operator may only read', async () => {
  render(<ToolsPage project="travel" permissions={permissions(TOOLS_READ)} />)
  await screen.findByRole('button', { name: /Current date/ })
  expect(screen.getByRole('button', { name: /Call tool/ })).toBeDisabled()
})

it('reads nothing without tools.read', () => {
  render(<ToolsPage project="travel" permissions={permissions()} />)
  expect(sent).toEqual([])
})
