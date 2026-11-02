import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import {
  CHANNELS_MANAGE,
  CHANNELS_MEMORY_MANAGE,
  CHANNELS_MEMORY_READ,
  CHANNELS_READ,
  CONVERSATIONS_READ,
  PROJECT_SCOPES_MANAGE,
  PROJECT_USERS_MANAGE,
  type Permissions,
} from '../permissions'
import type { ChannelLocation, ConsoleChannel, LocationBinding } from './api'
import { ChannelsPage } from './ChannelsPage'

const permissions = (...ids: string[]): Permissions => ({
  allow: ids.map((permission) => ({ permission, projects: null })),
  deny: [],
})
const ALL = [
  CHANNELS_READ,
  CHANNELS_MANAGE,
  PROJECT_USERS_MANAGE,
  PROJECT_SCOPES_MANAGE,
  CONVERSATIONS_READ,
  CHANNELS_MEMORY_READ,
  CHANNELS_MEMORY_MANAGE,
]

const binding = (connection: string, extra: Partial<LocationBinding>): LocationBinding => ({
  connection,
  name: connection[0].toUpperCase() + connection.slice(1),
  credential: 'shared',
  bound: false,
  authorized: true,
  available: false,
  effective: false,
  required_scope: `connections:${connection}`,
  provider_health: 'unknown',
  ...extra,
})

const TRAVEL: ChannelLocation = {
  id: 'C0TRV',
  label: '#travel',
  kind: 'channel',
  status: 'enabled',
  service_account: 'support',
  service_accounts: ['support', 'sales'],
  shared_with: ['#ops'],
  roles: ['slack-location', 'trip-planner'],
  scopes: ['trips:search'],
  connections: ['amadeus'],
  facts: [
    { label: 'Provider', value: 'slack-location', help: null, secret: false },
    { label: 'Subject', value: 'T0DEV:C0TRV', help: null, secret: false },
  ],
  direct_scopes: ['connections:weather'],
  denied_scopes: ['trips:book'],
  assignable_roles: ['slack-location', 'trip-planner', 'trip-viewer'],
  provenance: [
    { scope: 'trips:book', sources: ['role trip-planner'], denied: true, effective: false },
    { scope: 'trips:search', sources: ['role trip-planner'], denied: false, effective: true },
    { scope: 'custom:thing', sources: null, denied: false, effective: true },
  ],
  bindings: [
    binding('amadeus', { bound: true, available: true, effective: true, state: 'connected', last_event: { event: 'bound', by: 'ops@x', at: '2026-10-26T09:00:00Z' } }),
    binding('gdrive', { credential: 'account', state: 'pending', pending_until: '2026-10-28T12:00:00Z' }),
    binding('hotelbeds', { authorized: false, state: 'missing_permission' }),
    binding('weather', { state: 'revoked', last_event: { event: 'unbound', by: 'M. H.', at: '2026-10-26T10:00:00Z' } }),
  ],
}
const OFFSITE: ChannelLocation = {
  id: 'C0OFF',
  label: 'C0OFF',
  kind: 'channel',
  status: 'requested',
  roles: [],
  scopes: [],
  connections: [],
  facts: [
    { label: 'Last asked', value: '2026-10-28T11:30:00Z', help: null, secret: false },
    { label: 'Asked an operator', value: '2 person(s)', help: null, secret: false },
  ],
}
const MARKETING: ChannelLocation = { ...TRAVEL, id: 'C0MKT', label: '#marketing-trips', status: 'disabled', bindings: [] }

const slack = (locations: ChannelLocation[]): ConsoleChannel => ({
  id: 'slack',
  title: 'Slack',
  summary: null,
  parts: ['routes'],
  described: true,
  facts: [],
  endpoints: [],
  files: [],
  links: [],
  problems: [],
  actions: ['enable', 'disable', 'set_access', 'bind_connection', 'unbind_connection', 'cancel_consent', 'dismiss'],
  locations,
})

let calls: { url: string; init?: RequestInit }[]
let memory: unknown

beforeEach(() => {
  calls = []
  memory = {
    available: true,
    location: 'C0TRV',
    total: 1,
    offset: 0,
    limit: 25,
    entries: [
      { id: 'm1', type: 'fact', content: 'Team trips include a checked bag', created_at: '2026-10-20T10:00:00Z', updated_at: '2026-10-20T10:00:00Z', last_used_at: '2026-10-27T10:00:00Z', source_conversation_id: null, inactive: false },
    ],
  }
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url, init })
      if (url.includes('/conversations?'))
        return new Response(
          JSON.stringify({
            location: 'C0TRV',
            tenant_id: 'corp',
            total: 1,
            offset: 0,
            limit: 25,
            conversations: [{ conversation_id: 'conv-1', title: 'Lisbon offsite itinerary', status: 'active', channel: 'slack', created_at: null, updated_at: '2026-10-28T14:31:00Z', turns: 7, started_by: 'Ben', speakers: ['Ben', 'Alice'], more_speakers: 0 }],
          }),
        )
      if (url.includes('/memory/forget')) return new Response(JSON.stringify({ forgotten: true }))
      if (url.includes('/memory')) return new Response(JSON.stringify(memory))
      if (init?.method === 'POST') return new Response(JSON.stringify({ result: {} }))
      return new Response(JSON.stringify({ channels: [slack([TRAVEL, OFFSITE, MARKETING])] }))
    }),
  )
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

const posted = () => calls.filter((call) => call.init?.method === 'POST').map((call) => ({ url: call.url, body: JSON.parse(String(call.init?.body)) }))

async function openTravel(ids: string[] = ALL) {
  render(<ChannelsPage project="travel" permissions={permissions(...ids)} />)
  fireEvent.click(within(await screen.findByTestId('location-C0TRV')).getByRole('button', { name: 'Open' }))
}

it('filters locations by status, with counts, and offers to review a request', async () => {
  render(<ChannelsPage project="travel" permissions={permissions(...ALL)} />)
  expect(await screen.findByRole('tab', { name: 'All (3)' })).toBeInTheDocument()
  fireEvent.click(screen.getByRole('tab', { name: 'Requested (1)' }))
  expect(screen.getByTestId('location-C0OFF')).toHaveTextContent('Review & enable')
  expect(screen.getByTestId('location-C0OFF')).toHaveTextContent('2 person(s) asked an operator')
  expect(screen.queryByTestId('location-C0TRV')).toBeNull()
  fireEvent.click(screen.getByRole('tab', { name: 'Disabled (1)' }))
  expect(screen.getByTestId('location-C0MKT')).toBeInTheDocument()
})

it('enables a requested location only after its consequences are confirmed', async () => {
  render(<ChannelsPage project="travel" permissions={permissions(...ALL)} />)
  fireEvent.click(within(await screen.findByTestId('location-C0OFF')).getByRole('button', { name: 'Review & enable' }))
  fireEvent.click(screen.getByRole('button', { name: 'Enable' }))
  const dialog = screen.getByRole('dialog', { name: 'Enable C0OFF?' })
  expect(dialog).toHaveTextContent('default service account')
  expect(posted()).toEqual([])
  fireEvent.click(within(dialog).getByRole('button', { name: 'Enable' }))
  await vi.waitFor(() => expect(posted()).toHaveLength(1))
  expect(posted()[0]).toEqual({ url: '/api/agents/travel/channels/slack/actions', body: { name: 'enable', location: 'C0OFF' } })
})

it('names the permission every disabled control needs', async () => {
  await openTravel([CHANNELS_READ])
  expect(screen.getByRole('button', { name: 'Disable' })).toBeDisabled()
  expect(screen.getByText('Needs Manage channel locations')).toBeInTheDocument()
  expect(screen.getAllByText('Needs Manage project users')[0]).toBeInTheDocument()
  expect(screen.getAllByText('Needs Manage project scopes')).toHaveLength(2)
  fireEvent.click(screen.getByRole('tab', { name: 'Conversations' }))
  expect(screen.getByText(/Needs Read conversations/)).toBeInTheDocument()
  fireEvent.click(screen.getByRole('tab', { name: 'Memory' }))
  expect(screen.getByText(/Needs Read location memory/)).toBeInTheDocument()
  // Nothing was read that the operator may not see.
  expect(calls.some((call) => call.url.includes('/locations/'))).toBe(false)
})

it('saves roles, grants and denies each on its own, naming only that part', async () => {
  await openTravel()
  fireEvent.click(screen.getByRole('checkbox', { name: 'trip-viewer' }))
  fireEvent.click(screen.getByRole('button', { name: 'Save roles' }))
  await vi.waitFor(() => expect(posted()).toHaveLength(1))
  expect(posted()[0].body).toEqual({ name: 'set_access', location: 'C0TRV', arguments: { roles: ['slack-location', 'trip-planner', 'trip-viewer'] } })

  fireEvent.click(screen.getByRole('button', { name: 'Remove connections:weather' }))
  fireEvent.click(screen.getByRole('button', { name: 'Save direct grants' }))
  await vi.waitFor(() => expect(posted()).toHaveLength(2))
  expect(posted()[1].body.arguments).toEqual({ direct_scopes: [] })

  fireEvent.change(screen.getByLabelText('Add to Denies'), { target: { value: 'connections:hotelbeds' } })
  fireEvent.click(within(screen.getByRole('group', { name: 'Denies' })).getByRole('button', { name: 'Add' }))
  fireEvent.click(screen.getByRole('button', { name: 'Save denies' }))
  await vi.waitFor(() => expect(posted()).toHaveLength(3))
  expect(posted()[2].body.arguments).toEqual({ denied_scopes: ['connections:hotelbeds', 'trips:book'] })
})

it('assigns a location to a service account only after confirming, and says who shares it', async () => {
  await openTravel()
  const part = screen.getByRole('group', { name: 'Service account' })
  expect(part).toHaveTextContent('#ops')
  fireEvent.change(within(part).getByLabelText('Assigned to'), { target: { value: 'sales' } })
  fireEvent.click(within(part).getByRole('button', { name: 'Assign' }))
  expect(posted()).toEqual([])
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Assign' }))
  await vi.waitFor(() => expect(posted()).toHaveLength(1))
  expect(posted()[0].body).toEqual({ name: 'assign', location: 'C0TRV', arguments: { service_account: 'sales' } })
})

it('stops a whole service account only after confirming', async () => {
  await openTravel()
  fireEvent.click(screen.getByRole('button', { name: 'Stop service account' }))
  fireEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Stop' }))
  await vi.waitFor(() => expect(posted()).toHaveLength(1))
  expect(posted()[0].body).toMatchObject({ name: 'disable_service_account', location: 'C0TRV' })
})

it('reads effective permissions with where each comes from, and says when that is unknown', async () => {
  await openTravel()
  const effective = screen.getByTestId('effective')
  expect(effective).toHaveTextContent('Denied · overrides role trip-planner')
  expect(effective).toHaveTextContent('trips:searchrole trip-plannerAllowed')
  expect(effective).toHaveTextContent('Source unknown')
})

it('shows each connection in its lifecycle state, never claiming the provider is healthy', async () => {
  await openTravel()
  fireEvent.click(screen.getByRole('tab', { name: 'Connections' }))
  expect(screen.getByTestId('connection-amadeus')).toHaveTextContent('Connected')
  expect(screen.getByTestId('connection-amadeus')).toHaveTextContent('Whether the provider answers is not checked')
  expect(screen.getByTestId('connection-gdrive')).toHaveTextContent('Authorization pending')
  expect(screen.getByTestId('connection-hotelbeds')).toHaveTextContent('Permission missing')
  expect(screen.getByTestId('connection-weather')).toHaveTextContent('Unbound')
  expect(screen.getByTestId('connection-weather')).toHaveTextContent('by M. H.')

  fireEvent.click(within(screen.getByTestId('connection-amadeus')).getByRole('button', { name: 'Access check' }))
  const check = screen.getByRole('region', { name: 'Access check for Amadeus' })
  expect(check).toHaveTextContent('Unknown — ragbits does not probe providers')
  expect(check).toHaveTextContent('Not observed since this credential was bound')
})

it('unbinds a shared credential and cancels a pending consent only after confirming', async () => {
  await openTravel()
  fireEvent.click(screen.getByRole('tab', { name: 'Connections' }))
  fireEvent.click(within(screen.getByTestId('connection-amadeus')).getByRole('button', { name: 'Unbind' }))
  const unbind = screen.getByRole('dialog', { name: 'Unbind Amadeus from #travel?' })
  expect(unbind).toHaveTextContent('The shared credential itself is not deleted.')
  fireEvent.click(within(unbind).getByRole('button', { name: 'Unbind' }))
  await vi.waitFor(() => expect(posted()).toHaveLength(1))
  expect(posted()[0].body).toEqual({ name: 'unbind_connection', location: 'C0TRV', arguments: { connection: 'amadeus' } })
  await vi.waitFor(() => expect(screen.queryByRole('dialog')).toBeNull())

  fireEvent.click(within(screen.getByTestId('connection-gdrive')).getByRole('button', { name: 'Cancel authorization' }))
  const cancel = screen.getByRole('dialog', { name: 'Cancel the authorization of Gdrive?' })
  fireEvent.click(within(cancel).getByRole('button', { name: 'Cancel authorization' }))
  await vi.waitFor(() => expect(posted()).toHaveLength(2))
  expect(posted()[1].body).toEqual({ name: 'cancel_consent', location: 'C0TRV', arguments: { connection: 'gdrive' } })
})

it('lists the location’s own conversations from the project and links each to the viewer', async () => {
  await openTravel()
  fireEvent.click(screen.getByRole('tab', { name: 'Conversations' }))
  const link = await screen.findByRole('link', { name: 'Lisbon offsite itinerary' })
  expect(link.getAttribute('href')).toBe('/admin/conversation?agent=travel&tenant=corp&id=conv-1')
  expect(calls.some((call) => call.url === '/api/agents/travel/channels/slack/locations/C0TRV/conversations?offset=0&limit=25')).toBe(true)
  expect(screen.getByText('Ben, Alice')).toBeInTheDocument()
})

it('browses and forgets the location’s memory behind their own permissions', async () => {
  await openTravel()
  fireEvent.click(screen.getByRole('tab', { name: 'Memory' }))
  expect(await screen.findByTestId('memory-m1')).toHaveTextContent('Team trips include a checked bag')
  fireEvent.click(within(screen.getByTestId('memory-m1')).getByRole('button', { name: 'Forget' }))
  const dialog = screen.getByRole('dialog', { name: 'Forget this memory?' })
  fireEvent.click(within(dialog).getByRole('button', { name: 'Forget' }))
  await vi.waitFor(() => expect(posted().some((call) => call.url.endsWith('/memory/forget'))).toBe(true))
  expect(posted().find((call) => call.url.endsWith('/memory/forget'))?.body).toEqual({ memory_id: 'm1' })
  cleanup()

  await openTravel([CHANNELS_READ, CHANNELS_MEMORY_READ])
  fireEvent.click(screen.getByRole('tab', { name: 'Memory' }))
  expect(await screen.findByTestId('memory-m1')).toHaveTextContent('Needs Forget location memory')
  expect(within(screen.getByTestId('memory-m1')).queryByRole('button', { name: 'Forget' })).toBeNull()
})

it('says why memory is unavailable rather than showing nothing', async () => {
  memory = { available: false, reason: 'Memory is switched off on this server.' }
  await openTravel()
  fireEvent.click(screen.getByRole('tab', { name: 'Memory' }))
  expect(await screen.findByText('Memory is switched off on this server.')).toBeInTheDocument()
})

function servingTravel(onPost: (body: Record<string, unknown>) => Response | null = () => null) {
  let current: ChannelLocation = { ...TRAVEL }
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url, init })
      if (init?.method === 'POST') {
        const body = JSON.parse(String(init.body))
        const answer = onPost(body)
        if (answer) return answer
        if (body.name === 'set_access') current = { ...current, ...body.arguments }
        if (body.name === 'bind_connection') return new Response(JSON.stringify({ result: { authorize_url: 'https://idp.example/authorize?state=s1' } }))
        return new Response(JSON.stringify({ result: {} }))
      }
      if (url.includes('/memory')) return new Response(JSON.stringify(memory))
      return new Response(JSON.stringify({ channels: [slack([current, OFFSITE])] }))
    }),
  )
}

it('keeps an unsaved deny while the roles are saved and reloaded', async () => {
  servingTravel()
  await openTravel()
  fireEvent.change(screen.getByLabelText('Add to Denies'), { target: { value: 'connections:hotelbeds' } })
  fireEvent.click(within(screen.getByRole('group', { name: 'Denies' })).getByRole('button', { name: 'Add' }))
  fireEvent.click(screen.getByRole('checkbox', { name: 'trip-viewer' }))
  fireEvent.click(screen.getByRole('button', { name: 'Save roles' }))
  expect(await screen.findByText('Roles saved. Grants and denies unchanged.')).toBeInTheDocument()
  expect(screen.getByRole('checkbox', { name: 'trip-viewer' })).toBeChecked()
  // The deny draft survived the reload that re-rendered the location with its new roles.
  expect(within(screen.getByRole('group', { name: 'Denies' })).getByText('connections:hotelbeds')).toBeInTheDocument()
  expect(screen.getByRole('button', { name: 'Save denies' })).toBeEnabled()
})

it('asks before enabling a location by id, as it does from the detail', async () => {
  servingTravel()
  render(<ChannelsPage project="travel" permissions={permissions(...ALL)} />)
  fireEvent.change(await screen.findByLabelText('Channel id'), { target: { value: 'C0NEW' } })
  fireEvent.click(screen.getByRole('button', { name: 'Enable a location' }))
  expect(posted()).toEqual([])
  const dialog = screen.getByRole('dialog', { name: 'Enable C0NEW?' })
  fireEvent.click(within(dialog).getByRole('button', { name: 'Enable' }))
  await vi.waitFor(() => expect(posted()).toHaveLength(1))
  expect(posted()[0].body).toEqual({ name: 'enable', location: 'C0NEW', arguments: { channel_type: 'channel' } })
})

it('keeps a refused forget in its dialog, to retry', async () => {
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url, init })
      if (url.includes('/memory/forget')) return new Response(JSON.stringify({ detail: 'That memory is already gone.' }), { status: 422 })
      if (url.includes('/memory')) return new Response(JSON.stringify(memory))
      return new Response(JSON.stringify({ channels: [slack([TRAVEL])] }))
    }),
  )
  await openTravel()
  fireEvent.click(screen.getByRole('tab', { name: 'Memory' }))
  fireEvent.click(within(await screen.findByTestId('memory-m1')).getByRole('button', { name: 'Forget' }))
  const dialog = screen.getByRole('dialog', { name: 'Forget this memory?' })
  fireEvent.click(within(dialog).getByRole('button', { name: 'Forget' }))
  expect(await within(dialog).findByRole('alert')).toHaveTextContent('That memory is already gone.')
  expect(screen.getByRole('dialog', { name: 'Forget this memory?' })).toBeInTheDocument()
  expect(within(dialog).getByRole('button', { name: 'Forget' })).toBeEnabled()
})

it('keeps the consent page’s link on screen in case the popup was blocked', async () => {
  servingTravel()
  const opened = vi.fn(() => null)
  vi.stubGlobal('open', opened)
  await openTravel()
  fireEvent.click(screen.getByRole('tab', { name: 'Connections' }))
  const weather = screen.getByTestId('connection-weather')
  expect(within(weather).getByRole('button', { name: 'Bind again' })).toBeEnabled()
  const drive: ChannelLocation = TRAVEL
  expect(drive.bindings?.some((b) => b.connection === 'gdrive')).toBe(true)
  cleanup()

  const revokedAccount = { ...TRAVEL, bindings: [binding('gcal', { credential: 'account', state: 'unbound' })] }
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url, init })
      if (init?.method === 'POST') return new Response(JSON.stringify({ result: { authorize_url: 'https://idp.example/authorize?state=s1' } }))
      return new Response(JSON.stringify({ channels: [slack([revokedAccount])] }))
    }),
  )
  await openTravel()
  fireEvent.click(screen.getByRole('tab', { name: 'Connections' }))
  fireEvent.click(within(screen.getByTestId('connection-gcal')).getByRole('button', { name: 'Authorize for #travel' }))
  const link = await screen.findByRole('link', { name: "open the provider's consent page" })
  expect(link.getAttribute('href')).toBe('https://idp.example/authorize?state=s1')
  expect(opened).toHaveBeenCalled()
})

it('opens a location in place of the channel’s setup, with focus on its heading', async () => {
  const withSetup = { ...slack([TRAVEL]), files: [{ label: 'Slack app manifest', filename: 'm.json', content: '{}', media_type: 'application/json', help: null }] }
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify({ channels: [withSetup] }))))
  render(<ChannelsPage project="travel" permissions={permissions(...ALL)} />)
  await screen.findByText('Slack app manifest')
  fireEvent.click(within(await screen.findByTestId('location-C0TRV')).getByRole('button', { name: 'Open' }))
  expect(screen.queryByText('Slack app manifest')).toBeNull()
  expect(document.activeElement?.tagName).toBe('H2')
  expect(document.activeElement).toHaveTextContent('#travel')
  fireEvent.click(screen.getByRole('button', { name: '← Locations' }))
  expect(screen.getByText('Slack app manifest')).toBeInTheDocument()
})

it('binds a named shared credential the operator picks, and switches it', async () => {
  const hotel = binding('hotelbeds', {
    choices: [
      { id: 'production', label: 'Hotelbeds · production key', configured: true },
      { id: 'sandbox', label: 'Hotelbeds · sandbox', configured: true },
      { id: 'legacy', label: 'Hotelbeds · legacy', configured: false },
    ],
    state: 'unbound',
  })
  const location = { ...TRAVEL, bindings: [hotel] }
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, init?: RequestInit) => {
      calls.push({ url, init })
      if (init?.method === 'POST') return new Response(JSON.stringify({ result: { bound: 'shared' } }))
      return new Response(JSON.stringify({ channels: [slack([location])] }))
    }),
  )
  await openTravel()
  fireEvent.click(screen.getByRole('tab', { name: 'Connections' }))
  fireEvent.click(within(screen.getByTestId('connection-hotelbeds')).getByRole('button', { name: 'Bind credential' }))
  const dialog = screen.getByRole('dialog', { name: 'Bind Hotelbeds to #travel' })
  expect(within(dialog).getByRole('radio', { name: /legacy/ })).toBeDisabled()
  expect(dialog).toHaveTextContent('Not set up on this server')
  fireEvent.click(within(dialog).getByRole('radio', { name: /sandbox/ }))
  fireEvent.click(within(dialog).getByRole('button', { name: 'Bind credential' }))
  await vi.waitFor(() => expect(posted()).toHaveLength(1))
  expect(posted()[0].body).toEqual({ name: 'bind_connection', location: 'C0TRV', arguments: { connection: 'hotelbeds', credential: 'sandbox' } })
  cleanup()

  const bound = { ...TRAVEL, bindings: [{ ...hotel, bound: true, available: true, effective: true, state: 'connected' as const, choice: 'sandbox' }] }
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    calls.push({ url, init })
    if (init?.method === 'POST') return new Response(JSON.stringify({ result: { bound: 'shared' } }))
    return new Response(JSON.stringify({ channels: [slack([bound])] }))
  }))
  await openTravel()
  fireEvent.click(screen.getByRole('tab', { name: 'Connections' }))
  expect(screen.getByTestId('connection-hotelbeds')).toHaveTextContent('Bound to Hotelbeds · sandbox')
  fireEvent.click(within(screen.getByTestId('connection-hotelbeds')).getByRole('button', { name: 'Switch credential' }))
  const switching = screen.getByRole('dialog', { name: 'Switch Hotelbeds for #travel' })
  expect(within(switching).getByRole('radio', { name: /sandbox/ })).toBeDisabled()
  expect(within(switching).getByRole('radio', { name: /production/ })).toBeChecked()
})
