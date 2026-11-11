import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { CHANNELS_MANAGE, CHANNELS_READ, PROJECT_USERS_MANAGE, type Permissions } from '../permissions'
import type { ChannelKey, ConsoleChannel } from './api'
import { ChannelsPage } from './ChannelsPage'

const permissions = (...ids: string[]): Permissions => ({
  allow: ids.map((permission) => ({ permission, projects: null })),
  deny: [],
})

const KEY: ChannelKey = {
  id: 'k1',
  label: 'Claude Desktop',
  service_account: 'support',
  prefix: 'rmk_ab12',
  resource: 'https://ragbits.example.com/mcp',
  created_at: '2026-11-01T10:00:00Z',
  created_by: 'ops@example.com',
  last_used_at: null,
}

const mcp = (keys: ChannelKey[]): ConsoleChannel => ({
  id: 'mcp',
  title: 'MCP',
  summary: null,
  parts: ['routes'],
  described: true,
  facts: [],
  endpoints: [],
  files: [],
  links: [],
  problems: [],
  actions: ['mint_key', 'revoke_key'],
  options: { service_accounts: ['support', 'sales'] },
  keys,
})

let calls: { url: string; init?: RequestInit }[]
let keys: ChannelKey[]
let secret: string

beforeEach(() => {
  calls = []
  keys = [KEY]
  secret = 'rmk_cd34_supersecret'
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url, init })
      if (init?.method === 'POST') {
        const action = JSON.parse(String(init.body)) as { name: string; arguments: Record<string, string> }
        if (action.name === 'mint_key') {
          const key = { ...KEY, id: `k${keys.length + 1}`, prefix: secret.slice(0, 8), label: action.arguments.label, service_account: action.arguments.service_account }
          keys = [...keys, key]
          return new Response(JSON.stringify({ result: { key, secret } }))
        }
        keys = keys.filter((key) => key.id !== action.arguments.key)
        return new Response(JSON.stringify({ result: {} }))
      }
      return new Response(JSON.stringify({ channels: [mcp(keys)] }))
    }),
  )
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const posted = () =>
  calls.filter((call) => call.init?.method === 'POST').map((call) => [call.url, JSON.parse(String(call.init?.body))])

it('lists the keys by prefix, with no locations panel for a keys-only channel', async () => {
  render(<ChannelsPage project="travel" permissions={permissions(CHANNELS_READ, CHANNELS_MANAGE, PROJECT_USERS_MANAGE)} />)
  const panel = await screen.findByRole('region', { name: 'Service account keys' })
  const row = within(panel).getByTestId('key-k1')
  expect(row.textContent).toContain('Claude Desktop')
  expect(row.textContent).toContain('rmk_ab12')
  expect(row.textContent).toContain('support')
  expect(row.textContent).toContain('Never')
  expect(screen.queryByRole('region', { name: 'Locations' })).toBeNull()
})

it('mints a key for a service account and shows its secret once', async () => {
  render(<ChannelsPage project="travel" permissions={permissions(CHANNELS_READ, CHANNELS_MANAGE, PROJECT_USERS_MANAGE)} />)
  const panel = await screen.findByRole('region', { name: 'Service account keys' })
  fireEvent.change(within(panel).getByLabelText('Service account'), { target: { value: 'claude-desktop' } })
  fireEvent.change(within(panel).getByLabelText('Label'), { target: { value: 'Laptop' } })
  fireEvent.click(within(panel).getByRole('button', { name: 'Mint key' }))

  const shown = await screen.findByRole('status', { name: 'New key secret' })
  expect(shown.textContent).toContain(secret)
  expect(shown.textContent).toContain("won't be shown again")
  expect(within(shown).getByRole('button', { name: 'Copy the key secret' })).toBeTruthy()
  expect(posted()).toEqual([
    ['/api/agents/travel/channels/mcp/actions', { name: 'mint_key', arguments: { service_account: 'claude-desktop', label: 'Laptop' } }],
  ])
  expect(await screen.findByTestId('key-k2')).toBeTruthy()

  // Another mint replaces the secret; nothing keeps the first one.
  secret = 'rmk_ef56_othersecret'
  fireEvent.change(within(panel).getByLabelText('Service account'), { target: { value: 'support' } })
  fireEvent.click(within(panel).getByRole('button', { name: 'Mint key' }))
  expect((await screen.findByText('rmk_ef56_othersecret')).textContent).toBe('rmk_ef56_othersecret')
  expect(screen.queryByText('rmk_cd34_supersecret')).toBeNull()
})

it('drops the secret when the panel closes', async () => {
  const { unmount } = render(
    <ChannelsPage project="travel" permissions={permissions(CHANNELS_READ, CHANNELS_MANAGE, PROJECT_USERS_MANAGE)} />,
  )
  const panel = await screen.findByRole('region', { name: 'Service account keys' })
  fireEvent.change(within(panel).getByLabelText('Service account'), { target: { value: 'support' } })
  fireEvent.click(within(panel).getByRole('button', { name: 'Mint key' }))
  await screen.findByRole('status', { name: 'New key secret' })
  unmount()
  render(<ChannelsPage project="travel" permissions={permissions(CHANNELS_READ, CHANNELS_MANAGE, PROJECT_USERS_MANAGE)} />)
  await screen.findByRole('region', { name: 'Service account keys' })
  expect(screen.queryByRole('status', { name: 'New key secret' })).toBeNull()
})

it('revokes a key only after a confirming click', async () => {
  render(<ChannelsPage project="travel" permissions={permissions(CHANNELS_READ, CHANNELS_MANAGE)} />)
  const row = await screen.findByTestId('key-k1')
  fireEvent.click(within(row).getByRole('button', { name: 'Revoke' }))
  expect(posted()).toEqual([])
  fireEvent.click(within(row).getByRole('button', { name: 'Confirm revoke' }))
  await vi.waitFor(() => expect(screen.queryByTestId('key-k1')).toBeNull())
  expect(posted()).toEqual([['/api/agents/travel/channels/mcp/actions', { name: 'revoke_key', arguments: { key: 'k1' } }]])
})

it('says which permission minting needs, and revoking', async () => {
  const { unmount } = render(<ChannelsPage project="travel" permissions={permissions(CHANNELS_READ, CHANNELS_MANAGE)} />)
  let panel = await screen.findByRole('region', { name: 'Service account keys' })
  expect((within(panel).getByRole('button', { name: 'Mint key' }) as HTMLButtonElement).disabled).toBe(true)
  expect(panel.textContent).toContain('Needs Manage project users')
  expect((within(panel).getByRole('button', { name: 'Revoke' }) as HTMLButtonElement).disabled).toBe(false)
  unmount()

  render(<ChannelsPage project="travel" permissions={permissions(CHANNELS_READ, PROJECT_USERS_MANAGE)} />)
  panel = await screen.findByRole('region', { name: 'Service account keys' })
  expect((within(panel).getByRole('button', { name: 'Mint key' }) as HTMLButtonElement).disabled).toBe(true)
  expect((within(panel).getByRole('button', { name: 'Revoke' }) as HTMLButtonElement).disabled).toBe(true)
  expect(panel.textContent).toContain('Needs Manage channel locations')
})

it('offers the existing service accounts to pick from', async () => {
  render(<ChannelsPage project="travel" permissions={permissions(CHANNELS_READ, CHANNELS_MANAGE, PROJECT_USERS_MANAGE)} />)
  const panel = await screen.findByRole('region', { name: 'Service account keys' })
  const options = [...panel.querySelectorAll('datalist option')].map((option) => option.getAttribute('value'))
  expect(options).toEqual(['support', 'sales'])
})
