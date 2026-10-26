import { afterEach, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { VectorStorePage } from './VectorStorePage'

const permissions = { allow: [{ permission: 'admin:vector_store:read' }, { permission: 'admin:vector_store:manage' }], deny: [] }
const index = { id: 'docs', dimensions: 2, metric: 'cosine', description: 'Knowledge', count: 1 }
const record = { id: 'one', vector: [1, 0], text: 'A guide', metadata: { kind: 'guide' } }
afterEach(() => { cleanup(); vi.unstubAllGlobals() })

function mockApi() {
  const fetch = vi.fn(async (url: string, init?: RequestInit) => {
    let data: unknown
    if (url.endsWith('/vector-store')) data = { contract: 'ragbits.vector-store.v1', tenants: ['acme', 'other'] }
    else if (url.includes('/search')) data = { hits: [{ record, score: 1 }] }
    else if (url.includes('/records')) data = { records: [record], next_cursor: null }
    else if (init?.method === 'POST') data = index
    else data = { indexes: [index], index_count: 1, record_count: 1 }
    return new Response(JSON.stringify(data), { headers: { 'Content-Type': 'application/json' } })
  })
  vi.stubGlobal('fetch', fetch)
  return fetch
}

it('does not fetch without read permission', () => {
  const fetch = mockApi()
  render(<VectorStorePage project="demo" permissions={{ allow: [], deny: [] }} />)
  expect(screen.getByRole('alert').textContent).toContain('permission')
  expect(fetch).not.toHaveBeenCalled()
})

it('shows counts, browses and searches the selected tenant and index', async () => {
  const fetch = mockApi()
  render(<VectorStorePage project="demo" permissions={permissions} />)
  expect(await screen.findByText('1 indexes · 1 records')).toBeTruthy()
  expect(await screen.findByText('A guide')).toBeTruthy()
  fireEvent.change(screen.getByLabelText('Query vector (JSON array)'), { target: { value: '[1,0]' } })
  fireEvent.click(screen.getByRole('button', { name: 'Search' }))
  expect(await screen.findByText('Score 1.0000')).toBeTruthy()
  const call = fetch.mock.calls.find(([url]) => url.includes('/search'))!
  expect(call[0]).toContain('/indexes/docs/search?tenant=acme')
  expect(JSON.parse(String(call[1]?.body))).toEqual({ vector: [1, 0], limit: 10, metadata: {} })
  fireEvent.change(screen.getByLabelText('Tenant'), { target: { value: 'other' } })
  await waitFor(() => expect(fetch.mock.calls.some(([url]) => url.includes('/indexes?tenant=other'))).toBe(true))
  expect(screen.queryByText('Score 1.0000')).toBeNull()
})

it('hides writes for read-only operators', async () => {
  mockApi()
  render(<VectorStorePage project="demo" permissions={{ allow: [{ permission: 'admin:vector_store:read' }], deny: [] }} />)
  await screen.findByText('A guide')
  expect(screen.queryByText('Create index')).toBeNull()
  expect(screen.queryByText('Store records')).toBeNull()
  expect(screen.queryByRole('button', { name: 'Delete index' })).toBeNull()
})

it('reports malformed JSON without sending a search', async () => {
  const fetch = mockApi()
  render(<VectorStorePage project="demo" permissions={permissions} />)
  await screen.findByText('A guide')
  fireEvent.change(screen.getByLabelText('Query vector (JSON array)'), { target: { value: 'not JSON' } })
  fireEvent.click(screen.getByRole('button', { name: 'Search' }))
  expect(await screen.findByRole('alert')).toBeTruthy()
  expect(fetch.mock.calls.some(([url]) => url.includes('/search'))).toBe(false)
})

it('explains unavailable extensions', async () => {
  vi.stubGlobal('fetch', vi.fn(async () => new Response('{"detail":"Not Found"}', { status: 404 })))
  render(<VectorStorePage project="demo" permissions={permissions} />)
  expect((await screen.findByRole('alert')).textContent).toContain('Configure the vector_store extension')
})
