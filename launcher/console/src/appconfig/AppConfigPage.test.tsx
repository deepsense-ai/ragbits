import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { CONFIG_MANAGE, CONFIG_READ, type Permissions } from '../permissions'
import { draftOf, editorFor, parseDraft, provenance, type ConfigField } from './api'
import { AppConfigPage } from './AppConfigPage'

const permissions = (...ids: string[]): Permissions => ({
  allow: ids.map((permission) => ({ permission, projects: null })),
  deny: [],
})

const field = (overrides: Partial<ConfigField>): ConfigField => ({
  name: 'x',
  label: 'X',
  description: '',
  schema: { type: 'string' },
  env: null,
  editable: false,
  secret: false,
  source: 'default',
  set: true,
  value: '',
  default: '',
  updated_at: null,
  updated_by: null,
  ...overrides,
})

let fields: ConfigField[]
let sent: { url: string; method: string; body: unknown }[]

beforeEach(() => {
  sent = []
  fields = [
    field({ name: 'model', label: 'Model', value: 'openai:gpt-4o-mini', env: 'PYDANTIC_AI_MODEL' }),
    field({
      name: 'turns_per_hour',
      label: 'Turns per hour',
      description: 'Turns one user may start per hour.',
      schema: { type: 'integer', minimum: 0 },
      env: 'RAGBITS_TURNS_PER_HOUR',
      editable: true,
      value: 120,
      default: 120,
    }),
    field({ name: 'openai_api_key', label: 'Openai api key', secret: true, set: false, value: null, default: null }),
  ]
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      const method = init?.method ?? 'GET'
      const body = init?.body ? JSON.parse(String(init.body)) : undefined
      sent.push({ url, method, body })
      const name = url.split('/').pop()
      if (method === 'PUT') {
        if (body.value < 0) return new Response(JSON.stringify({ detail: 'turns_per_hour: must be >= 0' }), { status: 422 })
        fields = fields.map((f) => (f.name === name ? { ...f, value: body.value, source: 'console', updated_by: 'ada@example.com' } : f))
        return new Response(JSON.stringify(fields.find((f) => f.name === name)))
      }
      if (method === 'DELETE') {
        fields = fields.map((f) => (f.name === name ? { ...f, value: f.default, source: 'default', updated_by: null } : f))
        return new Response(JSON.stringify(fields.find((f) => f.name === name)))
      }
      return new Response(JSON.stringify({ config: 'Config', fields }))
    }),
  )
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

it('lists every field, editable apart from read-only, and never a secret', async () => {
  render(<AppConfigPage project="travel" permissions={permissions(CONFIG_READ)} />)
  expect(await screen.findByLabelText('Turns per hour value')).toHaveValue(120)
  expect(screen.getByText('openai:gpt-4o-mini')).toBeInTheDocument()
  expect(screen.getByText('Not set')).toBeInTheDocument()
  expect(screen.queryByLabelText('Model value')).toBeNull()
  expect(sent[0]).toEqual({ url: '/api/agents/travel/config', method: 'GET', body: undefined })
})

it('sends a changed value and shows who changed it', async () => {
  render(<AppConfigPage project="travel" permissions={permissions(CONFIG_READ, CONFIG_MANAGE)} />)
  const input = await screen.findByLabelText('Turns per hour value')
  fireEvent.change(input, { target: { value: '30' } })
  fireEvent.click(screen.getByRole('button', { name: 'Save' }))

  await waitFor(() => expect(screen.getByText(/Changed in the console by ada@example.com/)).toBeInTheDocument())
  expect(sent.at(-1)).toEqual({ url: '/api/agents/travel/config/turns_per_hour', method: 'PUT', body: { value: 30 } })

  fireEvent.click(screen.getByRole('button', { name: 'Reset' }))
  await waitFor(() => expect(screen.queryByRole('button', { name: 'Reset' })).toBeNull())
  expect(sent.at(-1)).toEqual({ url: '/api/agents/travel/config/turns_per_hour', method: 'DELETE', body: undefined })
})

it("shows the project's refusal beside the field", async () => {
  render(<AppConfigPage project="travel" permissions={permissions(CONFIG_READ, CONFIG_MANAGE)} />)
  fireEvent.change(await screen.findByLabelText('Turns per hour value'), { target: { value: '-1' } })
  fireEvent.click(screen.getByRole('button', { name: 'Save' }))
  expect(await screen.findByRole('alert')).toHaveTextContent('turns_per_hour: must be >= 0')
})

it('offers no change without config.manage', async () => {
  render(<AppConfigPage project="travel" permissions={permissions(CONFIG_READ)} />)
  expect(await screen.findByLabelText('Turns per hour value')).toBeDisabled()
  expect(screen.getByRole('button', { name: 'Save' })).toBeDisabled()
})

it('reads nothing without config.read', () => {
  render(<AppConfigPage project="travel" permissions={permissions()} />)
  expect(screen.getByText(/App config access is required/)).toBeInTheDocument()
  expect(sent).toEqual([])
})

it('says how to add one when the project serves no app config', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ detail: 'Not Found' }), { status: 404 })))
  render(<AppConfigPage project="travel" permissions={permissions(CONFIG_READ)} />)
  expect(await screen.findByText(/app.set_app_config\(config\)/)).toBeInTheDocument()
})

describe('editing a value', () => {
  it('picks an editor from the schema', () => {
    expect(editorFor({ type: 'boolean' })).toBe('boolean')
    expect(editorFor({ type: 'integer' })).toBe('integer')
    expect(editorFor({ type: 'string', enum: ['a', 'b'] })).toBe('choice')
    expect(editorFor({ type: 'array', items: { type: 'string' } })).toBe('json')
    expect(editorFor({ anyOf: [{ type: 'string' }, { type: 'null' }] })).toBe('json')
  })

  it('parses what was typed, refusing what the editor cannot send', () => {
    expect(parseDraft('integer', '12')).toEqual({ value: 12 })
    expect(parseDraft('integer', '1.5')).toEqual({ error: 'Enter a whole number.' })
    expect(parseDraft('number', '')).toEqual({ error: 'Enter a number.' })
    expect(parseDraft('json', '["a"]')).toEqual({ value: ['a'] })
    expect(parseDraft('json', '[a')).toEqual({ error: 'Enter valid JSON.' })
    expect(parseDraft('boolean', 'true')).toEqual({ value: true })
    expect(draftOf('json', ['a'])).toBe('[\n  "a"\n]')
  })

  it('says where a value came from', () => {
    expect(provenance(field({ source: 'environment', env: 'RAGBITS_TURNS_PER_HOUR' }))).toBe('From RAGBITS_TURNS_PER_HOUR')
    expect(provenance(field({ source: 'default' }))).toBe('Default')
  })
})
